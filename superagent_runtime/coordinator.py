"""Router 与 Worker 的角色工具，所有任务访问都经过聊天及任务边界检查。"""

import json
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .router import Router
from .messages import message_view, read_message
from .store import pack


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Read(Arguments):
    resource: str
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=8000)


class Trigger(Arguments):
    trigger_id: str


class Ticket(Arguments):
    ticket_id: str


class RouteItem(Arguments):
    trigger_id: str
    kind: Literal["accept", "attach", "ignore", "stop"]
    ticket_id: str | None = None
    title: str | None = Field(default=None, max_length=200)
    scope: str | None = Field(default=None, max_length=1500)
    reason: str | None = Field(default=None, max_length=500)
    # 只表示真实飞书群的新仓库改码任务，宿主会独立校验目标仓库。
    repository_task: bool = False


class Routes(Arguments):
    decisions: list[RouteItem] = Field(min_length=1, max_length=20)


class Reply(Arguments):
    purpose: Literal["answer", "result", "attention"]
    text: str = Field(min_length=1, max_length=20_000)
    trigger_id: str | None = None
    ticket_id: str | None = None


class Note(Ticket):
    text: str = Field(min_length=1, max_length=1000)


class Handback(Trigger):
    reason: str = Field(min_length=1, max_length=300)


class Thread(Arguments):
    thread: str


class ThreadReason(Thread):
    reason: str = Field(min_length=1, max_length=300)


class Report(Arguments):
    state: Literal["progress", "ready", "blocked", "failed", "dropped"]
    summary: str = Field(min_length=1, max_length=4000)
    human_action: str | None = None


class EvalRead(Trigger):
    # parent/root 通过消息来源的原生 ID 直接读取，聊天资源仍按当前权限范围提供。
    resource: Literal["message", "thread", "parent", "root"]
    offset: int = Field(default=0, ge=0)


class Assess(Trigger):
    decision: Literal["accept", "ignore", "unavailable"]
    title: str = Field(max_length=160)
    scope: str = Field(max_length=1500)
    reason: str = Field(max_length=500)


class Coordinator:
    def __init__(self, ctx, role):
        self.ctx, self.role = ctx, role
        self.router = Router(ctx.store)
        with ctx.store.connection() as db:
            self.chat_sid = ctx.session_id if role == "router" else db.execute(
                "SELECT parent FROM sessions WHERE id=?", (ctx.session_id,)
            ).fetchone()[0]

    def task(self, db, sid):
        row = db.execute("""SELECT id,parent FROM sessions WHERE id=? AND parent=? AND role='worker'
                            AND NOT EXISTS(SELECT 1 FROM session_archives WHERE sid=sessions.id)""",
                         (sid, self.chat_sid)).fetchone()
        if row is None or (self.role == "worker" and sid != self.ctx.session_id):
            raise ValueError("当前角色不能访问该任务")
        return row

    def trigger(self, db, trigger):
        row = db.execute("SELECT * FROM messages WHERE id=? AND sid=? AND direction='in' AND state='done'",
                         (trigger, self.chat_sid)).fetchone()
        if row is None or (self.role == "worker" and row["task_sid"] != self.ctx.session_id):
            raise ValueError("当前角色不能访问该消息")
        return row

    def tickets(self, db):
        """主会话仅看到同一聊天的任务摘要，Worker 的上下文访问限于自己的任务。"""
        rows = db.execute("""SELECT id,title,scope,state FROM sessions WHERE parent=? AND role='worker'
                             AND NOT EXISTS(SELECT 1 FROM session_archives WHERE sid=sessions.id)
                             ORDER BY rowid DESC LIMIT 30""",
                          (self.chat_sid,)).fetchall()
        result = []
        for row in rows:
            first = db.execute("SELECT prompt FROM turns WHERE sid=? ORDER BY id LIMIT 1", (row["id"],)).fetchone()
            if not first:
                continue
            original = json.loads(first[0])["message"]["text"]
            result.append({"ticket_id": row["id"], "title": row["title"] or original[:160],
                           "scope": row["scope"] or original, "state": row["state"] or "active"})
        return result

    def read_reference(self, db, trigger, section, offset, limit):
        """以可访问的触发消息为权限锚点读取引用。Worker 可读该输入明确引用的同群原文。"""
        message = json.loads(trigger["body"])["message"]
        meta = message["meta"]
        if section == "thread":
            if meta["threadId"] is None and meta["rootId"] is None:
                return {"status": "no_thread", "messages": [], "next_offset": None}
            root = meta["rootId"] or message["message_id"]
            rows = db.execute(
                """SELECT payload,at FROM messages WHERE sid=? AND source=? AND state='done' AND
                   (message_id=? OR json_extract(payload,'$.meta.rootId')=? OR
                    (? IS NOT NULL AND json_extract(payload,'$.meta.threadId')=?))
                   ORDER BY at,seq LIMIT ? OFFSET ?""",
                (self.chat_sid, message["source"], root, root, meta["threadId"], meta["threadId"], limit + 1, offset),
            ).fetchall()
            return {"status": "available", "messages": [message_view(json.loads(r["payload"]), r["at"]) for r in rows[:limit]],
                    "next_offset": offset + limit if len(rows) > limit else None}
        if section not in ("message", "parent", "root"):
            raise ValueError("消息上下文可读取 message、parent、root 或 thread")
        target = message["message_id"] if section == "message" else meta["parentId" if section == "parent" else "rootId"]
        if target is None:
            return {"status": "no_" + section, "message": None}
        original = read_message(db, self.chat_sid, target, message["source"])
        # 本地未收录时明确返回不可读，保留引用 ID 供后续核对，防止误用其他聊天的同名消息。
        return {"status": "available" if original else "unavailable", "message_id": target, "message": original}

    def read(self, db, args):
        parts = args.resource.split("/")
        resource = parts[0]
        offset, limit = args.offset, min(args.limit, 50)
        if resource == "tickets":
            if self.role != "router":
                raise ValueError("全局任务列表仅供 Router 使用")
            values = self.tickets(db)
        elif resource == "ticket" and len(parts) >= 2:
            sid = parts[1]
            self.task(db, sid)
            if len(parts) == 2:
                first = db.execute("SELECT prompt FROM turns WHERE sid=? ORDER BY id LIMIT 1", (sid,)).fetchone()
                detail = db.execute("SELECT title,scope,state,notes FROM sessions WHERE id=?", (sid,)).fetchone()
                return {"ticket_id": sid, "original_request": json.loads(first[0]),
                        "details": {key: detail[key] for key in ("title", "scope", "state")},
                        "notes": json.loads(detail["notes"]),
                        "read": [f"ticket/{sid}/inputs", f"ticket/{sid}/transcript"]}
            section = parts[2]
            if section in ("inputs", "transcript", "assignments"):
                values = [{"turn_id": row["id"], "state": row["state"], "input": json.loads(row["prompt"]),
                           "result": json.loads(row["output"]) if row["output"] else None}
                          for row in db.execute("SELECT id,state,prompt,output FROM turns WHERE sid=? ORDER BY id", (sid,))]
            elif section in ("result", "assignment"):
                row = db.execute("SELECT prompt,output FROM turns WHERE sid=? ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
                text = row["output"] if section == "result" else row["prompt"]
                text = text or ""
                end = offset + min(args.limit, 8000)
                return {"resource": args.resource, "offset": offset, "total_chars": len(text),
                        "text": text[offset:end], "next_offset": end if end < len(text) else None}
            else:
                raise ValueError("未知任务资源")
        elif resource == "trigger" and len(parts) in (2, 3):
            row = self.trigger(db, parts[1])
            if len(parts) == 3:
                return self.read_reference(db, row, parts[2], offset, limit)
            return {"trigger_id": row["id"], "state": row["routing_state"], "ticket_id": row["task_sid"],
                    "excluded_tickets": json.loads(row["excluded"]), "input": json.loads(row["body"]),
                    "context": {part: f"trigger/{row['id']}/{part}" for part in ("message", "parent", "root", "thread")}}
        elif resource in ("thread", "triggers", "decisions"):
            if resource == "thread" and len(parts) == 2 and parts[1] != self.chat_sid:
                raise ValueError("当前角色不能读取其他聊天")
            if self.role != "router":
                raise ValueError("Worker 通过自己的 ticket 资源读取上下文")
            values = [{"trigger_id": r["id"], "state": r["routing_state"], "ticket_id": r["task_sid"],
                       "input": json.loads(r["body"]), "decision": json.loads(r["decision"]) if r["decision"] else None}
                      for r in db.execute("SELECT * FROM messages WHERE sid=? AND direction='in' AND state='done' ORDER BY seq", (self.chat_sid,))]
        else:
            raise ValueError("可读取 tickets、trigger/<id>、thread/<id>、ticket/<id> 及其 inputs、transcript、result、assignment")
        return {"items": values[offset:offset + limit], "next_offset": offset + limit if offset + limit < len(values) else None}

    def route(self, db, args):
        results = []
        for decision in args.decisions:
            try:
                trigger = self.trigger(db, decision.trigger_id)
                if trigger["routing_state"] == "observed":
                    raise ValueError("普通群消息只用于上下文，当前策略要求 @ 或私聊才能发起工作")
                if decision.kind == "accept":
                    if not decision.title:
                        raise ValueError("accept 需要 title")
                    value = self.router.assign(db, decision.trigger_id, title=decision.title, scope=decision.scope,
                                               repository_task=decision.repository_task)
                elif decision.kind == "attach":
                    if not decision.ticket_id:
                        raise ValueError("attach 需要 ticket_id")
                    value = self.router.assign(db, decision.trigger_id, decision.ticket_id)
                elif decision.kind == "ignore":
                    if not decision.reason:
                        raise ValueError("ignore 需要 reason")
                    if trigger["routing_state"] == "assigned":
                        raise ValueError("已交付 Worker 的消息由 Worker 判断是否退回")
                    db.execute("UPDATE messages SET routing_state='ignored',decision=? WHERE id=?",
                               (pack({"kind": "ignore", "reason": decision.reason}), decision.trigger_id))
                    value = {"decision": "ignore"}
                else:
                    # 已交付的输入只能由所属 Worker 退回，不能改写它的归属状态。
                    if trigger["routing_state"] != "pending":
                        raise ValueError("停止决定需要一条等待研判的新请求")
                    self.stop(db, decision.ticket_id)
                    db.execute("UPDATE messages SET routing_state='ignored',decision=? WHERE id=?",
                               (pack({"kind": "stop", "ticket_id": decision.ticket_id, "reason": decision.reason}), decision.trigger_id))
                    value = {"ticket_id": decision.ticket_id, "decision": "stop"}
                results.append({"trigger_id": decision.trigger_id, "kind": decision.kind, **value})
            except ValueError as exc:
                results.append({"trigger_id": decision.trigger_id, "kind": decision.kind, "refused": str(exc)})
        return {"results": results}

    def stop(self, db, ticket_id):
        self.task(db, ticket_id)
        db.execute("UPDATE sessions SET state='stopped' WHERE id=?", (ticket_id,))
        for job in db.execute("""SELECT j.id,j.epoch FROM jobs j JOIN turns t ON t.id=j.turn
                                WHERE t.sid=? AND j.state IN ('ready','running','review')""", (ticket_id,)).fetchall():
            db.execute("UPDATE jobs SET state='failed',epoch=epoch+1,error='用户停止任务' WHERE id=?", (job["id"],))
            # 停止任务会作废当前认领；工具的实际退出时间仍可能未知。
            self.ctx.store.observe_job(db, job["id"], "stopped", attempt=job["epoch"])
        for turn in db.execute("SELECT id FROM turns WHERE sid=? AND state NOT IN ('done','failed')", (ticket_id,)).fetchall():
            db.execute("UPDATE turns SET state='failed',error='用户停止任务',epoch=epoch+1 WHERE id=?", (turn[0],))
            self.ctx.store.task_event(db, ticket_id, turn[0], "task.failed", error="用户停止任务")

    def execute(self, db, name, args):
        if name == "orchestrator_read":
            return self.read(db, args)
        if name == "orchestrator_route":
            return self.route(db, args)
        if name == "orchestrator_trigger_handback":
            self.trigger(db, args.trigger_id)
            if args.trigger_id == self.ctx.prompt.get("trigger_id") and db.execute("SELECT 1 FROM jobs WHERE turn=?", (self.ctx.id,)).fetchone():
                raise ValueError("本轮已经启动工具作业，请完成或明确处理已有副作用")
            return self.router.handback(db, self.ctx.session_id, args.trigger_id, args.reason)
        if name == "orchestrator_reply":
            trigger = args.trigger_id or self.ctx.prompt.get("trigger_id")
            if args.ticket_id:
                self.task(db, args.ticket_id)
                if args.purpose == "result":
                    original = json.loads(db.execute("SELECT prompt FROM turns WHERE sid=? ORDER BY id LIMIT 1", (args.ticket_id,)).fetchone()[0])
                    trigger = original["trigger_id"]
            self.trigger(db, trigger)
            return self.router.reply(db, trigger, args.text)
        if name == "orchestrator_trigger_requeue":
            row = self.trigger(db, args.trigger_id)
            # 重排评估不能提升普通群消息的触发级别，也不能从 Worker 手中夺走输入。
            if row["routing_state"] in ("observed", "assigned"):
                raise ValueError("普通群消息不能触发工作，已交给任务的消息须由 Worker 退回")
            turn = self.router.enqueue(db, args.trigger_id)
            return {"queued": True, "turn_id": turn}
        if name == "orchestrator_eval":
            row = self.trigger(db, args.trigger_id)
            return {"trigger_id": row["id"], "input": json.loads(row["body"]), "strength": "explicit",
                    "excluded_tickets": json.loads(row["excluded"]), "related_tickets": self.tickets(db)}
        if name == "orchestrator_eval_read":
            row = self.trigger(db, args.trigger_id)
            if args.resource in ("parent", "root"):
                return self.read_reference(db, row, args.resource, args.offset, 20)
            if args.resource == "thread":
                return self.read(db, Read(resource=f"thread/{row['sid']}", offset=args.offset))
            return self.read(db, Read(resource=f"trigger/{row['id']}", offset=args.offset))
        if name == "orchestrator_eval_decide":
            if args.decision == "unavailable":
                row = self.trigger(db, args.trigger_id)
                if row["routing_state"] != "pending":
                    raise ValueError("只能把等待研判的消息标记为无法判断")
                db.execute("UPDATE messages SET routing_state='review' WHERE id=?", (args.trigger_id,))
                return {"decision": "unavailable", "reason": args.reason}
            kind = "accept" if args.decision == "accept" else "ignore"
            return self.route(db, Routes(decisions=[RouteItem(trigger_id=args.trigger_id, kind=kind,
                title=args.title, scope=args.scope, reason=args.reason)]))
        if name in ("orchestrator_ticket_retry", "orchestrator_ticket_request_status", "orchestrator_ticket_note"):
            self.task(db, args.ticket_id)
            # 停止任务后不能通过备注或重试工具悄悄重新启动，新的工作应明确新建任务。
            detail = db.execute("SELECT state FROM sessions WHERE id=?", (args.ticket_id,)).fetchone()
            if detail and detail[0] == "stopped":
                raise ValueError("该任务已停止，请为新的工作创建任务")
            latest = db.execute("SELECT * FROM turns WHERE sid=? ORDER BY id DESC LIMIT 1", (args.ticket_id,)).fetchone()
            if name == "orchestrator_ticket_retry":
                # 后台作业可比发起轮次活得更久；不能只看最新 Turn 的失败标记判断可否重跑。
                if db.execute("""SELECT 1 FROM jobs j JOIN turns t ON t.id=j.turn
                                 WHERE t.sid=? AND j.state='review'""", (args.ticket_id,)).fetchone():
                    raise ValueError("该任务仍有执行结果未知的作业，请先人工核对")
                if latest["state"] != "failed":
                    raise ValueError("只有已明确失败的轮次可以重试，未知工具结果需人工核对")
                turn = self.ctx.store.new_turn(db, args.ticket_id, json.loads(latest["prompt"]))
                return {"ticket_id": args.ticket_id, "turn_id": turn}
            text = args.text if name == "orchestrator_ticket_note" else "请报告当前任务状态。"
            db.execute("UPDATE sessions SET notes=json_insert(notes,'$[#]',?) WHERE id=?", (text, args.ticket_id))
            if name == "orchestrator_ticket_request_status":
                source = self.trigger(db, self.ctx.prompt["trigger_id"])
                if source["routing_state"] == "pending":
                    self.router.assign(db, source["id"], args.ticket_id)
            else:
                body = json.loads(latest["prompt"])
                body["message"] = {"message_id": "@note/" + uuid.uuid4().hex, "sender_id": "router", "text": text}
                body["context_only"] = True
                self.ctx.store.submit_message(db, args.ticket_id, body, "steer", body["message"]["message_id"])
            return {"ticket_id": args.ticket_id, "state": latest["state"], "reason": "已登记并送入任务收件箱"}
        if name == "orchestrator_report":
            self.task(db, self.ctx.session_id)
            self.ctx.store.event(db, self.ctx.session_id, "worker.report", args.model_dump())
            self.ctx.store.task_event(db, self.ctx.session_id, self.ctx.id, "task.progress",
                                      report_state=args.state, summary=args.summary)
            db.execute("UPDATE sessions SET state=? WHERE id=?", (args.state, self.ctx.session_id))
            # 看板从任务事件读取进展，人工请求在原轮结算时随最终结果发送。
            return {"reported": True}
        if name in ("orchestrator_thread_follow", "orchestrator_thread_unrelated", "orchestrator_thread_unsubscribe"):
            if args.thread != self.chat_sid:
                raise ValueError("线程应使用当前聊天的 thread ID")
            if name == "orchestrator_thread_unsubscribe":
                changed = db.execute("""UPDATE sessions SET follow_reason=NULL
                                        WHERE parent=? AND follow_reason IS NOT NULL
                                        AND NOT EXISTS(SELECT 1 FROM session_archives WHERE sid=sessions.id)""",
                                     (self.chat_sid,)).rowcount
                return {"removed": bool(changed), "thread": args.thread}
            if name == "orchestrator_thread_follow":
                db.execute("UPDATE sessions SET follow_reason=? WHERE id=?", (args.reason, self.ctx.session_id))
                return {"followed": True, "thread": args.thread}
            db.execute("UPDATE sessions SET follow_reason=NULL WHERE id=? AND parent=?", (self.ctx.session_id, self.chat_sid))
            return {"removed": True, "thread": args.thread}
        raise ValueError("未知协调工具")


# 每个角色只注册自己可以调用的工具，宿主仍在执行时再次验证聊天和任务范围。
COMMON = {"orchestrator_read": (Read, "按资源引用分页读取消息、任务说明、输入和执行记录。")}
MAIN = {
    "orchestrator_route": (Routes, "批量决定新建任务 accept、附加 attach、忽略 ignore 或停止 stop，每项单独返回结果。"),
    "orchestrator_trigger_requeue": (Trigger, "将尚未交付任务的消息重新排入路由评估。"),
    "orchestrator_eval": (Trigger, "读取本次候选、已退回任务和同聊天任务摘要。"),
    "orchestrator_eval_read": (EvalRead, "读取候选的消息或聊天上下文。"),
    "orchestrator_eval_decide": (Assess, "提交候选的 accept、ignore 或 unavailable 判断。"),
    "orchestrator_reply": (Reply, "向触发消息发送回答、结果或需要人工处理的问题。"),
    "orchestrator_ticket_retry": (Ticket, "为已明确失败的任务重新登记一轮执行。"),
    "orchestrator_ticket_request_status": (Ticket, "查询任务当前状态并登记状态请求。"),
    "orchestrator_ticket_note": (Note, "给当前聊天内的任务补充备注。"),
    "orchestrator_thread_unsubscribe": (Thread, "解除当前聊天的上下文订阅。"),
}
WORKER = {
    "orchestrator_trigger_handback": (Handback, "退回超出本任务范围的后续输入，让 Router 重新分配。"),
    "orchestrator_report": (Report, "报告任务进展、完成、阻塞、失败或放弃及所需人工动作。"),
    "orchestrator_thread_follow": (ThreadReason, "订阅当前聊天作为本任务的上下文来源。"),
    "orchestrator_thread_unrelated": (ThreadReason, "解除与本任务无关的上下文订阅。"),
}
