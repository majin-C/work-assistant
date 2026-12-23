"""规则入口与持久化主会话，协调器模型通过工具提交实际路由决定。"""

import json
import re
import time
import uuid

from .github_access import linked_repositories, chat_repositories, repository_request
from .messages import Message, message_time, message_view, reply_context
from .questions import answer_question, match_question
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

    def accept_message(self, db, message, *, steer_now=False, upload=False, document_error=None):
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

        # 回答在常规引用分派之前处理，避免创建一个排在等待轮次后面、永远无法执行的新轮次。
        question = None
        if previous and previous["raw"] and message["source"] == "feishu" and not upload and not steer_now:
            question = match_question(db, chat_sid, message)
        dream_command = not steer_now and message["text"].strip() == "/dream"
        target = message.get("reply_to_task_id")
        dream_reference = False
        archived_reference = False
        if target and not dream_command:
            target_row = db.execute("""SELECT s.role,a.archived_at FROM sessions s
                                       LEFT JOIN session_archives a ON a.sid=s.id
                                       WHERE s.id=? AND s.parent=?""", (target, chat_sid)).fetchone()
            if target_row is None:
                raise KeyError(target)
            # 回复整理结果仍可作为新的聊天输入，不能插进只运行一次的 Dream 会话。
            dream_reference = target_row["role"] == "dream"
            archived_reference = target_row["archived_at"] is not None
            if dream_reference:
                target = None
        history = []
        if chat_type == "group":
            rows = db.execute("SELECT payload,at FROM messages WHERE sid=? AND state='done' ORDER BY seq DESC LIMIT 10", (chat_sid,)).fetchall()
            history = [message_view(json.loads(row["payload"]), row["at"]) for row in reversed(rows)]
        # 飞书入站时已登记消息 ID，标准化只补齐同一行，避免维护两份消息及映射表。
        trigger = previous["id"] if previous else uuid.uuid4().hex
        # 使用宿主的入库时间统一不同运行库的证据时序。飞书先收原始事件，再异步路由。
        received_ns = json.loads(previous["body"])["received_ns"] if previous and previous["body"] else time.time_ns()
        body = {"trigger_id": trigger, "received_ns": received_ns, "message": message_view(message, at),
                "group_history": history, "segments": message.get("segments")}
        if steer_now:
            # 指令由飞书网关识别并保留在持久路由输入里，模型只判断它属于哪个任务。
            body["steer_now"] = True
        reference = reply_context(db, chat_sid, message, trigger)
        if reference:
            body["replies_to"] = reference
        # 引用只确定目标。疑似停止请求仍需 Router 研判，避免执行“不要停止”等否定表达。
        check_stop = target and not steer_now and any(
            word in message["text"].casefold() for word in ("停止", "取消", "终止", "停下", "别做了", "stop"))
        if check_stop:
            body["referenced_ticket"] = target
        active = not upload and bool(dream_command or dream_reference or target or chat_type == "direct" or message.get("mentions_agent"))
        if previous is None:
            db.execute("INSERT INTO messages(id,source,chat_type,chat_id,message_id) VALUES(?,?,?,?,?)",
                       (trigger, message["source"], chat_type, chat_id, message["message_id"]))
        db.execute("""UPDATE messages SET sid=?,payload=?,at=?,body=?,routing_state=?,state='done'
                      WHERE id=?""", (chat_sid, pack(message), at, pack(body), "pending" if active else "observed", trigger))
        # 收件确认与入站去重在同一事务内。旁观群消息、HTTP 请求及内部改派均不产生回执。
        if not question and active and not document_error and previous is not None and message["source"] == "feishu" and previous["raw"] is not None:
            self.store.event(db, chat_sid, "message.received", {"trigger_id": trigger, "text": "消息已接收"})
        # 文件即使是私聊或引用已有任务，也只保存供点名读取，绝不单凭上传内容发起任务。
        if upload:
            response = {"action": "stored"}
            if document_error:
                db.execute("UPDATE messages SET decision=? WHERE id=?", (pack({"document_error": document_error}), trigger))
        elif document_error:
            self.reject(db, trigger, document_error)
            response = {"action": "rejected", "trigger_id": trigger}
        elif question:
            decision = answer_question(self, db, question, trigger, message)
            response = {"action": "answered" if decision.get("answered") else "rejected", "trigger_id": trigger}
        elif dream_command:
            task_sid, turn = self.store.new_dream(db, parent=chat_sid, trigger=trigger)
            decision = {"ticket_id": task_sid, "turn_id": turn, "trigger_id": trigger}
            db.execute("UPDATE messages SET routing_state='assigned',task_sid=?,decision=? WHERE id=?",
                       (task_sid, pack(decision), trigger))
            self._record_assignment(db, chat_sid, decision, None, received_ns)
            response = {"action": "replied", "task_id": task_sid, "trigger_id": trigger, "turn_id": turn}
        elif archived_reference:
            # 引用仍能定位原任务；恢复会话后才允许继续向该任务提交。
            self.reject(db, trigger, "引用的任务已归档。请在看板恢复任务，或发起新任务。")
            response = {"action": "rejected", "trigger_id": trigger}
        elif steer_now and dream_reference:
            self.reject(db, trigger, "Dream 任务不接收插话。要重新整理，请发送 /dream。")
            response = {"action": "rejected", "trigger_id": trigger}
        elif steer_now and message["text"] == "/立即":
            self.reject(db, trigger, "未插话。请在 /立即 后写上要补充的内容。")
            response = {"action": "rejected", "trigger_id": trigger}
        elif target and not check_stop:
            decision = self.assign(db, trigger, target)
            response = ({"action": "rejected", "trigger_id": trigger} if "refused" in decision else
                        {"action": "replied", "task_id": target, "trigger_id": trigger})
        elif active:
            turn = self.enqueue(db, trigger)
            response = {"action": "routing", "trigger_id": trigger, "routing_turn": turn}
        else:
            response = {"action": "stored"}
            # 明确订阅了该聊天的任务可以后续读取旁观消息，旁观消息本身不启动工作。
            db.execute("""UPDATE sessions SET notes=json_insert(notes,'$[#]',?)
                          WHERE parent=? AND follow_reason IS NOT NULL
                          AND NOT EXISTS(SELECT 1 FROM session_archives WHERE sid=sessions.id)""",
                       (pack(body["message"]), chat_sid))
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

    def assign(self, db, trigger, task_sid=None, *, title=None, scope=None, repository_task=False, repository=None):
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
        body = json.loads(row["body"])
        steer_now = body.get("steer_now", False)
        feishu = row["source"] == "feishu" and row["raw"] is not None
        binding = None
        # 只对已授权会话的新请求推断仓库。模型已归纳的修复目标能补足“按刚才说的办”等省略句。
        payload = json.loads(row["payload"])
        repository_task = repository_task or bool(repository)
        request_text = "\n".join([payload["text"], *(a["answer"] for a in body.get("clarifications", []))])
        eligible = repository_request(row, payload) and not task_sid
        if eligible:
            # 只看用户原话、回答和任务目标，不能把机器人问题中的选项当成用户授权。
            goal = " ".join((request_text, title or "", scope or ""))
            standalone = re.search(r"仅解释|只分析|不(?:要|用|需要)?(?:修改|改动|改|提交)|只读|仅讨论|只给方案", request_text)
            example = re.search(r"示例|伪代码|如何修复|怎么修复|修复建议|修复方案|独立脚本", goal)
            change = re.search(
                r"修复|修好|重构|改代码|修改.{0,10}(?:项目|仓库|代码|接口|功能)|"
                r"(?:开发|新增|实现).{0,15}(?:功能|接口|模块)|\b(?:fix|refactor)\b", goal, re.I)
            if standalone:
                repository_task = False
            elif not repository_task and change and not example:
                try:
                    repository_task = bool(chat_repositories(row["chat_id"], self.store.env_file))
                except ValueError as exc:
                    return self.reject(db, trigger, str(exc))
        if repository_task:
            # 模型只负责识别改码意图，可信原消息和部署绑定决定是否能访问仓库。
            if not eligible:
                return self.reject(db, trigger, "仓库改码请通过已绑定的飞书私聊或群内 @机器人发起新任务。")
            try:
                allowed = chat_repositories(row["chat_id"], self.store.env_file)
            except ValueError as exc:
                return self.reject(db, trigger, str(exc))
            if not allowed:
                return self.reject(db, trigger, "这个飞书会话尚未绑定 GitHub 仓库。")
            # 明确指定的仓库优先于模型推断。链接与用户回答都不能扩大授权范围。
            links = linked_repositories(request_text)
            if links - allowed.keys():
                return self.reject(db, trigger, "消息中的 GitHub 仓库和当前会话的授权绑定不一致。")
            selected = None
            for part in [payload["text"], *(a["answer"] for a in body.get("clarifications", []))]:
                named = {name for name in allowed if re.search(
                    r"(?<![a-z0-9_.-])" + re.escape(name) + r"(?![a-z0-9_.-])", part.casefold())}
                named.update(linked_repositories(part))
                if named:
                    selected = next(iter(named)) if len(named) == 1 else ""
            if selected is None:
                # 澄清时如果选中的仓库已解绑，不能静默把用户的回答改派到剩余仓库。
                for answer in body.get("clarifications", []):
                    value = answer["answer"].strip()
                    if re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", value):
                        selected = value.casefold()
                if selected is None:
                    selected = repository.casefold() if repository else next(iter(allowed)) if len(allowed) == 1 else ""
            if selected and selected not in allowed:
                return self.reject(db, trigger, "目标仓库未在本会话授权，请核对仓库名。")
            if not selected:
                # 模型漏填目标时由工具箱继续调用 ask_user。此时尚未创建任何 Worker 或工作区。
                return {"choose_repository": [item.repository for item in allowed.values()]}
            binding = allowed[selected]
        delivery = "steer"
        if task_sid:
            task = db.execute("""SELECT s.state,s.title,a.archived_at FROM sessions s
                                 LEFT JOIN session_archives a ON a.sid=s.id
                                 WHERE s.id=? AND s.parent=? AND s.role='worker'""",
                              (task_sid, row["sid"])).fetchone()
            if task is None:
                raise ValueError("目标任务不属于当前聊天")
            if task["archived_at"] is not None:
                raise ValueError("目标任务已归档，请选择未归档任务或新建任务")
            if task["state"] == "stopped":
                if feishu:
                    return self.reject(db, trigger, f"任务「{task['title']}」已停止，这条消息未安排执行。")
                raise ValueError("目标任务不属于当前聊天或已停止")
            if task_sid in json.loads(row["excluded"]):
                raise ValueError("该任务已退回此消息，请选择其他目标")
            title = task["title"]
            if steer_now:
                # 检查和提交共用 SQLite 写事务。仅检查目标 Session 的队首，从未开始的轮次不能接 /立即。
                head = self.store.queue_head(db, task_sid)
                if head is None or not head["epoch"] or head["state"] not in ("ready", "running", "waiting"):
                    return self.reject(db, trigger, f"任务「{title}」当前没有可插话的执行轮次。若要排队，请去掉 /立即 后重发。")
            elif feishu:
                delivery = "follow_up"
        else:
            if steer_now:
                return self.reject(db, trigger, "未插话。请引用要补充的任务消息，再发送 @机器人 /立即 加上补充内容。")
            task_sid = uuid.uuid4().hex
            self.store.new_session(db, task_sid, row["sid"])
            original = body["message"]["text"]
            title = title or original[:160]
            db.execute("UPDATE sessions SET title=?,scope=? WHERE id=?", (title, scope or original, task_sid))
            delivery = "prompt" if feishu else "steer"
        # 每次重分配用新的收件箱请求键，保留原 trigger_id 以关联整条纠错路径。
        request = trigger + "/" + str(len(json.loads(row["excluded"])))
        turn = self.store.submit_message(db, task_sid, body, delivery, request)
        if binding is not None:
            db.execute(
                """INSERT INTO github_deliveries(sid,turn,origin,repository,verify_command)
                   VALUES(?,?,?,?,?)""",
                (task_sid, turn, trigger, binding.repository, binding.verify_command),
            )
        decision = {"ticket_id": task_sid, "turn_id": turn, "trigger_id": trigger}
        db.execute("UPDATE messages SET routing_state='assigned',task_sid=?,decision=? WHERE id=?", (task_sid, pack(decision), trigger))
        self._record_assignment(db, row["sid"], decision, row["router_turn"], body.get("received_ns"))
        # 分派仅表示已投递。Worker 通过归属判断后才确认开启。
        return decision

    def started(self, db, task_sid, trigger):
        """在 Worker 接收检查点中登记回执，内部消息及已经转交的请求不能冒领。"""
        row = db.execute("""SELECT sid FROM messages WHERE id=? AND task_sid=? AND routing_state='assigned'
                            AND source='feishu' AND raw IS NOT NULL""", (trigger, task_sid)).fetchone()
        # 明确失败后重新创建的执行轮次也可能复用原 trigger，收件和开启均按用户请求去重。
        if row and not db.execute("""SELECT 1 FROM events WHERE sid=? AND kind='message.started'
                                     AND json_extract(body,'$.trigger_id')=?""", (row["sid"], trigger)).fetchone():
            self.store.event(db, row["sid"], "message.started", {"trigger_id": trigger, "text": "任务已开启"})

    def reject(self, db, trigger, text):
        """记录未安排执行的结果，并在同一事务内登记给原消息的回复。"""
        decision = {"refused": text}
        db.execute("UPDATE messages SET routing_state='ignored',decision=? WHERE id=?", (pack(decision), trigger))
        self.reply(db, trigger, text)
        return decision

    def _record_assignment(self, db, chat_sid, decision, router_turn, received_ns):
        """将公开分派和内部计时关联到同一个事件 ID，重分派保留独立记录。"""
        name, started_ns = "直接分派", received_ns
        if router_turn is not None:
            row = db.execute("SELECT value FROM steps WHERE turn=? AND key='@run/routing-start'",
                             (router_turn,)).fetchone()
            name, started_ns = "Router 分派", json.loads(row["value"]) if row else None
        event_id = self.store.event(db, chat_sid, "message.routed", decision)
        self.store.run_step(db, decision["ticket_id"], decision["turn_id"], str(event_id), "routing",
                            name, "done", started_ns=started_ns)

    def handback(self, db, task_sid, trigger, reason):
        """同一任务只能退回一次，后续路由排除该任务，避免循环分配。"""
        row = db.execute("SELECT * FROM messages WHERE id=? AND task_sid=?", (trigger, task_sid)).fetchone()
        if row is None or row["routing_state"] != "assigned":
            raise ValueError("这条消息当前不由该任务处理")
        if json.loads(row["body"]).get("steer_now"):
            # /立即 绑定已选中的 Session。归属核对拒绝后就地回复，避免重新投到另一个任务。
            self.reject(db, trigger, "这条 /立即 插话超出该任务的范围，未执行。请引用对应的任务消息后重发。")
            return {"trigger_id": trigger, "rejected": True}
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
