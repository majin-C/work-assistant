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
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, parent TEXT REFERENCES sessions(id));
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
 UNIQUE(turn,key));
CREATE INDEX IF NOT EXISTS job_queue ON jobs(state,until);
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY, sid TEXT NOT NULL REFERENCES sessions(id), kind TEXT NOT NULL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS session_events ON events(sid,id);
CREATE TABLE IF NOT EXISTS conversations(
 sid TEXT PRIMARY KEY REFERENCES sessions(id), chat_type TEXT NOT NULL, chat_id TEXT NOT NULL,
 UNIQUE(chat_type,chat_id));
CREATE TABLE IF NOT EXISTS chat_messages(
 -- 来源与 UTC 时间作为可查询列，原生回复/根帖/话题关系随完整消息保存在 payload.meta。
 seq INTEGER PRIMARY KEY, sid TEXT NOT NULL REFERENCES conversations(sid),
 message_id TEXT NOT NULL, source TEXT NOT NULL, at TEXT NOT NULL,
 payload TEXT NOT NULL, response TEXT NOT NULL, UNIQUE(sid,message_id));
CREATE INDEX IF NOT EXISTS chat_history ON chat_messages(sid,seq);
CREATE INDEX IF NOT EXISTS chat_timeline ON chat_messages(sid,at,seq);
CREATE TABLE IF NOT EXISTS router_sessions(sid TEXT PRIMARY KEY REFERENCES sessions(id));
CREATE TABLE IF NOT EXISTS routing_inputs(
 id TEXT PRIMARY KEY, chat_sid TEXT NOT NULL REFERENCES conversations(sid), message_id TEXT NOT NULL,
 body TEXT NOT NULL, state TEXT NOT NULL, task_sid TEXT REFERENCES sessions(id),
 router_turn INTEGER REFERENCES turns(id), excluded TEXT NOT NULL DEFAULT '[]',
 decision TEXT, UNIQUE(chat_sid,message_id));
CREATE INDEX IF NOT EXISTS routing_tasks ON routing_inputs(task_sid,state);
CREATE TABLE IF NOT EXISTS task_details(
 sid TEXT PRIMARY KEY REFERENCES sessions(id), title TEXT NOT NULL, scope TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'active');
CREATE TABLE IF NOT EXISTS task_notes(
 id INTEGER PRIMARY KEY, sid TEXT NOT NULL REFERENCES sessions(id), text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task_threads(
 sid TEXT NOT NULL REFERENCES sessions(id), chat_sid TEXT NOT NULL REFERENCES conversations(sid),
 reason TEXT NOT NULL, PRIMARY KEY(sid,chat_sid));
CREATE TABLE IF NOT EXISTS job_outputs(
 job_id TEXT PRIMARY KEY REFERENCES jobs(id), result TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS background_jobs(
 job_id TEXT PRIMARY KEY REFERENCES jobs(id), sid TEXT NOT NULL REFERENCES sessions(id),
 notify INTEGER NOT NULL DEFAULT 1);
"""

# 这两个类的作用是让 except 能区分两种退出原因
class LostLease(Exception):
    """写入者已经失去执行权，丢弃其迟到结果。"""


class Suspend(BaseException):
    """结束本次驱动；持久化等待条件由数据库保存。"""


class Store:
    def __init__(self, path):
        self.path = str(Path(path).resolve())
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
               SELECT c.sid,?,? FROM sessions s JOIN conversations c ON c.sid=s.parent
               WHERE s.id=?""",
            (kind, pack({"task_id": sid, "turn_id": turn, **data}), sid),
        )

    def create_session(self, parent=None):
        sid = uuid.uuid4().hex
        with self.transaction() as db:
            self.new_session(db, sid, parent)
        return sid

    def new_session(self, db, sid, parent):
        db.execute("INSERT INTO sessions VALUES(?,?)", (sid, parent))
        self.event(db, sid, "session.created", {"parent": parent})

    def submit(self, sid, body, kind="prompt", request_id=None):
        with self.transaction() as db:
            return self.submit_message(db, sid, body, kind, request_id or uuid.uuid4().hex)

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
        target = None
        if kind == "steer":
            target = db.execute(
                "SELECT id FROM turns WHERE sid=? AND state NOT IN ('done','failed') ORDER BY id LIMIT 1",
                (sid,),
            ).fetchone()
        turn = target[0] if target else self.new_turn(db, sid, body)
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

    def notify_job(self, db, job_id):
        """已经完成且需要通知的后台作业只登记一次后续轮次。"""
        job = db.execute("""SELECT j.turn,j.state,b.sid FROM jobs j JOIN background_jobs b ON b.job_id=j.id
                            WHERE j.id=? AND b.notify=1 AND j.state IN ('done','failed','review')""", (job_id,)).fetchone()
        if job:
            prompt = json.loads(db.execute("SELECT prompt FROM turns WHERE id=?", (job["turn"],)).fetchone()[0])
            prompt["job_notification"] = {"job_id": job_id, "state": job["state"]}
            db.execute("UPDATE background_jobs SET notify=2 WHERE job_id=?", (job_id,))
            self.new_turn(db, job["sid"], prompt)

    def claim(self, table, ttl, names=(), queue="worker"):
        # 只有队首轮次可以被认领；停在长工具或人工核对上的轮次仍占据队首。
        with self.transaction() as db:
            now = time.time()
            if table == "turns":
                # Router 主会话与执行任务的队列各自领取，模型路由不会占用两个 Worker 槽位。
                role = "EXISTS" if queue == "router" else "NOT EXISTS"
                row = db.execute(
                    f"""SELECT * FROM turns t WHERE
                    (state='ready' OR (state='running' AND until<=?))
                    AND {role}(SELECT 1 FROM router_sessions r WHERE r.sid=t.sid)
                    AND NOT EXISTS(SELECT 1 FROM turns p WHERE p.sid=t.sid AND p.id<t.id
                                   AND p.state NOT IN ('done','failed')) ORDER BY id LIMIT 1""",
                    (now,),
                ).fetchone()
            elif table == "jobs" and names:
                placeholders = ",".join("?" for _ in names)
                row = db.execute(
                    f"""SELECT * FROM jobs WHERE name IN ({placeholders})
                    AND (state='ready' OR (state='running' AND until<=?)) ORDER BY rowid LIMIT 1""",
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
                db.execute("UPDATE jobs SET state='review' WHERE id=?", (row["id"],))
                background = db.execute("SELECT 1 FROM background_jobs WHERE job_id=?", (row["id"],)).fetchone()
                if background:
                    # 已结束的启动轮次保持终态，后台结果未知通过新通知交给原 Session 核对。
                    db.execute("INSERT OR IGNORE INTO job_outputs(job_id,error) VALUES(?,?)", (row["id"], "执行结果未知，需要人工核对"))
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
            background = db.execute("""SELECT j.id FROM jobs j JOIN background_jobs b ON b.job_id=j.id
                                       WHERE j.turn=? AND j.key=? AND j.state='review'""", (turn, key)).fetchone()
            if background:
                job_id = background[0]
                db.execute("UPDATE jobs SET state='done' WHERE id=?", (job_id,))
                db.execute("""INSERT INTO job_outputs(job_id,result) VALUES(?,?)
                              ON CONFLICT(job_id) DO UPDATE SET result=excluded.result,error=NULL""", (job_id, pack(value)))
                db.execute("UPDATE background_jobs SET notify=1 WHERE job_id=?", (job_id,))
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
                "UPDATE jobs SET state='done' WHERE turn=? AND key=? AND state='review'",
                (turn, key),
            )
            db.execute(
                "UPDATE steps SET state='done',value=? WHERE turn=? AND key=?",
                (pack(value), turn, key),
            )
            db.execute("UPDATE turns SET state='ready' WHERE id=?", (turn,))
            self.event(db, row["sid"], "step.resolved", {"turn": turn, "key": key})
            self.task_event(db, row["sid"], turn, "task.queued")
