"""本机进程监督。队列提交事件唤醒工作池，空闲进程可全部退出。"""

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

from .store import Store


POOL_LIMITS = {"agent": 6, "tool": 8}


@dataclass
class Slot:
    name: str
    command: list[str]
    process: subprocess.Popen | None = None
    started_at: float = 0
    start_after: float = 0
    delay: float = 0.25

    def restart_later(self, store, now):
        """单个进程启动失败或异常退出时仅重试该槽位，不影响其他正在工作的进程。"""
        with store.transaction() as db:
            db.execute("""UPDATE process_slots SET state='restarting',pid=NULL,started=NULL,
                          changed=?,turn_id=NULL,job_id=NULL WHERE name=?""", (time.time(), self.name))
        # 长期稳定运行后恢复最小延迟，连续失败则退避到最多 5 秒。
        if now - self.started_at >= 10:
            self.delay = 0.25
        self.start_after = now + self.delay
        self.delay = min(self.delay * 2, 5)

    def launch(self, store, now):
        """常驻和弹性进程共用角色权限，先登记再启动，防止覆盖子进程上报的真实 PID。"""
        environment = os.environ.copy()
        environment["SUPERAGENT_SLOT"] = self.name
        if not self.name.startswith("agent-") and self.name not in ("router-agent", "dream"):
            environment.pop("DEEPSEEK_API_KEY", None)
        # 飞书凭证只交给适配器。沙箱由本机登录的 sbx 管理，无需分发云端密钥。
        if self.name != "feishu":
            environment.pop("FEISHU_APP_ID", None)
            environment.pop("FEISHU_APP_SECRET", None)
        with store.transaction() as db:
            stamp = time.time()
            db.execute("""INSERT OR REPLACE INTO process_slots(name,state,started,changed)
                          VALUES(?,'starting',?,?)""", (self.name, stamp, stamp))
        self.started_at = now
        try:
            self.process = subprocess.Popen(
                self.command, stdin=subprocess.PIPE, env=environment,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                start_new_session=os.name != "nt",
            )
        except OSError as exc:
            print(f"[{self.name}] 启动失败（{type(exc).__name__}），稍后重试", flush=True)
            self.restart_later(store, now)
            return
        print(f"[{self.name}] 已启动 PID {self.process.pid}", flush=True)


def watch_parent():
    """每条管道有一个读线程。普通字节表示重新认领，EOF 表示父进程退出。"""
    wake = threading.Event()

    def stop_at_eof():
        # 直接等待管道文件描述符。后台线程若持有 BufferedReader 的锁，空闲进程正常返回时
        # 解释器关闭 stdin 会发生锁冲突，导致退出码异常，监督器又把已经回收的进程拉起。
        while os.read(sys.stdin.fileno(), 1):
            wake.set()
        # 包括重启无响应进程在内，都依靠 SQLite 租约接管正在执行的工作。
        os._exit(0)

    threading.Thread(target=stop_at_eof, daemon=True).start()
    return wake


def demo_slots(db, port, lease, *, feishu=False, env_file=".env"):
    # API 进程只用路径读取或保存看板配置；模型密钥仍按既有规则分发。
    roles = (
        ("router", "api", ["--port", str(port)]),
        ("router-agent", "router-agent", []),
        ("dream", "dream", []),
    )
    if feishu:
        roles += (("feishu", "feishu", []),)
        # 单独轮询绑定仓库，不占用模型池，也不向监听器分发飞书或模型密钥。
        # 即使启动时没有绑定，也要能在保存第一条绑定后自动开始扫描。
        roles += (("pr-watch", "pr-watch", []),)

    def command(role, options):
        return [sys.executable, "-m", "superagent_runtime.cli", role, "--db", db,
                "--lease", str(lease), "--env-file", os.fspath(env_file), "--supervised", *options]

    # 工作池启动命令独立于活跃进程，最后一个 Worker 回收后仍能重新创建。
    services = [Slot(name, command(role, options)) for name, role, options in roles]
    templates = {"agent": command("agent", ["--app", "superagent_runtime.chat_agent"]),
                 "tool": command("tool", ["--app", "superagent_runtime.sandbox_tool"])}
    return services, templates


def pool_status(db, now, *, scheduling=False):
    """启动器与看板使用同一口径。只统计可并行领取的工作，跳过需人工核对的过期作业。"""
    from .sandbox_tool import TOOLS

    pools = {}
    for pool, maximum in POOL_LIMITS.items():
        rows = db.execute("SELECT name,state FROM process_slots WHERE name GLOB ?", (pool + "-*",)).fetchall()
        if pool == "agent":
            query, params = Store.candidates("turns", now)
        else:
            query, params = Store.candidates("jobs", now, tuple(TOOLS))
            # 失联的不可重放作业需要 Tool 先将其转入 review，但不算看板上的可执行任务。
            if not scheduling:
                query += " AND NOT (j.state='running' AND j.policy='never')"
        pools[pool] = {
            "min": 0, "max": maximum, "total": len(rows),
            "busy": sum(r["state"] == "busy" for r in rows),
            "idle": sum(r["state"] == "idle" for r in rows),
            "queued": db.execute("SELECT count(*) " + query, params).fetchone()[0],
        }
        if scheduling:
            pools[pool]["available"] = [r["name"] for r in rows if r["state"] == "idle"]
    return pools


def dispatch(slots, templates, pools):
    """先通知已就绪的空闲进程，剩余需求扣除冷启动和退避中的进程，避免重复扩容。"""
    for pool, status in pools.items():
        if not status["queued"]:
            continue
        active = {s.name: s for s in slots if s.name.startswith(pool + "-")}
        for name in status["available"][:status["queued"]]:
            # 管道消息只表示「请重新认领」，不指定任务。若恰逢进程退出，由退出事件再查队列。
            process = active[name].process
            try:
                os.write(process.stdin.fileno(), b"1")
            except OSError:
                continue
        needed = status["queued"] - (len(active) - status["busy"])
        if needed <= 0:
            continue
        free = [f"{pool}-{i}" for i in range(1, status["max"] + 1) if f"{pool}-{i}" not in active]
        for name in free[:needed]:
            slots.append(Slot(name, templates[pool].copy()))
            print(f"[{pool}] 有 {status['queued']} 项可认领，按需启动 {name}", flush=True)


def schedule(store, slots, templates):
    """先确认已收到的通知，再取同一快照。此后提交的新工作会再次置位，无须在派工时持有写锁。"""
    with store.connection() as db:
        db.execute("UPDATE queue_wakeup SET pending=0 WHERE pending=1")
        db.execute("BEGIN")
        now = time.time()
        pools = pool_status(db, now, scheduling=True)
        # 租约到期无需业务进程再次提交事件。按最近的到期时间重新判断，续过租的任务不会重复认领。
        deadline = db.execute("""
            SELECT min(until) FROM (
                SELECT t.until FROM turns t JOIN sessions s ON s.id=t.sid
                WHERE s.role='worker' AND t.state='running' AND t.until>?
                UNION ALL SELECT until FROM jobs WHERE state='running' AND until>?
            )""", (now, now)).fetchone()[0]
    dispatch(slots, templates, pools)
    return deadline or float("inf")


def supervise(store, slots, templates):
    """进程存活检查和看板心跳独立于派工。只有队列事件、启动恢复、租约到期或子进程退出才调度。"""
    stopping = False

    def request_stop(_signal, _frame):
        nonlocal stopping
        stopping = True

    # 每个数据库的监督器使用独立的回环地址端口，队列数据和执行权限始终只由 SQLite 提供。
    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    listener.bind(("127.0.0.1", 0))
    listener.settimeout(0.1)
    handlers = {number: signal.signal(number, request_stop) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        # 看板只显示本次 demo 的进程。父进程的更新时间用于识别意外退出遗留的旧记录。
        with store.transaction() as db:
            db.execute("DELETE FROM process_slots")
            now = time.time()
            db.execute("""INSERT INTO process_slots(name,pid,state,started,changed)
                          VALUES('supervisor',?,'running',?,?)""", (os.getpid(), now, now))
            db.execute("INSERT OR REPLACE INTO queue_wakeup VALUES(1,?,0)", (listener.getsockname()[1],))
        # 启动时主动恢复停机期间提交的工作。之后没有事件就不查询任务和作业队列。
        reschedule = True
        heartbeat = time.monotonic() + 1
        deadline = float("inf")
        while not stopping:
            now = time.monotonic()
            if now >= heartbeat:
                with store.connection() as db:
                    # 心跳只核对尚未确认的单行标记，覆盖提交后进程意外退出、未能发出数据报的窗口。
                    pending = db.execute("""UPDATE process_slots SET changed=? WHERE name='supervisor'
                                            RETURNING (SELECT pending FROM queue_wakeup)""",
                                         (time.time(),)).fetchone()[0]
                    reschedule |= bool(pending)
                heartbeat = now + 1
            if reschedule or time.time() >= deadline:
                deadline = schedule(store, slots, templates)
                reschedule = False
            for slot in slots.copy():
                if stopping:
                    break
                if slot.process is not None:
                    code = slot.process.poll()
                    if code is None:
                        continue
                    print(f"[{slot.name}] 已退出（{code}）", flush=True)
                    slot.process.stdin.close()
                    slot.process = None
                    reschedule = True
                    if code == 0 and slot.name.partition("-")[0] in POOL_LIMITS:
                        # 包括编号 1 在内，所有池内进程都允许正常退出。退出和入队竞争时立即重算。
                        slots.remove(slot)
                        with store.transaction() as db:
                            db.execute("DELETE FROM process_slots WHERE name=?", (slot.name,))
                        continue
                    slot.restart_later(store, now)
                if now >= slot.start_after:
                    slot.launch(store, now)
            if not reschedule and not stopping:
                # 收到本机通知立即返回。超时只为检查子进程和维护心跳，不触发定时扩容。
                try:
                    # Windows 对大于接收缓冲区的数据报会抛错，完整读取后只接受规定的单字节提示。
                    reschedule = listener.recv(65535) == b"1"
                except TimeoutError:
                    pass
    finally:
        listener.close()
        processes = [slot.process for slot in slots if slot.process is not None]
        for process in processes:
            process.stdin.close()  # 先同时通知所有子进程，避免等待期间继续认领。
        deadline = time.monotonic() + 3
        for process in processes:
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for number, handler in handlers.items():
            signal.signal(number, handler)
        with store.transaction() as db:
            db.execute("DELETE FROM queue_wakeup")
            db.execute("DELETE FROM process_slots")
