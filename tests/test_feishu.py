"""通过真实 SQLite 与受控飞书 API 验证入站消息、任务关联和回复接管。"""

import json
import sqlite3

import pytest

from superagent_runtime import Store, chat_agent, llm, router_agent, run_worker
from superagent_runtime.agent_tools import Toolbox
from superagent_runtime.feishu import FeishuGateway
from superagent_runtime.router import Router
from superagent_runtime.runtime import Lease, Turn, finish_turn


def assign_pending(store):
    """飞书投递专项测试用确定路由结果准备 Worker，语义判断由闭环测试覆盖。"""
    with store.transaction() as db:
        for row in db.execute("SELECT id,router_turn FROM messages WHERE routing_state='pending'").fetchall():
            Router(store).assign(db, row["id"], title="test")
            db.execute("UPDATE turns SET state='done',output=? WHERE id=?", (json.dumps({"silent": True}), row["router_turn"]))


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

    assert run_worker(store, agent, once=True)
    assert gateway.deliver_one() and gateway.deliver_one() and not gateway.deliver_one()
    assert [call[:2] for call in api.calls] == [("trigger", "已新建任务「test」，正在排队。"), ("trigger", "你好")]
    gateway.receive(event("reply", parent="om_sent_1"))
    assert gateway.route_one()
    with store.connection() as db:
        assert db.execute("SELECT task_sid FROM messages WHERE source='feishu' AND state='done' AND task_sid IS NOT NULL AND message_id='reply'").fetchone()[0] == task
        assert db.execute("SELECT count(*) FROM turns WHERE sid=?", (task,)).fetchone()[0] == 2
    # 引用另一个群的答复不会把当前群消息放进原任务。
    gateway.receive(event("foreign", chat="oc_other", parent="om_sent_1"))
    assert gateway.route_one()
    with store.connection() as db:
        assert not db.execute("SELECT 1 FROM messages WHERE source='feishu' AND state='done' AND task_sid IS NOT NULL AND message_id='foreign'").fetchone()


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
            "workspace_sandboxes",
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
    assert run_worker(store, lambda ctx: {"reply": "统计结果是三行"}, once=True)
    assert gateway.deliver_one() and gateway.deliver_one() and not gateway.deliver_one()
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
    api.fail = True
    assert not gateway.deliver_one()
    assert not gateway.deliver_one()  # 退避时间内不向飞书再次发送。
    with store.transaction() as db:
        original = dict(db.execute("SELECT * FROM messages WHERE direction='out'").fetchone())
        # 模拟飞书收到了请求但进程在保存确认前退出，交给租约超时恢复。
        db.execute("UPDATE messages SET state='running',until=0 WHERE direction='out'")
    api.fail = False
    assert FeishuGateway(Store(store.path), api).deliver_one()
    assert api.calls == [("1", "已新建任务「test」，正在排队。", original["id"])] * 2
    with store.connection() as db:
        row = db.execute("SELECT state,epoch FROM messages WHERE direction='out'").fetchone()
        assert tuple(row) == ("done", 2)
    assert not gateway.deliver_one()
    # 回复回执成功后，原任务仍会单独投递最终结果。
    assert run_worker(store, lambda ctx: {"reply": "结果"}, once=True)
    assert gateway.deliver_one() and not gateway.deliver_one()
    assert api.calls[-1][:2] == ("1", "结果")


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


def test_worker_attention_passes_through_router_and_is_delivered_once(tmp_path, monkeypatch):
    """阻塞报告需要主会话转交问题，不能遗漏或同时发送 Worker 的内部说明。"""
    from superagent_runtime import chat_agent, llm, router_agent

    store = Store(tmp_path / "db")
    api = API()
    gateway = FeishuGateway(store, api)
    gateway.receive(event("needs-input", kind="p2p"))
    assert gateway.route_one()
    assign_pending(store)
    assert gateway.deliver_one()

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
    assert not gateway.deliver_one()
    assert run_worker(store, router_agent.run_turn, queue="router", once=True)
    assert gateway.deliver_one() and not gateway.deliver_one()
    assert api.calls[-1][:2] == ("needs-input", "请提供需要分析的文件。")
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
    assert gateway.deliver_one() and gateway.deliver_one()
    api.calls.clear()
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
    assert gateway.deliver_one()

    def model(messages, **options):
        if options.get("schema"):
            data = json.loads(messages[-1]["content"])
            return {"belongs": data["original_request"]["message_id"] == "B", "reason": "请求明确写了 B"}
        context = json.loads(messages[1]["content"])
        if "related_tickets" in context and messages[-1]["role"] != "tool":
            decision = {"kind": "attach", "ticket_id": targets["B"], "trigger_id": context["trigger_id"]}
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
    assert reopened.deliver_one() and reopened.deliver_one() and not reopened.deliver_one()
    assert [call[:2] for call in api.calls] == [
        ("wrong", "已排到任务「test」队尾，前面的请求完成后会处理这条。"),
        ("wrong", "已排到任务「test」队尾，前面的请求完成后会处理这条。"),
        ("wrong", "已处理 B 的补充事项"),
    ]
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
    assert gateway.deliver_one() and not gateway.deliver_one()
    assert api.calls[0][0] == "parent" and "路由失败" in api.calls[0][1]


@pytest.mark.parametrize("kind", ["worker-result", "router-reply"])
def test_same_message_id_in_other_http_chat_never_delivered_to_feishu(tmp_path, kind):
    store = Store(tmp_path / "db")
    api = API()
    gateway = FeishuGateway(store, api)
    gateway.receive(event("duplicate", chat="feishu-room", kind="p2p"))
    assert gateway.route_one()
    assign_pending(store)
    assert run_worker(store, lambda ctx: {"reply": "飞书的回复"}, once=True)
    assert gateway.deliver_one() and gateway.deliver_one()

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
    assert [call[:2] for call in api.calls] == [("duplicate", "已新建任务「test」，正在排队。"), ("duplicate", "飞书的回复")]
    with store.connection() as db:
        # 后续引用必须仍然指向飞书任务，独立验证同步映射未被同 ID 的本地任务覆盖。
        sid = router.conversation("direct", "feishu-room")
        target = db.execute("SELECT task_sid FROM messages WHERE sid=? AND message_id='duplicate'", (sid,)).fetchone()[0]
        assert db.execute("SELECT task_sid FROM messages WHERE source='feishu' AND message_id='om_sent_1'").fetchone()[0] == target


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
        result = Toolbox(ctx, "router").execute("decide", "orchestrator_route", json.dumps({"decisions": [{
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
    assert gateway.deliver_one() and gateway.deliver_one()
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
    assert gateway.deliver_one() and gateway.deliver_one() and not gateway.deliver_one()
    assert [call[:2] for call in api.calls[-2:]] == [
        ("queued", "已排到任务「test」队尾，前面的请求完成后会处理这条。"),
        ("steer", "已将插话送到任务「test」的当前轮次，等待下一次模型调用处理。"),
    ]
    with store.connection() as db:
        assert dict(db.execute("SELECT * FROM turns WHERE id=?", (second["id"],)).fetchone()) == second
        assert db.execute("SELECT count(*) FROM inbox WHERE sid=?", (second["sid"],)).fetchone()[0] == 1
        queued = db.execute("SELECT turn FROM inbox WHERE sid=? AND kind='follow_up'", (first["sid"],)).fetchone()[0]
        assert queued > first["id"]
    steers = current.model("model", lambda messages: messages)
    assert [item["message"]["text"] for item in steers] == ["补充要求"]

    # 即使 Worker 发现插话内容属于另一项任务，也拒绝本次投递，保持两个 Session 的归属边界。
    gateway.receive(event("wrong", parent="A", mentioned=api.bot_id, text="/立即 @_user_1 改做任务 B"))
    assert gateway.route_one() and gateway.deliver_one()
    toolbox = Toolbox(current, "worker")
    monkeypatch.setattr(toolbox, "belongs", lambda key, body: False)
    assert current.model("scope", lambda messages: toolbox.filter_steers(1, messages)) == []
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
    assert gateway.deliver_one()

    # 首轮还没开始时拒绝插话。首轮最后一个模型边界之后收到的插话也不会转成普通排队。
    gateway.receive(event("early", parent="original", mentioned=api.bot_id, text="@_user_1 /立即 补充"))
    assert gateway.route_one() and gateway.deliver_one()
    assert api.calls[-1][:2] == ("early", "任务「test」当前没有可插话的执行轮次。若要排队，请去掉 /立即 后重发。")
    current = Turn(Lease(store, "turns", store.claim("turns", 60), 60))
    assert current.model("last", lambda messages: messages) == []
    gateway.receive(event("late", parent="original", mentioned=api.bot_id, text="@_user_1 /立即 补充"))
    assert gateway.route_one() and gateway.deliver_one()
    finish_turn(current, {"silent": True})
    assert gateway.deliver_one() and not gateway.deliver_one()
    assert api.calls[-1][:2] == ("late", "当前轮已结束，这条 /立即 插话未执行。若要继续该任务，请去掉 /立即 后重发。")
    assert store.claim("turns", 60) is None
