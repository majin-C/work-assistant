"""用真实 SQLite 和角色工具驱动任务，根据外部可观察结果检查协调行为。"""

import base64
import io
import json
import os

import pytest
from PIL import Image

from superagent_runtime import Store, chat_agent, sandbox_tool, llm, router_agent, run_worker
from superagent_runtime.agent_tools import Toolbox
from superagent_runtime.router import Router
from superagent_runtime.runtime import Lease, Turn, finish_job, finish_turn
from superagent_runtime.store import LostLease


def receive(router, mid, text, *, room="room", mention=True, **extra):
    """所有任务从同一群聊入口进入，其他群也可以使用相同的消息 ID。"""
    return router.accept({"message_id": mid, "sender_id": "human", "chat_type": "group",
                          "chat_id": room, "mentions_agent": mention, "text": text, **extra})


def claim_box(store, role):
    row = store.claim("turns", 30, queue=role)
    assert row is not None, f"{role} 应有可领取轮次"
    return Toolbox(Turn(Lease(store, "turns", row, 30)), role)


def invoke(box, key, tool_name, **args):
    # 实际模型发送 JSON 字符串，通过同一个参数验证和检查点入口执行。
    return box.execute(key, tool_name, json.dumps(args, ensure_ascii=False))


def open_task(store, router, mid, text):
    received = receive(router, mid, text)
    main = claim_box(store, "router")
    value = invoke(main, "assign", "orchestrator_route", decisions=[{
        "trigger_id": received["trigger_id"], "kind": "accept", "title": text,
    }])
    finish_turn(main.ctx, {"silent": True})
    worker = claim_box(store, "worker")
    assert worker.ctx.session_id == value["results"][0]["ticket_id"]
    return worker


def test_role_scoped_read(tmp_path):
    """Worker 无需组装路径或传任务编号，limit=1 也能读到完整需求。"""
    store = Store(tmp_path / "db")
    router = Router(store)
    worker = open_task(store, router, "om_a", "检查登录接口")
    receive(router, "om_b", "查看进展")
    main = claim_box(store, "router")
    name = "orchestrator_read"
    # 从实际发送给模型的参数规范检查角色差异，避免只在执行时拒绝。
    def fields(box):
        return next(t["function"]["parameters"]["properties"] for t in box.schemas()
                    if t["function"]["name"] == name)

    assert "ticket_id" not in fields(worker)
    for key in ("tickets", "chat_history"):
        assert key in fields(main)["resource"]["enum"] and key not in fields(worker)["resource"]["enum"]
        assert "error" in invoke(worker, key, name, resource=key)
    for i, invalid in enumerate(("/header", "thread/abc", "tasks", "file.txt")):
        assert "error" in invoke(worker, f"bad{i}", name, resource=invalid)
    assert "error" in invoke(worker, "platform", name, resource="parent", trigger_id="om_a")
    assert invoke(worker, "current", name, resource="message")["message"]["message_id"] == "om_a"
    assert invoke(worker, "read", name, resource="assignment", limit=1)["input"]["message"]["text"] == "检查登录接口"
    sid = invoke(main, "list", name, resource="tickets")["items"][0]["ticket_id"]
    assert invoke(main, "detail", name, resource="ticket", ticket_id=sid)["original_request"]["message"]["text"] == "检查登录接口"
    assert "error" in invoke(main, "missing", name, resource="ticket")
    page = invoke(main, "history", name, resource="chat_history", limit=1)
    assert len(page["items"]) == 1 and page["next_offset"] == 1


def test_subscribed_group_context_stays_with_followers_and_stops_on_unsubscribe(tmp_path):
    store = Store(tmp_path / "db")
    router = Router(store)
    first = open_task(store, router, "first", "会议纪要")
    second = open_task(store, router, "second", "研发排期")
    thread = router.conversation("group", "room")
    for box in (first, second):
        assert invoke(box, "follow", "orchestrator_thread_follow", thread=thread, reason="需要本群背景")["followed"]

    # 普通消息只为已订阅任务补充上下文。重复入站和其他群使用同 ID 均不能增加本群备注。
    for room in ("room", "room", "another"):
        assert receive(router, "first-note", "群内记录" if room == "room" else "外群记录",
                       room=room, mention=False)["action"] == "stored"
    assert invoke(first, "unrelated", "orchestrator_thread_unrelated", thread=thread, reason="已结束记录")["removed"]
    receive(router, "second-note", "仅第二个任务可见", mention=False)
    assert store.claim("turns", 30, queue="router") is None
    assert store.claim("turns", 30, queue="worker") is None
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM inbox").fetchone()[0] == 2

    receive(router, "unsubscribe", "解除本群订阅")
    main = claim_box(store, "router")
    assert invoke(main, "unsubscribe", "orchestrator_thread_unsubscribe", thread=thread)["removed"]
    receive(router, "last-note", "解除后的消息", mention=False)
    for box, expected in ((first, ["群内记录"]), (second, ["群内记录", "仅第二个任务可见"])):
        details = invoke(box, "context", "orchestrator_read", resource="ticket")
        assert [json.loads(note)["text"] for note in details["notes"]] == expected


@pytest.mark.parametrize("claimed", [False, True], ids=["queued", "running"])
def test_cancel_stays_in_its_session_without_queuing_another_turn(tmp_path, claimed):
    store = Store(tmp_path / "db")
    router = Router(store)
    first = open_task(store, router, "A", "后台工作 A")
    second = open_task(store, router, "B", "后台工作 B")
    params = {"description": "输出本任务结果", "command": "printf ready", "run_in_background": True}
    job = invoke(first, "start", "bash", **params)["job_id"]
    other = invoke(second, "start", "bash", **params)["job_id"]
    if claimed:
        lease = Lease(store, "jobs", store.claim("jobs", 30, ["bash"]), 30)
        assert lease.row["id"] == job

    assert [item["job_id"] for item in invoke(second, "list", "job_list")["items"]] == [other]
    for name in ("job_output", "job_kill"):
        assert "error" in invoke(second, name, name, job_id=job)
    assert invoke(first, "cancel", "job_kill", job_id=job, reason="用户取消")["error"] == "用户取消"
    repeated = invoke(first, "repeat", "job_kill", job_id=job)
    if claimed:
        # 运行中的 Bash 在工具进程确认退出前仍持有作业，重复取消保留原原因。
        assert repeated["state"] == "running" and repeated["cancel_requested"]
        finish_job(lease, {"stdout": "取消时的结果"})
    else:
        assert repeated["state"] == "failed"
    # 另一任务真正结算成功，两个后台结果留在各自 Job 上。
    assert run_worker(store, tools={"bash": lambda job_ctx, args: {"stdout": job_ctx.id}}, once=True)
    assert invoke(second, "result", "job_output", job_id=other)["result"] == {"stdout": other}
    final = invoke(first, "result", "job_output", job_id=job)
    assert final["state"] == "failed" and final["error"] == "用户取消" and final.get("result") is None
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM turns WHERE sid IN (?,?)",
                          (first.ctx.session_id, second.ctx.session_id)).fetchone()[0] == 2


def test_review_requeue_does_not_create_a_worker_until_decision(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    original = receive(router, "unknown", "继续刚才那个")["trigger_id"]
    # 模型只给了自然语言，未调用路由工具。必须保留输入供核对，也不能投给任意任务。
    monkeypatch.setattr(llm, "request", lambda *args, **kwargs: {"role": "assistant", "content": "暂无法判断"})
    assert run_worker(store, router_agent.run_turn, queue="router", once=True)
    events = store.events(router.conversation("group", "room"))
    assert [e["data"]["trigger_id"] for e in events if e["kind"] == "message.review"] == [original]
    assert store.claim("turns", 30, queue="worker") is None

    receive(router, "clarify", "重新处理刚才的请求")
    main = claim_box(store, "router")
    first = invoke(main, "retry1", "orchestrator_trigger_requeue", trigger_id=original)
    second = invoke(main, "retry2", "orchestrator_trigger_requeue", trigger_id=original)
    assert first["queued"] and first["turn_id"] == second["turn_id"]
    finish_turn(main.ctx, {"silent": True})
    retried = claim_box(store, "router")
    assert retried.ctx.prompt["trigger_id"] == original
    decided = invoke(retried, "decide", "orchestrator_eval_decide", trigger_id=original,
                     decision="accept", title="整理会议", scope="整理当前会议记录", reason="已有明确任务")
    assert decided["results"][0]["ticket_id"] == claim_box(store, "worker").ctx.session_id


def test_worker_cannot_hand_back_origin_or_an_input_after_starting_its_job(tmp_path):
    store = Store(tmp_path / "db")
    router = Router(store)
    original = open_task(store, router, "original", "整理会议")
    origin_id = original.ctx.prompt["trigger_id"]
    assert "error" in invoke(original, "refuse-origin", "orchestrator_trigger_handback",
                             trigger_id=origin_id, reason="尝试退回首轮")
    finish_turn(original.ctx, {"reply": "已整理"})
    target = original.ctx.session_id
    received = receive(router, "supplement", "加上安排表", reply_to_task_id=target)
    later = claim_box(store, "worker")
    later.ctx.start_job("launched", "shell", {"description": "已启动外部工作"})
    assert "error" in invoke(later, "refuse-after-start", "orchestrator_trigger_handback",
                             trigger_id=received["trigger_id"], reason="有作业在执行")
    # 检查拒绝没有先撤走所有权或发布重排事件，已经登记的同一个 Job 仍然可领取。
    assert store.claim("turns", 30, queue="router") is None
    with store.connection() as db:
        assert [tuple(row) for row in db.execute("SELECT DISTINCT routing_state,task_sid,excluded FROM messages")] == [
            ("assigned", target, "[]")]
        assert db.execute("SELECT count(*) FROM events WHERE kind='message.handback'").fetchone()[0] == 0
        assert db.execute("SELECT state FROM jobs WHERE turn=?", (later.ctx.id,)).fetchone()[0] == "ready"


def test_group_context_window_is_frozen_at_trigger_before_router_runs(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    for i in range(12):
        receive(router, str(i), f"记录{i}", mention=False)
    receive(router, "other", "其他群", room="another", mention=False)
    opened = receive(router, "mention", "整理最近的讨论")
    receive(router, "newer", "触发之后才出现", mention=False)
    seen = []

    def model(messages, **options):
        context = json.loads(messages[1]["content"])
        if "related_tickets" in context and len(messages) == 2:
            seen.append(context["input"]["group_history"])
            decision = {"trigger_id": opened["trigger_id"], "kind": "accept", "title": "讨论纪要"}
            return {"role": "assistant", "content": "", "tool_calls": [{"id": "route", "type": "function",
                    "function": {"name": "orchestrator_route", "arguments": json.dumps({"decisions": [decision]})}}]}
        if "ticket_id" in context:
            seen.append(context["group_history"])
        return {"role": "assistant", "content": "完成"}

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, router_agent.run_turn, queue="router", once=True)
    assert run_worker(store, chat_agent.run_turn, once=True)
    expected = [str(i) for i in range(2, 12)]
    assert [[item["message_id"] for item in history] for history in seen] == [expected, expected]


def test_image_and_text_in_one_native_call_batch_reach_model_in_protocol_order(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    box = open_task(store, router, "media", "一起读取图片和说明")
    image_data = io.BytesIO()
    Image.new("RGB", (12, 6), "blue").save(image_data, format="PNG")
    files = {"sample.png": image_data.getvalue(), "note.txt": "图注".encode()}
    # 仅替换沙箱文件字节来源，Toolbox、作业挂起和原生工具消息都按生产方式执行。
    monkeypatch.setattr(sandbox_tool, "workspace_file", lambda job, file_path, limit: files[file_path])
    received = []

    def model(messages, **options):
        if len(messages) == 2:
            calls = []
            for call_id, name, path in (("picture", "read_image", "sample.png"), ("caption", "read", "note.txt")):
                calls.append({"id": call_id, "type": "function", "function": {
                    "name": name, "arguments": json.dumps({"file_path": path}),
                }})
            return {"role": "assistant", "content": "", "tool_calls": calls}
        received.extend(messages[3:])
        return {"role": "assistant", "content": "图片与图注均已收到"}

    monkeypatch.setattr(llm, "request", model)
    from superagent_runtime.store import Suspend

    with pytest.raises(Suspend):
        chat_agent.run_turn(box.ctx)
    for _ in range(2):
        assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
        assert run_worker(store, chat_agent.run_turn, once=True)
    with store.connection() as db:
        done = db.execute("SELECT state,output FROM turns WHERE id=?", (box.ctx.id,)).fetchone()
    assert done["state"] == "done" and json.loads(done["output"])["reply"] == "图片与图注均已收到"
    # 同批所有 tool 回复都必须紧随 assistant，之后才允许插入携带像素的 user 消息。
    assert [msg["role"] for msg in received] == ["tool", "tool", "user"]
    assert [msg["tool_call_id"] for msg in received[:2]] == ["picture", "caption"]
    assert json.loads(received[0]["content"]) == {"file_path": "sample.png", "width": 12, "height": 6}
    assert json.loads(received[1]["content"])["text"] == "1: 图注"
    image = next(block for block in received[2]["content"] if block["type"] == "image_url")
    header, encoded = image["image_url"]["url"].split(",", 1)
    assert header == "data:image/jpeg;base64"
    with Image.open(io.BytesIO(base64.b64decode(encoded, validate=True))) as picture:
        assert picture.size == (12, 6) and picture.format == "JPEG"


def test_worker_can_use_thread_id_from_model_input_to_receive_future_group_notes(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    worker = open_task(store, router, "follow", "帮我跟踪本群会议变动")
    contexts = []

    def model(messages, **options):
        if options.get("schema"):
            return {"belongs": True, "reason": "询问本次会议"}
        # 真实 Pi 会话保留旧轮次，选择最后一个任务输入而非固定 messages[1]。
        context = next(json.loads(item["content"]) for item in reversed(messages)
                       if item["role"] == "user" and isinstance(item["content"], str)
                       and "ticket_id" in json.loads(item["content"]))
        if messages[-1]["role"] == "user":
            contexts.append(context)
            if context["message"]["message_id"] == "follow":
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "subscribe", "type": "function",
                        "function": {"name": "orchestrator_thread_follow", "arguments": json.dumps({
                            "thread": context["thread"], "reason": "用户要求跟踪本群会议",
                        })}}]}
        return {"role": "assistant", "content": "已记录"}

    # 模型只能使用真正交给它的上下文和 schema，不能让测试从数据库替它填订阅参数。
    monkeypatch.setattr(llm, "request", model)
    finish_turn(worker.ctx, chat_agent.run_turn(worker.ctx))
    sid = worker.ctx.session_id
    receive(router, "ambient", "会议改到周四下午", mention=False)
    assert store.claim("turns", 30) is None
    receive(router, "ask", "有什么新变动？", reply_to_task_id=sid)
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert [json.loads(item)["text"] for item in contexts[-1]["notes"]] == ["会议改到周四下午"]


def test_killing_uncertain_job_keeps_it_available_for_manual_resolution(tmp_path):
    store = Store(tmp_path / "db")
    box = open_task(store, Router(store), "shell", "后台处理")
    start = invoke(box, "start", "bash", description="执行一次", command="printf ok", run_in_background=True)
    job_id = start["job_id"]
    lost = store.claim("jobs", 30, ["bash"])
    with store.transaction() as db:
        db.execute("UPDATE jobs SET until=0 WHERE id=?", (job_id,))
    assert store.claim("jobs", 30, ["bash"]) is None
    assert invoke(box, "check", "job_output", job_id=job_id)["state"] == "review"
    # 取消请求无法证明失联前命令是否已经产生副作用；人工确认必须仍然可以完成。
    invoke(box, "cancel", "job_kill", job_id=job_id)
    assert invoke(box, "recheck", "job_output", job_id=job_id)["state"] == "review"
    store.resolve(lost["turn"], lost["key"], {"stdout": "已核实"})
    final = invoke(box, "confirmed", "job_output", job_id=job_id)
    assert final["state"] == "done" and final["result"] == {"stdout": "已核实"}


def test_stop_fences_running_turn_and_job_and_preserves_other_task(tmp_path):
    store = Store(tmp_path / "db")
    router = Router(store)
    active = open_task(store, router, "stop-me", "长时间处理")
    neighbor = open_task(store, router, "keep", "其他工作")
    job_id = active.ctx.start_job("launch", "test-tool", {})["job_id"]
    lease = Lease(store, "jobs", store.claim("jobs", 30, ["test-tool"]), 30)
    source = receive(router, "stop", "请停止长时间处理")
    main = claim_box(store, "router")
    result = invoke(main, "stop", "orchestrator_route", decisions=[{
        "kind": "stop", "trigger_id": source["trigger_id"], "ticket_id": active.ctx.session_id,
    }])
    assert result["results"][0]["decision"] == "stop"
    with pytest.raises(LostLease):
        finish_job(lease, {"stdout": "已经停止后才返回"})
    with pytest.raises(LostLease):
        finish_turn(active.ctx, {"reply": "迟到的答复"})
    finish_turn(neighbor.ctx, {"reply": "独立完成"})
    with store.connection() as db:
        assert db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == "failed"
    terminal = [(e["kind"], e["data"]["task_id"]) for e in store.events(main.ctx.session_id)
                if e["kind"] in ("task.failed", "task.succeeded")]
    assert terminal == [("task.failed", active.ctx.session_id), ("task.succeeded", neighbor.ctx.session_id)]


def test_batch_refuses_foreign_trigger_without_discarding_valid_siblings(tmp_path):
    store = Store(tmp_path / "db")
    router = Router(store)
    original = receive(router, "create", "独立任务")["trigger_id"]
    extra = receive(router, "chat", "收到")["trigger_id"]
    foreign = receive(router, "create", "其他群的任务", room="elsewhere")["trigger_id"]
    main = claim_box(store, "router")
    batch = invoke(main, "route", "orchestrator_route", decisions=[
        {"trigger_id": original, "kind": "accept", "title": "任务"},
        {"trigger_id": foreign, "kind": "accept", "title": "跨群任务"},
        {"trigger_id": extra, "kind": "ignore", "reason": "无需处理"},
    ])["results"]
    assert "ticket_id" in batch[0] and "refused" in batch[1] and batch[2]["decision"] == "ignore"
    with store.connection() as db:
        states = dict(db.execute("SELECT id,routing_state FROM messages"))
        assert states == {original: "assigned", extra: "ignored", foreign: "pending"}
        assert db.execute("SELECT count(*) FROM sessions WHERE role='worker' AND parent IS NOT NULL").fetchone()[0] == 1


def test_router_notes_status_and_retry_reach_the_correct_worker(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    worker = open_task(store, router, "plan", "拟定会议安排")
    sid = worker.ctx.session_id
    finish_turn(worker.ctx, {"reply": "初稿已完成"})
    source = receive(router, "status", "会议安排进度如何？")["trigger_id"]
    main = claim_box(store, "router")
    assert invoke(main, "eval", "orchestrator_eval", trigger_id=source)["related_tickets"][0]["ticket_id"] == sid
    info = invoke(main, "message", "orchestrator_eval_read", trigger_id=source, resource="message")
    assert info["input"]["message"]["message_id"] == "status"
    # 备注触发的轮次静默完成，但模型实际看到了备注。状态查询应定向到同一任务。
    invoke(main, "note", "orchestrator_ticket_note", ticket_id=sid, text="先安排会议室")
    seen = []

    def model(messages, **options):
        seen.append(json.loads(messages[1]["content"]))
        return {"role": "assistant", "content": "会议室已安排"}

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, chat_agent.run_turn, once=True)
    with store.connection() as db:
        output = db.execute("SELECT output FROM turns WHERE sid=? ORDER BY id DESC LIMIT 1", (sid,)).fetchone()[0]
        assert json.loads(output)["silent"]
    assert seen[0]["message"]["text"] == "先安排会议室" and "先安排会议室" in seen[0]["notes"]
    assert invoke(main, "status", "orchestrator_ticket_request_status", ticket_id=sid)["ticket_id"] == sid
    status = claim_box(store, "worker")
    assert status.ctx.session_id == sid and status.ctx.prompt["trigger_id"] == source
    finish_turn(status.ctx, None, error="已知错误")
    retry = invoke(main, "retry", "orchestrator_ticket_retry", ticket_id=sid)
    fresh = claim_box(store, "worker")
    assert fresh.ctx.id == retry["turn_id"] != status.ctx.id and fresh.ctx.prompt == status.ctx.prompt
    assert "error" in invoke(main, "repeat", "orchestrator_ticket_retry", ticket_id=sid)
    # 保存最终结果前，飞书中途不发任务确认。
    assert "orchestrator_ack" not in fresh.names()
    replies = [e["data"] for e in store.events(main.ctx.session_id) if e["kind"] == "message.reply"]
    assert not replies


@pytest.mark.parametrize(("name", "args"), [
    ("bash", {"description": "参数越界", "command": "true", "timeoutMs": 0}),
    ("bash", {"description": "参数越界", "command": "true", "timeoutMs": 300_001}),
    ("bash", {"description": "目录无效", "command": "true", "workdir": "../"}),
    ("read", {"file_path": "a.txt", "offset": 0}),
    ("read_image", {"file_path": "/outside/bad.png"}),
    ("job_output", {"job_id": "unknown", "wait": True, "timeout_ms": 5001}),
    ("skill", {"name": "nonexistent"}),
    ("orchestrator_route", {"decisions": []}),
], ids=["timeout-zero", "timeout-too-long", "outside-workdir", "bad-offset", "outside-image",
        "wait-too-long", "unknown-skill", "router-tool-from-worker"])
def test_invalid_tool_request_returns_error_without_side_effect(tmp_path, name, args):
    store = Store(tmp_path / "db")
    box = open_task(store, Router(store), "bounds", "校验输入")
    # 使用模型可见的工具入口，输入错误必须返回可读错误，并且不能登记作业或修改任务归属。
    assert invoke(box, "invalid", name, **args)["error"]
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
        assert db.execute("SELECT task_sid FROM messages").fetchone()[0] == box.ctx.session_id


@pytest.mark.skipif(os.getenv("SUPERAGENT_TEST_SBX") != "1", reason="真实 Docker Sandboxes 测试需显式开启")
@pytest.mark.parametrize(("command", "timed_out", "code"), [
    ("printf marker >&2; exit 7", False, 7),
    ("sleep 20", True, None),
], ids=["nonzero-exit", "deadline"])
def test_real_shell_preserves_command_failure_and_deadline(tmp_path, track_live_workspace, command, timed_out, code):
    store = Store(tmp_path / "db")
    track_live_workspace(store.path)
    box = open_task(store, Router(store), "shell", "检查命令状态")
    job = invoke(box, "launch", "bash", command=command, description="测试失败输出",
                 run_in_background=True, timeoutMs=500)
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    output = invoke(box, "output", "job_output", job_id=job["job_id"])
    # Job 完成表示拿到了确定的执行结果。业务命令是否成功由退出码和超时字段表达。
    assert output["state"] == "done"
    result = output["result"]
    assert result["timed_out"] is timed_out and result["exit_code"] != 0
    if code is not None:
        assert result["exit_code"] == code and result["stderr"] == "marker"
