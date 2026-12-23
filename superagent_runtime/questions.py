"""飞书问答。问题与出站事件共用身份，回答和唤醒在同一事务提交。"""

import json

from pydantic import BaseModel, ConfigDict, Field

from .store import Suspend, pack


class AskUser(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=1200)
    options: list[str] = Field(default_factory=list, max_length=6)


def ask(box, key, args):
    """Router 放行同群其他请求；Worker 释放租约，重放时只返回已经登记的回答。"""
    ctx = box.ctx
    trigger = ctx.prompt.get("trigger_id")
    question = args.question.strip()
    if not question or any(not option.strip() or len(option) > 200 for option in args.options):
        return {"error": "请提出一个明确问题，单个选项最多 200 字。"}
    text = "\n".join([question, *(f"{i}. {o}" for i, o in enumerate(args.options, 1)),
                      "请引用本消息回答，或在仅有一个待答问题时 @我回答。"])

    def register(db):
        origin = db.execute("SELECT * FROM messages WHERE id=? AND source='feishu' AND raw IS NOT NULL",
                            (trigger,)).fetchone()
        if not origin or origin["sid"] != box.coordinator.chat_sid:
            return {"error": "当前输入没有可回复的飞书消息。"}
        if box.role == "router":
            if origin["routing_state"] != "pending" or origin["router_turn"] != ctx.id:
                return {"error": "请在分配当前请求之前提问。"}
            db.execute("UPDATE messages SET routing_state='waiting_user' WHERE id=?", (trigger,))
        elif origin["task_sid"] != ctx.session_id:
            return {"error": "当前消息不属于本任务。"}
        event = ctx.store.event(db, origin["sid"], "message.reply",
                                {"trigger_id": trigger, "message_id": origin["message_id"], "text": text, "options": args.options})
        db.execute("INSERT INTO user_questions(event,origin,turn) VALUES(?,?,?)", (event, trigger, ctx.id))
        return {"event": event}

    # 注册用独立检查点。即使进程在登记和释放槽位之间退出，也不会重复发问。
    registered = ctx.atomic(key + "/question", args.model_dump(), register)
    if "error" in registered:
        return registered
    if box.role == "router":
        box.waiting_user = True
        return {"waiting_user": True}
    with ctx.lease.write() as db:
        row = db.execute("SELECT answer FROM user_questions WHERE event=?", (registered["event"],)).fetchone()
        if row["answer"]:
            return json.loads(row["answer"])
        db.execute("UPDATE turns SET state='waiting' WHERE id=?", (ctx.id,))
        ctx.store.task_event(db, ctx.session_id, ctx.id, "task.waiting_user", question=question)
    raise Suspend()


def match_question(db, sid, message):
    """只匹配已经实际送达的提问。引用优先，同人唯一问题才允许无引用作答。"""
    parent = message["meta"]["parentId"]
    # 明确的控制命令依旧交给现有路由；用户可以引用原任务停止它。
    if not parent and (message["text"].strip() == "/dream" or "停止任务" in message["text"]):
        return None
    if not parent and not (message["mentions_agent"] or message["chat_type"] == "direct"):
        return None
    rows = db.execute("""
        SELECT q.*, m.task_sid,m.payload,m.body,m.routing_state,s.role,t.state,
               e.body AS question, out.message_id AS sent_id
        FROM user_questions q JOIN messages m ON m.id=q.origin JOIN events e ON e.id=q.event
        JOIN messages out ON out.event_id=q.event AND out.state='done'
        JOIN turns t ON t.id=q.turn JOIN sessions s ON s.id=t.sid
        WHERE m.sid=? AND ((? IS NOT NULL AND out.message_id=?) OR
            (? IS NULL AND q.answer IS NULL AND json_extract(m.payload,'$.sender_id')=?
             AND (m.routing_state='waiting_user' OR (s.role='worker' AND t.state IN ('running','waiting')))))
    """, (sid, parent, parent, parent, message["sender_id"])).fetchall()
    return rows[0] if len(rows) == 1 else None


def answer_question(router, db, row, trigger, message):
    """已答或已停止的问题不能再触发执行；回答不能扩大原消息授权。"""
    if not message["text"].replace("@SuperAgent", "").strip():
        return router.reject(db, trigger, "请引用问题并写明答案。")
    if json.loads(row["payload"])["sender_id"] != message["sender_id"]:
        return router.reject(db, trigger, "请由原提问人回答这个问题。")
    worker = row["role"] == "worker"
    if row["answer"] or (worker and row["state"] not in ("waiting", "running")) or (
            not worker and row["routing_state"] != "waiting_user"):
        return router.reject(db, trigger, "该问题已经结束，请重新派活。")
    # 已加载工作区不能被回答里的其他仓库链接重定向，保留问题等待正确答复。
    if worker:
        from .github_access import linked_repositories

        repo = db.execute("SELECT repository FROM github_deliveries WHERE sid=?", (row["task_sid"],)).fetchone()
        if repo and linked_repositories(message["text"]) - {repo["repository"].casefold()}:
            return router.reject(db, trigger, "回答中的仓库与当前任务不一致，请引用原问题重新回答。")
    # 按提问时展示的顺序解释编号。即便等待期间列表变化，也不能让同一编号指向别的仓库。
    question = json.loads(row["question"])
    options = question.get("options", [])
    text = message["text"].strip()
    number = text.removeprefix("@SuperAgent").strip()
    if number in {str(i) for i in range(1, len(options) + 1)}:
        text = options[int(number) - 1]
    answer = {"question": question["text"], "answer": text}
    if message.get("segments"):
        answer["segments"] = message["segments"]
    db.execute("UPDATE user_questions SET answer=? WHERE event=?", (pack(answer), row["event"]))
    db.execute("UPDATE messages SET routing_state='answered',task_sid=? WHERE id=?", (row["task_sid"], trigger))
    if worker:
        # 与手动暂停独立。即使变为 ready，调度器仍会等人点击继续。
        db.execute("UPDATE turns SET state='ready' WHERE id=? AND state='waiting'", (row["turn"],))
    else:
        # 保留原飞书触发 ID 和授权；新建研判轮次，避免等待用户时占住整个聊天队首。
        body = json.loads(row["body"])
        body.setdefault("clarifications", []).append(answer)
        body["message"]["text"] += "\n澄清问题：" + answer["question"] + "\n用户回答：" + answer["answer"]
        if answer.get("segments"):
            body["segments"] = (body.get("segments") or []) + answer["segments"]
        db.execute("UPDATE messages SET body=?,router_turn=NULL WHERE id=?", (pack(body), row["origin"]))
        router.enqueue(db, row["origin"])
    return {"answered": True}
