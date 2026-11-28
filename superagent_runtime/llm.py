"""DeepSeek 的结构化判断与原生工具调用，重试预算以一次模型步骤为单位。"""

import os
import time

from openai import APIConnectionError, APIError, APIStatusError, OpenAI

from .store import pack


def request(messages, *, tools=None, schema=None):
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise RuntimeError("缺少 DEEPSEEK_API_KEY")
    parameters = {"model": "deepseek-flash", "messages": messages, "max_tokens": 4096,
                  "extra_body": {"thinking": {"type": "disabled"}}}
    if schema is not None:
        parameters["response_format"] = {"type": "json_object"}
    elif tools:
        parameters["tools"] = tools
    with OpenAI(api_key=key, base_url="https://api.deepseek.com", timeout=60, max_retries=0) as client:
        for attempt in range(2):
            try:
                response = client.chat.completions.create(**parameters)
                if not response.choices or response.choices[0].finish_reason not in ("stop", "tool_calls"):
                    raise ValueError("模型未完成回复")
                message = response.choices[0].message
                if schema is not None:
                    return schema.model_validate_json(message.content or "").model_dump()
                calls = [{"id": item.id, "type": "function", "function": {
                    "name": item.function.name, "arguments": item.function.arguments,
                }} for item in (message.tool_calls or [])]
                if not calls and not (message.content or "").strip():
                    raise ValueError("模型返回为空")
                value = {"role": "assistant", "content": message.content or ""}
                if calls:
                    value["tool_calls"] = calls
                return value
            except ValueError:
                failure = "DeepSeek 未返回有效结构化结果"
            except APIStatusError as exc:
                failure = f"DeepSeek 请求失败（HTTP {exc.status_code}）"
                if exc.status_code not in (408, 429) and not 500 <= exc.status_code < 600:
                    raise RuntimeError(failure) from None
            except APIConnectionError:
                failure = "DeepSeek 连接失败或超时"
            except APIError:
                raise RuntimeError("DeepSeek 调用失败") from None
            if attempt == 0:
                time.sleep(0.5)
    raise RuntimeError(failure)


def run_loop(ctx, instruction, context, toolbox, *, max_steps=12):
    """重建同一份工具消息轨迹，已提交模型与工具步骤均按固定键复用。"""
    # 模型消息字符串使用规范化 JSON，保证从数据库恢复后字典顺序变化不会改变步骤输入。
    messages = [{"role": "system", "content": instruction},
                {"role": "user", "content": pack(context)}]
    for index in range(max_steps):
        def call(steers):
            steers = toolbox.filter_steers(index, steers)
            additions = [{"role": "user", "content": pack(item)} for item in steers]
            reply = request(messages + additions, tools=toolbox.schemas())
            return {"steering": additions, "reply": reply}

        saved = ctx.model(f"agent.model.{index}", call, inputs=[messages, toolbox.names()])
        messages.extend(saved["steering"])
        reply = saved["reply"]
        messages.append(reply)
        calls = reply.get("tool_calls") or []
        if not calls:
            return {"reply": reply["content"]}
        # 一个 assistant 回合的原生工具结果必须连续返回；图片是用户内容块，待整批结算后追加。
        image_messages = []
        for call_index, invocation in enumerate(calls):
            function = invocation["function"]
            key = f"agent.tool.{index}.{call_index}"
            result = toolbox.execute(key, function["name"], function["arguments"])
            if toolbox.handed_back:
                return {"handed_back": True}
            # 图片通过独立图片块进入模型上下文，工具的文字结果记录尺寸和读取位置。
            image = result.get("image") if isinstance(result, dict) else None
            text = {k: v for k, v in result.items() if k != "image"} if image else result
            messages.append({"role": "tool", "tool_call_id": invocation["id"],
                             "content": pack(text)})
            if image:
                image_messages.append({"role": "user", "content": [
                    {"type": "text", "text": f"工具调用 {invocation['id']} 返回的图片：{result['file_path']}"},
                    {"type": "image_url", "image_url": {"url": image}},
                ]})
        messages.extend(image_messages)
    raise RuntimeError("本轮工具调用超过 12 个模型步骤，请缩小任务范围")
