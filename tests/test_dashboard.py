"""从看板的只读 HTTP 入口核对持久化任务、分派和作业状态。"""

import json

import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient

from superagent_runtime import Store, llm, run_worker
from superagent_runtime.agent_tools import Toolbox
from superagent_runtime.api import create_app
from superagent_runtime.chat_agent import run_turn
from superagent_runtime.router import Router
from superagent_runtime.runtime import Lease, finish_job
from superagent_runtime.store import LostLease


def _message(room, message_id="message"):
    return {"message_id": message_id, "chat_type": "direct", "chat_id": room,
            "sender_id": "tester", "text": "私有正文"}


def _assign(store, room):
    router = Router(store)
    receipt = router.accept(_message(room))
    with store.transaction() as db:
        return router.assign(db, receipt["trigger_id"], title=f"{room} 的任务")


def test_dashboard_model_updates_only_saved_model_fields(tmp_path):
    env = tmp_path / ".env.custom"
    unrelated = b"# deployment\r\nE2B_API_KEY='fixture-other'\r\n"
    env.write_bytes(unrelated + b"DEEPSEEK_API_KEY='fixture-current'\r\n")
    store = Store(tmp_path / "db")
    with TestClient(create_app(store, env_file=env), base_url="http://127.0.0.1:8000") as client:
        path = "/api/dashboard/model"
        original = client.get(path)
        assert original.headers["Cache-Control"] == "no-store"
        assert original.json() == {"model": "deepseek-flash", "base_url": "https://api.deepseek.com", "has_api_key": True}
        update = {"model": "vendor/model-id", "base_url": "https://provider.example/v1/"}
        foreign = {"Origin": "https://foreign.example"}
        assert client.get(path, headers=foreign).status_code == 403
        assert client.post(path, json=update, headers=foreign).status_code == 403
        assert client.post(path, content="{}", headers={"Content-Type": "text/plain"}).status_code == 415
        unchanged = env.read_bytes()

        # 旧密钥不能被发给另一服务。非法输入的 422 也只返回通用提示。
        assert client.post(path, json=update).status_code == 422
        invalid = client.post(path, json=update | {"api_key": ["fixture-private"]})
        assert invalid.status_code == 422 and "fixture-private" not in invalid.text
        assert env.read_bytes() == unchanged
        key = "fixture-'new"
        saved = client.post(path, json=update | {"api_key": key})
        assert saved.status_code == 200
        assert saved.headers["Cache-Control"] == "no-store"
        assert saved.json() == {"model": "vendor/model-id", "base_url": "https://provider.example/v1", "has_api_key": True}
        assert "fixture-" not in client.get(path).text and "fixture-" not in saved.text
        assert env.read_bytes().startswith(unrelated)
        assert dotenv_values(env)["DEEPSEEK_API_KEY"] == key
        assert client.post(path, json=update | {"model": "vendor/other"}).status_code == 200
        assert dotenv_values(env)["DEEPSEEK_API_KEY"] == key


def test_dashboard_shows_authoritative_github_delivery(tmp_path):
    store = Store(tmp_path / "db")
    task = _assign(store, "alpha")
    sid, turn = task["ticket_id"], task["turn_id"]
    url = "https://github.com/team/demo/pull/1"
    with store.transaction() as db:
        # 看板只显示交付元数据。验收命令和完整输出保留在作业记录内。
        db.execute("""INSERT INTO github_deliveries(sid,turn,origin,repository,verify_command,base_branch,
                          base_commit,verification,pull_request)
                       VALUES(?,?,(SELECT id FROM messages WHERE task_sid=?),'team/demo','私有命令','main',?,?,?)""",
                   (sid, turn, sid, "a" * 40, json.dumps({"exit_code": 0, "stdout": "私有输出"}),
                    json.dumps({"url": url})))
        db.executemany("INSERT INTO jobs(id,turn,key,name,args,policy,state,result) VALUES(?,?,?,?,'{}','safe','done',?)",
                       [(name, turn, name, name, result) for name, result in (
                           ("github_prepare", "{}"), ("github_verify", '{"exit_code":0}'), ("github_publish", "{}"))])
    with TestClient(create_app(store)) as client:
        response = client.get(f"/api/dashboard/tasks/{sid}")
        assert response.status_code == 200 and "私有" not in response.text
        result = response.json()["github_delivery"]
        assert result["base_commit"] == "a" * 40 and result["verify_exit_code"] == 0
        assert result["pull_request_url"] == url
        assert [stage["state"] for stage in result["stages"]] == ["done", "done", "done"]


def test_dashboard_archives_and_restores_session_without_replacing_workspace(tmp_path):
    store = Store(tmp_path / "db")
    task = _assign(store, "alpha")
    sid, turn = task["ticket_id"], task["turn_id"]
    router = Router(store)
    chat_sid = router.conversation("direct", "alpha")
    archive = f"/api/dashboard/sessions/{sid}/archive"
    restore = f"/api/dashboard/sessions/{sid}/restore"

    with TestClient(create_app(store), base_url="http://127.0.0.1:8000") as client:
        assert client.post(archive, json={}).status_code == 409
        with store.transaction() as db:
            db.execute("UPDATE turns SET state='done' WHERE id=?", (turn,))
            db.execute("""INSERT INTO jobs(id,turn,key,name,args,policy,state,background)
                          VALUES('job',?,'shell','bash','{}','never','review',1)""", (turn,))
            db.execute("INSERT INTO workspace_sandboxes VALUES(?,'existing-sandbox',1)", (sid,))

        # 已结算轮次也可能留下结果未知的远端作业。归档必须检查第二条队列。
        assert client.get("/api/dashboard/sessions", params={"sid": sid}).json()["selected"]["pending"] == 0
        blocked = client.post(archive, json={})
        assert blocked.status_code == 409 and "工具作业" in blocked.json()["detail"]
        with store.transaction() as db:
            db.execute("UPDATE jobs SET state='done' WHERE id='job'")

        assert client.post(archive, json={}, headers={"Origin": "https://foreign.example"}).status_code == 403
        assert client.post(f"/api/dashboard/sessions/{chat_sid}/archive", json={}).status_code == 409
        archived = client.post(archive, json={})
        assert archived.status_code == 200 and archived.json()["archived_at"] > 0
        assert client.post(archive, json={}).json() == archived.json()
        assert client.get("/api/dashboard/board").json()["columns"]["closed"]["total"] == 0
        assert client.get("/api/dashboard/sessions").json()["counts"]["worker"] == 0
        history = client.get("/api/dashboard/sessions", params={"archived": True, "sid": sid}).json()["selected"]
        assert history["last_turn"] == turn and history["archived_at"] == archived.json()["archived_at"]
        assert client.get(f"/api/dashboard/tasks/{sid}").json()["selected_turn"] == turn

        # 飞书引用旧任务仍能得到拒绝回执，收件箱和派活两个入口都不能再给它创建轮次。
        message = _message("alpha", "follow-archived") | {"reply_to_task_id": sid}
        assert router.accept(message)["action"] == "rejected"
        with pytest.raises(ValueError, match="已归档"):
            store.submit(sid, {"text": "继续"})
        fresh = router.accept(_message("alpha", "route-archived"))
        with pytest.raises(ValueError, match="已归档"), store.transaction() as db:
            router.assign(db, fresh["trigger_id"], sid)

        assert client.post(restore, json={}).json() == {"archived_at": None}
        assert client.post(restore, json={}).json() == {"archived_at": None}
        assert client.get("/api/dashboard/sessions", params={"archived": True}).json()["sessions"] == []
        assert client.get("/api/dashboard/sessions").json()["counts"]["worker"] == 1
        follow_up = router.accept(_message("alpha", "follow-restored") | {"reply_to_task_id": sid})
        assert follow_up["action"] == "replied" and follow_up["task_id"] == sid
        with store.connection() as db:
            assert db.execute("SELECT sandbox_id,initialized FROM workspace_sandboxes WHERE sid=?",
                              (sid,)).fetchone()[:] == ("existing-sandbox", 1)
        assert [event["kind"] for event in store.events(sid) if event["kind"] in ("session.archived", "session.restored")] == [
            "session.archived", "session.restored",
        ]


def test_dashboard_board_queues_and_session_head(tmp_path):
    """任务归栏和轮次队列各用自己的状态，失联租约不能计为占用。"""
    store = Store(tmp_path / "db")
    old = _assign(store, "alpha")
    waiting = _assign(store, "beta")
    with store.transaction() as db:
        db.execute("UPDATE turns SET state='failed' WHERE id=?", (old["turn_id"],))
    assert run_worker(store, lambda ctx: ctx.run_job("pi.tool.0.0", "read", {"text": "私有参数"}), once=True)
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='running',until=0")
        next_turn = store.new_turn(db, waiting["ticket_id"], {"text": "私有正文"})
    with TestClient(create_app(store)) as client:
        board = client.get("/api/dashboard/board").json()["columns"]
        assert board["active"]["tasks"][0]["state"] == "waiting"
        assert board["closed"]["tasks"][0]["state"] == "failed"
        execution = client.get("/api/dashboard/execution")
        assert "私有" not in execution.text
        queues = execution.json()["queues"]
        assert queues["tool"]["states"] == {"interrupted": 1}
        assert queues["worker"]["items"][1]["head"] == waiting["turn_id"]
        sessions = client.get("/api/dashboard/sessions", params={"role": "worker", "sid": waiting["ticket_id"]}).json()
        assert sessions["counts"] == {"router": 2, "worker": 2, "dream": 0}
        assert [turn["id"] for turn in sessions["selected"]["turns"]] == [waiting["turn_id"], next_turn]


def test_dashboard_lists_multiple_chats_and_keeps_turns_scoped(tmp_path):
    store = Store(tmp_path / "db")
    first = _assign(store, "alpha")
    assert run_worker(store, lambda ctx: ctx.run_job("pi.tool.0.0", "read", {"text": "私有参数"}), once=True)
    second = _assign(store, "beta")

    def finish_with_background_job(ctx):
        # 用真实检查点和后台 Job 区分任务轮次结算与工具执行状态。
        ctx.effect("pi.model.0", lambda: {"input": "私有模型输入"})
        ctx.effect("pi.tool.0.0", lambda: ctx.start_job("pi.tool.0.0/operation", "bash", {"text": "私有 Bash 参数"}))
        return {"reply": "私有答复"}

    assert run_worker(store, finish_with_background_job, once=True)
    with TestClient(create_app(store)) as client:
        path = "/api/dashboard/tasks"
        response = client.get(path, params={"limit": 1})
        page = response.json()
        assert response.headers["cache-control"] == "no-store"
        assert page["has_more"] and page["tasks"][0]["task_id"] == second["ticket_id"]
        assert page["tasks"][0]["state"] == "done"
        assert page["tasks"][0]["background_jobs"][0]["tool"] == "bash"

        filtered = client.get(path, params={"state": "waiting"}).json()["tasks"]
        assert len(filtered) == 1 and filtered[0]["task_id"] == first["ticket_id"]
        assert filtered[0]["blocked_on"]["tool"] == "read"
        assert client.get(path, params={"offset": 1}).json()["tasks"][0]["chat_id"] == "alpha"

        detail_path = f"{path}/{second['ticket_id']}"
        detail = client.get(detail_path)
        assert "私有" not in detail.text
        assert [step["kind"] for step in detail.json()["steps"]] == ["routing", "model", "tool"]
        assert detail.json()["steps"][-1]["state"] == "ready"
        assert detail.json()["steps"][-1]["duration_ms"] is None
        assert client.get(detail_path, params={"turn": first["turn_id"]}).status_code == 404
        assert client.get(f"{path}/missing").status_code == 404


def test_dashboard_uses_the_right_routing_attempt_after_handback(tmp_path):
    store = Store(tmp_path / "db")
    router = Router(store)
    router.accept(_message("origin"))
    with TestClient(create_app(store)) as client:
        path = "/api/dashboard/tasks"

        def assign_from_router(ctx):
            # 走真实 Router 认领事务；模型决策用固定分派替代。
            with ctx.lease.write() as db:
                return router.assign(db, ctx.prompt["trigger_id"], title="语义路由任务")

        assert run_worker(store, assign_from_router, queue="router", once=True)
        original = client.get(path).json()["tasks"][0]["task_id"]
        first_route = client.get(f"{path}/{original}").json()["steps"][0]
        assert first_route["name"] == "Router 分派" and first_route["duration_ms"] >= 0

        direct = router.accept(_message("origin", "follow-up") | {"reply_to_task_id": original})
        with store.connection() as db:
            turn = db.execute("SELECT json_extract(decision,'$.turn_id') FROM messages WHERE id=?",
                              (direct["trigger_id"],)).fetchone()[0]
        direct_detail = client.get(f"{path}/{original}", params={"turn": turn}).json()
        assert direct_detail["steps"][-1]["name"] == "直接分派"
        assert direct_detail["steps"][-1]["duration_ms"] >= 0
        with store.transaction() as db:
            router.handback(db, original, direct["trigger_id"], "改派")

        assert run_worker(store, assign_from_router, queue="router", once=True)
        replacement = client.get(path).json()["tasks"][0]["task_id"]
        assert replacement != original
        reroute = client.get(f"{path}/{replacement}").json()["steps"]
        assert len(reroute) == 1 and reroute[0]["name"] == "Router 分派"
        assert reroute[0]["duration_ms"] >= 0
        assert client.get(f"{path}/{original}", params={"turn": turn}).json() == direct_detail


def test_pi_records_model_rejection_retry_and_inline_tool_without_replaying(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    assigned = _assign(store, "pi")
    calls = []

    def model(messages, **options):
        if not options.get("tools"):
            return {"role": "assistant", "content": "摘要"}
        calls.append(messages)
        if len(calls) == 1:
            raise llm.ContextTooLong("首次请求超长")
        if len(calls) == 2:
            return {"role": "assistant", "content": "", "tool_calls": [{"id": "tool-1", "type": "function",
                    "function": {"name": "skill", "arguments": '{"name":"missing"}'}}]}
        return {"role": "assistant", "content": "完成"}

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, run_turn, once=True)
    with TestClient(create_app(store)) as client:
        url = f"/api/dashboard/tasks/{assigned['ticket_id']}"
        steps = client.get(url).json()["steps"][1:]
        assert [(step["kind"], step["state"]) for step in steps] == [
            ("model", "failed"), ("model", "done"), ("tool", "failed"), ("model", "done"),
        ]
        assert steps[1]["name"].endswith("重试") and steps[2]["name"] == "skill"
        assert all(step["duration_ms"] >= 0 for step in steps)
        # 重新领取已保存轮次，Pi 读取原模型与工具检查点，观察记录保持原样。
        with store.transaction() as db:
            db.execute("UPDATE turns SET state='ready' WHERE id=?", (assigned["turn_id"],))
        assert run_worker(store, run_turn, once=True)
        assert len(calls) == 3 and client.get(url).json()["steps"][1:] == steps


def test_bash_queue_execution_and_cancellation_use_job_boundaries(tmp_path):
    store = Store(tmp_path / "db")
    assigned = _assign(store, "bash")
    assert run_worker(store, lambda ctx: ctx.start_job("pi.tool.0.0", "bash", {}), once=True)
    url = f"/api/dashboard/tasks/{assigned['ticket_id']}"
    with TestClient(create_app(store)) as client:
        def bash_step(turn=None):
            params = {"turn": turn} if turn else {}
            return next(step for step in client.get(url, params=params).json()["steps"] if step["name"] == "bash")

        queued = bash_step()
        assert queued["state"] == "ready" and queued["queue_ms"] >= 0 and queued["duration_ms"] is None
        lease = Lease(store, "jobs", store.claim("jobs", 60, ["bash"]), 60)
        running = bash_step()
        assert running["state"] == "running" and running["queue_ms"] >= 0 and running["duration_ms"] >= 0
        finish_job(lease, {"exit_code": 2, "stderr": "私有命令输出"})
        done = bash_step()
        assert done["state"] == "failed" and done["queue_ms"] == running["queue_ms"]
        assert done["duration_ms"] >= running["duration_ms"]
        assert "私有" not in client.get(url).text

        task = assigned["ticket_id"]
        turn = store.submit(task, {"message": "排队后取消"})
        assert run_worker(store, lambda ctx: ctx.start_job("pi.tool.0.0", "bash", {}), once=True)
        job_id = client.get(url).json()["task"]["background_jobs"][0]["job_id"]
        store.submit(task, {"message": "取消命令"})
        assert run_worker(store, lambda ctx: Toolbox(ctx, "worker").execute(
            "cancel", "job_kill", json.dumps({"job_id": job_id})), once=True)
        stopped = bash_step(turn)
        assert stopped["state"] == "stopped" and stopped["duration_ms"] is None


def test_job_reclaims_and_unknown_results_keep_distinct_step_states(tmp_path):
    store = Store(tmp_path / "db")
    assigned = _assign(store, "reclaim")
    assert run_worker(store, lambda ctx: ctx.run_job("pi.tool.0.0", "read", {}, replay="safe"), once=True)
    old = Lease(store, "jobs", store.claim("jobs", 60, ["read"]), 60)
    with store.transaction() as db:
        db.execute("UPDATE jobs SET until=0 WHERE id=?", (old.row["id"],))
    new = Lease(store, "jobs", store.claim("jobs", 60, ["read"]), 60)
    with pytest.raises(LostLease):
        finish_job(old, {"text": "过期结果"})
    finish_job(new, {"text": "新结果"})
    with TestClient(create_app(store)) as client:
        url = f"/api/dashboard/tasks/{assigned['ticket_id']}"
        steps = [step for step in client.get(url).json()["steps"] if step["name"] == "read"]
        assert [(step["attempt"], step["state"]) for step in steps] == [(1, "interrupted"), (2, "done")]
        assert steps[0]["duration_ms"] is None and steps[1]["duration_ms"] >= 0

        # Bash 失联时保留待核对态和排队时间，不用租约到期推测命令的结束时间。
        task = assigned["ticket_id"]
        assert run_worker(store, lambda ctx: ctx.run_job("pi.tool.0.0", "read", {}, replay="safe"), once=True)
        turn = store.submit(task, {"message": "运行 Bash"})
        assert run_worker(store, lambda ctx: ctx.start_job("pi.tool.1.0", "bash", {}), once=True)
        bash = store.claim("jobs", 60, ["bash"])
        with store.transaction() as db:
            db.execute("UPDATE jobs SET until=0 WHERE id=?", (bash["id"],))
        assert store.claim("jobs", 60, ["bash"]) is None
        review = client.get(url, params={"turn": turn}).json()["steps"][0]
        assert review["state"] == "review" and review["queue_ms"] >= 0 and review["duration_ms"] is None
