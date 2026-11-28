"""从消息入口验证 DSH 风格引用、跨群边界、模型上下文和时间去重。"""

import asyncio
import json

import httpx
import pytest

from superagent_runtime import Store, chat_agent, llm, router_agent, run_worker
from superagent_runtime.agent_tools import Toolbox
from superagent_runtime.api import create_app
from superagent_runtime.router import Router
from superagent_runtime.runtime import Lease, Turn, finish_turn


def receive(router, message_id, text, *, room="group", mention=False, **extra):
    return router.accept({"chat_type": "group", "chat_id": room, "sender_id": "user",
                          "message_id": message_id, "text": text, "mentions_agent": mention, **extra})


def tool(box, key, name="orchestrator_read", **arguments):
    # 使用真实的模型工具入口，校验参数、权限范围及检查点保存均会执行。
    return box.execute(key, name, json.dumps(arguments))


def claim(store, role):
    row = store.claim("turns", 30, queue=role)
    assert row is not None
    return Toolbox(Turn(Lease(store, "turns", row, 30)), role)


def test_old_quote_is_visible_to_router_and_worker(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    original = "第三季度统计要求\n" + "保留这段原文。" * 40
    receive(router, "old", original)
    for index in range(15):
        receive(router, f"ordinary-{index}", "普通聊天")
    accepted = receive(router, "question", "按引用的要求分析", mention=True, meta={"parentId": "old"})
    seen = []

    def model(messages, **kwargs):
        context = json.loads(messages[1]["content"])
        seen.append(context)
        if "related_tickets" in context:
            if messages[-1]["role"] == "tool":
                return {"role": "assistant", "content": "已分配"}
            return {"role": "assistant", "content": "", "tool_calls": [{
                "id": "route", "type": "function", "function": {"name": "orchestrator_route",
                "arguments": json.dumps({"decisions": [{"trigger_id": accepted["trigger_id"],
                                                       "kind": "accept", "title": "季度分析"}]})}}]}
        if messages[-1]["role"] == "tool":
            result = json.loads(messages[-1]["content"])
            assert result["message"]["text"] == original
            return {"role": "assistant", "content": "已读取原文"}
        return {"role": "assistant", "content": "", "tool_calls": [{
            "id": "read", "type": "function", "function": {"name": "orchestrator_read",
            "arguments": json.dumps({"resource": context["replies_to"]["read"]})}}]}

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, router_agent.run_turn, queue="router", once=True)
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert "old" not in [m["message_id"] for m in seen[0]["input"]["group_history"]]
    summary = seen[0]["input"]["replies_to"]
    assert summary["message_id"] == "old" and len(summary["preview"]) == 160
    assert seen[2]["replies_to"] == summary
    assert seen[2]["message"]["meta"]["parentId"] == "old"
    assert store.events(router.conversation("group", "group"))[-1]["kind"] == "task.succeeded"


def test_reference_reads_keep_chat_source_and_task_boundaries(tmp_path):
    store = Store(tmp_path / "db")
    router = Router(store)
    other = receive(router, "foreign", "其他群的内容", room="other", mention=True)
    foreign_box = claim(store, "router")
    finish_turn(foreign_box.ctx, {"silent": True})
    receive(router, "another-source", "同群另一平台的原文", source="feishu")
    accepted = receive(router, "question", "引用未收录的消息", mention=True,
                       meta={"parentId": "foreign", "rootId": "another-source"})
    box = claim(store, "router")
    reference = f"trigger/{accepted['trigger_id']}"
    assert tool(box, "parent", resource=reference + "/parent") == {
        "status": "unavailable", "message_id": "foreign", "message": None,
    }
    assert tool(box, "root", resource=reference + "/root")["status"] == "unavailable"
    assert "error" in tool(box, "foreign", resource=f"trigger/{other['trigger_id']}/message")
    value = tool(box, "assign", "orchestrator_route", decisions=[{
        "trigger_id": accepted["trigger_id"], "kind": "accept", "title": "核对引用",
    }])
    finish_turn(box.ctx, {"silent": True})
    worker = claim(store, "worker")
    assert worker.ctx.session_id == value["results"][0]["ticket_id"]
    assert tool(worker, "own-parent", resource=reference + "/parent")["status"] == "unavailable"
    assert "error" in tool(worker, "other-input", resource=f"trigger/{other['trigger_id']}/parent")


def test_parent_root_and_thread_are_distinct_and_paginated(tmp_path):
    store = Store(tmp_path / "db")
    router = Router(store)
    receive(router, "root", "根消息", at="2026-11-27T08:00:00+08:00")
    receive(router, "parent", "中间回复", at="2026-11-27T00:01:00Z",
            meta={"parentId": "root", "rootId": "root", "threadId": "topic"})
    receive(router, "unrelated", "同群其他话题")
    receive(router, "root", "跨群同名根消息", room="other")
    accepted = receive(router, "child", "引用中间回复", mention=True, at="2026-11-27T00:02:00Z",
                       meta={"parentId": "parent", "rootId": "root", "threadId": "topic"})
    box = claim(store, "router")
    path = f"trigger/{accepted['trigger_id']}"
    parent = tool(box, "read-parent", "orchestrator_eval_read", trigger_id=accepted["trigger_id"], resource="parent")
    root = tool(box, "read-root", resource=path + "/root")
    assert parent["message"]["text"] == "中间回复" and root["message"]["text"] == "根消息"
    assert root["message"]["at"] == "2026-11-27T00:00:00.000+00:00"
    first = tool(box, "page-1", resource=path + "/thread", limit=2)
    second = tool(box, "page-2", resource=path + "/thread", limit=2, offset=first["next_offset"])
    assert [m["message_id"] for m in first["messages"] + second["messages"]] == ["root", "parent", "child"]
    assert second["next_offset"] is None
    with store.connection() as db:
        fields = {r["name"] for r in db.execute("PRAGMA table_info(chat_messages)")}
    assert {"source", "at", "payload"} <= fields


def test_message_timestamp_and_reference_changes_obey_idempotency(tmp_path):
    store = Store(tmp_path / "db")
    router = Router(store)
    accepted = receive(router, "first", "第一次接收")
    with store.connection() as db:
        [initial] = db.execute("SELECT at FROM chat_messages").fetchall()
    assert Router(Store(store.path)).accept({"message_id": "first", "text": "第一次接收", "sender_id": "user",
                                           "chat_type": "group", "chat_id": "group"}) == accepted
    with store.connection() as db:
        assert [r[0] for r in db.execute("SELECT at FROM chat_messages")] == [initial[0]]
    receive(router, "explicit", "带平台时间", at="2026-11-27T08:00:00+08:00")
    assert receive(router, "explicit", "带平台时间", at="2026-11-27T00:00:00Z")["action"] == "stored"
    with pytest.raises(ValueError, match="不同内容"):
        receive(router, "first", "第一次接收", meta={"parentId": "explicit"})


def test_http_accepts_reference_metadata_and_rejects_invalid_shapes(tmp_path):
    store = Store(tmp_path / "db")
    request = {"message_id": "one", "chat_type": "group", "chat_id": "group", "sender_id": "user", "text": "引用"}

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(store)), base_url="http://test") as client:
            for fields in ({"meta": {"parentId": ""}}, {"meta": {"unknown": "x"}}, {"at": "2026-11-27T08:00:00"}):
                assert (await client.post("/messages", json={**request, **fields})).status_code == 422
            response = await client.post("/messages", json={**request, "meta": {"parentId": "old"}, "at": "2026-11-27T08:00:00Z"})
            assert response.status_code == 202
    asyncio.run(check())
