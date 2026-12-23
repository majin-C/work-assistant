"""通过真实 SQLite 与受控飞书 API 验证入站消息、任务关联和回复接管。"""

import json
import sqlite3
import threading

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import OpenAI

from superagent_runtime import Store, chat_agent, llm, router_agent, run_worker
from superagent_runtime.agent_tools import Toolbox
from superagent_runtime.api import create_app
from superagent_runtime.feishu import FeishuGateway
from superagent_runtime.router import Router
from superagent_runtime.runtime import Lease, Turn, finish_turn


def assign_pending(store):
    """飞书投递专项测试用确定路由结果准备 Worker，语义判断由闭环测试覆盖。"""
    with store.transaction() as db:
        for row in db.execute("SELECT id,router_turn FROM messages WHERE routing_state='pending'").fetchall():
            Router(store).assign(db, row["id"], title="test")
            db.execute("UPDATE turns SET state='done',output=? WHERE id=?", (json.dumps({"silent": True}), row["router_turn"]))


def assert_receipt(gateway, mid, text="消息已接收"):
    """逐条核对真实出站顺序，随后让业务断言只统计结果及其网络重试。"""
    assert gateway.deliver_one()
    sent = gateway.api.calls.pop()
    assert sent[:2] == (mid, text)


class API:
    bot_id = "ou_bot"

    def __init__(self):
        self.calls = []
        self.fail = False
        self.receipts = {}

    def reply(self, message_id, text, request_id):
        self.calls.append((message_id, text, request_id))
        if self.fail:
            raise OSError("模拟飞书网络中断")
        if request_id not in self.receipts:
            self.receipts[request_id] = "om_sent" if not self.receipts else f"om_sent_{len(self.receipts)}"
        return self.receipts[request_id]


@pytest.mark.parametrize("malformed", [
    {"create_time": "9" * 32}, {"create_time": "not-a-time"},
    {"mentions": [{"key": "@_user_1", "name": "A", "id": None}]},
    {"mentions": ["missing mention object"]},
])
def test_invalid_platform_message_does_not_block_next_chat_message(tmp_path, malformed):
    """错误入站只结算自身；重启后的正常消息仍能推进，原始记录可核查。"""
    store = Store(tmp_path / "db")
    gateway = FeishuGateway(store, API())
    bad = event("bad")
    bad["message"].update(malformed)
    gateway.receive(bad)
    gateway.receive(event("next", text="下一条正常消息"))
    assert gateway.route_one()
    resumed = FeishuGateway(Store(store.path), gateway.api)
    assert resumed.route_one() and not resumed.route_one()
    with store.connection() as db:
        rows = db.execute("SELECT message_id,state,raw FROM messages ORDER BY seq").fetchall()
        assert [(row["message_id"], row["state"]) for row in rows] == [("bad", "failed"), ("next", "done")]
        assert json.loads(rows[0]["raw"]) == bad


def event(message_id, *, chat="oc_group", kind="group", parent=None, mentioned=None, text="@_user_1 你好"):
    return {
        "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_human"}},
        "message": {
            "message_id": message_id, "chat_id": chat, "chat_type": kind,
            "create_time": "1795708800000",
            "message_type": "text", "content": json.dumps({"text": text}),
            "parent_id": parent, "mentions": [
                {"key": "@_user_1", "name": "SuperAgent", "id": {"open_id": mentioned}}
            ] if mentioned else [],
        },
    }


def github_binding(tmp_path):
    """使用独立测试绑定，避免读取开发机上的真实飞书或 GitHub 配置。"""
    from dotenv import set_key
    # 使用临时配置文件，模拟多个进程读取同一份动态绑定。
    set_key(tmp_path / ".env", "SUPERAGENT_GITHUB_BINDINGS", json.dumps({
        "oc_group": [{"repository": "team/demo", "verify_command": "python3 -m unittest discover"}],
    }))


@pytest.mark.parametrize("entry", ["dashboard", "router"])
def test_resume_failed_chess_model_after_bash_once(tmp_path, monkeypatch, entry):
    """复现飞书改码失败顺序。运行真实 Pi、HTTP 编解码、作业检查点和续跑，只替换远程端点。"""
    # 此用例的虚拟命令只有 pwd 或 printf，前后版本一致；真实快照和队列由子 Agent 联调覆盖。
    monkeypatch.setattr("superagent_runtime.review_gate.snapshot", lambda *a, **kw: {"tree": "same", "diff": ""})
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    api = API()
    gateway = FeishuGateway(store, api)
    gateway.receive(event("chess", mentioned=api.bot_id, text="@_user_1 国际象棋游戏最小实现"))
    assert gateway.route_one()
    assign_pending(store)
    with store.connection() as db:
        sid, turn = db.execute("SELECT sid,id FROM turns WHERE state='ready'").fetchone()
    requests, executions = [], []

    def respond(request):
        # 首次要求读工作区，接着两次都触及输出上限，直到明确续跑才生成有效答复。
        requests.append(json.loads(request.content))
        index = len(requests)
        stop = "tool_calls" if index == 1 else "length" if index <= 3 else "stop"
        message = {"role": "assistant", "content": "完成测试" if index == 4 else "private partial output"}
        if index == 1:
            message["tool_calls"] = [{"type": "function", "id": "inspect", "function": {
                "name": "bash", "arguments": json.dumps({"command": "pwd", "description": "检查工作区"})}}]
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 1, "model": "deepseek-flash",
            "choices": [{"index": 0, "finish_reason": stop, "message": message}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 16, "total_tokens": 66},
        })

    def bash(job, args):
        executions.append(job.id)
        return {"exit_code": 0, "stdout": "private workspace", "stderr": ""}

    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-key")

    def client(**kwargs):
        # 每次模型调用都由上下文管理器关闭独立客户端，重试只重用本次请求的连接。
        return OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(respond)))

    monkeypatch.setattr(llm, "OpenAI", client)
    monkeypatch.setattr("superagent_runtime.runtime.FAST_JOB_WAIT_SECONDS", 0)
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert run_worker(store, tools={"bash": bash}, once=True)
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert len(requests) == 3 and all(req["max_tokens"] == 16384 for req in requests)
    assert "分段" in requests[-1]["messages"][-1]["content"]
    path = f"/api/dashboard/tasks/{sid}"
    assert_receipt(gateway, "chess")
    assert_receipt(gateway, "chess", "任务已开启")
    with TestClient(create_app(store), base_url="http://127.0.0.1:8000") as dashboard:
        detail = dashboard.get(path)
        assert "private" not in detail.text
        failed = detail.json()
        assert failed["task"]["state"] == "failed"
        assert [(r["finish_reason"], r["retry"]) for r in failed["steps"][-1]["requests"]] == [
            ("length", 0), ("length", 1)]
        epoch = failed["resume_epoch"]
        assert epoch == 2
        resume = f"{path}/turns/{turn}/resume?epoch={epoch}"
        if entry == "dashboard":
            # 发送中的旧失败不能越过新结果。平台确认之前禁止继续，确认后保留原投递记录。
            api.fail = True
            assert not gateway.deliver_one()
            assert dashboard.post(resume, json={}).status_code == 409
            api.fail = False
            with store.transaction() as db:
                db.execute("UPDATE messages SET until=0 WHERE direction='out'")
            assert gateway.deliver_one() and "失败" in api.calls[0][1]
            assert api.calls[0] == api.calls[1]
            assert dashboard.post(resume, json={}, headers={"Origin": "https://other.example"}).status_code == 403
            assert dashboard.post(resume, content="{}", headers={"Content-Type": "text/plain"}).status_code == 415
            assert dashboard.post(resume.replace("epoch=2", "epoch=1"), json={}).status_code == 409
            assert dashboard.post(resume, json={}).status_code == 202
        else:
            # Router 发起的重试也必须保留轮次号，尚未投递的旧失败不应在新结果后补发。
            gateway.receive(event("retry", mentioned=api.bot_id, text="@_user_1 重试"))
            assert gateway.route_one()
            ctx = Turn(Lease(store, "turns", store.claim("turns", 30, queue="router"), 30))
            retry = Toolbox(ctx, "router").execute("retry", "orchestrator_ticket_retry", json.dumps({"ticket_id": sid}))
            assert retry == {"ticket_id": sid, "turn_id": turn}
            finish_turn(ctx, {"silent": True})
        if entry == "router":
            assert_receipt(gateway, "retry")
        assert dashboard.post(resume, json={}).status_code == 409
        assert not gateway.deliver_one()
        assert run_worker(Store(store.path, memory_dir=store.memory_dir), chat_agent.run_turn, once=True)
        done = dashboard.get(path).json()
        assert done["resume_epoch"] is None and done["turns"] == [{"turn_id": turn, "state": "done"}]
        assert [s["state"] for s in done["steps"] if s["kind"] == "model"] == ["done", "failed", "done"]
        assert len(done["steps"][-1]["requests"]) == 1 and done["steps"][-1]["attempt"] == 2
        assert len(requests) == 4 and requests[3]["messages"] == requests[1]["messages"]
        assert len(executions) == 1 and not run_worker(store, tools={"bash": bash}, once=True)
        assert dashboard.post(resume, json={}).status_code == 409
    assert gateway.deliver_one() and api.calls[-1][:2] == ("chess", "完成测试")
    assert len(api.receipts) == 4 and not gateway.deliver_one()


@pytest.mark.parametrize("mode", ["ok", "unbound", "foreign", "local"])
def test_repository_route_requires_real_mention_and_bound_repository(tmp_path, monkeypatch, mode):
    github_binding(tmp_path)
    store = Store(tmp_path / "db")
    router = Router(store)
    gateway = FeishuGateway(store, API())
    if mode == "local":
        response = router.accept({"message_id": "change", "chat_id": "oc_group", "chat_type": "group",
                                  "sender_id": "ou_human", "text": "修改项目", "mentions_agent": True})
        trigger = response["trigger_id"]
    else:
        plain = event("plain", text="请改代码")
        message = event("change", chat="oc_other" if mode == "unbound" else "oc_group",
                        mentioned=gateway.api.bot_id,
                        text="@_user_1 修复项目" + (" https://github.com/team/other" if mode == "foreign" else ""))
        gateway.receive(plain)
        gateway.receive(message)
        gateway.receive(message)
        assert gateway.route_one() and gateway.route_one() and not gateway.route_one()
        with store.connection() as db:
            trigger = db.execute("SELECT id FROM messages WHERE message_id='change'").fetchone()[0]
            assert db.execute("SELECT routing_state FROM messages WHERE message_id='plain'").fetchone()[0] == "observed"
    with store.transaction() as db:
        decision = router.assign(db, trigger, title="修复", repository_task=True)
        rows = db.execute("SELECT sid,origin,repository FROM github_deliveries").fetchall()
        if mode == "ok":
            assert [tuple(row) for row in rows] == [(decision["ticket_id"], trigger, "team/demo")]
            assert router.assign(db, trigger, repository_task=True)["reused"]
        else:
            assert "refused" in decision and not rows


@pytest.mark.parametrize("mode", ["success", "prepare", "empty", "tests", "timeout", "publish", "blocked"])
def test_github_feishu_delivery_reports_authoritative_results(tmp_path, monkeypatch, mode):
    """让真实 Router、Worker、等待型工具队列和飞书投递关联同一条消息。"""
    github_binding(tmp_path)
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    api = API()
    gateway = FeishuGateway(store, api)
    gateway.receive(event("github-work", mentioned=api.bot_id, text="@_user_1 修好项目"))
    assert gateway.route_one()

    def assign(ctx):
        tool = Toolbox(ctx, "router")
        outcome = tool.execute("route", "orchestrator_route", json.dumps({"decisions": [{
            "trigger_id": ctx.prompt["trigger_id"], "kind": "accept", "title": "修复", "repository_task": True,
        }]}))
        assert outcome["results"][0]["ticket_id"]
        return {"silent": True}

    assert run_worker(store, assign, queue="router", once=True)
    stages = []

    def prepare(job, args):
        stages.append("prepare")
        return {"error": "专用用户未登录。"} if mode == "prepare" else {"base_commit": "a" * 40}

    def work(ctx, instruction, context, toolbox, **kwargs):
        assert context["repository_workspace"]["repository"] == "team/demo"

        def model_reply():
            stages.append("work")
            return {"reply": "已修改文件。"}

        # 无论经历了多少模型步骤，明确报告人工阻塞时都只回复原消息，不进入验收和发布。
        if mode == "blocked":
            toolbox.report = {"state": "blocked", "human_action": "请提供测试数据。"}
        # 生产 Pi 循环从模型检查点恢复，等待验收或发布不会重新生成改码步骤。
        return ctx.effect("github-test.model", model_reply, replay="safe")

    def verify(job, args):
        stages.append("verify")
        return {
            "empty": {"error": "工作区没有可提交的变更。"},
            "tests": {"error": "验收命令未通过。", "exit_code": 127, "stderr": "dependency not found"},
            "timeout": {"error": "验收超时。", "timed_out": True, "exit_code": -9},
        }.get(mode, {"command": "python3 -m unittest discover", "exit_code": 0})

    def publish(job, args):
        assert args["issue"]["criteria"] == ["项目测试通过"]
        stages.append("publish")
        return ({"error": "未能确认 Draft PR 已创建。", "branch": "superagent/test"}
                if mode == "publish" else {"url": "https://github.com/team/demo/pull/3", "issue_url": "https://github.com/team/demo/issues/2"})

    # 只用该任务的需求文本生成摘要。验收失败时不得调用摘要模型。
    def summarize(messages, *, schema):
        assert schema is chat_agent.Requirement and mode in ("success", "publish")
        assert "修好项目" in messages[1]["content"]
        return {"summary": "修好项目", "criteria": ["项目测试通过"]}

    monkeypatch.setattr(llm, "request", summarize)
    monkeypatch.setattr(chat_agent, "run_loop", work)
    tools = {"github_prepare": prepare, "github_verify": verify, "github_publish": publish}
    while run_worker(store, chat_agent.run_turn, once=True):
        run_worker(store, tools=tools, once=True)
    # 首次发送失败后，现有出站队列以原 UUID 重试同一条回复。
    assert_receipt(gateway, "github-work")
    assert_receipt(gateway, "github-work", "任务已开启")
    api.fail = True
    assert not gateway.deliver_one()
    api.fail = False
    resumed = FeishuGateway(Store(store.path), api)
    with store.transaction() as db:
        db.execute("UPDATE messages SET until=0 WHERE direction='out'")
    assert resumed.deliver_one() and not resumed.deliver_one()
    assert len(api.calls) == 2 and api.calls[0] == api.calls[1]
    assert api.calls[0][0] == "github-work"
    text = api.calls[-1][1]
    if mode == "prepare":
        assert stages == ["prepare"] and "未登录" in text
    elif mode == "blocked":
        assert stages == ["prepare", "work"] and "请提供测试数据" in text
    elif mode in {"empty", "tests", "timeout"}:
        assert stages == ["prepare", "work", "verify"]
        assert ("没有可提交" if mode == "empty" else "dependency not found" if mode == "tests" else "超时") in text
    else:
        assert stages == ["prepare", "work", "verify", "publish"]
        assert ("superagent/test" if mode == "publish" else "https://github.com/team/demo/pull/3") in text
        if mode == "success":
            assert "https://github.com/team/demo/issues/2" in text


def test_dashboard_resolves_names_for_existing_feishu_conversations(tmp_path):
    store = Store(tmp_path / "db")
    gateway = FeishuGateway(store, API())
    gateway.receive(event("direct", chat="oc_direct", kind="p2p"))
    gateway.receive(event("group", mentioned=gateway.api.bot_id))
    gateway.receive(event("hidden", chat="oc_hidden", kind="p2p"))
    assert all(gateway.route_one() for _ in range(3))
    assign_pending(store)

    class NamesAPI(API):
        def conversation_name(self, kind, chat_id, sender_id):
            self.calls.append((kind, chat_id, sender_id))
            if chat_id == "oc_hidden":
                raise OSError("测试名称暂不可读")
            return "  林同学  " if kind == "direct" else "项目讨论群"

    # 旧会话留在同一个 SQLite 中，重启网关后可以补齐名字。
    names = NamesAPI()
    gateway = FeishuGateway(Store(store.path), names)
    with TestClient(create_app(store)) as client:
        path = "/api/dashboard/tasks"
        assert all(task["is_feishu"] and task["chat_name"] is None for task in client.get(path).json()["tasks"])
        stopping = threading.Event()
        gateway.refresh_names_once(stopping)
        gateway.refresh_names_once(stopping)
        assert sorted(names.calls) == [("direct", "oc_direct", "ou_human"),
                                       ("direct", "oc_hidden", "ou_human"), ("group", "oc_group", "ou_human")]
        tasks = {task["chat_id"]: task for task in client.get(path).json()["tasks"]}
        assert {key: value["chat_name"] for key, value in tasks.items()} == {
            "oc_direct": "林同学", "oc_group": "项目讨论群", "oc_hidden": None,
        }
        detail = client.get(f"{path}/{tasks['oc_direct']['task_id']}").json()
        assert detail["task"]["chat_name"] == "林同学"

    gateway.receive(event("still-routes", chat="oc_hidden", kind="p2p"))
    assert gateway.route_one()


def test_feishu_plain_messages_mentions_and_reply_mapping(tmp_path):
    store = Store(tmp_path / "db")
    api = API()
    gateway = FeishuGateway(store, api)
    plain = event("plain", mentioned="ou_other_bot")
    gateway.receive(plain)
    gateway.receive(plain)
    gateway.receive(event("trigger", mentioned=api.bot_id))
    # 模拟接收之后网关退出，新实例从数据库按接收顺序路由，重复投递不会创建第二项任务。
    gateway = FeishuGateway(Store(store.path), api)
    assert gateway.route_one() and gateway.route_one() and not gateway.route_one()
    assign_pending(store)
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM turns t WHERE EXISTS(SELECT 1 FROM sessions s WHERE s.id=t.sid AND s.role='worker')").fetchone()[0] == 1
        task = db.execute("SELECT task_sid FROM messages WHERE source='feishu' AND state='done' AND task_sid IS NOT NULL AND message_id='trigger'").fetchone()[0]

    def agent(ctx):
        assert ctx.prompt["message"]["text"] == "@SuperAgent 你好"
        assert [m["message_id"] for m in ctx.prompt["group_history"]] == ["plain"]
        return {"reply": "你好"}

    assert_receipt(gateway, "trigger")
    assert not gateway.deliver_one()
    assert run_worker(store, agent, once=True)
    assert gateway.deliver_one() and not gateway.deliver_one()
    assert [call[:2] for call in api.calls] == [("trigger", "你好")]
    gateway.receive(event("reply", parent="om_sent"))
    assert gateway.route_one()
    with store.connection() as db:
        assert db.execute("SELECT task_sid FROM messages WHERE source='feishu' AND state='done' AND task_sid IS NOT NULL AND message_id='reply'").fetchone()[0] == task
        assert db.execute("SELECT count(*) FROM turns WHERE sid=?", (task,)).fetchone()[0] == 2
    # 引用另一个群的答复不会把当前群消息放进原任务。
    gateway.receive(event("foreign", chat="oc_other", parent="om_sent"))
    assert gateway.route_one()
    with store.connection() as db:
        assert not db.execute("SELECT 1 FROM messages WHERE source='feishu' AND state='done' AND task_sid IS NOT NULL AND message_id='foreign'").fetchone()


def test_receipt_before_router_and_start_only_after_acceptance(tmp_path, monkeypatch):
    """模拟真实网关先回复，再分派。引用早到的收件回执也能定位最新任务。"""
    store = Store(tmp_path / "db")
    api = API()
    gateway = FeishuGateway(store, api)
    incoming = event("request", mentioned=api.bot_id)
    gateway.receive(incoming)
    assert gateway.route_one()
    assert_receipt(gateway, "request")
    gateway.receive(incoming)
    assert not gateway.route_one() and not gateway.deliver_one()
    # 早到的引用必须等待原请求的路由决定，不能当作旁观群消息丢弃。
    gateway.receive(event("follow", parent="om_sent", text="继续第二步"))
    assert not gateway.route_one()
    assign_pending(store)
    assert not gateway.deliver_one()

    def model(messages, **options):
        # 收到业务模型请求时，开启事件必须已经独立提交。
        assert_receipt(gateway, "request", "任务已开启")
        return {"role": "assistant", "content": "已完成"}

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert_receipt(gateway, "request", "已完成")
    assert not gateway.deliver_one()
    assert gateway.route_one()
    assert_receipt(gateway, "follow")
    with store.connection() as db:
        ids = dict(db.execute("SELECT message_id,task_sid FROM messages WHERE direction='in'"))
        assert ids["request"] and ids["follow"] == ids["request"]


def test_receipt_retry_precedes_start_and_result(tmp_path, monkeypatch):
    """网关离线时可以继续执行，但同一请求的最终结果不能抢在回执之前发送。"""
    store = Store(tmp_path / "db")
    api = API()
    gateway = FeishuGateway(store, api)
    gateway.receive(event("retry-order", kind="p2p"))
    assert gateway.route_one()
    api.fail = True
    assert not gateway.deliver_one()
    assign_pending(store)
    monkeypatch.setattr(llm, "request", lambda *a, **kw: {"role": "assistant", "content": "完成"})
    assert run_worker(store, chat_agent.run_turn, once=True)
    api.fail = False
    with store.transaction() as db:
        db.execute("UPDATE messages SET until=9999999999 WHERE direction='out'")
    assert not gateway.deliver_one() and not gateway.deliver_one()
    with store.transaction() as db:
        db.execute("UPDATE messages SET until=0 WHERE direction='out'")
    assert gateway.deliver_one() and api.calls[0] == api.calls[1]
    assert_receipt(gateway, "retry-order", "任务已开启")
    assert_receipt(gateway, "retry-order", "完成")
    assert not gateway.deliver_one()


def test_stop_quote_reaches_router_without_starting_worker(tmp_path):
    """停止请求引用已完成的任务，确认本次指令只收到收件和停止回执。"""
    store = Store(tmp_path / "db")
    gateway = FeishuGateway(store, API())
    gateway.receive(event("task", kind="p2p"))
    assert gateway.route_one()
    assert_receipt(gateway, "task")
    assign_pending(store)
    assert run_worker(store, lambda ctx: {"silent": True}, once=True)
    gateway.receive(event("stop", parent="task", kind="p2p", text="停止这个任务"))
    assert gateway.route_one()
    assert_receipt(gateway, "stop")

    def stop(ctx):
        with store.connection() as db:
            body = json.loads(db.execute("SELECT body FROM messages WHERE message_id='stop'").fetchone()[0])
        result = Toolbox(ctx, "router").execute("stop", "orchestrator_route", json.dumps({"decisions": [{
            "kind": "stop", "ticket_id": body["referenced_ticket"], "trigger_id": body["trigger_id"],
        }]}))
        assert result["results"][0]["decision"] == "stop"
        return {"silent": True}

    assert run_worker(store, stop, queue="router", once=True)
    assert_receipt(gateway, "stop", "任务已停止")
    assert not gateway.deliver_one() and store.claim("turns", 60) is None


def test_single_message_row_survives_normalization_and_router_decision(tmp_path):
    store = Store(tmp_path / "db")
    gateway = FeishuGateway(store, API())
    incoming = event("one", mentioned=gateway.api.bot_id)
    gateway.receive(incoming)
    gateway.receive(incoming)
    with store.connection() as db:
        [raw] = db.execute("SELECT * FROM messages").fetchall()
        assert raw["state"] == "ready" and raw["payload"] is None and raw["sid"] is None
        assert json.loads(raw["raw"]) == incoming
        assert {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {
            # Pi 上下文独立存储，入站标准化仍然只更新原来的 messages 记录。
            "sessions", "messages", "turns", "inbox", "steps", "jobs", "events", "agent_contexts",
            "workspace_sandboxes", "user_questions", "github_deliveries", "github_issues", "pr_reviews", "session_archives", "task_pauses", "process_slots", "queue_wakeup",
        }
        assert not db.execute("SELECT name FROM sqlite_master WHERE type='view'").fetchall()
    # 标准化和语义路由原地更新，内部输入 ID、接收顺序和原始事件均保留。
    assert gateway.route_one()
    assign_pending(store)
    with store.connection() as db:
        [routed] = db.execute("SELECT * FROM messages").fetchall()
        assert (routed["id"], routed["seq"], routed["raw"]) == (raw["id"], raw["seq"], raw["raw"])
        assert routed["state"] == "done" and routed["routing_state"] == "assigned"
        assert routed["task_sid"] is not None and json.loads(routed["payload"])["mentions_agent"]
    gateway.receive(incoming)
    assert not gateway.route_one()


def test_feishu_keeps_native_references_and_quotes_sent_bot_message(tmp_path):
    store = Store(tmp_path / "db")
    gateway = FeishuGateway(store, API())
    root = event("root")
    root["message"]["content"] = json.dumps({"text": "按第三季度统计"})
    gateway.receive(root)
    question = event("question", parent="root", mentioned=gateway.api.bot_id)
    question["message"].update(root_id="root", thread_id="topic")
    gateway.receive(question)
    assert gateway.route_one() and gateway.route_one()
    with store.connection() as db:
        row = db.execute("SELECT source,at,payload FROM messages WHERE message_id='question'").fetchone()
        payload = json.loads(row["payload"])
        source = db.execute("SELECT body FROM messages WHERE message_id='question'").fetchone()
    assert row["source"] == "feishu" and row["at"] == "2026-11-26T16:00:00.000+00:00"
    assert payload["meta"] == {"parentId": "root", "rootId": "root", "threadId": "topic"}
    assert json.loads(source[0])["replies_to"]["preview"] == "按第三季度统计"
    assign_pending(store)
    # 收件回调忽略机器人自身事件，已发送回复由交付事务保存，引用时仍能取到原文。
    assert_receipt(gateway, "question")
    assert run_worker(store, lambda ctx: {"reply": "统计结果是三行"}, once=True)
    assert gateway.deliver_one() and not gateway.deliver_one()
    gateway.receive(event("follow", parent="om_sent_1"))
    assert gateway.route_one()
    with store.connection() as db:
        bot = json.loads(db.execute("SELECT payload FROM messages WHERE message_id='om_sent_1'").fetchone()[0])
        follow = json.loads(db.execute("SELECT body FROM messages WHERE message_id='follow'").fetchone()[0])
        assert db.execute("SELECT count(*) FROM messages WHERE message_id='om_sent_1'").fetchone()[0] == 1
    assert bot["sender_id"] == gateway.api.bot_id and bot["meta"]["parentId"] == "question"
    assert bot["meta"]["rootId"] == "root" and bot["meta"]["threadId"] == "topic"
    assert follow["message"]["meta"]["parentId"] == "om_sent_1"
    assert follow["replies_to"]["preview"] == "统计结果是三行"


def test_feishu_routing_and_mapping_roll_back_together(tmp_path):
    store = Store(tmp_path / "db")
    gateway = FeishuGateway(store, API())
    gateway.receive(event("1", kind="p2p"))
    with store.transaction() as db:
        db.execute("""CREATE TRIGGER reject_link BEFORE UPDATE ON messages
                      BEGIN SELECT RAISE(ABORT, '模拟意外中断'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        gateway.route_one()
    with store.transaction() as db:
        assert db.execute("SELECT state FROM messages WHERE direction='in'").fetchone()[0] == "ready"
        assert db.execute("SELECT count(*) FROM turns").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM messages WHERE state='done'").fetchone()[0] == 0
        db.execute("DROP TRIGGER reject_link")
    assert FeishuGateway(Store(store.path), gateway.api).route_one()


def test_feishu_delivery_reuses_uuid_after_failure_and_lost_ack(tmp_path):
    store = Store(tmp_path / "db")
    api = API()
    gateway = FeishuGateway(store, api)
    gateway.receive(event("1", kind="p2p"))
    assert gateway.route_one()
    assign_pending(store)
    assert_receipt(gateway, "1")
    assert not gateway.deliver_one()
    assert run_worker(store, lambda ctx: {"reply": "结果"}, once=True)
    api.fail = True
    assert not gateway.deliver_one()
    assert not gateway.deliver_one()  # 退避时间内不向飞书再次发送。
    with store.transaction() as db:
        original = dict(db.execute("SELECT * FROM messages WHERE direction='out' AND state!='done'").fetchone())
        # 模拟飞书收到了请求但进程在保存确认前退出，交给租约超时恢复。
        db.execute("UPDATE messages SET state='running',until=0 WHERE direction='out' AND state!='done'")
    api.fail = False
    assert FeishuGateway(Store(store.path), api).deliver_one()
    assert api.calls == [("1", "结果", original["id"])] * 2
    with store.connection() as db:
        row = db.execute("SELECT state,epoch FROM messages WHERE direction='out' AND epoch=2").fetchone()
        assert tuple(row) == ("done", 2)
    assert not gateway.deliver_one()


@pytest.mark.parametrize("background", [False, True], ids=["wait-in-turn", "explicit-background"])
def test_feishu_delivers_final_reply_after_bash_settles(tmp_path, monkeypatch, background):
    """Bash 结算前飞书保持安静，结算后同一请求只交付一个最终结果。"""
    # 此用例的虚拟命令只有 pwd 或 printf，前后版本一致；真实快照和队列由子 Agent 联调覆盖。
    monkeypatch.setattr("superagent_runtime.review_gate.snapshot", lambda *a, **kw: {"tree": "same", "diff": ""})
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    api = API()
    gateway = FeishuGateway(store, api)
    gateway.receive(event("bash-request", kind="p2p"))
    assert gateway.route_one()
    assign_pending(store)
    assert_receipt(gateway, "bash-request")
    assert not gateway.deliver_one()

    def model(messages, **options):
        if messages[-1]["role"] == "tool":
            if not background:
                assert "job-output-marker" in messages[-1]["content"]
            return {"role": "assistant", "content": "检查完成"}
        return {"role": "assistant", "content": "", "tool_calls": [{
            "id": "run", "type": "function", "function": {"name": "bash", "arguments": json.dumps({
                "description": "核对输出", "command": "printf OK", "run_in_background": background,
            })},
        }]}

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert_receipt(gateway, "bash-request", "任务已开启")
    assert not gateway.deliver_one()
    with store.connection() as db:
        [origin] = db.execute("SELECT id,state FROM turns WHERE sid=(SELECT task_sid FROM messages WHERE message_id='bash-request')").fetchall()
        assert origin["state"] == ("done" if background else "waiting")
    reopened = Store(store.path)
    assert run_worker(reopened, tools={"bash": lambda job, args: {"stdout": "job-output-marker", "exit_code": 0}}, once=True)
    if not background:
        assert not gateway.deliver_one()
        assert run_worker(reopened, chat_agent.run_turn, once=True)
    assert gateway.deliver_one() and not gateway.deliver_one()
    assert [call[:2] for call in api.calls] == [("bash-request", "检查完成")]
    with reopened.connection() as db:
        assert [tuple(row) for row in db.execute(
            "SELECT id,state FROM turns WHERE sid=(SELECT task_sid FROM messages WHERE message_id='bash-request')"
        )] == [(origin["id"], "done")]


def test_bad_feishu_message_does_not_block_next_message(tmp_path):
    store = Store(tmp_path / "db")
    gateway = FeishuGateway(store, API())
    # 原始事件、规范化内容和处理状态更新在同一张 messages 表中。
    with store.connection() as db:
        fields = {row['name'] for row in db.execute('PRAGMA table_info(messages)')}
        assert {'raw', 'payload', 'state', 'routing_state', 'task_sid'} <= fields
    bad = event("bad")
    bad["message"]["content"] = "invalid json"
    gateway.receive(bad)
    gateway.receive(event("next", kind="p2p"))
    assert gateway.route_one() and gateway.route_one()
    with store.connection() as db:
        assert [tuple(row) for row in db.execute(
            "SELECT message_id,state FROM messages WHERE direction='in' ORDER BY seq"
        )] == [("bad", "failed"), ("next", "done")]
        assert db.execute("SELECT count(*) FROM turns").fetchone()[0] == 1


def test_feishu_does_not_process_bot_messages(tmp_path):
    store = Store(tmp_path / "db")
    gateway = FeishuGateway(store, API())
    own = event("own")
    own["sender"]["sender_type"] = "app"
    gateway.receive(own)
    assert not gateway.route_one()


def test_worker_attention_is_the_single_final_reply(tmp_path, monkeypatch):
    """阻塞报告留在看板，原轮结算时只投递需要用户处理的问题。"""
    store = Store(tmp_path / "db")
    api = API()
    gateway = FeishuGateway(store, api)
    gateway.receive(event("needs-input", kind="p2p"))
    assert gateway.route_one()
    assign_pending(store)
    assert_receipt(gateway, "needs-input")
    assert not gateway.deliver_one()

    def model(messages, **options):
        if messages[-1]["role"] == "tool":
            return {"role": "assistant", "content": "内部说明：等待用户提供文件"}
        return {"role": "assistant", "content": "", "tool_calls": [{
            "id": "report", "type": "function", "function": {
                "name": "orchestrator_report", "arguments": json.dumps({
                    "state": "blocked", "summary": "缺少原始文件", "human_action": "请提供需要分析的文件。",
                }),
            },
        }]}

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert not run_worker(store, router_agent.run_turn, queue="router", once=True)
    assert_receipt(gateway, "needs-input", "任务已开启")
    assert gateway.deliver_one() and not gateway.deliver_one()
    assert [call[:2] for call in api.calls] == [("needs-input", "请提供需要分析的文件。")]
    with store.connection() as db:
        assert db.execute("SELECT state FROM sessions WHERE role='worker' AND parent IS NOT NULL").fetchone()[0] == "blocked"


def test_feishu_wrong_quote_reassigned_then_bot_reply_points_to_final_worker(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    api = API()
    gateway = FeishuGateway(store, api)
    # 先建立同一私聊中的 A、B 两个任务。初始轮静默结算，使投递断言只统计本次纠错。
    for mid in ("A", "B"):
        gateway.receive(event(mid, kind="p2p"))
    assert gateway.route_one() and gateway.route_one()
    assign_pending(store)
    assert_receipt(gateway, "A")
    assert_receipt(gateway, "B")
    assert not gateway.deliver_one()
    with store.connection() as db:
        targets = dict(db.execute("""SELECT message_id,task_sid FROM messages WHERE source='feishu'
                                  AND direction='in' AND state='done' AND task_sid IS NOT NULL"""))
    assert targets["A"] != targets["B"]
    for _ in targets:
        assert run_worker(store, lambda ctx: {"silent": True}, once=True)
    wrong = event("wrong", kind="p2p", parent="A")
    wrong["message"]["content"] = json.dumps({"text": "实际想继续任务 B"})
    gateway.receive(wrong)
    assert gateway.route_one()
    assert_receipt(gateway, "wrong")
    assert not gateway.deliver_one()

    def model(messages, **options):
        if options.get("schema"):
            data = json.loads(messages[-1]["content"])
            return {"belongs": data["original_request"]["message_id"] == "B", "reason": "请求明确写了 B"}
        context = json.loads(messages[1]["content"])
        if "related_tickets" in context and messages[-1]["role"] != "tool":
            decision = {"kind": "attach", "ticket_id": targets["B"], "trigger_id": context["trigger_id"]}
            assert context["handbacks"][0]["reason"] == "请求明确写了 B"
            return {"role": "assistant", "content": "", "tool_calls": [{"id": "reroute", "type": "function",
                    "function": {"name": "orchestrator_route", "arguments": json.dumps({"decisions": [decision]})}}]}
        return {"role": "assistant", "content": "已处理 B 的补充事项"}

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert not gateway.deliver_one()
    assert run_worker(store, router_agent.run_turn, queue="router", once=True)
    assert run_worker(store, chat_agent.run_turn, once=True)
    # 在发送前重开网关。飞书重复推送原事件也只能向该条补充请求发送一次 B 的结果。
    reopened = FeishuGateway(Store(store.path), api)
    reopened.receive(wrong)
    assert not reopened.route_one()
    assert_receipt(reopened, "wrong", "任务已开启")
    assert reopened.deliver_one() and not reopened.deliver_one()
    assert [call[:2] for call in api.calls] == [("wrong", "已处理 B 的补充事项")]
    sent_result = api.receipts[api.calls[-1][2]]
    reopened.receive(event("continued", kind="p2p", parent=sent_result))
    assert reopened.route_one()
    with store.connection() as db:
        links = dict(db.execute("SELECT message_id,task_sid FROM messages WHERE source='feishu' AND state='done' AND task_sid IS NOT NULL"))
        assert links["A"] == targets["A"]
        assert links["wrong"] == links[sent_result] == links["continued"] == targets["B"]
        row = db.execute("SELECT excluded FROM messages WHERE message_id='wrong'").fetchone()
        assert json.loads(row[0]) == [targets["A"]]


def test_quote_waits_for_its_parent_without_blocking_other_chats(tmp_path):
    store = Store(tmp_path / "db")
    gateway = FeishuGateway(store, API())
    gateway.receive(event("pending", chat="A", kind="p2p"))
    assert gateway.route_one()
    gateway.receive(event("quote", chat="A", kind="p2p", parent="pending"))
    gateway.receive(event("later", chat="A", kind="p2p"))
    gateway.receive(event("unrelated", chat="B", kind="p2p"))
    # A 等待异步研判时，同聊天保持接收顺序，B 的请求仍能先交给自己的主会话。
    assert gateway.route_one()
    with store.connection() as db:
        states = dict(db.execute("SELECT message_id,state FROM messages WHERE direction='in'"))
        assert states == {"pending": "done", "quote": "ready", "later": "ready", "unrelated": "done"}
    assign_pending(store)
    assert gateway.route_one() and gateway.route_one()
    with store.connection() as db:
        links = dict(db.execute("SELECT message_id,task_sid FROM messages WHERE source='feishu' AND state='done' AND task_sid IS NOT NULL"))
        assert links["quote"] == links["pending"] != links["unrelated"]


def test_router_failure_releases_quoted_and_independent_messages(tmp_path):
    store = Store(tmp_path / "db")
    api = API()
    gateway = FeishuGateway(store, api)
    gateway.receive(event("parent", kind="p2p"))
    assert gateway.route_one()
    gateway.receive(event("reply", kind="p2p", parent="parent"))
    gateway.receive(event("separate", kind="p2p"))
    assert not gateway.route_one()

    def fail(ctx):
        raise RuntimeError("模拟路由模型不可用")

    # 使用真实失败结算事务验证队首放行和持久化回执。
    assert run_worker(store, fail, queue="router", once=True)
    assert gateway.route_one() and gateway.route_one()
    with store.connection() as db:
        assert dict(db.execute("SELECT message_id,routing_state FROM messages")) == {
            "parent": "review", "reply": "pending", "separate": "pending"}
    assert_receipt(gateway, "parent")
    assert gateway.deliver_one()
    assert api.calls[0][0] == "parent" and "路由失败" in api.calls[0][1]
    assert_receipt(gateway, "reply")
    assert_receipt(gateway, "separate")
    assert not gateway.deliver_one()


@pytest.mark.parametrize("kind", ["worker-result", "router-reply"])
def test_same_message_id_in_other_http_chat_never_delivered_to_feishu(tmp_path, kind):
    store = Store(tmp_path / "db")
    api = API()
    gateway = FeishuGateway(store, api)
    gateway.receive(event("duplicate", chat="feishu-room", kind="p2p"))
    assert gateway.route_one()
    assign_pending(store)
    assert_receipt(gateway, "duplicate")
    assert run_worker(store, lambda ctx: {"reply": "飞书的回复"}, once=True)
    assert gateway.deliver_one() and not gateway.deliver_one()

    # message_id 的唯一性只在一个聊天内成立。另一个 HTTP 聊天可以合法使用同一 ID。
    router = Router(store)
    local = router.accept({"chat_type": "direct", "chat_id": "local", "message_id": "duplicate",
                           "sender_id": "local-user", "text": "本地请求"})
    if kind == "worker-result":
        assign_pending(store)
        assert run_worker(store, lambda ctx: {"reply": "仅本地可见"}, once=True)
    else:
        with store.transaction() as db:
            router.reply(db, local["trigger_id"], "仅本地可见")
    assert not gateway.deliver_one()
    assert [call[:2] for call in api.calls] == [("duplicate", "飞书的回复")]
    with store.connection() as db:
        # 后续引用必须仍然指向飞书任务，独立验证同步映射未被同 ID 的本地任务覆盖。
        sid = router.conversation("direct", "feishu-room")
        target = db.execute("SELECT task_sid FROM messages WHERE sid=? AND message_id='duplicate'", (sid,)).fetchone()[0]
        assert db.execute("SELECT task_sid FROM messages WHERE source='feishu' AND message_id='om_sent'").fetchone()[0] == target


def test_ignored_handback_does_not_reuse_previous_link_on_later_quote(tmp_path):
    store = Store(tmp_path / "db")
    gateway = FeishuGateway(store, API())
    gateway.receive(event("original", kind="p2p"))
    assert gateway.route_one()
    assign_pending(store)
    assert run_worker(store, lambda ctx: {"silent": True}, once=True)
    gateway.receive(event("misquoted", kind="p2p", parent="original"))
    assert gateway.route_one()
    # 错引一条闲聊，主会话决定直接答复后忽略。后续引用不能凭旧缓存重新送回 A。
    from superagent_runtime.agent_tools import Toolbox

    def reject(ctx):
        result = Toolbox(ctx, "worker").execute("return", "orchestrator_trigger_handback", json.dumps({
            "trigger_id": ctx.prompt["trigger_id"], "reason": "闲聊",
        }))
        assert result["queued"]
        return {"handed_back": True}

    def ignore(ctx):
        # 普通闲聊应先回复用户，再结束路由。
        box = Toolbox(ctx, "router")
        box.execute("answer", "orchestrator_reply", json.dumps({"purpose": "answer", "text": "你好"}))
        result = box.execute("decide", "orchestrator_route", json.dumps({"decisions": [{
            "trigger_id": ctx.prompt["trigger_id"], "kind": "ignore", "reason": "无需任务",
        }]}))
        assert result["results"][0]["decision"] == "ignore"
        return {"silent": True}

    assert run_worker(store, reject, once=True)
    assert run_worker(store, ignore, once=True, queue="router")
    gateway.receive(event("later", kind="p2p", parent="misquoted"))
    assert gateway.route_one()
    with store.connection() as db:
        states = dict(db.execute("SELECT message_id,routing_state FROM messages"))
        assert states == {"original": "assigned", "misquoted": "ignored", "later": "pending"}
        assert not db.execute("SELECT 1 FROM messages WHERE source='feishu' AND state='done' AND task_sid IS NOT NULL AND message_id='misquoted'").fetchone()


@pytest.mark.parametrize("command", ["@_user_1 /立即 补充要求", "/立即 @_user_1 补充要求"])
def test_feishu_immediate_and_normal_follow_up_stay_in_the_target_session(tmp_path, monkeypatch, command):
    store = Store(tmp_path / "db")
    api = API()
    gateway = FeishuGateway(store, api)
    for name in ("A", "B"):
        gateway.receive(event(name, mentioned=api.bot_id))
        assert gateway.route_one()
    assign_pending(store)
    assert_receipt(gateway, "A")
    assert_receipt(gateway, "B")
    assert not gateway.deliver_one()
    first = store.claim("turns", 60)
    second = store.claim("turns", 60)
    current = Turn(Lease(store, "turns", first, 60))
    assert first["sid"] != second["sid"]

    # A、B 同时运行。普通跟进排在 A 后面，/立即 只进入 A 的当前轮，两者都不会改动 B。
    follow_up = event("queued", parent="A", mentioned=api.bot_id, text="@_user_1 完成后再跑一项检查")
    immediate = event("steer", parent="A", mentioned=api.bot_id, text=command)
    for incoming in (follow_up, immediate, immediate):
        gateway.receive(incoming)
    assert gateway.route_one() and gateway.route_one() and not gateway.route_one()
    assert_receipt(gateway, "queued")
    assert_receipt(gateway, "steer")
    assert not gateway.deliver_one()
    with store.connection() as db:
        assert dict(db.execute("SELECT * FROM turns WHERE id=?", (second["id"],)).fetchone()) == second
        assert db.execute("SELECT count(*) FROM inbox WHERE sid=?", (second["sid"],)).fetchone()[0] == 1
        queued = db.execute("SELECT turn FROM inbox WHERE sid=? AND kind='follow_up'", (first["sid"],)).fetchone()[0]
        assert queued > first["id"]
    steers = current.model("model", lambda messages: messages)
    assert [item["message"]["text"] for item in steers] == ["补充要求"]

    # 即使 Worker 发现插话内容属于另一项任务，也拒绝本次投递，保持两个 Session 的归属边界。
    gateway.receive(event("wrong", parent="A", mentioned=api.bot_id, text="/立即 @_user_1 改做任务 B"))
    assert gateway.route_one()
    assert_receipt(gateway, "wrong")
    assert not gateway.deliver_one()
    toolbox = Toolbox(current, "worker")
    monkeypatch.setattr(llm, "request", lambda *a, **kw: {"belongs": False, "reason": "独立工作"})
    assert current.model("scope", lambda messages: toolbox.filter_steers(1, messages, [])) == []
    assert gateway.deliver_one() and not gateway.deliver_one()
    assert api.calls[-1][:2] == ("wrong", "这条 /立即 插话超出该任务的范围，未执行。请引用对应的任务消息后重发。")
    with store.connection() as db:
        row = db.execute("SELECT routing_state,task_sid,router_turn FROM messages WHERE message_id='wrong'").fetchone()
        assert tuple(row) == ("ignored", first["sid"], None)
    assert store.claim("turns", 60) is None
    finish_turn(current, {"silent": True})
    assert store.claim("turns", 60)["id"] == queued


def test_feishu_immediate_without_usable_boundary_reports_nonexecution(tmp_path):
    store = Store(tmp_path / "db")
    api = API()
    gateway = FeishuGateway(store, api)
    gateway.receive(event("original", mentioned=api.bot_id))
    assert gateway.route_one()
    assign_pending(store)
    assert_receipt(gateway, "original")
    assert not gateway.deliver_one()

    # 首轮还没开始时拒绝插话。首轮最后一个模型边界之后收到的插话也不会转成普通排队。
    gateway.receive(event("early", parent="original", mentioned=api.bot_id, text="@_user_1 /立即 补充"))
    assert gateway.route_one()
    assert_receipt(gateway, "early")
    assert gateway.deliver_one()
    assert api.calls[-1][:2] == ("early", "任务「test」当前没有可插话的执行轮次。若要排队，请去掉 /立即 后重发。")
    current = Turn(Lease(store, "turns", store.claim("turns", 60), 60))
    assert current.model("last", lambda messages: messages) == []
    gateway.receive(event("late", parent="original", mentioned=api.bot_id, text="@_user_1 /立即 补充"))
    assert gateway.route_one()
    assert_receipt(gateway, "late")
    assert not gateway.deliver_one()
    finish_turn(current, {"silent": True})
    assert gateway.deliver_one() and not gateway.deliver_one()
    assert api.calls[-1][:2] == ("late", "当前轮已结束，这条 /立即 插话未执行。若要继续该任务，请去掉 /立即 后重发。")
    assert store.claim("turns", 60) is None


def test_paused_task_accepts_feishu_change_while_two_others_run(tmp_path):
    """固定路由决定，验证三项派工时暂停 A、领取 B/C、引用插话并恢复原轮次。"""
    store = Store(tmp_path / "db")
    api = API()
    gateway = FeishuGateway(store, api)
    for name in ("coupon", "delivery", "points"):
        gateway.receive(event(name, mentioned=api.bot_id, text=f"@_user_1 独立开发 {name}"))
        assert gateway.route_one()
    assign_pending(store)
    received = []
    with TestClient(create_app(store), base_url="http://127.0.0.1:8000") as client:
        def develop(ctx):
            def inspect():
                # 在检查接口期间点暂停，恢复时这次外部操作不能再执行。
                received.append(ctx.id)
                path = "/api/dashboard/tasks/" + ctx.session_id
                assert client.post(path + "/pause", json={}).json()["state"] == "pausing"

            ctx.effect("inspect", inspect)
            changes = ctx.model("next", lambda messages: messages)
            received.extend(change["message"]["text"] for change in changes)
            return {"reply": "ok"}

        assert run_worker(store, develop, once=True)
        with store.connection() as db:
            sid = db.execute("SELECT sid FROM turns WHERE id=?", (received[0],)).fetchone()[0]
        # 同时持有 B、C 两个独立租约。此时 A 的新消息仍应由飞书入口写回原轮次。
        others = [store.claim("turns", 60) for _ in range(2)]
        assert len({sid, *(row["sid"] for row in others)}) == 3
        gateway.receive(event("change", parent="coupon", mentioned=api.bot_id,
                              text="@_user_1 /立即 忽略券码大小写"))
        assert gateway.route_one() and not store.claim("turns", 60)
        assert client.post(f"/api/dashboard/tasks/{sid}/continue", json={}).status_code == 200
        assert run_worker(store, develop, once=True)
        assert received == [received[0], "忽略券码大小写"]
        with store.connection() as db:
            assert db.execute("SELECT state FROM turns WHERE id=?", (received[0],)).fetchone()[0] == "done"

def test_rich_repository_request_keeps_code_links_and_mentions(tmp_path, monkeypatch):
    """飞书复制粘贴产生 post 也应触发一次真实派活，保留原样代码和链接目标。"""
    github_binding(tmp_path)
    store = Store(tmp_path / "db")
    gateway = FeishuGateway(store, API())
    incoming = event("post", mentioned="ou_bot")
    post = {"title": "修复蓝图", "content": [
        [{"tag": "at", "user_id": "@_user_1"}, {"tag": "text", "text": " 修改当前仓库"}],
        [{"tag": "a", "text": "仓库", "href": "https://github.com/team/demo"}],
        [], [{"tag": "code_block", "language": "python", "text": "if x:\n    print(x)"}],
        [{"tag": "md", "text": "**请测试**"}],
    ]}
    incoming["message"].update(message_type="post", content=json.dumps(post))
    gateway.receive(incoming)
    gateway.receive(incoming)
    assert gateway.route_one() and not gateway.route_one()
    assert_receipt(gateway, "post")
    with store.transaction() as db:
        row = db.execute("SELECT * FROM messages WHERE direction='in'").fetchone()
        assert row["routing_state"] == "pending"
        assert json.loads(row["payload"])["text"] == (
            "修复蓝图\n@SuperAgent 修改当前仓库\n[仓库](https://github.com/team/demo)\n\n"
            "```python\nif x:\n    print(x)\n```\n**请测试**")
        Router(store).assign(db, row["id"], title="修复", repository_task=True)
        assert db.execute("SELECT repository FROM github_deliveries").fetchone()[0] == "team/demo"


def test_group_files_are_read_once_then_selected_by_reference_name_or_sender(tmp_path):
    """同群不同用户及跨群同名文件隔离。上传不派活，后续只携带指定的正文。"""
    store = Store(tmp_path / "db")
    api = API()
    downloads = []

    def download(mid, key):
        # 下载阶段不得持有 SQLite 写锁，以便其他 Worker 正常提交。
        with store.transaction():
            downloads.append((mid, key))
        return f"需求 {mid}\n\n/立即 @SuperAgent".encode()

    api.download_file = download
    gateway = FeishuGateway(store, api)
    for mid, name, sender, chat in [
        ("first", "需求.md", "ou_human", "oc_group"), ("second", "蓝图.txt", "ou_human", "oc_group"),
        ("other", "他人.txt", "ou_other", "oc_group"), ("foreign", "需求.md", "ou_human", "oc_other"),
    ]:
        incoming = event(mid, chat=chat)
        incoming["sender"]["sender_id"]["open_id"] = sender
        incoming["message"].update(message_type="file", content=json.dumps({"file_name": name, "file_key": mid}))
        gateway.receive(incoming)
        gateway.receive(incoming)
        assert gateway.route_one()
    assert len(downloads) == 4 and not gateway.deliver_one()
    with store.connection() as db:
        assert not db.execute("SELECT * FROM turns").fetchall()
    # 重建网关，验证从持久化消息选取文档，不依赖进程内缓存。
    gateway = FeishuGateway(store, api)
    for mid, text, parent, expected in [
        ("quote", "看刚才的文档", "first", "first"), ("name", "按照需求.md开发", None, "first"),
        ("recent", "按刚才的文档修改当前仓库", None, "second"), ("plain", "早上好", None, None),
    ]:
        gateway.receive(event(mid, parent=parent, text="@_user_1 " + text, mentioned=api.bot_id))
        assert gateway.route_one()
        with store.transaction() as db:
            row = db.execute("SELECT id,body FROM messages WHERE message_id=?", (mid,)).fetchone()
            body = json.loads(row["body"])
            assert not body.get("steer_now")
            if expected:
                ticket = Router(store).assign(db, row["id"], title="开发")
                prompt = db.execute("SELECT prompt FROM turns WHERE sid=?", (ticket["ticket_id"],)).fetchone()
                assert "".join(json.loads(prompt[0])["segments"]).endswith(f"需求 {expected}\n\n/立即 @SuperAgent")
            else:
                assert body["segments"] is None
                assert "需求 first" not in json.dumps(body["group_history"], ensure_ascii=False)
    assert len(downloads) == 4


def test_cloud_links_and_unreadable_material(tmp_path):
    """只向官方接口请求真实文档链接；重复、普通网址、伪造域名和示例代码都不发起额外读取。"""
    from superagent_runtime.feishu_content import DocumentError

    store = Store(tmp_path / "db")
    api = API()
    calls = []

    def cloud(kind, token):
        calls.append((kind, token))
        if token == "Denied":
            raise DocumentError("文档未授权")
        return "第一段\n\n第二段" + "甲" * 17000

    api.cloud_text = cloud
    gateway = FeishuGateway(store, api)
    url = "https://tenant.feishu.cn/docx/Doc1"
    gateway.receive(event("passive", text=url))
    assert gateway.route_one() and not calls
    gateway.receive(event("active", text=f"@_user_1 {url} {url}?a=b https://tenant.feishu.cn/wiki/Wiki2 "
                          "https://notfeishu.cn/docx/Bad `https://tenant.feishu.cn/docx/Demo`", mentioned=api.bot_id))
    assert gateway.route_one()
    assert calls == [("docx", "Doc1"), ("wiki", "Wiki2")]
    assert_receipt(gateway, "active")
    with store.connection() as db:
        segments = json.loads(db.execute("SELECT body FROM messages WHERE message_id='active'").fetchone()[0])["segments"]
        assert "".join(segments).count("第一段\n\n第二段") == 2
    gateway.receive(event("bad", text="@_user_1 https://tenant.feishu.cn/docx/Denied", mentioned=api.bot_id))
    assert gateway.route_one()
    assert_receipt(gateway, "bad", "文档未授权")
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM turns").fetchone()[0] == 1


def test_file_formats_and_rejection(tmp_path):
    """构造真实的 Word 表格和 PDF 文本页，避免用固定解析结果代替文件测试。"""
    from io import BytesIO
    from docx import Document
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    from superagent_runtime.feishu_content import extract, DocumentError

    doc = Document()
    doc.add_paragraph("需求")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "登录"
    table.cell(0, 1).text = "成功"
    output = BytesIO()
    doc.save(output)
    assert extract("需求.DOCX", output.getvalue()) == "需求\n登录\t成功"
    assert extract("a.txt", "验收".encode("gb18030")) == "验收"
    assert extract("a.md", b"# Title\n\n- test") == "# Title\n\n- test"
    pdf = PdfWriter()
    page = pdf.add_blank_page(width=300, height=300)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 20 200 Td (Acceptance) Tj ET")
    page[NameObject("/Contents")] = stream
    output = BytesIO()
    pdf.write(output)
    assert "Acceptance" in extract("acceptance.pdf", output.getvalue())
    with pytest.raises(DocumentError, match="正文"):
        extract("empty.txt", b" ")
    with pytest.raises(DocumentError, match="10 MiB"):
        extract("large.txt", b"x" * (10 * 1024 * 1024 + 1))

def test_real_sdk_document_requests_without_network(monkeypatch):
    """使用本机官方 SDK 的请求构造器和资源路径，只拦截最后一层网络调用。"""
    from io import BytesIO
    from types import SimpleNamespace
    import lark_oapi as lark
    from superagent_runtime.feishu import FeishuAPI

    api = FeishuAPI.__new__(FeishuAPI)
    api.client = lark.Client.builder().app_id("test").app_secret("test").build()

    def resource(req):
        assert req.message_id == "om_upload" and req.file_key == "file_key" and req.type == "file"
        return SimpleNamespace(success=lambda: True, file=BytesIO(b"hello"))

    def node(req):
        assert req.token == "W123"
        result = SimpleNamespace(obj_type="docx", obj_token="D456")
        return SimpleNamespace(success=lambda: True, data=SimpleNamespace(node=result))

    def content(req):
        assert req.document_id == "D456"
        return SimpleNamespace(success=lambda: True, data=SimpleNamespace(content="验收条件"))

    monkeypatch.setattr(api.client.im.v1.message_resource, "get", resource)
    monkeypatch.setattr(api.client.wiki.v2.space, "get_node", node)
    monkeypatch.setattr(api.client.docx.v1.document, "raw_content", content)
    assert api.download_file("om_upload", "file_key") == b"hello"
    assert api.cloud_text("wiki", "W123") == api.cloud_text("docx", "D456") == "验收条件"


def test_failed_attachment_never_dispatches_partial_request(tmp_path):
    """权限错误持久保存，引用时明确提示，不能误用上一份已成功解析的材料。"""
    from superagent_runtime.feishu_content import DocumentError

    def denied(mid, key):
        raise DocumentError("请检查资源权限")

    store = Store(tmp_path / "db")
    api = API()
    api.download_file = denied
    gateway = FeishuGateway(store, api)
    upload = event("denied")
    upload["message"].update(message_type="file", content=json.dumps({"file_name": "task.doc", "file_key": "key"}))
    gateway.receive(upload)
    assert gateway.route_one() and not gateway.deliver_one()
    gateway.receive(event("ask", text="@_user_1 按文档修复", parent="denied", mentioned=api.bot_id))
    assert gateway.route_one()
    assert_receipt(gateway, "ask", "请检查资源权限")
    with store.connection() as db:
        assert not db.execute("SELECT * FROM turns").fetchall()

def test_default_repository_for_inferred_code_fix(tmp_path, monkeypatch):
    """复现群内省略仓库名，Router 已识别修复目标却没有选择仓库的真实情况。"""
    github_binding(tmp_path)
    store = Store(tmp_path / "db")
    gateway = FeishuGateway(store, API())
    gateway.receive(event("context", text="请修复蓝图名称含句号时未抛 ValueError 的问题"))
    gateway.receive(event("request", text="@_user_1 按照刚才的要求解决我的问题", mentioned="ou_bot"))
    assert gateway.route_one() and gateway.route_one()
    with store.transaction() as db:
        trigger = db.execute("SELECT id FROM messages WHERE message_id='request'").fetchone()[0]
        Router(store).assign(db, trigger, title="修复蓝图名称校验问题", scope="在代码中实现校验逻辑并测试")
        assert db.execute("SELECT repository FROM github_deliveries").fetchone()[0] == "team/demo"

@pytest.mark.parametrize("role", ["router", "worker"])
def test_ask_user_resume_in_real_loop(tmp_path, monkeypatch, role):
    """真实 Pi 循环、SQLite、网关和进程重建，只模拟模型及飞书网络。"""
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    api = API()
    gateway = FeishuGateway(store, api)
    gateway.receive(event("ask", text="@_user_1 请整理资料", mentioned=api.bot_id))
    assert gateway.route_one()
    assert_receipt(gateway, "ask")
    if role == "worker":
        assign_pending(store)
    calls = []

    def model(messages, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": "question", "type": "function", "function": {
                    "name": "ask_user", "arguments": json.dumps({"question": "输出哪种格式？", "options": ["PDF", "Word"]})}}]}
        if len(calls) == 2 and role == "router":
            body = json.loads(messages[1]["content"])
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": "route", "type": "function", "function": {"name": "orchestrator_route",
                "arguments": json.dumps({"decisions": [{"kind": "accept", "trigger_id": body["trigger_id"],
                                                        "title": "整理资料"}]})}}]}
        return {"role": "assistant", "content": "已处理"}

    monkeypatch.setattr(llm, "request", model)
    run = router_agent.run_turn if role == "router" else chat_agent.run_turn
    assert run_worker(store, run, queue=role, once=True)
    if role == "worker":
        assert_receipt(gateway, "ask", "任务已开启")
    assert gateway.deliver_one()
    assert "输出哪种格式" in api.calls[-1][1]
    question_id = api.receipts[api.calls[-1][2]]
    assert not gateway.deliver_one() and len(calls) == 1
    assert not run_worker(store, run, queue=role, once=True)
    store = Store(store.path, memory_dir=tmp_path / "memory")
    gateway = FeishuGateway(store, api)
    reply = (event("answer", parent=question_id, text="请给 PDF") if role == "worker" else
             event("answer", text="@_user_1 请给 PDF", mentioned=api.bot_id))
    gateway.receive(reply)
    gateway.receive(reply)
    assert gateway.route_one() and not gateway.route_one()
    assert run_worker(store, run, queue=role, once=True)
    assert "请给 PDF" in json.dumps(calls[1], ensure_ascii=False)
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM user_questions WHERE answer IS NOT NULL").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM sessions WHERE role='worker'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM turns t JOIN sessions s ON t.sid=s.id WHERE s.role='worker'").fetchone()[0] == 1
        assert not db.execute("SELECT error FROM turns WHERE state='failed'").fetchall()
    if role == "worker":
        assert_receipt(gateway, "ask", "已处理")


def test_concurrent_questions_require_owner_and_matching_quote(tmp_path):
    """同群两个请求均能提问，其他人不能代答，引用第二个问题只恢复第二个请求。"""
    store = Store(tmp_path / "db")
    gateway = FeishuGateway(store, API())

    def clarify(ctx):
        result = Toolbox(ctx, "router").execute("question", "ask_user", '{"question":"请确认范围"}')
        assert result["waiting_user"]
        return {"silent": True}

    # 在投递问题前登记两个任务，模拟同一人连续派活。
    for mid in ("first", "second"):
        gateway.receive(event(mid, mentioned="ou_bot"))
        assert gateway.route_one()
        assert run_worker(store, clarify, queue="router", once=True)
    while gateway.deliver_one():
        pass
    questions = [gateway.api.receipts[key] for _, text, key in gateway.api.calls if "请确认范围" in text]
    assert len(questions) == 2
    stranger = event("stranger", parent=questions[1], text="替他回答")
    stranger["sender"]["sender_id"]["open_id"] = "other"
    gateway.receive(stranger)
    assert gateway.route_one()
    gateway.receive(event("owner", parent=questions[1], text="第二项"))
    assert gateway.route_one()
    with store.connection() as db:
        assert db.execute("SELECT routing_state FROM messages WHERE message_id='first'").fetchone()[0] == "waiting_user"
        assert db.execute("SELECT routing_state FROM messages WHERE message_id='second'").fetchone()[0] == "pending"
        assert db.execute("SELECT routing_state FROM messages WHERE message_id='stranger'").fetchone()[0] == "ignored"
        assert db.execute("SELECT count(*) FROM user_questions WHERE answer IS NULL").fetchone()[0] == 1


@pytest.mark.parametrize("mode", ["explicit", "context", "ask", "foreign"])
@pytest.mark.parametrize("private", [False, True])
def test_multi_repo_selection(tmp_path, mode, private):
    """显式目标优先，模型可根据上下文选择；没有唯一目标时先提问，收到选项编号再建任务。"""
    from dotenv import set_key

    store = Store(tmp_path / "db")
    repos = [{"repository": "team/api", "verify_command": "pytest"},
             {"repository": "team/web", "verify_command": "npm test"}]
    set_key(store.env_file, "SUPERAGENT_GITHUB_BINDINGS", json.dumps({
        # 私聊和群聊有不同授权。跨会话指定真实存在的仓库也必须拒绝。
        "oc_direct" if private else "oc_group": repos,
        "oc_group" if private else "oc_direct": [{"repository": "other/web"}],
    }))
    gateway = FeishuGateway(store, API())
    text = "修复 team/web 登录" if mode == "explicit" else "修复刚才的登录问题"
    source = {"chat": "oc_direct", "kind": "p2p"} if private else {"mentioned": "ou_bot"}
    gateway.receive(event("fix", text=text if private else "@_user_1 " + text, **source))
    assert gateway.route_one()
    assert_receipt(gateway, "fix")

    def route(ctx):
        choice = {"explicit": "team/api", "context": "team/web", "foreign": "other/web"}.get(mode)
        decision = {"kind": "accept", "trigger_id": ctx.prompt["trigger_id"], "title": "修复登录",
                    "repository_task": True, "repository": choice}
        Toolbox(ctx, "router").execute("choose", "orchestrator_route", json.dumps({"decisions": [decision]}))
        return {"silent": True}

    assert run_worker(store, route, queue="router", once=True)
    if mode == "ask":
        with store.connection() as db:
            assert not db.execute("SELECT * FROM sessions WHERE role='worker'").fetchall()
        assert gateway.deliver_one()
        assert "2. team/web" in gateway.api.calls[-1][1]
        # 私聊无需引用，群聊沿用引用答复。
        if private:
            gateway.receive(event("answer", text="2", **source))
        else:
            gateway.receive(event("answer", parent=gateway.api.receipts[gateway.api.calls[-1][2]], text="2"))
        assert gateway.route_one()
        assert run_worker(store, route, queue="router", once=True)
    with store.connection() as db:
        rows = db.execute("SELECT repository,verify_command FROM github_deliveries").fetchall()
        assert [tuple(r) for r in rows] == ([] if mode == "foreign" else [("team/web", "npm test")])
