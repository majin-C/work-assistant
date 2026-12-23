"""统一聊天消息及 DSH 风格的原生引用元数据。"""

import json
from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator


Identifier = Annotated[str, Field(min_length=1, max_length=256)]
ChatType = Literal["group", "direct"]
Segment = Annotated[str, Field(max_length=16_384)]


class MessageMeta(BaseModel):
    """保留来源平台的直接回复、话题根和线程 ID，名称与 DSH 的 meta 一致。"""

    model_config = ConfigDict(extra="forbid")
    parentId: Identifier | None = None
    rootId: Identifier | None = None
    threadId: Identifier | None = None


class Message(BaseModel):
    # 消息与引用 ID 都以所属聊天为作用域。时间须带时区，宿主统一存成 UTC。
    model_config = ConfigDict(extra="forbid")
    message_id: Identifier
    chat_type: ChatType
    chat_id: Identifier
    sender_id: Identifier
    text: Annotated[str, Field(min_length=1, max_length=8192)]
    source: Literal["local", "feishu"] = "local"
    at: AwareDatetime | None = None
    meta: MessageMeta = Field(default_factory=MessageMeta)
    mentions_agent: bool = False
    reply_to_task_id: Identifier | None = None
    segments: Annotated[list[Segment], Field(min_length=1, max_length=16)] | None = None

    @field_validator("at")
    @classmethod
    def utc_timestamp(cls, value):
        # 相同时刻使用不同的时区表示也规范成同一请求，重投比较不会发生伪冲突。
        try:
            return value.astimezone(timezone.utc) if value is not None else None
        except OverflowError as exc:
            # 带偏移的本地时间即使在有效年份内，转 UTC 也可能越界。让 HTTP 返回字段校验错误。
            raise ValueError("消息时间换算为 UTC 后超出支持范围") from exc


def message_time(value):
    """缺少平台时间时仅在首次入库生成接收时间，避免重投影响请求去重。"""
    instant = datetime.fromisoformat(value) if value else datetime.now(timezone.utc)
    return instant.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def message_view(payload, at):
    """模型使用的消息投影，保留发言人、时间和引用关系，原始请求另用于幂等比较。"""
    return {key: payload[key] for key in ("message_id", "sender_id", "text", "source", "meta")} | {"at": at}


def read_message(db, chat_sid, message_id, source):
    """始终带当前聊天范围查原文，即使消息未触发任务或已超出最近历史窗口。"""
    row = db.execute(
        "SELECT payload,at FROM messages WHERE sid=? AND message_id=? AND source=? AND state='done'",
        (chat_sid, message_id, source),
    ).fetchone()
    return message_view(json.loads(row["payload"]), row["at"]) if row else None


def reply_context(db, chat_sid, message, trigger_id):
    """按原生 parentId 附上有界摘要，并给出以当前输入为权限锚点的全文资源。"""
    parent = message["meta"]["parentId"]
    if parent is None:
        return None
    reference = {"message_id": parent, "read": {"resource": "parent", "trigger_id": trigger_id}}
    original = read_message(db, chat_sid, parent, message["source"])
    if original:
        reference.update(sender_id=original["sender_id"], at=original["at"],
                         preview=" ".join(original["text"].split())[:160])
    return reference
