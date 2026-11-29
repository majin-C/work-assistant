"""规则入口与持久化主会话，协调器模型通过工具提交实际路由决定。"""

import json
import uuid

from .messages import Message, message_time, message_view, reply_context
from .store import Store, pack


class Router:
    def __init__(self, store: Store):
        self.store = store

    def conversation(self, chat_type, chat_id):
        with self.store.connection() as db:
            row = db.execute("SELECT id FROM sessions WHERE role='router' AND chat_type=? AND chat_id=?", (chat_type, chat_id)).fetchone()
            return row[0] if row else None

    def accept(self, message):
        with self.store.transaction() as db:
            return self.accept_message(db, message)

    def accept_message(self, db, message):
        """同一事务接收消息。引用直接交给原任务，待研判消息进入 Router 自己的队列。"""
        # HTTP 和平台适配器共用规范化规则，省略可选字段和显式默认值可安全重投。
        message = Message.model_validate(message).model_dump(mode="json")
        chat_type, chat_id = message["chat_type"], message["chat_id"]
        existing = db.execute("SELECT id FROM sessions WHERE role='router' AND chat_type=? AND chat_id=?", (chat_type, chat_id)).fetchone()
        chat_sid = existing[0] if existing else uuid.uuid4().hex
        if not existing:
            db.execute("INSERT INTO sessions(id,role,chat_type,chat_id) VALUES(?,'router',?,?)", (chat_sid, chat_type, chat_id))
        previous = db.execute("""SELECT * FROM messages WHERE source=? AND chat_type=? AND chat_id=?
                                 AND message_id=? AND direction='in'""",
                              (message["source"], chat_type, chat_id, message["message_id"])).fetchone()
        if previous and previous["state"] == "done":
            if previous["payload"] != pack(message):
                raise ValueError("同一聊天里的消息 ID 对应了不同内容")
            return json.loads(previous["response"])

        at = message_time(message["at"])

        target = message.get("reply_to_task_id")
        if target and not db.execute("SELECT 1 FROM sessions WHERE id=? AND parent=?", (target, chat_sid)).fetchone():
            raise KeyError(target)
        history = []
        if chat_type == "group":
            rows = db.execute("SELECT payload,at FROM messages WHERE sid=? AND state='done' ORDER BY seq DESC LIMIT 10", (chat_sid,)).fetchall()
            history = [message_view(json.loads(row["payload"]), row["at"]) for row in reversed(rows)]
        # 飞书入站时已登记消息 ID，标准化只补齐同一行，避免维护两份消息及映射表。
        trigger = previous["id"] if previous else uuid.uuid4().hex
        body = {"trigger_id": trigger, "message": message_view(message, at),
                "group_history": history, "segments": message.get("segments")}
        reference = reply_context(db, chat_sid, message, trigger)
        if reference:
            body["replies_to"] = reference
        active = bool(target or chat_type == "direct" or message.get("mentions_agent"))
        if previous is None:
            db.execute("INSERT INTO messages(id,source,chat_type,chat_id,message_id) VALUES(?,?,?,?,?)",
                       (trigger, message["source"], chat_type, chat_id, message["message_id"]))
        db.execute("""UPDATE messages SET sid=?,payload=?,at=?,body=?,routing_state=?,state='done'
                      WHERE id=?""", (chat_sid, pack(message), at, pack(body), "pending" if active else "observed", trigger))
        if target:
            self.assign(db, trigger, target)
            response = {"action": "replied", "task_id": target, "trigger_id": trigger}
        elif active:
            turn = self.enqueue(db, trigger)
            response = {"action": "routing", "trigger_id": trigger, "routing_turn": turn}
        else:
            response = {"action": "stored"}
            # 明确订阅了该聊天的任务可以后续读取旁观消息，旁观消息本身不启动工作。
            db.execute("""UPDATE sessions SET notes=json_insert(notes,'$[#]',?)
                          WHERE parent=? AND follow_reason IS NOT NULL""", (pack(body["message"]), chat_sid))
        self.store.event(db, chat_sid, "message.accepted", {"message_id": message["message_id"], **response})
        db.execute("UPDATE messages SET response=? WHERE id=?", (pack(response), trigger))
        return response

    def enqueue(self, db, trigger):
        row = db.execute("SELECT * FROM messages WHERE id=? AND direction='in'", (trigger,)).fetchone()
        if row is None:
            raise ValueError("未知触发消息")
        current = db.execute("SELECT state FROM turns WHERE id=?", (row["router_turn"],)).fetchone()
        if current and current[0] not in ("done", "failed"):
            return row["router_turn"]
        turn = self.store.new_turn(db, row["sid"], {"trigger_id": trigger, "role": "router"})
        db.execute("UPDATE messages SET router_turn=?,routing_state='pending' WHERE id=?", (turn, trigger))
        self.store.event(db, row["sid"], "message.routing", {"trigger_id": trigger})
        return turn

    def assign(self, db, trigger, task_sid=None, *, title=None, scope=None):
        """路由结果与原消息进入 Worker 收件箱一起提交，重复决定复用已有目标。"""
        row = db.execute("SELECT * FROM messages WHERE id=? AND direction='in'", (trigger,)).fetchone()
        if row is None:
            raise ValueError("未知触发消息")
        if row["routing_state"] == "assigned":
            if task_sid and task_sid != row["task_sid"]:
                raise ValueError("消息已交给另一任务，须先由该 Worker 退回")
            return {"ticket_id": row["task_sid"], "reused": True}
        if row["routing_state"] != "pending":
            raise ValueError("该消息当前不等待路由")
        if task_sid:
            task = db.execute("SELECT id,state FROM sessions WHERE id=? AND parent=?", (task_sid, row["sid"])).fetchone()
            if task is None or task["state"] == "stopped":
                raise ValueError("目标任务不属于当前聊天或已停止")
            if task_sid in json.loads(row["excluded"]):
                raise ValueError("该任务已退回此消息，请选择其他目标")
        else:
            task_sid = uuid.uuid4().hex
            self.store.new_session(db, task_sid, row["sid"])
            original = json.loads(row["body"])["message"]["text"]
            db.execute("UPDATE sessions SET title=?,scope=? WHERE id=?", (title or original[:160], scope or original, task_sid))
        body = json.loads(row["body"])
        # 每次重分配用新的收件箱请求键，保留原 trigger_id 以关联整条纠错路径。
        request = trigger + "/" + str(len(json.loads(row["excluded"])))
        turn = self.store.submit_message(db, task_sid, body, "steer", request)
        decision = {"ticket_id": task_sid, "turn_id": turn, "trigger_id": trigger}
        db.execute("UPDATE messages SET routing_state='assigned',task_sid=?,decision=? WHERE id=?", (task_sid, pack(decision), trigger))
        self.store.event(db, row["sid"], "message.routed", decision)
        return decision

    def handback(self, db, task_sid, trigger, reason):
        """同一任务只能退回一次，后续路由排除该任务，避免循环分配。"""
        row = db.execute("SELECT * FROM messages WHERE id=? AND task_sid=?", (trigger, task_sid)).fetchone()
        if row is None or row["routing_state"] != "assigned":
            raise ValueError("这条消息当前不由该任务处理")
        first = db.execute("SELECT prompt FROM turns WHERE sid=? ORDER BY id LIMIT 1", (task_sid,)).fetchone()
        if first and json.loads(first[0]).get("trigger_id") == trigger:
            raise ValueError("任务的原始请求由自身处理，退回只用于后续输入")
        excluded = json.loads(row["excluded"])
        if task_sid in excluded:
            raise ValueError("该任务已经退回过此消息")
        excluded.append(task_sid)
        db.execute("UPDATE messages SET routing_state='pending',task_sid=NULL,router_turn=NULL,excluded=?,decision=NULL WHERE id=?",
                   (pack(excluded), trigger))
        turn = self.enqueue(db, trigger)
        self.store.event(db, row["sid"], "message.handback", {"trigger_id": trigger, "from_task_id": task_sid, "reason": reason})
        return {"trigger_id": trigger, "queued": True, "routing_turn": turn}

    def reply(self, db, trigger, text):
        row = db.execute("SELECT sid,message_id FROM messages WHERE id=?", (trigger,)).fetchone()
        if row is None:
            raise ValueError("未知触发消息")
        self.store.event(db, row["sid"], "message.reply", {"trigger_id": trigger, "message_id": row["message_id"], "text": text})
        return {"status": "pending"}
