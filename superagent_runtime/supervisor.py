"""演示进程的固定槽位和异常退出后的自动拉起。"""

import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass


@dataclass
class Slot:
    name: str
    command: list[str]
    process: subprocess.Popen | None = None
    started_at: float = 0
    start_after: float = 0
    delay: float = 0.25


def watch_parent():
    """父进程持有专用 stdin 管道。父进程突然退出时，子进程也停止认领。"""
    def stop_at_eof():
        sys.stdin.buffer.read(1)
        # 包括重启无响应进程在内，都依靠 SQLite 租约接管正在执行的工作。
        os._exit(0)

    threading.Thread(target=stop_at_eof, daemon=True).start()


def demo_slots(db, port, lease, *, feishu=False, env_file=".env"):
    # API 进程只用路径读取或保存看板配置；模型密钥仍按既有规则分发。
    roles = (
        ("router", "api", ["--port", str(port), "--env-file", os.fspath(env_file)]),
        ("router-agent", "router-agent", []),
        ("agent-1", "agent", ["--app", "superagent_runtime.chat_agent"]),
        ("agent-2", "agent", ["--app", "superagent_runtime.chat_agent"]),
        ("tool-1", "tool", ["--app", "superagent_runtime.sandbox_tool"]),
        ("tool-2", "tool", ["--app", "superagent_runtime.sandbox_tool"]),
        ("dream", "dream", []),
    )
    if feishu:
        roles += (("feishu", "feishu", []),)
    return [
        Slot(name, [sys.executable, "-m", "superagent_runtime.cli", role, "--db", db,
                    "--lease", str(lease), "--supervised", *options])
        for name, role, options in roles
    ]


def supervise(slots):
    """每个槽位只启动一个子进程。先停止拉起循环，再结束所有活跃子进程。"""
    stopping = False

    def request_stop(_signal, _frame):
        nonlocal stopping
        stopping = True

    handlers = {number: signal.signal(number, request_stop) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        while not stopping:
            now = time.monotonic()
            for slot in slots:
                if stopping:
                    break
                if slot.process is not None:
                    code = slot.process.poll()
                    if code is None:
                        continue
                    print(f"[{slot.name}] 已退出（{code}）", flush=True)
                    slot.process.stdin.close()
                    slot.process = None
                    # 长期稳定运行后恢复最小延迟，连续退出则退避到最多 5 秒。
                    if now - slot.started_at >= 10:
                        slot.delay = 0.25
                    slot.start_after = now + slot.delay
                    slot.delay = min(slot.delay * 2, 5)
                if now >= slot.start_after:
                    environment = os.environ.copy()
                    if not slot.name.startswith("agent-") and slot.name not in ("router-agent", "dream"):
                        environment.pop("DEEPSEEK_API_KEY", None)
                    # Router 和 Worker 只操作队列。E2B 凭证只交给实际访问沙箱的工具进程。
                    if not slot.name.startswith("tool-"):
                        environment.pop("E2B_API_KEY", None)
                    if slot.name != "feishu":
                        environment.pop("FEISHU_APP_ID", None)
                        environment.pop("FEISHU_APP_SECRET", None)
                    slot.process = subprocess.Popen(
                        slot.command, stdin=subprocess.PIPE, env=environment,
                        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                        start_new_session=os.name != "nt",
                    )
                    slot.started_at = now
                    print(f"[{slot.name}] 已启动 PID {slot.process.pid}", flush=True)
            time.sleep(0.1)
    finally:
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
