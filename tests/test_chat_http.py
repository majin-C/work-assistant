"""通过 FastAPI 的 ASGI 入口验证并发投递、参数校验及事件游标。"""

import asyncio

import httpx

from superagent_runtime import Store, run_worker
from superagent_runtime.api import create_app
from superagent_runtime.router import Router
from superagent_runtime.runtime import Job, Lease, finish_job


def test_redelivery_matches_utc_instant_and_invalid_time_creates_no_turn(tmp_path):
    """先拒绝无时区时间，再重投同一时刻和冲突时刻，检查实际 SQLite 队列只入队一次。"""
    store = Store(tmp_path / "db")
    body = {"message_id": "time", "chat_type": "direct", "chat_id": "room", "sender_id": "u", "text": "记录"}

    async def deliver():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(store)), base_url="http://test") as client:
            # 包含缺少时区以及换算后超出 datetime 上下界的时间。HTTP 应统一返回输入错误。
            for invalid in ("2026-12-06T08:30:00", "0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"):
                response = await client.post("/messages", json=body | {"at": invalid})
                assert response.status_code == 422
            with store.connection() as db:
                assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
            first = await client.post("/messages", json=body | {"at": "2026-12-06T08:30:00+08:00"})
            repeated = await client.post("/messages", json=body | {"at": "2026-12-06T00:30:00Z"})
            assert first.status_code == repeated.status_code == 202 and first.json() == repeated.json()
            conflict = await client.post("/messages", json=body | {"at": "2026-12-06T00:30:01Z"})
            assert conflict.status_code == 409

    asyncio.run(deliver())
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM turns").fetchone()[0] == 1


def test_concurrent_http_redelivery_is_scoped_to_one_conversation(tmp_path):
    store = Store(tmp_path / "db")
    message = {"message_id": "1", "chat_type": "direct", "chat_id": "same",
               "sender_id": "u", "text": "收到请回复"}

    async def send_requests():
        transport = httpx.ASGITransport(app=create_app(store))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 模拟多个接入线程同时重投同一消息，显式默认字段和省略字段含义相同。
            requests = [client.post("/messages", json=message) for _ in range(6)]
            requests.append(client.post("/messages", json={**message, "mentions_agent": False}))
            deliveries = await asyncio.gather(*requests)
            first = deliveries[0].json()
            assert first["action"] == "routing"
            assert all(r.status_code == 202 and r.json() == first for r in deliveries)
            with store.transaction() as db:
                assigned = Router(store).assign(db, first["trigger_id"], title="消息测试")
                target = assigned["ticket_id"]
            conflict = await client.post("/messages", json={**message, "text": "被修改"})
            assert conflict.status_code == 409

            # 相同 chat_id 和 message_id 在群聊与私聊各自独立；跨聊天回复会回滚。
            group = {**message, "chat_type": "group"}
            foreign = await client.post("/messages", json={**group, "reply_to_task_id": target})
            assert foreign.status_code == 404
            ordinary = await client.post("/messages", json=group)
            assert ordinary.status_code == 202 and ordinary.json() == {"action": "stored"}
            return target

    task = asyncio.run(send_requests())
    router = Router(store)
    direct = store.events(router.conversation("direct", "same"))
    group = store.events(router.conversation("group", "same"))
    assert [e["kind"] for e in direct] == ["message.routing", "message.accepted", "task.queued", "message.routed"]
    assert direct[-1]["data"]["ticket_id"] == task
    assert [e["kind"] for e in group] == ["message.accepted"]
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM turns t WHERE EXISTS(SELECT 1 FROM sessions s WHERE s.id=t.sid AND s.role='worker')").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 2


def test_http_input_limits_and_invalid_sse_cursors(tmp_path):
    store = Store(tmp_path / "db")
    message = {"message_id": "1", "chat_type": "direct", "chat_id": "room",
               "sender_id": "u", "text": "统计"}

    async def check():
        transport = httpx.ASGITransport(app=create_app(store))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for fields in ({"segments": []}, {"segments": ["x"] * 17},
                           {"segments": ["字" * 16385]}, {"text": ""}, {"unknown": 1}):
                response = await client.post("/messages", json={**message, **fields})
                assert response.status_code == 422
            url = "/conversations/direct/room/events"
            assert (await client.get(url)).status_code == 404
            # 上界本身可以入库。验证错误游标会在打开流之前立即得到 HTTP 错误。
            accepted = await client.post("/messages", json={**message, "segments": ["字" * 16384] + [""] * 15})
            assert accepted.status_code == 202
            for cursor in ("-1", "abc", str(2**63)):
                assert (await client.get(url, params={"after": cursor})).status_code == 400
                response = await client.get(url, params={"after": 0}, headers={"Last-Event-ID": cursor})
                assert response.status_code == 400

    asyncio.run(check())


def test_task_snapshot_shows_waiting_job_and_keeps_chat_scope(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    message = {"message_id": "waiting", "chat_type": "direct", "chat_id": "team/one",
               "sender_id": "u", "text": "统计样本"}
    accepted = router.accept(message)
    with store.transaction() as db:
        assigned = router.assign(db, accepted["trigger_id"], title="统计样本")
    task_id, turn_id = assigned["ticket_id"], assigned["turn_id"]
    assert run_worker(store, lambda ctx: ctx.run_job("sample", "analyze_text", {}, replay="safe"), once=True)
    job = Job(Lease(store, "jobs", store.claim("jobs", 60, ["analyze_text"]), 60))
    job.checkpoint({"completed_segments": 2})
    store.submit(task_id, {"message": "后续任务"}, kind="follow_up")
    router.accept({**message, "chat_id": "team/two"})
    sid = router.conversation("direct", "team/one")

    async def check():
        transport = httpx.ASGITransport(app=create_app(store))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            path = f"/conversations/direct/team/one/tasks/{task_id}/snapshot"
            response = await client.get(path)
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            snapshot = response.json()
            assert snapshot["task_id"] == task_id and snapshot["state"] == "waiting"
            assert snapshot["current_turn"] == {"turn_id": turn_id, "state": "waiting",
                                                 "blocked_on": {"kind": "job", "job_id": job.id}}
            assert snapshot["queued_turns"] == 1 and snapshot["last_result"] is None
            assert snapshot["jobs"] == [{"job_id": job.id, "turn_id": turn_id, "tool": "analyze_text",
                                         "state": "running", "background": False, "progress": {"completed_segments": 2}}]
            assert snapshot["event_cursor"] == str(store.events(sid)[-1]["id"])
            assert (await client.get(path.replace("team/one", "team/two"))).status_code == 404

            # 在快照已读队首、尚未读作业和游标时，从另一连接结算 Job。
            # 同一个读事务应继续看到结算前的状态与游标，之后的 SSE 能补到唤醒事件。
            queue_head = store.queue_head

            def settle_after_head(db, current_task):
                head = queue_head(db, current_task)
                finish_job(job.lease, {"count": 7})
                return head

            with monkeypatch.context() as patch:
                patch.setattr(store, "queue_head", settle_after_head)
                raced = await client.get(path)
            assert raced.json() == snapshot
            events = store.events(sid, int(snapshot["event_cursor"]))
            assert [(item["kind"], item["data"]["turn_id"]) for item in events] == [("task.queued", turn_id)]
            resumed = (await client.get(path)).json()
            assert resumed["current_turn"] == {"turn_id": turn_id, "state": "ready", "blocked_on": None}
            assert resumed["jobs"] == [] and resumed["event_cursor"] == str(events[-1]["id"])

    asyncio.run(check())
