"""规则、主会话模型、Worker 退回与基础工具的闭环验收。"""

import json
import os
import threading
import time

import pytest
from PIL import Image

from superagent_runtime import Store, chat_agent, llm, router_agent, run_worker
from superagent_runtime import sandbox_tool
from superagent_runtime.agent_tools import Toolbox
from superagent_runtime.router import Router
from superagent_runtime.runtime import Lease, Turn, finish_turn
from superagent_runtime.store import LostLease


def message(mid, text, **extra):
    return {"message_id": mid, "chat_type": "direct", "chat_id": "chat", "sender_id": "user", "text": text, **extra}


def seed(router, mid, text):
    """只为单项测试准备已有任务，真正的模型分流另走 run_turn 入口。"""
    accepted = router.accept(message(mid, text))
    with router.store.transaction() as db:
        assigned = router.assign(db, accepted["trigger_id"], title=text, scope=text)
        db.execute("UPDATE turns SET state='done',output='{}' WHERE id=?", (accepted["routing_turn"],))
    return assigned["ticket_id"]


def tool(name, arguments):
    return {"role": "assistant", "content": "", "tool_calls": [{
        "id": "call", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)},
    }]}


def test_rule_and_model_route_use_separate_queues(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    accepted = router.accept(message("new", "请编写测试方案"))
    assert accepted["action"] == "routing"
    assert not run_worker(store, lambda ctx: {}, once=True)
    requests = []

    def model(messages, **options):
        requests.append(messages)
        if messages[-1]["role"] == "tool":
            return {"role": "assistant", "content": "已分派"}
        context = json.loads(messages[1]["content"])
        return tool("orchestrator_route", {"decisions": [{"trigger_id": context["trigger_id"],
                    "kind": "accept", "title": "测试方案", "scope": "编写软件测试方案"}]})

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, router_agent.run_turn, queue="router", once=True)
    with store.connection() as db:
        routed = dict(db.execute("SELECT * FROM messages").fetchone())
        assert routed["routing_state"] == "assigned"
        assert db.execute("SELECT count(*) FROM sessions WHERE role='worker' AND parent IS NOT NULL").fetchone()[0] == 1
    assert run_worker(store, lambda ctx: {"reply": "完成"}, once=True)
    quote = router.accept(message("quote", "补充一项回归测试", reply_to_task_id=routed["task_sid"]))
    assert quote["action"] == "replied"
    assert not run_worker(store, router_agent.run_turn, queue="router", once=True)
    assert len(requests) == 2


def test_misrouted_follow_up_returns_and_reassigns_once(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    first = seed(router, "A", "编写软件测试方案")
    second = seed(router, "B", "安排露营计划")
    while run_worker(store, lambda ctx: {"reply": "初始任务完成"}, once=True):
        pass
    # 引用 A 却继续谈露营，规则先把消息交给 A，Worker 归属判断后退回。
    accepted = router.accept(message("wrong", "露营计划增加雨天安排", reply_to_task_id=first))
    observed = []

    def model(messages, **options):
        if options.get("schema"):
            context = json.loads(messages[-1]["content"])
            return {"belongs": "露营" in context["original_request"]["text"], "reason": "按原任务范围判断"}
        context = json.loads(messages[1]["content"])
        if "related_tickets" in context:
            observed.append(context)
            if messages[-1]["role"] == "tool":
                result = json.loads(messages[-1]["content"])
                if "refused" not in result["results"][0]:
                    return {"role": "assistant", "content": "已转交"}
                target = second
            else:
                target = first  # 故意验证宿主会拒绝再次投给已退回的任务。
            return tool("orchestrator_route", {"decisions": [{"trigger_id": context["trigger_id"],
                        "kind": "attach", "ticket_id": target}]})
        assert "软件测试" not in json.dumps(context.get("task_history"), ensure_ascii=False)
        return {"role": "assistant", "content": "露营雨天安排已补充"}

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, chat_agent.run_turn, once=True)
    with store.connection() as db:
        row = db.execute("SELECT * FROM messages WHERE id=?", (accepted["trigger_id"],)).fetchone()
        assert row["routing_state"] == "pending" and json.loads(row["excluded"]) == [first]
    assert run_worker(store, router_agent.run_turn, queue="router", once=True)
    assert run_worker(store, chat_agent.run_turn, once=True)
    with store.connection() as db:
        row = db.execute("SELECT * FROM messages WHERE id=?", (accepted["trigger_id"],)).fetchone()
        assert row["routing_state"] == "assigned" and row["task_sid"] == second
        ends = [json.loads(r[0]) for r in db.execute("SELECT body FROM events WHERE kind='task.succeeded'")]
        wrong = db.execute("SELECT id FROM turns WHERE sid=? ORDER BY id DESC LIMIT 1", (first,)).fetchone()[0]
        assert all(item["turn_id"] != wrong for item in ends)
        assert len([item for item in ends if item["result"]["reply"] == "露营雨天安排已补充"]) == 1
    assert observed[0]["excluded_tickets"] == [first]


def test_worker_context_resources_and_file_tools_are_isolated(tmp_path):
    store = Store(tmp_path / "db")
    router = Router(store)
    first = seed(router, "A", "读取自己的工作区")
    second = seed(router, "B", "另一任务")
    ctx = Turn(Lease(store, "turns", store.claim("turns", 20), 20))
    box = Toolbox(ctx, "worker")
    assert ctx.session_id == first
    assert "orchestrator_route" not in box.names()
    assert set(("skill", "read", "read_image", "bash", "job_list", "job_output", "job_kill")).issubset(box.names())
    result = box.execute("forbidden", "orchestrator_read", json.dumps({"resource": f"ticket/{second}"}))
    assert "error" in result
    assert "error" in box.execute("escape", "read", json.dumps({"file_path": "../other/.env"}))
    (box.builtins.directory / "text.txt").write_text("first\nsecond\nthird", encoding="utf-8")
    result = box.execute("read", "read", json.dumps({"file_path": "text.txt", "offset": 2, "limit": 1}))
    assert result["text"] == "2: second" and result["next_offset"] == 3
    Image.new("RGB", (40, 20), "red").save(box.builtins.directory / "sample.png")
    image = box.execute("image", "read_image", json.dumps({"file_path": "sample.png"}))
    assert (image["width"], image["height"]) == (40, 20)
    assert image["image"].startswith("data:image/jpeg;base64,")
    assert "Session" in box.execute("skill", "skill", '{"name":"workspace"}')["text"]


def test_read_pages_reassemble_long_lines_and_continues_until_eof(tmp_path):
    store = Store(tmp_path / "db")
    seed(Router(store), "A", "分页读取")
    ctx = Turn(Lease(store, "turns", store.claim("turns", 30), 30))
    box = Toolbox(ctx, "worker")
    lines = ["", "一" * 130_001, *["正常行" * 200] * 120, "END"]
    (box.builtins.directory / "data.txt").write_text("\n".join(lines), encoding="utf-8")
    offset, column, recovered = 1, 0, {}
    for page in range(8):
        result = box.execute(f"read-{page}", "read", json.dumps(
            {"file_path": "data.txt", "offset": offset, "column": column}))
        assert len(result["text"]) <= 64_000
        for line in result["text"].splitlines():
            number, content = line.split(": ", 1)
            recovered[int(number)] = recovered.get(int(number), "") + content
        offset, column = result["next_offset"], result["next_column"]
        if offset is None:
            break
    assert offset is None and list(recovered.values()) == lines


def test_route_tool_replay_keeps_one_task_and_fences_old_writer(tmp_path):
    store = Store(tmp_path / "db")
    accepted = Router(store).accept(message("new", "创建测试任务"))
    old = Turn(Lease(store, "turns", store.claim("turns", 20, queue="router"), 20))
    arguments = json.dumps({"decisions": [{"trigger_id": accepted["trigger_id"], "kind": "accept", "title": "测试任务"}]})
    first = Toolbox(old, "router").execute("route", "orchestrator_route", arguments)
    with store.transaction() as db:
        db.execute("UPDATE turns SET until=0 WHERE id=?", (old.id,))
    recovered = Turn(Lease(store, "turns", store.claim("turns", 20, queue="router"), 20))
    assert Toolbox(recovered, "router").execute("route", "orchestrator_route", arguments) == first
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM sessions WHERE role='worker' AND parent IS NOT NULL").fetchone()[0] == 1
    with pytest.raises(LostLease):
        Toolbox(old, "router").execute("late", "orchestrator_read", '{"resource":"tickets"}')


def test_coordination_cannot_promote_observed_or_steal_assigned_input(tmp_path):
    store = Store(tmp_path / "db")
    router = Router(store)
    # 同一聊天里的旁观消息可作为上下文，但主会话工具不能把它提升为工作请求。
    router.accept({**message("ambient", "普通群闲聊"), "chat_type": "group"})
    active = router.accept({**message("active", "请处理此事"), "chat_type": "group", "mentions_agent": True})
    ctx = Turn(Lease(store, "turns", store.claim("turns", 20, queue="router"), 20))
    box = Toolbox(ctx, "router")
    with store.connection() as db:
        ambient = db.execute("SELECT id FROM messages WHERE routing_state='observed'").fetchone()[0]
    refused = box.execute("requeue", "orchestrator_trigger_requeue", json.dumps({"trigger_id": ambient}))
    assert "error" in refused
    assigned = box.execute("route", "orchestrator_route", json.dumps({"decisions": [{
        "trigger_id": active["trigger_id"], "kind": "accept", "title": "工作请求",
    }]}))
    assert assigned["results"][0]["ticket_id"]
    refused = box.execute("unavailable", "orchestrator_eval_decide", json.dumps({
        "trigger_id": active["trigger_id"], "decision": "unavailable", "title": "", "scope": "", "reason": "无法判断",
    }))
    assert "error" in refused
    with store.connection() as db:
        assert db.execute("SELECT routing_state FROM messages WHERE id=?", (ambient,)).fetchone()[0] == "observed"
        assert db.execute("SELECT routing_state FROM messages WHERE id=?", (active["trigger_id"],)).fetchone()[0] == "assigned"


def test_unrelated_steer_is_returned_while_original_tool_result_continues(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    target = seed(router, "A", "统计软件测试用例的非空行")
    seen = []

    def model(messages, **options):
        if options.get("schema"):
            return {"belongs": False, "reason": "露营属于其他任务"}
        if messages[-1]["role"] == "tool":
            # 错投的插话在模型边界已被退回，业务报告阶段继续处理原工具的真实结果。
            seen.append(messages)
            return {"role": "assistant", "content": "统计完成，共 1 行"}
        return tool("analyze_text", {})

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, chat_agent.run_turn, once=True)
    wrong = router.accept(message("wrong", "请另外安排露营计划", reply_to_task_id=target))
    assert run_worker(store, tools={"analyze_text": lambda job, args: {"non_empty_lines": 1}}, once=True)
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert "露营" not in json.dumps(seen[0], ensure_ascii=False)
    with store.connection() as db:
        moved = db.execute("SELECT routing_state,excluded FROM messages WHERE id=?", (wrong["trigger_id"],)).fetchone()
        assert moved["routing_state"] == "pending" and json.loads(moved["excluded"]) == [target]
        completed = db.execute("SELECT output FROM turns WHERE sid=? ORDER BY id", (target,)).fetchall()
        assert len(completed) == 1 and json.loads(completed[0][0])["reply"] == "统计完成，共 1 行"


def test_background_review_preserves_start_turn_and_can_be_resolved(tmp_path):
    store = Store(tmp_path / "db")
    sid = seed(Router(store), "A", "执行后台任务")
    ids = []

    def agent(ctx):
        ids.append(ctx.start_job("background", "unknown", {"command": "append"})["job_id"])
        return {"reply": "后台已启动"}

    assert run_worker(store, agent, once=True)
    claimed = store.claim("jobs", 10, ["unknown"])
    with store.transaction() as db:
        db.execute("UPDATE jobs SET until=0 WHERE id=?", (claimed["id"],))
    assert not store.claim("jobs", 10, ["unknown"])
    with store.connection() as db:
        assert db.execute("SELECT state FROM turns WHERE id=?", (claimed["turn"],)).fetchone()[0] == "done"
        assert db.execute("SELECT state FROM jobs WHERE id=?", (ids[0],)).fetchone()[0] == "review"
    store.resolve(claimed["turn"], "background", {"stdout": "已核对"})
    with store.connection() as db:
        assert db.execute("SELECT state FROM jobs WHERE id=?", (ids[0],)).fetchone()[0] == "done"
        assert json.loads(db.execute("SELECT result FROM jobs WHERE id=?", (ids[0],)).fetchone()[0])["stdout"] == "已核对"
        assert db.execute("SELECT count(*) FROM turns WHERE sid=?", (sid,)).fetchone()[0] == 3
    with pytest.raises(ValueError):
        store.resolve(claimed["turn"], "background", {})


def test_retry_cannot_bypass_uncertain_background_result_or_stopped_task(tmp_path):
    store = Store(tmp_path / "db")
    router = Router(store)
    target = seed(router, "original", "运行不能自动重发的后台命令")

    def launch(ctx):
        ctx.start_job("shell", "bash", {"command": "append"})
        return {"reply": "后台已登记"}

    assert run_worker(store, launch, once=True)
    with store.transaction() as db:
        # 模拟旧后台调用已进入核对、而较新的模型通知轮次明确失败，覆盖跨轮次状态组合。
        db.execute("UPDATE jobs SET state='review'")
        failed = store.new_turn(db, target, {"message": {"text": "通知处理失败"}})
        db.execute("UPDATE turns SET state='failed' WHERE id=?", (failed,))
    router.accept(message("retry", "请重试上一个任务"))
    ctx = Turn(Lease(store, "turns", store.claim("turns", 20, queue="router"), 20))
    box = Toolbox(ctx, "router")
    result = box.execute("retry", "orchestrator_ticket_retry", json.dumps({"ticket_id": target}))
    assert "error" in result and "核对" in result["error"]
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='failed'")
        db.execute("UPDATE sessions SET state='stopped' WHERE id=?", (target,))
    result = box.execute("note", "orchestrator_ticket_note", json.dumps({"ticket_id": target, "text": "附加工作"}))
    assert "error" in result and "停止" in result["error"]
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM turns WHERE sid=?", (target,)).fetchone()[0] == 2


def test_router_consumes_already_observed_job_notification_silently(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    received = Router(store).accept(message("check", "检查路由依赖"))
    ctx = Turn(Lease(store, "turns", store.claim("turns", 20, queue="router"), 20))
    job_id = ctx.start_job("check", "check", {})["job_id"]
    assert run_worker(store, tools={"check": lambda job, args: {"stdout": "ok"}}, once=True)
    # 完成通知已经入队，主会话原轮次在结束前又读到了结果，应将通知视为已消费。
    box = Toolbox(ctx, "router")
    assert box.execute("output", "job_output", json.dumps({"job_id": job_id}))["state"] == "done"
    with store.transaction() as db:
        db.execute("UPDATE messages SET routing_state='ignored' WHERE id=?", (received["trigger_id"],))
    finish_turn(ctx, {"silent": True, "observed_jobs": sorted(box.builtins.completed_jobs)})

    def unexpected(*args, **kwargs):
        raise AssertionError("已汇报结果的完成通知不应重复调用模型")

    monkeypatch.setattr(llm, "request", unexpected)
    assert run_worker(store, router_agent.run_turn, queue="router", once=True)
    with store.connection() as db:
        row = db.execute("SELECT state,output FROM turns ORDER BY id DESC LIMIT 1").fetchone()
        assert row["state"] == "done" and json.loads(row["output"]) == {"silent": True}


@pytest.mark.skipif(os.getenv("SUPERAGENT_TEST_E2B") != "1", reason="真实 E2B 工具测试需显式开启")
def test_seven_builtins_execute_in_real_sandbox(tmp_path):
    from dotenv import load_dotenv
    from e2b import Sandbox, SandboxNotFoundException

    load_dotenv()
    sandbox_tool.require_e2b_key()

    def assert_destroyed(sandbox_id):
        # 只接受服务明确报告沙箱不存在，连接错误会让验收失败。
        with pytest.raises(SandboxNotFoundException):
            Sandbox.get_info(sandbox_id, request_timeout=10)

    store = Store(tmp_path / "db")
    seed(Router(store), "shell", "执行工作区文件操作")
    ctx = Turn(Lease(store, "turns", store.claim("turns", 30), 30))
    box = Toolbox(ctx, "worker")
    created = box.execute("shell.start", "bash", json.dumps({
        "description": "创建测试文件", "command": "printf 'first\\nsecond\\n' > result.txt; id -u",
        "run_in_background": True, "timeoutMs": 5000,
    }))
    assert created["state"] == "ready"
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    output = box.execute("shell.output", "job_output", json.dumps({"job_id": created["job_id"]}))
    assert output["state"] == "done" and output["result"]["exit_code"] == 0
    assert output["result"]["stdout"].strip().isdigit()
    assert int(output["result"]["stdout"]) > 0
    assert_destroyed(output["progress"]["sandbox_id"])
    text = box.execute("shell.read", "read", '{"file_path":"result.txt"}')
    assert text["text"] == "1: first\n2: second"
    assert len(box.execute("shell.list", "job_list", '{}')["items"]) == 1
    assert "工作区" in box.execute("shell.skill", "skill", '{"name":"workspace"}')["text"]
    Image.new("RGB", (20, 10), "blue").save(box.builtins.directory / "image.png")
    assert box.execute("shell.image", "read_image", '{"file_path":"image.png"}')["image"].startswith("data:image/")

    slow = box.execute("slow.start", "bash", json.dumps({"description": "取消测试", "command": "printf cancel > cancelled.txt; sleep 60",
                                                        "run_in_background": True, "timeoutMs": 70_000}))
    followup = box.execute("followup.start", "bash", json.dumps({
        "description": "读取前一个作业保存的文件",
        "command": "test -z \"$E2B_API_KEY\" && test ! -e cancelled.txt && python3 -c \"print(open('result.txt').read())\"",
        "run_in_background": True,
    }))
    thread = threading.Thread(target=run_worker, args=(store,), kwargs={"tools": sandbox_tool.TOOLS, "once": True})
    thread.start()
    try:
        # 持久进度需确认远程命令已派发，随后的同 Session Job 必须仍在排队。
        deadline = time.monotonic() + 25
        while True:
            current = box.builtins.job(slow["job_id"])
            if current.get("progress", {}).get("phase") == "running":
                break
            assert current["state"] not in {"done", "failed", "review"}, current
            assert time.monotonic() < deadline, "未观察到运行中的 E2B 沙箱"
            time.sleep(0.1)
        sandbox_id = current["progress"]["sandbox_id"]
        assert Sandbox.get_info(sandbox_id, request_timeout=10).sandbox_id == sandbox_id
        assert not run_worker(store, tools=sandbox_tool.TOOLS, once=True)
        cancelled = box.execute("slow.kill", "job_kill", json.dumps({"job_id": slow["job_id"], "reason": "测试取消"}))
        assert cancelled["state"] == "failed" and cancelled["error"] == "测试取消"
    finally:
        thread.join(20)
    assert not thread.is_alive()
    assert_destroyed(sandbox_id)
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    later = box.builtins.job(followup["job_id"])
    assert later["state"] == "done" and later["result"]["exit_code"] == 0, later
    assert later["result"]["stdout"].strip() == "first\nsecond"
    assert_destroyed(later["progress"]["sandbox_id"])


@pytest.mark.skipif(os.getenv("SUPERAGENT_TEST_DEEPSEEK") != "1", reason="真实模型纠错测试需显式开启")
def test_actual_model_hands_back_and_router_reassigns(tmp_path):
    from dotenv import load_dotenv
    from pathlib import Path

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    store = Store(tmp_path / "db")
    router = Router(store)
    first = seed(router, "A", "任务A：编写软件测试方案，代号青松-R7K2。当前只需回复已记录。")
    second = seed(router, "B", "任务B：规划周末露营，代号海豹-M9T4。当前只需回复已记录。")
    for _ in range(2):
        assert run_worker(store, chat_agent.run_turn, once=True)
    while run_worker(store, router_agent.run_turn, queue="router", once=True):
        pass
    received = router.accept(message("wrong", "请继续已有的周末露营任务B，补充三条雨天安排，不创建新任务。", reply_to_task_id=first))
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert run_worker(store, router_agent.run_turn, queue="router", once=True)
    with store.connection() as db:
        row = db.execute("SELECT * FROM messages WHERE id=?", (received["trigger_id"],)).fetchone()
        assert row["routing_state"] == "assigned" and row["task_sid"] == second
        assert json.loads(row["excluded"]) == [first]
    assert run_worker(store, chat_agent.run_turn, once=True)
    with store.connection() as db:
        final = db.execute("SELECT state,output FROM turns WHERE sid=? ORDER BY id DESC LIMIT 1", (second,)).fetchone()
        assert final["state"] == "done"
        assert json.loads(final["output"])["reply"].strip()
