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
            row = db.execute("SELECT sid FROM conversations WHERE chat_type=? AND chat_id=?", (chat_type, chat_id)).fetchone()
            return row[0] if row else None

    def accept(self, message):
        with self.store.transaction() as db:
            return self.accept_message(db, message)

    def accept_message(self, db, message):
        """同一事务接收消息。引用直接交给原任务，待研判消息进入 Router 自己的队列。"""
        # HTTP 和平台适配器共用规范化规则，省略可选字段和显式默认值可安全重投。
        message = Message.model_validate(message).model_dump(mode="json")
        chat_type, chat_id = message["chat_type"], message["chat_id"]
        existing = db.execute("SELECT sid FROM conversations WHERE chat_type=? AND chat_id=?", (chat_type, chat_id)).fetchone()
        chat_sid = existing[0] if existing else uuid.uuid4().hex
        if not existing:
            db.execute("INSERT INTO sessions(id) VALUES(?)", (chat_sid,))
            db.execute("INSERT INTO conversations VALUES(?,?,?)", (chat_sid, chat_type, chat_id))
        db.execute("INSERT OR IGNORE INTO router_sessions VALUES(?)", (chat_sid,))
        previous = db.execute("SELECT payload,response FROM chat_messages WHERE sid=? AND message_id=?", (chat_sid, message["message_id"])).fetchone()
        if previous:
            if previous["payload"] != pack(message):
                raise ValueError("同一聊天里的消息 ID 对应了不同内容")
            return json.loads(previous["response"])

        at = message_time(message["at"])

        target = message.get("reply_to_task_id")
        if target and not db.execute("SELECT 1 FROM sessions WHERE id=? AND parent=?", (target, chat_sid)).fetchone():
            raise KeyError(target)
        history = []
        if chat_type == "group":
            rows = db.execute("SELECT payload,at FROM chat_messages WHERE sid=? ORDER BY seq DESC LIMIT 10", (chat_sid,)).fetchall()
            history = [message_view(json.loads(row["payload"]), row["at"]) for row in reversed(rows)]
        trigger = uuid.uuid4().hex
        body = {"trigger_id": trigger, "message": message_view(message, at),
                "group_history": history, "segments": message.get("segments")}
        reference = reply_context(db, chat_sid, message, trigger)
        if reference:
            body["replies_to"] = reference
        active = bool(target or chat_type == "direct" or message.get("mentions_agent"))
        db.execute("INSERT INTO routing_inputs(id,chat_sid,message_id,body,state) VALUES(?,?,?,?,?)",
                   (trigger, chat_sid, message["message_id"], pack(body), "pending" if active else "observed"))
        if target:
            self.assign(db, trigger, target)
            response = {"action": "replied", "task_id": target, "trigger_id": trigger}
        elif active:
            turn = self.enqueue(db, trigger)
            response = {"action": "routing", "trigger_id": trigger, "routing_turn": turn}
        else:
            response = {"action": "stored"}
            # 明确订阅了该聊天的任务可以后续读取旁观消息，旁观消息本身不启动工作。
            for follower in db.execute("SELECT sid FROM task_threads WHERE chat_sid=?", (chat_sid,)).fetchall():
                db.execute("INSERT INTO task_notes(sid,text) VALUES(?,?)", (follower[0], pack(body["message"])))
        self.store.event(db, chat_sid, "message.accepted", {"message_id": message["message_id"], **response})
        db.execute("INSERT INTO chat_messages(sid,message_id,source,at,payload,response) VALUES(?,?,?,?,?,?)",
                   (chat_sid, message["message_id"], message["source"], at, pack(message), pack(response)))
        return response

    def enqueue(self, db, trigger):
        row = db.execute("SELECT * FROM routing_inputs WHERE id=?", (trigger,)).fetchone()
        if row is None:
            raise ValueError("未知触发消息")
        current = db.execute("SELECT state FROM turns WHERE id=?", (row["router_turn"],)).fetchone()
        if current and current[0] not in ("done", "failed"):
            return row["router_turn"]
        turn = self.store.new_turn(db, row["chat_sid"], {"trigger_id": trigger, "role": "router"})
        db.execute("UPDATE routing_inputs SET router_turn=?,state='pending' WHERE id=?", (turn, trigger))
        self.store.event(db, row["chat_sid"], "message.routing", {"trigger_id": trigger})
        return turn

    def assign(self, db, trigger, task_sid=None, *, title=None, scope=None):
        """路由结果与原消息进入 Worker 收件箱一起提交，重复决定复用已有目标。"""
        row = db.execute("SELECT * FROM routing_inputs WHERE id=?", (trigger,)).fetchone()
        if row is None:
            raise ValueError("未知触发消息")
        if row["state"] == "assigned":
            if task_sid and task_sid != row["task_sid"]:
                raise ValueError("消息已交给另一任务，须先由该 Worker 退回")
            return {"ticket_id": row["task_sid"], "reused": True}
        if row["state"] != "pending":
            raise ValueError("该消息当前不等待路由")
        if task_sid:
            task = db.execute("""SELECT s.id,d.state FROM sessions s LEFT JOIN task_details d ON d.sid=s.id
                                 WHERE s.id=? AND s.parent=?""", (task_sid, row["chat_sid"])).fetchone()
            if task is None or task["state"] == "stopped":
                raise ValueError("目标任务不属于当前聊天或已停止")
            if task_sid in json.loads(row["excluded"]):
                raise ValueError("该任务已退回此消息，请选择其他目标")
        else:
            task_sid = uuid.uuid4().hex
            self.store.new_session(db, task_sid, row["chat_sid"])
            original = json.loads(row["body"])["message"]["text"]
            db.execute("INSERT INTO task_details(sid,title,scope) VALUES(?,?,?)", (task_sid, title or original[:160], scope or original))
        body = json.loads(row["body"])
        # 每次重分配用新的收件箱请求键，保留原 trigger_id 以关联整条纠错路径。
        request = trigger + "/" + str(len(json.loads(row["excluded"])))
        turn = self.store.submit_message(db, task_sid, body, "steer", request)
        decision = {"ticket_id": task_sid, "turn_id": turn, "trigger_id": trigger}
        db.execute("UPDATE routing_inputs SET state='assigned',task_sid=?,decision=? WHERE id=?", (task_sid, pack(decision), trigger))
        self.store.event(db, row["chat_sid"], "message.routed", decision)
        return decision

    def handback(self, db, task_sid, trigger, reason):
        """同一任务只能退回一次，后续路由排除该任务，避免循环分配。"""
        row = db.execute("SELECT * FROM routing_inputs WHERE id=? AND task_sid=?", (trigger, task_sid)).fetchone()
        if row is None or row["state"] != "assigned":
            raise ValueError("这条消息当前不由该任务处理")
        first = db.execute("SELECT prompt FROM turns WHERE sid=? ORDER BY id LIMIT 1", (task_sid,)).fetchone()
        if first and json.loads(first[0]).get("trigger_id") == trigger:
            raise ValueError("任务的原始请求由自身处理，退回只用于后续输入")
        excluded = json.loads(row["excluded"])
        if task_sid in excluded:
            raise ValueError("该任务已经退回过此消息")
        excluded.append(task_sid)
        db.execute("UPDATE routing_inputs SET state='pending',task_sid=NULL,router_turn=NULL,excluded=?,decision=NULL WHERE id=?",
                   (pack(excluded), trigger))
        turn = self.enqueue(db, trigger)
        self.store.event(db, row["chat_sid"], "message.handback", {"trigger_id": trigger, "from_task_id": task_sid, "reason": reason})
        return {"trigger_id": trigger, "queued": True, "routing_turn": turn}

    def reply(self, db, trigger, text):
        row = db.execute("SELECT chat_sid,message_id FROM routing_inputs WHERE id=?", (trigger,)).fetchone()
        if row is None:
            raise ValueError("未知触发消息")
        self.store.event(db, row["chat_sid"], "message.reply", {"trigger_id": trigger, "message_id": row["message_id"], "text": text})
        return {"status": "pending"}
