"""从 Worker 的持久化执行记录还原 Dream 的只读会话分支。"""

import json

from .context_compact import ContextCompactor
from .memory import SECRET, load_recall, load_stage_args
from .store import pack


def original_messages(db, turn):
    """Pi 每次压缩前已保存原始输入。取本次新增部分，避免重复历史或把摘要当作原文。"""
    turn_id = turn["id"]
    baseline = db.execute("SELECT json_array_length(value) FROM steps WHERE turn=? AND key='pi.context'",
                          (turn_id,)).fetchone()
    last_step = None
    for row in db.execute(
        """SELECT CAST(substr(key,12) AS INTEGER) AS n, json_extract(spec,'$[1][0]') AS raw
           FROM steps WHERE turn=? AND key GLOB 'pi.prepare.*' ORDER BY n""", (turn_id,)
    ):
        messages = json.loads(row["raw"])
        if row["n"] == 0:
            # 第一次输入的前缀是旧轮次的 Pi 基线，后面才是本轮请求及已接收的插话。
            if baseline is None or baseline[0] >= len(messages):
                raise ValueError("Worker 轮次缺少可还原的原始输入")
            start = baseline[0]
        else:
            # 上一模型回答、整批工具结果（包括校验失败）和新插话都在上次压缩之后追加。
            # 从最近的 assistant 起读取，连手动 compact 移走的工具原文也可恢复。
            start = next((i for i in reversed(range(len(messages))) if messages[i]["role"] == "assistant"), None)
            if last_step != row["n"] - 1 or start is None:
                raise ValueError("Worker 的历史步骤不连续")
        yield from messages[start:]
        last_step = row["n"]

    if last_step is None:
        # 尚未发出模型请求就结算的轮次仍有原始入队消息，例如在判断任务归属时发生故障。
        if db.execute("SELECT 1 FROM steps WHERE turn=? AND key GLOB 'pi.model.*' LIMIT 1", (turn_id,)).fetchone():
            raise ValueError("已调用模型的轮次缺少压缩前的历史记录")
        yield {"role": "user", "content": turn["prompt"]}
    else:
        # 最后一次回答之后没有下一份 prepare。超限补救成功时取同一步的 retry 回答。
        key = f"pi.model.{last_step}"
        row = db.execute("""SELECT value FROM steps WHERE turn=? AND key IN (?,?) AND state='done'
                            ORDER BY key DESC LIMIT 1""", (turn_id, key, key + ".retry")).fetchone()
        answer = json.loads(row[0]) if row else {}
        if answer.get("role") == "assistant":
            yield answer
            if answer["stop_reason"] == "stop":
                return
            # 工具批次中途结算失败时，Pi 还没有下一份 prepare。保留已经提交的工具结果。
            for result in db.execute("""SELECT key,state,value FROM steps WHERE turn=? AND key GLOB ?
                                        AND instr(key,'/')=0 ORDER BY rowid""",
                                     (turn_id, f"pi.tool.{last_step}.*")):
                yield {"role": "toolResult", "step": result["key"], "state": result["state"],
                       "content": json.loads(result["value"]) if result["value"] else None}
    output = json.loads(turn["output"] or "null")
    if output and output.get("reply"):
        yield {"role": "assistant", "content": output["reply"]}


def transcript_blocks(store, task, through_turn):
    """只读已冻结范围的原任务。正文作为带角色的数据，历史工具调用不会进入执行器。"""
    with store.connection() as db:
        for turn in db.execute(
            """SELECT id,prompt,state,output,error FROM turns WHERE sid=? AND id<=?
               AND state IN ('done','failed') AND coalesce(json_extract(output,'$.handed_back'),0)=0
               ORDER BY id""", (task, through_turn)
        ):
            yield {"type": "text", "text": f"\n[Worker 轮次 {turn['id']}]\n"}
            auto = db.execute("""SELECT json_extract(value,'$.recall_file') FROM steps
                                 WHERE turn=? AND key='worker.memory' AND state='done'""", (turn["id"],)).fetchone()
            if auto and auto[0]:
                yield {"type": "text", "text": "[当时召回的参考资料]\n" + load_recall(store.memory_dir, auto[0])}
            for message in original_messages(db, turn):
                # 保留角色、工具名及调用编号。图片沿用模型的原生图片输入，不能把 base64 当作文字证据。
                label = {key: message[key] for key in ("role", "tool_name", "tool_call_id", "is_error", "step", "state")
                         if key in message}
                yield {"type": "text", "text": "\n" + pack(label) + "\n"}
                content = message["content"]
                blocks = content if isinstance(content, list) else [content]
                for block in blocks:
                    if isinstance(block, dict) and block.get("type") == "toolCall" and block["name"] == "memory_stage":
                        block = {**block, "arguments": load_stage_args(store.memory_dir, task, block["arguments"])}
                    if isinstance(block, dict) and block.get("type") == "image":
                        url = f"data:{block['mime_type']};base64,{block['data']}"
                        yield {"type": "image_url", "image_url": {"url": url}}
                    else:
                        value = block["text"] if isinstance(block, dict) and block.get("type") == "text" else block
                        yield {"type": "text", "text": value if isinstance(value, str) else pack(value)}
                if message.get("tool_name") == "memory_search":
                    ref = (message.get("details") or {}).get("recall_file")
                    if ref:
                        yield {"type": "text", "text": load_recall(store.memory_dir, ref)}
            if turn["error"]:
                yield {"type": "text", "text": "\n[轮次失败] " + turn["error"]}


def history_pages(store, task, through_turn):
    """复用现有的文本审核预算，按顺序分页。单条超长工具输出也逐字覆盖。"""
    limit = ContextCompactor.SUMMARY_INPUT_CHAR_LIMIT
    page, size = [], 0
    for block in transcript_blocks(store, task, through_turn):
        if block["type"] == "image_url":
            # 单张图片是不可拆分的消息。独立分页也避免多张图片集中撑满同一模型请求。
            if page:
                yield "".join(page)
                page, size = [], 0
            yield [block]
            continue
        text = SECRET.sub("[已省略凭证]", block["text"])
        # 能整段放入新页时保留完整消息。只有单个块本身超过预算才在块内切分。
        if page and size + len(text) > limit:
            yield "".join(page)
            page, size = [], 0
        offset = 0
        while offset < len(text):
            end = min(len(text), offset + limit - size)
            page.append(text[offset:end])
            size += end - offset
            offset = end
            if size == limit:
                yield "".join(page)
                page, size = [], 0
    if page:
        yield "".join(page)
