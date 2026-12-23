"""持久步骤、后台作业及逻辑 Thread 的公共执行接口。"""

import json
import threading
import time
import uuid
from contextlib import contextmanager
from functools import cached_property

from .store import LostLease, Suspend, pack
from .tool_diagnostics import tool_error


FAST_JOB_WAIT_SECONDS = 1.0
IDLE_SECONDS = 60


class Lease:
    """每次状态提交都校验认领代次；后台续租与执行函数使用独立连接。"""

    def __init__(self, store, table, row, ttl):
        self.store, self.table, self.row, self.ttl = store, table, row, ttl

    def check(self, db):
        valid = db.execute(
            f"SELECT 1 FROM {self.table} WHERE id=? AND epoch=? AND state='running' AND until>?",
            (self.row["id"], self.row["epoch"], time.time()),
        ).fetchone()
        if not valid:
            raise LostLease()

    @contextmanager
    def write(self):
        with self.store.transaction() as db:
            self.check(db)
            yield db

    def renew(self, stop):
        while not stop.wait(self.ttl / 3):
            try:
                with self.write() as db:
                    db.execute(
                        f"UPDATE {self.table} SET until=? WHERE id=?",
                        (time.time() + self.ttl, self.row["id"]),
                    )
            except LostLease:
                return


class PauseRequested(BaseException):
    """像等待工具一样退出当前执行栈，避免被工具的普通异常处理转成失败。"""


class Turn:
    def __init__(self, lease):
        self.lease = lease
        self.store = lease.store
        self.id, self.session_id = lease.row["id"], lease.row["sid"]
        self.prompt = json.loads(lease.row["prompt"])
        self.used = set()

    @cached_property
    def pi_context(self):
        """归属判断和业务循环共享本轮冻结的历史，重放时绝不读取本轮已提交的新结果。"""
        def baseline(db):
            row = db.execute("SELECT messages FROM agent_contexts WHERE sid=?", (self.session_id,)).fetchone()
            return json.loads(row[0]) if row else []

        return self.atomic("pi.context", None, baseline)

    def initial_prompt(self):
        """取本 Session 首轮的原始输入。输入在入队时已固定，与该轮是否成功无关。"""
        with self.store.connection() as db:
            row = db.execute(
                "SELECT prompt FROM turns WHERE sid=? ORDER BY id LIMIT 1", (self.session_id,)
            ).fetchone()
            return json.loads(row["prompt"])

    def history(self):
        """当前轮以前的已完成问答；重放时排除当前轮和后续排队消息。"""
        with self.store.connection() as db:
            rows = db.execute(
                """SELECT prompt,output FROM turns WHERE sid=? AND id<? AND state='done'
                   AND coalesce(json_extract(output,'$.handed_back'),0)=0 ORDER BY id""",
                (self.session_id, self.id),
            )
            return [(json.loads(r[0]), json.loads(r[1])) for r in rows]

    def _check_pause(self, db):
        # 只在开启下一步之前让出执行权。已发出的请求必须先保存结果，避免继续时重复执行。
        if db.execute("SELECT 1 FROM task_pauses WHERE sid=?", (self.session_id,)).fetchone():
            raise PauseRequested()

    def _open(self, db, key, spec):
        self._check_pause(db)
        if not key or key in self.used:
            raise ValueError(f"本轮步骤键应唯一且非空: {key!r}")
        self.used.add(key)
        row = db.execute(
            "SELECT * FROM steps WHERE turn=? AND key=?", (self.id, key)
        ).fetchone()
        if row and row["spec"] != pack(spec):
            raise ValueError(f"步骤 {key} 的类型或输入与持久记录不一致")
        if row and row["state"] == "failed":
            raise RuntimeError(json.loads(row["value"]))
        if not row:
            db.execute(
                "INSERT INTO steps VALUES(?,?,?,'running',NULL)",
                (self.id, key, pack(spec)),
            )
        return row

    def _done(self, db, key, value):
        db.execute(
            "UPDATE steps SET state='done',value=? WHERE turn=? AND key=?",
            (pack(value), self.id, key),
        )

    def _record_call(self, db, key, observation, state, *, error=None):
        kind, name = observation
        # 参数校验和直接抛出的异常有时没有完成检查点，必须在本次执行结束时记下安全摘要。
        # 不使用轮次级错误替代工具错误，否则同一轮的多个工具会显示相同的失败原因。
        reason = None
        if kind == "tool" and state == "failed":
            reason = tool_error(error) or "工具调用报错，详情未公开"
        self.store.run_step(db, self.session_id, self.id, key, kind, name, state,
                            attempt=self.lease.row["epoch"], reason=reason)

    def _invoke_call(self, key, call, observation):
        try:
            return call()
        except (LostLease, Suspend):
            # 挂起和失去认领权都不是已确认的失败，时间线依据之后的作业或认领状态结算。
            raise
        except Exception as exc:
            if observation is not None:
                with self.lease.write() as db:
                    self._record_call(db, key, observation, "failed", error=f"{type(exc).__name__}: {exc}")
            raise

    def observe_tool(self, key, name, call):
        """记录工具入口，完成的检查点在恢复时沿用原来的执行记录。"""
        with self.lease.write() as db:
            self._check_pause(db)
            row = db.execute("SELECT state FROM steps WHERE turn=? AND key=?", (self.id, key)).fetchone()
            observation = None if row and row["state"] in ("done", "failed") else ("tool", name)
            if observation:
                self._record_call(db, key, observation, "running")
        value = self._invoke_call(key, call, observation)
        if observation:
            # Job 的实际运行状态和耗时由工具进程记录。此处只判断工具调用本身是否报错。
            error = value.get("error") if isinstance(value, dict) and "job_id" not in value else None
            with self.lease.write() as db:
                self._record_call(db, key, observation, "failed" if error else "done", error=error)
        return value

    def effect(self, key, call, *, inputs=None, replay="never", observation=None):
        """在事务外执行用户函数。若上次退出时结果未知，仅 safe 策略允许自动重发。"""
        policy(replay)
        uncertain = False
        with self.lease.write() as db:
            row = self._open(db, key, ["effect", inputs, replay])
            if row and row["state"] == "done":
                return json.loads(row["value"])
            if row and replay == "never":
                db.execute(
                    "UPDATE steps SET state='review' WHERE turn=? AND key=?",
                    (self.id, key),
                )
                db.execute("UPDATE turns SET state='review' WHERE id=?", (self.id,))
                self.store.event(
                    db, self.session_id, "step.uncertain", {"turn": self.id, "key": key}
                )
                self.store.task_event(db, self.session_id, self.id, "task.review")
                uncertain = True
            if observation and not uncertain:
                self._record_call(db, key, observation, "running")
        if uncertain:
            raise Suspend()
        result = self._invoke_call(key, call, observation)
        with self.lease.write() as db:
            self._done(db, key, result)
            if observation:
                refused = isinstance(result, dict) and result.get("context_too_long")
                self._record_call(db, key, observation, "failed" if refused else "done")
            self.store.event(
                db, self.session_id, "step.completed", {"turn": self.id, "key": key}
            )
        return result

    def atomic(self, key, inputs, call):
        """协调工具的数据库副作用和步骤结果在同一租约事务内提交。"""
        with self.lease.write() as db:
            previous = self._open(db, key, ["atomic", inputs])
            if previous and previous["state"] == "done":
                return json.loads(previous["value"])
            value = call(db)
            self._done(db, key, value)
            return value

    def start_job(self, key, name, args, *, replay="never"):
        """后台启动立即返回稳定 ID，调用方可用该 ID 读取作业状态和结果。"""
        policy(replay)
        with self.lease.write() as db:
            old = self._open(db, key, ["background", name, args, replay])
            if old and old["state"] == "done":
                return json.loads(old["value"])
            job_id = uuid.uuid4().hex
            db.execute(
                "INSERT INTO jobs(id,turn,key,name,args,policy,state,background) VALUES(?,?,?,?,?,?,'ready',1)",
                (job_id, self.id, key, name, pack(args), replay),
            )
            self.store.observe_job(db, job_id, "ready")
            value = {"job_id": job_id, "state": "ready"}
            self._done(db, key, value)
            return value

    def model(self, key, call, *, inputs=None):
        """冻结此模型边界接收的插话；重放旧边界时新来的插话留给下一次模型调用。"""
        with self.lease.write() as db:
            boundary = "@inbox/" + key
            row = self._open(db, boundary, ["model-inbox", key])
            if row is None:
                rows = db.execute(
                    "SELECT seq,body FROM inbox WHERE turn=? AND placement IS NULL ORDER BY seq",
                    (self.id,),
                ).fetchall()
                messages = [json.loads(r["body"]) for r in rows]
                db.execute(
                    "UPDATE inbox SET placement=? WHERE turn=? AND placement IS NULL",
                    (boundary, self.id),
                )
                self._done(db, boundary, messages)
            else:
                messages = json.loads(row["value"])
        return self.effect(
            key,
            lambda: call(messages),
            inputs=["model", inputs, messages],
            replay="safe",
        )

    def emit(self, key, data):
        """输出事件和步骤完成一起提交，防止重放重复发布。"""
        with self.lease.write() as db:
            if not self._open(db, key, ["emit", data]):
                self.store.event(
                    db, self.session_id, "output", {"turn": self.id, "data": data}
                )
                self._done(db, key, None)

    def _park_for_job(self, db, key, name):
        """调用方持有轮次租约，并已在本事务内确认该步骤仍在等待。"""
        job = db.execute("SELECT id FROM jobs WHERE turn=? AND key=?", (self.id, key)).fetchone()
        db.execute("UPDATE turns SET state='waiting' WHERE id=?", (self.id,))
        self.store.task_event(db, self.session_id, self.id, "task.waiting_tool", job_id=job["id"], tool=name)

    def run_job(self, key, name, args, *, replay="never", fast_wait=False):
        """登记同步作业。启用快速等待时，首次登记后给短作业一秒交回结果。"""
        policy(replay)
        with self.lease.write() as db:
            row = self._open(db, key, ["job", name, args, replay])
            if row and row["state"] == "done":
                return json.loads(row["value"])
            if not row:
                job = uuid.uuid4().hex
                db.execute(
                    "INSERT INTO jobs(id,turn,key,name,args,policy,state) VALUES(?,?,?,?,?,?,'ready')",
                    (job, self.id, key, name, pack(args), replay),
                )
                self.store.observe_job(db, job, "ready")
                db.execute(
                    "UPDATE steps SET state='waiting' WHERE turn=? AND key=?",
                    (self.id, key),
                )
                self.store.event(
                    db,
                    self.session_id,
                    "job.queued",
                    {"turn": self.id, "job": job, "key": key},
                )
            # 只在首次登记时等待。崩溃恢复时复用已有步骤，未结算的作业直接挂起。
            wait_briefly = row is None and fast_wait
            if not wait_briefly:
                self._park_for_job(db, key, name)
        if wait_briefly:
            # 先提交登记事务，让 Tool Worker 能立即领取。等待时不持有读连接或写锁。
            deadline = time.monotonic() + FAST_JOB_WAIT_SECONDS
            while time.monotonic() < deadline:
                with self.store.connection() as db:
                    self.lease.check(db)
                    state = db.execute(
                        "SELECT state FROM steps WHERE turn=? AND key=?", (self.id, key),
                    ).fetchone()[0]
                remaining = deadline - time.monotonic()
                if state != "waiting" or remaining <= 0:
                    break
                time.sleep(min(0.1, remaining))
            with self.lease.write() as db:
                # 与工具结算共用写事务边界。先结算就取结果，先挂起就由结算唤醒。
                row = db.execute("SELECT state,value FROM steps WHERE turn=? AND key=?",
                                 (self.id, key)).fetchone()
                if row["state"] == "done":
                    return json.loads(row["value"])
                if row["state"] == "failed":
                    raise RuntimeError(json.loads(row["value"]))
                self._park_for_job(db, key, name)
        raise Suspend()

    def spawn(self, key, prompt):
        """创建独立会话与首轮请求；父轮重放时取回原子会话 ID。"""
        with self.lease.write() as db:
            row = self._open(db, key, ["spawn", prompt])
            if row:
                return json.loads(row["value"])
            sid = uuid.uuid4().hex
            self.store.new_session(db, sid, self.session_id)
            self.store.new_turn(db, sid, prompt)
            self._done(db, key, sid)
            return sid

    def join(self, key, sid):
        """等待指定 Thread 的首轮结果；注册等待和检查结果共用一个写事务。"""
        with self.lease.write() as db:
            step = self._open(db, key, ["join", sid])
            if step and step["state"] == "done":
                return json.loads(step["value"])
            row = db.execute(
                "SELECT * FROM turns WHERE sid=? ORDER BY id LIMIT 1", (sid,)
            ).fetchone()
            if not row or sid == self.session_id:
                raise ValueError("无效的 Thread 依赖")
            if row["state"] == "failed":
                raise RuntimeError(row["error"])
            if row["state"] == "done":
                value = json.loads(row["output"])
                self._done(db, key, value)
                return value
            db.execute(
                "UPDATE turns SET state='waiting',wait_sid=? WHERE id=?", (sid, self.id)
            )
        raise Suspend()


def policy(value):
    if value not in ("safe", "never"):
        raise ValueError("replay 只接受 safe 或 never")


class ReviewJob(RuntimeError):
    """作业可能已产生副作用，需要人工核对后才能继续。"""


class Job:
    """提供稳定的作业 ID、最近一次进度及受认领代次保护的进度提交。"""

    def __init__(self, lease):
        self.lease = lease
        self.id = lease.row["id"]
        self.progress = json.loads(lease.row["progress"] or "null")

    def checkpoint(self, progress):
        with self.lease.write() as db:
            db.execute(
                "UPDATE jobs SET progress=? WHERE id=?", (pack(progress), self.id)
            )
            # 保存进度和发布事件共用作业租约。接管者会从该进度继续，已提交的段无需再发布。
            turn = self.lease.row["turn"]
            sid = db.execute("SELECT sid FROM turns WHERE id=?", (turn,)).fetchone()[0]
            self.lease.store.task_event(
                db, sid, turn, "task.progress", job_id=self.id, progress=progress
            )
        self.progress = progress


def finish_turn(ctx, value, error=None):
    with ctx.lease.write() as db:
        db.execute(
            "UPDATE turns SET state=?,output=?,error=? WHERE id=?",
            ("failed" if error else "done", pack(value), error, ctx.id),
        )
        ctx.store.event(
            db,
            ctx.session_id,
            "turn.failed" if error else "turn.done",
            {"turn": ctx.id, "error": error, "result": value, "completed_ns": time.time_ns()},
        )
        if error:
            # 只结算仍归本轮研判的入站消息。已经分派或重排到其他轮次的消息保留其决定。
            origin = db.execute("""UPDATE messages SET routing_state='review'
                                   WHERE router_turn=? AND routing_state='pending'
                                   RETURNING id,source,raw IS NOT NULL AS platform""", (ctx.id,)).fetchone()
            if origin:
                ctx.store.event(db, ctx.session_id, "message.review", {"trigger_id": origin["id"], "reason": "路由失败"})
                if origin["source"] == "feishu" and origin["platform"]:
                    ctx.store.event(db, ctx.session_id, "message.reply",
                                    {"trigger_id": origin["id"], "text": "这条消息路由失败，请重发或引用目标任务。"})
        # 最终结果与轮次状态一起提交，SSE 回放和故障接管都看到同一条结果。
        transferred = isinstance(value, dict) and value.get("handed_back")
        ctx.store.task_event(
            db, ctx.session_id, ctx.id, "task.failed" if error else "task.handed_back" if transferred else "task.succeeded",
            **({"error": error} if error else {"result": value}),
        )
        # 最后一次模型调用之后收到的普通插话进入后续轮次。飞书 /立即 专指原轮，错过时报告未执行。
        late = db.execute(
            "SELECT seq,body FROM inbox WHERE turn=? AND placement IS NULL ORDER BY seq",
            (ctx.id,),
        ).fetchall()
        for msg in late:
            body = json.loads(msg["body"])
            if isinstance(body, dict) and body.get("steer_now"):
                db.execute("UPDATE inbox SET placement='@missed' WHERE seq=?", (msg["seq"],))
                ctx.store.task_event(db, ctx.session_id, ctx.id, "message.steer_missed", trigger_id=body["trigger_id"])
                continue
            new = ctx.store.new_turn(db, ctx.session_id, body)
            db.execute(
                "UPDATE inbox SET turn=?,placement='@prompt' WHERE seq=?",
                (new, msg["seq"]),
            )
        db.execute(
            "UPDATE turns SET state='ready',wait_sid=NULL WHERE state='waiting' AND wait_sid=?",
            (ctx.session_id,),
        )

        # 暂停可能恰好撞上最后一次模型回复。已自然结束时不能留下阻塞未来消息的标记。
        if not ctx.store.queue_head(db, ctx.session_id):
            db.execute("DELETE FROM task_pauses WHERE sid=?", (ctx.session_id,))


def _finish_job(db, lease, result, error, state):
    row = lease.row
    # 作业结果和状态同事务结算，由认领代次保护。
    db.execute("UPDATE jobs SET state=?,result=?,error=? WHERE id=?", (state, pack(result), error, row["id"]))
    # 运行库保存可供模型处理的工具错误；看板用实际命令和工具结果标记步骤。
    failed = isinstance(result, dict) and (result.get("error") or result.get("timed_out") or result.get("exit_code"))
    observed = state
    if state == "done" and failed:
        # GitHub 的已知远端冲突仍可回执原消息，在看板单列为待核对。
        observed = "review" if result.get("review") is True else "failed"
    lease.store.observe_job(db, row["id"], observed)
    sid = db.execute("SELECT sid FROM turns WHERE id=?", (row["turn"],)).fetchone()[0]
    if not row["background"]:
        # 显式后台作业通过原 Job ID 查询。同步作业则把结果写回发起它的持久步骤。
        db.execute(
            "UPDATE steps SET state=?,value=? WHERE turn=? AND key=?",
            (state, pack(error or result), row["turn"], row["key"]),
        )
        # 快速等待中的原轮已持有 Agent 租约，正常结果只需落盘。结果未知时立即进入核对，
        # 让快速等待方失去轮次租约，由人工确认后再恢复。
        changed = db.execute(
            """UPDATE turns SET state=? WHERE id=?
               AND (state='waiting' OR (state='running' AND ?='review'))""",
            ("review" if state == "review" else "ready", row["turn"], state),
        ).rowcount
        if changed:
            lease.store.task_event(
                db, sid, row["turn"], "task.review" if state == "review" else "task.queued",
                job_id=row["id"],
            )
    lease.store.event(
        db, sid, "job.uncertain" if state == "review" else "job." + state,
        {"turn": row["turn"], "job": row["id"], "key": row["key"], "completed_ns": time.time_ns()},
    )


def finish_job(lease, result, error=None, *, review=False):
    with lease.write() as db:
        if lease.row["name"] == "bash" and not review:
            # 取消请求和结算竞争时，以同一事务内的作业记录为准。已产生的沙箱文件保留。
            cancellation = db.execute("SELECT error FROM jobs WHERE id=?", (lease.row["id"],)).fetchone()[0]
            if cancellation:
                result, error = None, cancellation
        _finish_job(db, lease, result, error, "review" if review else "failed" if error else "done")


def run_worker(
    store, run_turn=None, *, tools=None, lease_seconds=10, poll=0.1, once=False, queue="worker",
    wake=None,
):
    """一个进程运行一个角色。普通异常会写入持久记录；崩溃由租约到期接管。"""
    # 在领取工作前拒绝 NaN 和无穷大，否则新租约可能失效或永远无法由其他进程接管。
    if ((run_turn is None) == (tools is None) or not 0 < lease_seconds < float("inf")
            or not 0 < poll < float("inf") or queue not in ("worker", "router", "dream")):
        raise ValueError("必须指定一个角色，时间参数须为有限正数")
    table = "turns" if tools is None else "jobs"
    # 受管工作池从能够认领时开始计时，不把进程冷启动时间算进去。
    idle_since = time.monotonic()
    while True:
        # 先清除旧事件再查库。认领过程中到达的新通知会保留到 wait，避免空读和睡眠间丢失唤醒。
        if wake is not None:
            wake.clear()
        row = store.claim(table, lease_seconds, tuple(tools or ()), queue)
        if row:
            lease = Lease(store, table, row, lease_seconds)
            stop = threading.Event()
            heartbeat = threading.Thread(target=lease.renew, args=(stop,), daemon=True)
            heartbeat.start()
            try:
                if tools is None:
                    ctx = Turn(lease)
                    try:
                        result = run_turn(ctx)
                        finish_turn(ctx, result)
                    except PauseRequested:
                        # 原轮次重新排队，暂停标记阻止认领。若用户已点继续，ready 事件会再次唤醒池。
                        with lease.write() as db:
                            db.execute("UPDATE turns SET state='ready',until=0 WHERE id=?", (ctx.id,))
                    except (LostLease, Suspend):
                        raise
                    except Exception as exc:
                        finish_turn(ctx, None, f"{type(exc).__name__}: {exc}")
                else:
                    job = Job(lease)
                    try:
                        result = tools[row["name"]](job, json.loads(row["args"]))
                        finish_job(lease, result)
                    except LostLease:
                        raise
                    except ReviewJob as exc:
                        finish_job(lease, None, str(exc), review=True)
                    except Exception as exc:
                        finish_job(lease, None, f"{type(exc).__name__}: {exc}")
            except (Suspend, LostLease):
                pass
            finally:
                stop.set()
                heartbeat.join()
                if store.slot:
                    store.release_slot()
                # 包括挂起、正常结束和租约失效，均从本次离开执行函数后重新计算连续空闲时间。
                idle_since = time.monotonic()
        if once:
            return bool(row)
        if not row:
            # 先在事务内尝试认领，只有确实没有拿到工作才主动返回。父进程不会按旧快照杀忙碌进程。
            if wake is not None:
                remaining = IDLE_SECONDS - (time.monotonic() - idle_since)
                if remaining <= 0:
                    return
                wake.wait(remaining)
            else:
                # 独立运行的 Worker 和常驻 Router 使用各自的原队列，没有监督器的派工管道。
                time.sleep(poll)
