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
    unrelated = b"# deployment\r\nOTHER_SERVICE_KEY='fixture-other'\r\n"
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
        db.execute("INSERT INTO github_issues(sid,number,url) VALUES(?,2,?)",
                   (sid, "https://github.com/team/demo/issues/2"))
        db.executemany("INSERT INTO jobs(id,turn,key,name,args,policy,state,result) VALUES(?,?,?,?,'{}','safe','done',?)",
                       [(name, turn, name, name, result) for name, result in (
                           ("github_prepare", "{}"), ("github_verify", '{"exit_code":0}'), ("github_publish", "{}"))])
    with TestClient(create_app(store)) as client:
        response = client.get(f"/api/dashboard/tasks/{sid}")
        assert response.status_code == 200 and "私有" not in response.text
        result = response.json()["github_delivery"]
        assert result["base_commit"] == "a" * 40 and result["verify_exit_code"] == 0
        assert result["pull_request_url"] == url
        assert result["issue_url"] == "https://github.com/team/demo/issues/2"
        assert [stage["state"] for stage in result["stages"]] == ["done", "done", "done"]

        # 验收命令结算成功但业务执行失败，不能让 SQLite 把非数字的 error 文本当成假值。
        with store.transaction() as db:
            db.execute("UPDATE jobs SET result=? WHERE turn=? AND name='github_verify'",
                       (json.dumps({"error": "验收命令未通过。", "exit_code": 1,
                                    "stderr": "AssertionError: 私有内容", "command": "私有命令"}), turn))
        failed = client.get(f"/api/dashboard/tasks/{sid}")
        stage = failed.json()["github_delivery"]["stages"][1]
        assert stage["state"] == "failed" and "断言未通过" in stage["reason"] and "私有" not in failed.text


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


def test_task_history_includes_every_turn_and_loads_only_requested_steps(tmp_path):
    """任务内的序号不能用全局 ID 推算。超过看板每页 12 条时，最早的轮次也应可访问。"""
    store = Store(tmp_path / "db")
    task = _assign(store, "history")
    sid, first = task["ticket_id"], task["turn_id"]

    def first_round(ctx):
        # 第一轮有模型记录，其他空轮次也要出现在历史列表，不能复用第一轮步骤。
        ctx.effect("pi.model.0", lambda: "私有模型回复", replay="safe", observation=("model", "历史模型"))
        return {"reply": "私有答复"}

    assert run_worker(store, first_round, once=True)
    other = _assign(store, "other")
    ids = [first]
    with store.transaction() as db:
        # 人为交错全局编号，同时保留失败、执行队首及后续尚未调度的轮次。
        for _ in range(31):
            ids.append(store.new_turn(db, sid, {"message": "私有正文"}))
        db.execute("UPDATE turns SET state='done' WHERE sid=? AND id<?", (sid, ids[-2]))
        db.execute("UPDATE turns SET state='failed' WHERE id=?", (ids[1],))

    with TestClient(create_app(store)) as client:
        url = f"/api/dashboard/tasks/{sid}"
        # 深链接同样要读取最新 HTML，防止刷新数据时仍使用不认识错误摘要的旧版前端。
        html = client.get("/dashboard", params={"task": sid, "turn": first})
        assert html.status_code == 200 and html.headers["cache-control"] == "no-store"
        current = client.get(url).json()
        assert [item["turn_id"] for item in current["turns"]] == ids[::-1]
        assert current["selected_turn"] == ids[-2] and current["steps"] == []
        assert current["turns"][-2]["state"] == "failed"
        historical = client.get(url, params={"turn": first})
        assert historical.json()["turns"] == current["turns"]
        assert historical.json()["selected_turn"] == first and "私有" not in historical.text
        assert historical.json()["steps"][-1]["name"] == "历史模型"
        assert client.get(url, params={"turn": other["turn_id"]}).status_code == 404


@pytest.mark.parametrize(("index", "model_failed"), [(50, False), (150, False), (151, True)])
def test_model_resume_requires_a_failed_request_at_any_step(tmp_path, index, model_failed):
    """步数再多也只根据实际模型失败开放续跑，单独完成输入准备时不允许补发请求。"""
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    assigned = _assign(store, "long-task")
    sid, turn = assigned["ticket_id"], assigned["turn_id"]

    def fail(ctx):
        def reject():
            raise RuntimeError("模拟中断")

        ctx.effect(f"pi.prepare.{index}", lambda: [], replay="safe")
        if model_failed:
            return ctx.effect(f"pi.model.{index}", reject, replay="safe", observation=("model", "deepseek-flash"))
        reject()

    assert run_worker(store, fail, once=True)
    with TestClient(create_app(store), base_url="http://127.0.0.1:8000") as client:
        url = f"/api/dashboard/tasks/{sid}"
        assert client.get(url).json()["resume_epoch"] == (1 if model_failed else None)
        resume = f"{url}/turns/{turn}/resume?epoch=1"
        assert client.post(resume, json={}).status_code == (202 if model_failed else 409)
        assert client.post(resume, json={}).status_code == 409


@pytest.mark.parametrize("blocker", ["archived", "stopped", "new_turn", "review", "running", "other_task", "tool"])
def test_model_resume_requires_current_failed_worker_boundary(tmp_path, blocker):
    """页面上的旧按钮没有继续执行的权限。写事务必须重新检查当前状态和失败类型。"""
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    assigned = _assign(store, "blocked")
    sid, turn = assigned["ticket_id"], assigned["turn_id"]

    def fail(ctx):
        def reject():
            raise RuntimeError("模拟失败，私有错误原文不能出现在看板")

        # 模型步骤异常和工具步骤异常在库里都留下 running，只有模型允许续跑。
        if blocker == "tool":
            return ctx.effect("pi.tool.0.0", reject, replay="safe", observation=("tool", "bash"))
        return ctx.effect("pi.model.0", reject, replay="safe", observation=("model", "deepseek-flash"))

    assert run_worker(store, fail, once=True)
    if blocker == "archived":
        store.set_session_archived(sid, True)
    elif blocker == "new_turn":
        store.submit(sid, {"message": "更新的请求"})
    elif blocker == "other_task":
        sid = _assign(store, "unrelated")["ticket_id"]
    elif blocker == "stopped":
        with store.transaction() as db:
            db.execute("UPDATE sessions SET state='stopped' WHERE id=?", (sid,))
    elif blocker in ("review", "running"):
        with store.transaction() as db:
            db.execute("""INSERT INTO jobs(id,turn,key,name,args,policy,state,background)
                          VALUES('pending',?,'op','bash','{}','never',?,1)""", (turn, blocker))

    with TestClient(create_app(store), base_url="http://127.0.0.1:8000") as client:
        url = f"/api/dashboard/tasks/{sid}"
        detail = client.get(url, params={"turn": turn})
        if blocker == "other_task":
            assert detail.status_code == 404
        else:
            assert detail.json()["resume_epoch"] is None and "私有" not in detail.text
        assert client.post(f"{url}/turns/{turn}/resume?epoch=1", json={}).status_code == 409
    with store.connection() as db:
        assert db.execute("SELECT state FROM turns WHERE id=?", (turn,)).fetchone()[0] == "failed"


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
        assert steps[2]["reason"] == "未知技能，可用技能为 workspace"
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
        assert done["reason"] == "命令未成功 · 退出码 2"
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
        assert "取消" in stopped["reason"]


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
        assert "租约" in steps[0]["reason"] and "reason" not in steps[1]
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
        assert "需人工核对" in review["reason"]


def test_distinct_tool_reasons_and_private_error_output(tmp_path):
    """同一轮两个 Bash 和一个内联工具分别失败，不能串用原因或把命令原文带到看板。"""
    store = Store(tmp_path / "db")
    assigned = _assign(store, "diagnostics")

    def work(ctx):
        # 旧记录只有失败状态和检查点，引入新摘要后应可直接读取，无须修改历史。
        key = "pi.tool.0.0"
        ctx.effect(key, lambda: {"error": "路径必须位于当前沙箱工作区"},
                   inputs=["read", {"file_path": "私有路径"}], replay="safe")
        with ctx.lease.write() as db:
            store.run_step(db, ctx.session_id, ctx.id, key, "tool", "read", "failed", attempt=1)
        ctx.start_job("pi.tool.1.0/operation", "bash", {"command": "私有命令"})
        ctx.start_job("pi.tool.2.0/operation", "bash", {"command": "私有命令"})
        return {"reply": "工具报错不妨碍模型汇报结果"}

    assert run_worker(store, work, once=True)
    for result in [
        {"exit_code": 1, "stderr": '  File "/私有目录", line 15, in f\n'
                                   "TypeError: 私有函数 missing 1 required positional argument: '私有参数'"},
        {"exit_code": -9, "timed_out": True, "stderr": "私有输出", "stdout": "私有内容"},
    ]:
        finish_job(Lease(store, "jobs", store.claim("jobs", 60, ["bash"]), 60), result)
    with TestClient(create_app(store)) as client:
        response = client.get(f"/api/dashboard/tasks/{assigned['ticket_id']}")
        assert "私有" not in response.text and response.json()["task"]["state"] == "done"
        steps = [item for item in response.json()["steps"] if item["kind"] == "tool"]
        assert [s["state"] for s in steps] == ["failed", "failed", "failed"]
        assert [s["reason"] for s in steps] == [
            "路径必须位于当前沙箱工作区",
            "TypeError · 函数调用缺少必需的位置参数（第 15 行） · 退出码 1",
            "命令执行超时 · 退出码 -9",
        ]


def test_immediate_rejection_and_exception_without_checkpoint(tmp_path, monkeypatch):
    """Pi 参数拒绝没有进入工具执行器。原轮次重放时只保留一条，且不冲掉后续工具。"""
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    assigned = _assign(store, "rejections")
    sid, turn = assigned["ticket_id"], assigned["turn_id"]
    responses = iter([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "invalid", "type": "function", "function": {"name": "read", "arguments": "{}"}},
            {"id": "missing", "type": "function", "function": {"name": "私有工具名", "arguments": "{}"}},
            {"id": "valid", "type": "function", "function": {"name": "skill", "arguments": '{"name":"workspace"}'}},
        ]},
        {"role": "assistant", "content": "已检查"},
    ])
    monkeypatch.setattr(llm, "request", lambda *a, **kw: next(responses))
    assert run_worker(store, run_turn, once=True)
    with store.transaction() as db:
        db.execute("UPDATE turns SET state='ready' WHERE id=?", (turn,))
    assert run_worker(store, run_turn, once=True)
    with TestClient(create_app(store)) as client:
        response = client.get(f"/api/dashboard/tasks/{sid}")
        assert "私有" not in response.text
        tools = [s for s in response.json()["steps"] if s["kind"] == "tool"]
        assert [s["name"] for s in tools] == ["read", "未知工具", "skill"]
        assert "参数校验" in tools[0]["reason"] and "没有该工具" in tools[1]["reason"]
        assert tools[2]["state"] == "done" and "reason" not in tools[2]

        def reject():
            raise PermissionError("私有用户和路径")

        store.submit(sid, {"message": "检查异常"})
        assert run_worker(store, lambda ctx: ctx.observe_tool("pi.tool.0.0", "read", reject), once=True)
        failure = client.get(f"/api/dashboard/tasks/{sid}")
        assert "私有" not in failure.text and "权限不足" in failure.json()["steps"][-1]["reason"]


def test_pause_task_between_steps(tmp_path):
    """在外部请求执行期间暂停，保留它的结果，同一轮恢复时只执行剩余步骤。"""
    store = Store(tmp_path / "db")
    task = _assign(store, "pause")
    path = "/api/dashboard/tasks/" + task["ticket_id"]
    calls = []
    with TestClient(create_app(store), base_url="http://127.0.0.1:8000") as client:
        def first():
            calls.append("first")
            assert client.post(path + "/pause", json={}).json()["state"] == "pausing"
            return 42

        def execute(ctx):
            assert ctx.id == task["turn_id"]
            assert ctx.effect("one", first) == 42
            ctx.effect("two", lambda: calls.append("second"))
            return {"reply": "ok"}

        assert client.get(path).json()["task"]["can_pause"]
        assert client.post(path + "/pause", json={}, headers={"Origin": "https://other.test"}).status_code == 403
        assert run_worker(store, execute, once=True)
        assert calls == ["first"]
        assert client.get(path).json()["task"]["state"] == "paused"
        # 即使重建 Store，暂停也应生效，其他会话仍然可以运行。
        assert not run_worker(Store(tmp_path / "db"), execute, once=True)
        other = _assign(store, "other")
        assert run_worker(store, lambda ctx: {"reply": str(ctx.id)}, once=True)
        assert client.get("/api/dashboard/tasks/" + other["ticket_id"]).json()["task"]["state"] == "done"
        assert client.post(path + "/continue", json={}).json()["state"] == "ready"
        assert run_worker(store, execute, once=True)
        assert calls == ["first", "second"]
        assert client.post(path + "/pause", json={}).status_code == 409


def test_pause_task_waiting_for_job(tmp_path):
    """排队作业不能启动，已认领的作业可以交回结果，继续时原轮次直接复用它。"""
    store = Store(tmp_path / "db")
    task = _assign(store, "tool")
    path = "/api/dashboard/tasks/" + task["ticket_id"]

    def execute(ctx):
        return ctx.run_job("read-file", "read", {})

    with TestClient(create_app(store), base_url="http://127.0.0.1:8000") as client:
        assert client.post(path + "/pause", json={}).json()["state"] == "paused"
        assert not run_worker(store, execute, once=True)
        assert client.post(path + "/continue", json={}).status_code == 200
        assert run_worker(store, execute, once=True)
        assert client.post(path + "/pause", json={}).json()["state"] == "paused"
        assert not store.claim("jobs", 30, ("read",))
        assert client.post(path + "/continue", json={}).json()["state"] == "waiting"
        job = store.claim("jobs", 30, ("read",))
        assert client.post(path + "/pause", json={}).json()["state"] == "pausing"
        finish_job(Lease(store, "jobs", job, 30), {"reply": "ok"})
        assert client.get(path).json()["task"]["state"] == "paused"
        assert not run_worker(store, execute, once=True)
        assert client.post(path + "/continue", json={}).json()["state"] == "ready"
        assert run_worker(store, execute, once=True)
        assert client.get(path).json()["task"]["state"] == "done"
