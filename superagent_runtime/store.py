"""本机 SQLite 的事务、会话收件箱、持久化事件和 worker 认领。"""

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


WORKSPACE_JOBS = ("bash", "read", "read_image", "github_prepare", "github_verify", "github_publish")


def pack(value):
    """规范化 JSON，重放时可比较同一个请求或步骤的输入。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


SCHEMA = """
-- 主会话身份、任务说明、备注和当前聊天订阅均属于 Session，随同一记录更新。
CREATE TABLE IF NOT EXISTS sessions(
 id TEXT PRIMARY KEY, parent TEXT REFERENCES sessions(id), role TEXT NOT NULL DEFAULT 'worker',
 chat_type TEXT, chat_id TEXT, title TEXT, scope TEXT, state TEXT NOT NULL DEFAULT 'active',
 notes TEXT NOT NULL DEFAULT '[]', follow_reason TEXT, UNIQUE(chat_type,chat_id));
-- 归档独立于任务运行状态。恢复复用原 Session、历史以及 Workspace 绑定。
CREATE TABLE IF NOT EXISTS session_archives(
 sid TEXT PRIMARY KEY REFERENCES sessions(id), archived_at INTEGER NOT NULL);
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
 result TEXT, error TEXT, background INTEGER NOT NULL DEFAULT 0,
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
-- 受控仓库任务从飞书原消息到实际 PR 共用同一记录，独立于普通聊天任务。
CREATE TABLE IF NOT EXISTS github_deliveries(
 sid TEXT PRIMARY KEY REFERENCES sessions(id), turn INTEGER NOT NULL REFERENCES turns(id),
 origin TEXT NOT NULL UNIQUE REFERENCES messages(id), repository TEXT NOT NULL,
 verify_command TEXT NOT NULL, repository_id INTEGER, base_branch TEXT, base_commit TEXT,
 prepared INTEGER NOT NULL DEFAULT 0, patch BLOB, verification TEXT,
 head_commit TEXT, pushed INTEGER NOT NULL DEFAULT 0, pull_request TEXT, review TEXT);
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
        return db.execute(
            "INSERT INTO events(sid,kind,body) VALUES(?,?,?)", (sid, kind, pack(body))
        ).lastrowid

    @staticmethod
    def run_step(db, sid, turn, key, kind, name, state, *, attempt=None, started_ns=None, at_ns=None):
        """在执行事务中追加看板所需的边界。事件只记录标识和状态，不接收内容字段。"""
        Store.event(db, sid, "run.step", {"turn_id": turn, "key": key, "kind": kind, "name": name,
                    "state": state, "attempt": attempt, "started_ns": started_ns,
                    "at_ns": time.time_ns() if at_ns is None else at_ns})

    @staticmethod
    def observe_job(db, job_id, state, *, attempt=None):
        """从作业事务记录 Pi Worker Job 的边界，工具参数和结果留在原表。"""
        job = db.execute("""SELECT j.turn,j.name,j.epoch,t.sid FROM jobs j
                            JOIN turns t ON j.turn=t.id JOIN sessions s ON t.sid=s.id
                            WHERE j.id=? AND s.role='worker' AND j.key GLOB 'pi.tool.*'""",
                         (job_id,)).fetchone()
        if job:
            Store.run_step(db, job["sid"], job["turn"], job_id, "job", job["name"], state,
                           attempt=job["epoch"] if attempt is None else attempt)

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

    @staticmethod
    def archive_blocker(db, sid):
        """归档检查包括已经结算轮次所启动的后台作业。"""
        if db.execute("SELECT 1 FROM turns WHERE sid=? AND state NOT IN ('done','failed') LIMIT 1",
                      (sid,)).fetchone():
            return "会话还有待处理或待核对的轮次。"
        if db.execute("""SELECT 1 FROM jobs j JOIN turns t ON j.turn=t.id
                         WHERE t.sid=? AND j.state IN ('ready','running','review') LIMIT 1""",
                      (sid,)).fetchone():
            return "会话还有未结束或待核对的工具作业。"
        return None

    def set_session_archived(self, sid, archived):
        """用同一个写事务串行化归档与新轮次入队，重复请求复用原归档时间。"""
        with self.transaction() as db:
            row = db.execute("""SELECT s.role,a.archived_at FROM sessions s
                                LEFT JOIN session_archives a ON a.sid=s.id WHERE s.id=?""",
                             (sid,)).fetchone()
            if row is None:
                raise KeyError(sid)
            if row["role"] == "router":
                raise ValueError("Router Session 承接聊天入口，当前支持归档 Worker 和 Dream。")
            current = row["archived_at"]
            if archived == (current is not None):
                return current
            if archived:
                if reason := self.archive_blocker(db, sid):
                    raise ValueError(reason)
                now = int(time.time())
                db.execute("INSERT INTO session_archives(sid,archived_at) VALUES(?,?)", (sid, now))
                self.event(db, sid, "session.archived", {"archived_at": now})
                return now
            db.execute("DELETE FROM session_archives WHERE sid=?", (sid,))
            self.event(db, sid, "session.restored", {})
            return None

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
        # 新轮次的统一入口，防止通过重试或直接提交绕过归档。
        if db.execute("SELECT 1 FROM session_archives WHERE sid=?", (sid,)).fetchone():
            raise ValueError("该会话已归档，请先在看板恢复。")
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
            activity = self.task_activity(db, task_id, task["state"])
            cursor = db.execute("SELECT coalesce(max(id),0) FROM events WHERE sid=?", (chat_sid,)).fetchone()[0]
        return {"task_id": task_id, "title": task["title"], **activity,
                # 以十进制字符串保留 SQLite 事件 ID 的完整精度。
                "event_cursor": str(cursor)}

    def task_activity(self, db, task_id, session_state):
        """在调用方的读事务中统一计算任务快照和看板使用的执行状态。"""
        head = self.queue_head(db, task_id)
        queued = db.execute(
            "SELECT count(*) FROM turns WHERE sid=? AND id>? AND state='ready'",
            (task_id, head["id"]),
        ).fetchone()[0] if head else 0
        # 即使轮次结算，后台作业也可能正在执行或需要核对。
        jobs = [dict(row) | {"background": bool(row["background"]), "progress": json.loads(row["progress"] or "null")}
                for row in db.execute(
                    """SELECT j.id AS job_id,j.turn AS turn_id,j.name AS tool,j.state,j.background,j.progress
                       FROM jobs j JOIN turns t ON t.id=j.turn
                       WHERE t.sid=? AND j.state IN ('ready','running','review') ORDER BY j.rowid""", (task_id,))]
        # 静默通知和退回的轮次保留上一次对用户可见的结算。
        result = db.execute(
            """SELECT id AS turn_id,state,json_extract(output,'$.reply') AS reply,error FROM turns
               WHERE sid=? AND (state='failed' OR (state='done'
                     AND coalesce(json_extract(output,'$.silent'),0)=0
                     AND coalesce(json_extract(output,'$.handed_back'),0)=0))
               ORDER BY id DESC LIMIT 1""", (task_id,),
        ).fetchone()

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
            "state": "stopped" if session_state == "stopped" else state,
            "current_turn": current, "queued_turns": queued, "jobs": jobs,
            "last_result": dict(result) if result else None,
        }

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
                    AND NOT EXISTS(SELECT 1 FROM session_archives WHERE sid=t.sid)
                    AND NOT EXISTS(SELECT 1 FROM turns p JOIN sessions ps ON ps.id=p.sid
                                   WHERE p.id<t.id AND p.state NOT IN ('done','failed')
                                   AND (p.sid=t.sid OR (s.role='dream' AND ps.role='dream')))
                    ORDER BY t.id LIMIT 1""",
                    (now, queue),
                ).fetchone()
            elif table == "jobs" and names:
                placeholders = ",".join("?" for _ in names)
                remote = ",".join("?" for _ in WORKSPACE_JOBS)
                # 同一 Workspace 的远端操作按入队顺序执行。结果未知的 Bash 仍占队首，
                # 等人工确认命令结束后，后续读取才会观察其最终的文件状态。
                row = db.execute(
                    f"""SELECT j.* FROM jobs j JOIN turns t ON t.id=j.turn
                    WHERE j.name IN ({placeholders})
                    AND (j.state='ready' OR (j.state='running' AND j.until<=?))
                    AND NOT EXISTS(SELECT 1 FROM session_archives WHERE sid=t.sid)
                    AND (j.name NOT IN ({remote}) OR NOT EXISTS(
                        SELECT 1 FROM jobs p JOIN turns pt ON pt.id=p.turn
                        WHERE p.rowid<j.rowid AND p.name IN ({remote}) AND pt.sid=t.sid
                        AND p.state IN ('ready','running','review')
                    ))
                    ORDER BY j.rowid LIMIT 1""",
                    (*names, now, *WORKSPACE_JOBS, *WORKSPACE_JOBS),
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
                if not row["background"]:
                    # 等待这个作业的原轮进入核对。显式后台作业的状态留在作业记录中。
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
                self.observe_job(db, row["id"], "review")
                self.task_event(db, sid, row["turn"], "task.review", job_id=row["id"])
                return None
            claimed = db.execute(
                f"""UPDATE {table} SET state='running',epoch=epoch+1,until=?
                    WHERE id=? RETURNING *""",
                (now + ttl, row["id"]),
            ).fetchone()
            if table == "turns":
                self.task_event(db, row["sid"], row["id"], "task.running")
                if queue == "router":
                    # 新认领会替换失联尝试的起点；分派事务把本次有效起点写入目标轮次的事件。
                    db.execute("""INSERT INTO steps(turn,key,spec,state,value)
                                  VALUES(?,'@run/routing-start','null','done',?)
                                  ON CONFLICT(turn,key) DO UPDATE SET value=excluded.value""",
                               (row["id"], pack(time.time_ns())))
            else:
                self.observe_job(db, row["id"], "running")
            return dict(claimed)

    def resolve(self, turn, key, value):
        """操作员从外部确认实际结果后，明确解除一次不确定调用。"""
        with self.transaction() as db:
            background = db.execute("SELECT id FROM jobs WHERE turn=? AND key=? AND state='review' AND background=1",
                                    (turn, key)).fetchone()
            if background:
                job_id = background[0]
                db.execute("UPDATE jobs SET state='done',result=?,error=NULL WHERE id=?", (pack(value), job_id))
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
