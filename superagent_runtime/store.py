"""本机 SQLite 的事务、会话收件箱、持久化事件和 worker 认领。"""

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


def pack(value):
    """规范化 JSON，重放时可比较同一个请求或步骤的输入。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


SCHEMA = """
-- 主会话身份、任务说明、备注和当前聊天订阅均属于 Session，随同一记录更新。
CREATE TABLE IF NOT EXISTS sessions(
 id TEXT PRIMARY KEY, parent TEXT REFERENCES sessions(id), role TEXT NOT NULL DEFAULT 'worker',
 chat_type TEXT, chat_id TEXT, title TEXT, scope TEXT, state TEXT NOT NULL DEFAULT 'active',
 notes TEXT NOT NULL DEFAULT '[]', follow_reason TEXT, UNIQUE(chat_type,chat_id));
CREATE TABLE IF NOT EXISTS turns(
 id INTEGER PRIMARY KEY, sid TEXT NOT NULL REFERENCES sessions(id), prompt TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'ready', epoch INTEGER NOT NULL DEFAULT 0,
 until REAL NOT NULL DEFAULT 0, output TEXT, error TEXT, wait_sid TEXT REFERENCES sessions(id));
CREATE INDEX IF NOT EXISTS turn_queue ON turns(sid,id,state);
CREATE TABLE IF NOT EXISTS inbox(
 seq INTEGER PRIMARY KEY, sid TEXT NOT NULL, request TEXT NOT NULL, kind TEXT NOT NULL,
 body TEXT NOT NULL, turn INTEGER NOT NULL REFERENCES turns(id), placement TEXT, UNIQUE(sid,request));
CREATE TABLE IF NOT EXISTS steps(
 turn INTEGER NOT NULL REFERENCES turns(id), key TEXT NOT NULL, spec TEXT NOT NULL,
 state TEXT NOT NULL, value TEXT, PRIMARY KEY(turn,key));
CREATE TABLE IF NOT EXISTS jobs(
 id TEXT PRIMARY KEY, turn INTEGER NOT NULL REFERENCES turns(id), key TEXT NOT NULL,
 name TEXT NOT NULL, args TEXT NOT NULL, policy TEXT NOT NULL, state TEXT NOT NULL,
 epoch INTEGER NOT NULL DEFAULT 0, until REAL NOT NULL DEFAULT 0, progress TEXT,
 result TEXT, error TEXT, background INTEGER NOT NULL DEFAULT 0, notify INTEGER NOT NULL DEFAULT 0,
 UNIQUE(turn,key));
CREATE INDEX IF NOT EXISTS job_queue ON jobs(state,until);
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY, sid TEXT NOT NULL REFERENCES sessions(id), kind TEXT NOT NULL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS session_events ON events(sid,id);
-- Pi 的会话上下文与业务队列分开保存；每个 Session 只保留最新有效的模型视图。
-- 完整请求、工具结果和压缩结果仍可从 turns/steps 重放，压缩不会删除业务历史。
CREATE TABLE IF NOT EXISTS agent_contexts(
 sid TEXT PRIMARY KEY REFERENCES sessions(id), turn INTEGER NOT NULL REFERENCES turns(id),
 messages TEXT NOT NULL);
-- Session ID 是 Workspace 身份，沙箱 ID 在不同工具进程和轮次之间共享。
CREATE TABLE IF NOT EXISTS workspace_sandboxes(
 sid TEXT PRIMARY KEY REFERENCES sessions(id), sandbox_id TEXT NOT NULL UNIQUE,
 initialized INTEGER NOT NULL DEFAULT 0);
-- 一条入站消息从 raw 接收到标准化及路由均更新自身。出站记录同时承担持久化投递。
-- state 表示接收/发送状态，routing_state 单独记录业务分配，两个生命周期各自清晰。
CREATE TABLE IF NOT EXISTS messages(
 seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, sid TEXT REFERENCES sessions(id),
 source TEXT NOT NULL, chat_type TEXT NOT NULL, chat_id TEXT NOT NULL, message_id TEXT,
 direction TEXT NOT NULL DEFAULT 'in', raw TEXT, payload TEXT, at TEXT,
 state TEXT NOT NULL DEFAULT 'ready', response TEXT, body TEXT, routing_state TEXT,
 task_sid TEXT REFERENCES sessions(id), router_turn INTEGER REFERENCES turns(id),
 excluded TEXT NOT NULL DEFAULT '[]', decision TEXT,
 event_id INTEGER UNIQUE REFERENCES events(id), epoch INTEGER NOT NULL DEFAULT 0,
 until REAL NOT NULL DEFAULT 0, error TEXT,
 UNIQUE(source,chat_type,chat_id,message_id));
CREATE INDEX IF NOT EXISTS message_history ON messages(sid,state,seq);
CREATE INDEX IF NOT EXISTS message_timeline ON messages(sid,at,seq);
CREATE INDEX IF NOT EXISTS message_tasks ON messages(task_sid,routing_state);
CREATE INDEX IF NOT EXISTS message_intake ON messages(direction,source,state,seq);
"""

# 这两个类的作用是让 except 能区分两种退出原因
class LostLease(Exception):
    """写入者已经失去执行权，丢弃其迟到结果。"""


class Suspend(BaseException):
    """结束本次驱动；持久化等待条件由数据库保存。"""


class Store:
    def __init__(self, path, *, memory_dir=None):
        self.path = str(Path(path).resolve())
        # 服务从项目目录启动。数据库换位置时，共享记忆目录仍由项目目录决定。
        self.memory_dir = Path(memory_dir if memory_dir is not None else "memory").resolve()
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def connection(self):
        # 每次打开短连接；避免从父进程继承连接或在线程之间共享游标。
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @staticmethod
    def event(db, sid, kind, body):
        db.execute(
            "INSERT INTO events(sid,kind,body) VALUES(?,?,?)", (sid, kind, pack(body))
        )

    @staticmethod
    def task_event(db, sid, turn, kind, **data):
        # 只有聊天任务直属于聊天会话。公开事件与产生它的运行状态共用事务。
        db.execute(
            """INSERT INTO events(sid,kind,body)
               SELECT c.id,?,? FROM sessions s JOIN sessions c ON c.id=s.parent
               WHERE s.id=? AND c.role='router'""",
            (kind, pack({"task_id": sid, "turn_id": turn, **data}), sid),
        )

    def create_session(self, parent=None):
        sid = uuid.uuid4().hex
        with self.transaction() as db:
            self.new_session(db, sid, parent)
        return sid

    def new_session(self, db, sid, parent, *, role="worker", title=None):
        db.execute("INSERT INTO sessions(id,parent,role,title) VALUES(?,?,?,?)", (sid, parent, role, title))
        self.event(db, sid, "session.created", {"parent": parent})

    def new_dream(self, db, *, parent=None, trigger=None, day=None):
        """定时和手动整理共用任务轮次；定时任务没有聊天父会话。"""
        sid = uuid.uuid4().hex
        self.new_session(db, sid, parent, role="dream", title="整理长期记忆")
        turn = self.new_turn(db, sid, {"trigger_id": trigger, "scheduled_day": day})
        return sid, turn

    def schedule_dream(self, day):
        """在同一个写事务中检查和登记日期，复用轮次参数作为持久调度记录。"""
        with self.transaction() as db:
            if db.execute("""SELECT 1 FROM sessions s JOIN turns t ON t.sid=s.id
                             WHERE s.role='dream' AND s.parent IS NULL
                             AND json_extract(t.prompt,'$.scheduled_day')=?""", (day,)).fetchone():
                return None
            _, turn = self.new_dream(db, day=day)
            return turn

    def submit(self, sid, body, kind="prompt", request_id=None):
        with self.transaction() as db:
            return self.submit_message(db, sid, body, kind, request_id or uuid.uuid4().hex)

    @staticmethod
    def queue_head(db, sid):
        """返回同一 Session 的队首。调用方可以在同一写事务内验证并投递插话。"""
        return db.execute(
            "SELECT id,state,epoch,wait_sid FROM turns WHERE sid=? AND state NOT IN ('done','failed') ORDER BY id LIMIT 1",
            (sid,),
        ).fetchone()

    def submit_message(self, db, sid, body, kind, request_id):
        """在调用方的事务内入队，供聊天 Router 原子地提交整条消息。"""
        if kind not in ("prompt", "steer", "follow_up"):
            raise ValueError("未知消息类型")
        if not db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
            raise KeyError(sid)
        old = db.execute(
            "SELECT turn,kind,body FROM inbox WHERE sid=? AND request=?", (sid, request_id)
        ).fetchone()
        if old:
            if (old["kind"], old["body"]) != (kind, pack(body)):
                raise ValueError("同一请求 ID 的消息内容发生变化")
            return old["turn"]
        # 插话绑定队首轮次，包括正在等待工具的轮次。队列为空时建立后续轮次。
        target = self.queue_head(db, sid) if kind == "steer" else None
        turn = target["id"] if target else self.new_turn(db, sid, body)
        db.execute(
            "INSERT INTO inbox(sid,request,kind,body,turn,placement) VALUES(?,?,?,?,?,?)",
            (sid, request_id, kind, pack(body), turn, None if target else "@prompt"),
        )
        self.event(
            db, sid, "message.accepted",
            {"turn": turn, "kind": kind, "body": body, "request": request_id},
        )
        return turn

    def new_turn(self, db, sid, body):
        turn = db.execute(
            "INSERT INTO turns(sid,prompt) VALUES(?,?)", (sid, pack(body))
        ).lastrowid
        self.task_event(db, sid, turn, "task.queued")
        return turn

    def events(self, sid, after=0, limit=128):
        with self.connection() as db:
            rows = db.execute(
                "SELECT id,kind,body FROM events WHERE sid=? AND id>? ORDER BY id LIMIT ?",
                (sid, after, limit),
            )
            return [
                {"id": r["id"], "kind": r["kind"], "data": json.loads(r["body"])}
                for r in rows
            ]

    def task_snapshot(self, chat_sid, task_id):
        """读取一个聊天任务的当前展示状态及同一读事务内的聊天事件游标。"""
        with self.connection() as db:
            # WAL 中的延迟读事务固定第一次读取时的版本，允许 Worker 并发提交。
            # 任一后续提交的事件都在返回的游标之后，不会被客户端跳过。
            db.execute("BEGIN")
            task = db.execute("SELECT title,state FROM sessions WHERE id=? AND parent=? AND role IN ('worker','dream')",
                              (task_id, chat_sid)).fetchone()
            if task is None:
                return None
            head = self.queue_head(db, task_id)
            queued = db.execute(
                "SELECT count(*) FROM turns WHERE sid=? AND id>? AND state='ready'",
                (task_id, head["id"]),
            ).fetchone()[0] if head else 0
            # 已结束轮次仍可能有后台作业，按任务归属查询，避免丢失这类正在进行或待核对的工作。
            jobs = [
                dict(row) | {"background": bool(row["background"]), "progress": json.loads(row["progress"] or "null")}
                for row in db.execute(
                    """SELECT j.id AS job_id,j.turn AS turn_id,j.name AS tool,j.state,j.background,j.progress
                       FROM jobs j JOIN turns t ON t.id=j.turn
                       WHERE t.sid=? AND j.state IN ('ready','running','review') ORDER BY j.rowid""", (task_id,),
                )
            ]
            # 静默通知和已退回的轮次不会覆盖用户可见的上一条结果。
            result = db.execute(
                """SELECT id AS turn_id,state,json_extract(output,'$.reply') AS reply,error FROM turns
                   WHERE sid=? AND (state='failed' OR (state='done'
                         AND coalesce(json_extract(output,'$.silent'),0)=0
                         AND coalesce(json_extract(output,'$.handed_back'),0)=0))
                   ORDER BY id DESC LIMIT 1""", (task_id,),
            ).fetchone()
            cursor = db.execute("SELECT coalesce(max(id),0) FROM events WHERE sid=?", (chat_sid,)).fetchone()[0]

        # 以队首和作业的持久状态说明阻塞。队列为空时展示最近一次可见的轮次结算。
        current = None
        if head:
            state = head["state"]
            blocked_on = None
            if state in ("waiting", "review"):
                blocking_job = next((job for job in jobs if job["turn_id"] == head["id"] and not job["background"]), None)
                if state == "review":
                    blocked_on = {"kind": "review", "job_id": blocking_job["job_id"] if blocking_job else None}
                elif head["wait_sid"]:
                    blocked_on = {"kind": "session", "session_id": head["wait_sid"]}
                elif blocking_job:
                    blocked_on = {"kind": "job", "job_id": blocking_job["job_id"]}
            current = {"turn_id": head["id"], "state": state, "blocked_on": blocked_on}
        else:
            state = result["state"] if result else "idle"
        return {
            "task_id": task_id, "title": task["title"],
            "state": "stopped" if task["state"] == "stopped" else state,
            "current_turn": current, "queued_turns": queued, "jobs": jobs,
            "last_result": dict(result) if result else None,
            # 使用 SSE 的十进制字符串表示，避免浏览器解析大整数后丢失游标精度。
            "event_cursor": str(cursor),
        }

    def notify_job(self, db, job_id):
        """已经完成且需要通知的后台作业只登记一次后续轮次。"""
        job = db.execute("""SELECT j.turn,j.state,t.sid FROM jobs j JOIN turns t ON t.id=j.turn
                            WHERE j.id=? AND j.background=1 AND j.notify=1
                            AND j.state IN ('done','failed','review')""", (job_id,)).fetchone()
        if job:
            prompt = json.loads(db.execute("SELECT prompt FROM turns WHERE id=?", (job["turn"],)).fetchone()[0])
            # 插件轮次可以接收任意 JSON 输入。通知需要附加字段，标量和数组作为原值保存在 prompt。
            if not isinstance(prompt, dict):
                prompt = {"prompt": prompt}
            prompt["job_notification"] = {"job_id": job_id, "state": job["state"]}
            db.execute("UPDATE jobs SET notify=2 WHERE id=?", (job_id,))
            self.new_turn(db, job["sid"], prompt)

    def claim(self, table, ttl, names=(), queue="worker"):
        # 只有队首轮次可以被认领；停在长工具或人工核对上的轮次仍占据队首。
        with self.transaction() as db:
            now = time.time()
            if table == "turns":
                # 三种轮次分开认领。Dream 即使有多个认领者，也只能领取全局队首；
                # 前一个 Dream 提交文件后、轮次结算前，后一个不能替换它的发布标记。
                row = db.execute(
                    """SELECT t.* FROM turns t JOIN sessions s ON s.id=t.sid
                    WHERE (t.state='ready' OR (t.state='running' AND t.until<=?)) AND s.role=?
                    AND NOT EXISTS(SELECT 1 FROM turns p JOIN sessions ps ON ps.id=p.sid
                                   WHERE p.id<t.id AND p.state NOT IN ('done','failed')
                                   AND (p.sid=t.sid OR (s.role='dream' AND ps.role='dream')))
                    ORDER BY t.id LIMIT 1""",
                    (now, queue),
                ).fetchone()
            elif table == "jobs" and names:
                placeholders = ",".join("?" for _ in names)
                # 同一 Workspace 的远端操作按入队顺序执行。结果未知的 Bash 仍占队首，
                # 等人工确认命令结束后，后续读取才会观察其最终的文件状态。
                row = db.execute(
                    f"""SELECT j.* FROM jobs j JOIN turns t ON t.id=j.turn
                    WHERE j.name IN ({placeholders})
                    AND (j.state='ready' OR (j.state='running' AND j.until<=?))
                    AND (j.name NOT IN ('bash','read','read_image') OR NOT EXISTS(
                        SELECT 1 FROM jobs p JOIN turns pt ON pt.id=p.turn
                        WHERE p.rowid<j.rowid AND p.name IN ('bash','read','read_image') AND pt.sid=t.sid
                        AND p.state IN ('ready','running','review')
                    ))
                    ORDER BY j.rowid LIMIT 1""",
                    (*names, now),
                ).fetchone()
            else:
                return None
            if not row:
                return None
            if (
                table == "jobs"
                and row["state"] == "running"
                and row["policy"] == "never"
            ):
                db.execute("UPDATE jobs SET state='review',error=? WHERE id=?",
                           ("执行结果未知，需要人工核对", row["id"]))
                if row["background"]:
                    # 已结束的启动轮次保持终态，后台结果未知通过新通知交给原 Session 核对。
                    self.notify_job(db, row["id"])
                else:
                    db.execute("UPDATE turns SET state='review' WHERE id=?", (row["turn"],))
                sid = db.execute(
                    "SELECT sid FROM turns WHERE id=?", (row["turn"],)
                ).fetchone()[0]
                self.event(
                    db,
                    sid,
                    "job.uncertain",
                    {"job": row["id"], "turn": row["turn"], "key": row["key"]},
                )
                self.task_event(db, sid, row["turn"], "task.review", job_id=row["id"])
                return None
            claimed = db.execute(
                f"""UPDATE {table} SET state='running',epoch=epoch+1,until=?
                    WHERE id=? RETURNING *""",
                (now + ttl, row["id"]),
            ).fetchone()
            if table == "turns":
                self.task_event(db, row["sid"], row["id"], "task.running")
            return dict(claimed)

    def resolve(self, turn, key, value):
        """操作员从外部确认实际结果后，明确解除一次不确定调用。"""
        with self.transaction() as db:
            background = db.execute("SELECT id FROM jobs WHERE turn=? AND key=? AND state='review' AND background=1",
                                    (turn, key)).fetchone()
            if background:
                job_id = background[0]
                db.execute("UPDATE jobs SET state='done',result=?,error=NULL,notify=1 WHERE id=?", (pack(value), job_id))
                self.notify_job(db, job_id)
                return
            row = db.execute(
                "SELECT * FROM turns WHERE id=? AND state='review'", (turn,)
            ).fetchone()
            step = db.execute(
                "SELECT state FROM steps WHERE turn=? AND key=?", (turn, key)
            ).fetchone()
            if not row or not step or step[0] not in ("review", "waiting"):
                raise ValueError("该步骤没有等待核对")
            db.execute(
                "UPDATE jobs SET state='done',result=?,error=NULL WHERE turn=? AND key=? AND state='review'",
                (pack(value), turn, key),
            )
            db.execute(
                "UPDATE steps SET state='done',value=? WHERE turn=? AND key=?",
                (pack(value), turn, key),
            )
            db.execute("UPDATE turns SET state='ready' WHERE id=?", (turn,))
            self.event(db, row["sid"], "step.resolved", {"turn": turn, "key": key})
            self.task_event(db, row["sid"], turn, "task.queued")
