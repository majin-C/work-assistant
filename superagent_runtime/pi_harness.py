"""用本地 Python Pi 驱动模型和工具循环，SQLite 负责业务任务的持久恢复。

Pi 的 AgentHarness v4 仍是 scaffold，因此这里使用已实现的 run_agent_loop、
工具协议和 compaction 模块。适配器只连接模型传输、检查点和现有工具权限。
"""

import asyncio
import json

from pydantic import TypeAdapter
from pi_agent import AgentContext, AgentLoopConfig, AgentTool, AgentToolResult, run_agent_loop
from pi_agent.harness.compaction.compaction import (
    DEFAULT_COMPACTION_SETTINGS,
    compact,
    estimate_context_tokens,
    estimate_tokens,
    prepare_compaction,
    should_compact,
)
from pi_agent.harness.messages import (
    CompactionSummaryMessage,
    convert_to_llm,
    create_compaction_summary_message,
)
from pi_ai.api_registry import register_api_provider
from pi_ai.models_runtime import Models
from pi_ai.stream import complete_simple
from pi_ai.types import (
    AssistantMessage,
    EventDone,
    EventError,
    ImageContent,
    Model,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)

from . import llm
from .store import pack


# 128k 是本服务采用的上下文预算；保留 Pi 默认的压缩余量与近期消息预算。
# 模型 ID、HTTP 重试与凭证仍由唯一的 llm.request 传输入口管理。
MODEL = Model(id="deepseek-flash", name="DeepSeek", provider="deepseek",
              api="superagent-deepseek", base_url="https://api.deepseek.com",
              context_window=128000, max_tokens=4096)
MESSAGE = TypeAdapter(UserMessage | AssistantMessage | ToolResultMessage | CompactionSummaryMessage)


def _dump(messages):
    """Pi 为工具结果生成实时戳；规范化后，进程重放不会改变步骤输入。"""
    return [message.model_dump(mode="json") | {"timestamp": 0} for message in messages]


def _load(messages):
    return [MESSAGE.validate_python(message) for message in messages]


def _openai_messages(context):
    """将 Pi 消息映射到既有 DeepSeek 传输，保留原生工具 ID 和图片内容。

    同一批工具结果必须连续；图片统一放到这批结果之后的用户图片消息中。
    这里只做协议转换，不决定下一步调用什么工具。
    """
    messages = []
    if context.system_prompt:
        messages.append({"role": "system", "content": context.system_prompt})
    images = []
    for message in context.messages:
        if message.role != "toolResult" and images:
            messages.append({"role": "user", "content": images})
            images = []
        if message.role == "assistant":
            value = {"role": "assistant", "content": "".join(
                block.text for block in message.content if isinstance(block, TextContent))}
            calls = [{"id": block.id, "type": "function", "function": {
                "name": block.name, "arguments": pack(block.arguments),
            }} for block in message.content if isinstance(block, ToolCall)]
            if calls:
                value["tool_calls"] = calls
        elif message.role == "toolResult":
            value = {"role": "tool", "tool_call_id": message.tool_call_id,
                     "content": "".join(block.text for block in message.content if isinstance(block, TextContent))}
            images.extend({"type": "image_url", "image_url": {
                "url": f"data:{block.mime_type};base64,{block.data}",
            }} for block in message.content if isinstance(block, ImageContent))
        else:
            content = message.content
            if isinstance(content, list):
                content = [{"type": "text", "text": block.text} if isinstance(block, TextContent)
                           else {"type": "image_url", "image_url": {
                               "url": f"data:{block.mime_type};base64,{block.data}"}} for block in content]
            value = {"role": "user", "content": content}
        messages.append(value)
    if images:
        messages.append({"role": "user", "content": images})
    return messages


class DeepSeekProvider:
    """Pi 的模型接口适配：普通推理和 Pi 压缩共用相同的 HTTP 重试预算。"""

    async def stream_simple(self, model, context, options=None):
        tools = [{"type": "function", "function": {
            "name": tool.name, "description": tool.description, "parameters": tool.parameters,
        }} for tool in context.tools or []]
        try:
            reply = llm.request(_openai_messages(context), tools=tools or None,
                                max_tokens=min(options.max_tokens or model.max_tokens, model.max_tokens)
                                if options else model.max_tokens)
            content = [TextContent(text=reply["content"])] if reply["content"] else []
            for call in reply.get("tool_calls", []):
                content.append(ToolCall(id=call["id"], name=call["function"]["name"],
                                        arguments=json.loads(call["function"]["arguments"])))
            message = AssistantMessage(content=content, api=model.api, provider=model.provider,
                                       model=model.id, timestamp=0,
                                       stop_reason="toolUse" if reply.get("tool_calls") else "stop")
        except Exception as exc:
            # Pi 要求模型故障编码成 error 消息；外层在保存成功检查点之前将其抛出。
            message = AssistantMessage(content=[], api=model.api, provider=model.provider,
                                       model=model.id, timestamp=0, stop_reason="error", error_message=str(exc))
            yield EventError(reason="error", error=message)
            return
        yield EventDone(reason=message.stop_reason, message=message)

    stream = stream_simple


register_api_provider(MODEL.api, DeepSeekProvider(), source_id="superagent")


class _RuntimeFailure(BaseException):
    """让租约丢失等运行库故障穿透 Pi 的普通工具异常处理，禁止继续提交结果。"""

    def __init__(self, cause):
        self.cause = cause


def run_loop(ctx, instruction, context, toolbox, *, max_steps=12):
    """一个逻辑 Session 复用一个 Pi 上下文；每次调度重建轻量循环实例。

    基线上下文先冻结为步骤，模型、压缩和工具各自有稳定步骤键。工具挂起会
    直接退出本次驱动；重领任务从冻结基线重放，已经完成的外部副作用不会重做。
    """
    def baseline(db):
        row = db.execute("SELECT messages FROM agent_contexts WHERE sid=?", (ctx.session_id,)).fetchone()
        return json.loads(row[0]) if row else []

    saved = ctx.atomic("pi.context", None, baseline)
    state = {"index": 0, "tool_index": 0, "has_tools": False, "messages": _load(saved)}

    async def transform(messages, _cancel):
        # 直接更新 Pi 的活动消息列表，使本轮后续调用和最终保存都使用压缩后的视图。
        state["messages"] = messages
        settings = DEFAULT_COMPACTION_SETTINGS
        overhead = estimate_tokens(UserMessage(content=instruction + pack(toolbox.schemas()), timestamp=0))
        tokens = estimate_context_tokens(messages)["tokens"] + overhead
        if not should_compact(tokens, MODEL.context_window, settings):
            return messages
        entries = [{"type": "message", "id": str(i), "seq": i, "timestamp": 0, "message": item}
                   if not isinstance(item, CompactionSummaryMessage) else {
                       "type": "compaction", "id": str(i), "seq": i, "timestamp": 0,
                       "summary": item.summary, "retained_tail": [],
                   } for i, item in enumerate(messages)]
        preparation = prepare_compaction(entries, settings)
        if not preparation["ok"] or not preparation["value"]:
            raise RuntimeError("Pi 无法压缩当前上下文，请缩小单条输入或工具输出")

        def summarize():
            # 在独立线程的事件循环运行 Pi 摘要请求，既有同步检查点包住整个压缩结果。
            result = asyncio.run(compact(preparation["value"], Models(), MODEL))
            if not result["ok"]:
                raise RuntimeError(f"Pi 上下文压缩失败: {result['error']}")
            value = result["value"]
            summary = create_compaction_summary_message(value["summary"], value["tokens_before"], 0)
            return _dump([summary, *value["retained_tail"]])

        reduced = await asyncio.to_thread(ctx.effect, f"pi.compact.{state['index']}", summarize,
                                          inputs=_dump(messages), replay="safe")
        messages[:] = _load(reduced)
        if should_compact(estimate_context_tokens(messages)["tokens"] + overhead, MODEL.context_window, settings):
            raise RuntimeError("Pi 压缩后仍超出上下文预算，请缩小单条输入或工具输出")
        return messages

    def steering():
        index = state["index"]
        if index >= max_steps or (index > 0 and not state["has_tools"]):
            # 最终答复已经产生时停止收取插话；运行库将它排到已有后续轮次之后。
            # 这保持同 Session 的队列顺序，避免 Pi 默认的最终答复后补问跳过队首。
            return []
        # 复用运行库的收件箱冻结语义；重放已消费边界时不会吞入后来到达的插话。
        bodies = ctx.model(f"pi.inbox.{index}", lambda items: toolbox.filter_steers(index, items))
        return [UserMessage(content=pack(body), timestamp=0) for body in bodies]

    async def stream(model, model_context, options):
        index = state["index"]
        if index >= max_steps:
            raise RuntimeError(f"本轮工具调用超过 {max_steps} 个模型步骤，请缩小任务范围")

        def request():
            response = asyncio.run(complete_simple(model, model_context, options))
            if response.stop_reason in ("error", "aborted"):
                raise RuntimeError(response.error_message or "Pi 模型请求失败")
            return _dump([response])[0]

        # 所有时间戳在比较前归一化。工具 schema 也参与输入校验，避免恢复时悄悄换协议。
        result = await asyncio.to_thread(ctx.effect, f"pi.model.{index}", request,
                                        inputs=[instruction, _dump(model_context.messages), toolbox.schemas()],
                                        replay="safe")
        state["index"] += 1
        state["tool_index"] = 0
        message = AssistantMessage.model_validate(result)
        state["has_tools"] = any(isinstance(block, ToolCall) for block in message.content)
        yield EventDone(reason=message.stop_reason, message=message)

    def bind(name):
        async def execute(_call_id, arguments, _cancel, _update):
            if toolbox.handed_back:
                return AgentToolResult(content=[TextContent(text="输入已退回 Router")], terminate=True)
            key = f"pi.tool.{state['index'] - 1}.{state['tool_index']}"
            state["tool_index"] += 1
            try:
                value = toolbox.execute(key, name, pack(arguments))
            except Exception as exc:
                raise _RuntimeFailure(exc) from exc
            image = value.get("image") if isinstance(value, dict) else None
            text = {key: item for key, item in value.items() if key != "image"} if image else value
            content = [TextContent(text=pack(text))]
            if image:
                header, data = image.split(",", 1)
                content.append(ImageContent(data=data, mime_type=header[5:].split(";", 1)[0]))
            return AgentToolResult(content=content, terminate=toolbox.handed_back)
        return execute

    async def drive():
        # 工具仍由 Toolbox 授权和 Docker 执行。顺序调用保持事务及副作用的稳定顺序。
        tools = [AgentTool(name=name, label=name, description=description,
                           parameters=schema.model_json_schema(), execute=bind(name), execution_mode="sequential")
                 for name, (schema, description) in toolbox.registry.items()]
        config = AgentLoopConfig(model=MODEL, convert_to_llm=convert_to_llm,
                                 transform_context=transform, get_steering_messages=steering,
                                 tool_execution="sequential", should_stop_after_turn=lambda _: toolbox.handed_back)
        return await run_agent_loop([UserMessage(content=pack(context), timestamp=0)],
                                    AgentContext(system_prompt=instruction, messages=_load(saved), tools=tools),
                                    config, emit=lambda _: None, stream_fn=stream)

    try:
        generated = asyncio.run(drive())
    except _RuntimeFailure as exc:
        raise exc.cause
    if toolbox.handed_back:
        # 错投消息不得污染原任务记忆；其退回动作已经在工具检查点中提交。
        return {"handed_back": True}
    reply = next((item for item in reversed(generated) if isinstance(item, AssistantMessage)), None)
    if reply is None or reply.stop_reason != "stop":
        raise RuntimeError("Pi 未生成完整答复")
    snapshot = _dump(state["messages"])

    def commit(db):
        # 与检查点共用租约事务。即便提交后进程退出，重放仍从 pi.context 的旧基线开始。
        db.execute("""INSERT INTO agent_contexts(sid,turn,messages) VALUES(?,?,?)
                      ON CONFLICT(sid) DO UPDATE SET turn=excluded.turn,messages=excluded.messages""",
                   (ctx.session_id, ctx.id, pack(snapshot)))

    ctx.atomic("pi.commit", snapshot, commit)
    return {"reply": "".join(block.text for block in reply.content if isinstance(block, TextContent))}
