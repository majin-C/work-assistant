"""工具进程管理每个 Workspace 的 E2B 执行环境，并在本机统计消息原文。"""

import json
import logging
import math
import os
import shlex
import threading
from pathlib import Path

from .builtin_tools import IMAGE_BYTES, TEXT_BYTES, format_image, page_text
from .github_delivery import STAGES, run_github_job
from .runtime import ReviewJob
from .sandbox_guest import CANCEL_DIR, USER
from .store import LostLease


REQUEST_TIMEOUT = 30
PAUSE_GRACE_SECONDS = 120
GUEST = Path(__file__).with_name("sandbox_guest.py").read_text(encoding="utf-8")
LOGGER = logging.getLogger(__name__)


def count_segment(segment):
    """只统计非空行，中文和 Unicode 分隔符遵循 Python 的分行规则。"""
    return sum(bool(line.strip()) for line in segment.splitlines())


def analyze_text(job, args):
    """累计结果逐段落盘，失联接管时从未提交的第一段继续。"""
    segments = args["segments"]
    progress = job.progress or {"completed_segments": 0, "non_empty_lines": 0}
    for index in range(progress["completed_segments"], len(segments)):
        progress = {
            "completed_segments": index + 1,
            "non_empty_lines": progress["non_empty_lines"] + count_segment(segments[index]),
        }
        job.checkpoint(progress)
    return progress


def require_e2b_key():
    key = os.environ.get("E2B_API_KEY", "").strip()
    if not key:
        raise RuntimeError("请先设置 E2B_API_KEY")
    return key


def workspace_sandbox(job, active_seconds):
    """通过 SQLite 中的 Session 绑定连接同一个沙箱，首次访问才创建。"""
    key = require_e2b_key()
    from e2b import Sandbox

    with job.lease.store.connection() as db:
        job.lease.check(db)
        sid = db.execute("SELECT sid FROM turns WHERE id=?", (job.lease.row["turn"],)).fetchone()[0]
        binding = db.execute("SELECT sandbox_id,initialized FROM workspace_sandboxes WHERE sid=?", (sid,)).fetchone()

    # 空闲时由服务端自动暂停。每次连接把期限延到长于本次操作，工作区文件仍在同一块远端磁盘上。
    options = {"api_key": key, "request_timeout": REQUEST_TIMEOUT, "timeout": active_seconds + PAUSE_GRACE_SECONDS}
    try:
        if binding:
            sandbox = Sandbox.connect(binding["sandbox_id"], **options)
        else:
            # 创建响应丢失时用相同幂等键重取。先保存身份，再执行可重试的初始化。
            sandbox = Sandbox.create(
                template="base", idempotency_key=sid, metadata={"workspace_id": sid},
                allow_internet_access=False, network={"allow_public_traffic": False},
                lifecycle={"on_timeout": "pause"}, **options,
            )
            with job.lease.write() as db:
                db.execute("INSERT INTO workspace_sandboxes(sid,sandbox_id) VALUES(?,?)", (sid, sandbox.sandbox_id))
        if not binding or not binding["initialized"]:
            # 初始化中断时仍重连原 ID。已有文件留在原处，目录初始化不会重写文件内容。
            sandbox.commands.run(
                f"(id -u {USER} >/dev/null 2>&1 || useradd --create-home --shell /bin/bash {USER})"
                f" && install -d -m 0750 -o {USER} -g {USER} /workspace"
                f" && install -d -m 0700 {CANCEL_DIR.as_posix()}",
                user="root", timeout=30, request_timeout=REQUEST_TIMEOUT,
            )
            with job.lease.write() as db:
                db.execute("UPDATE workspace_sandboxes SET initialized=1 WHERE sid=?", (sid,))
        return sandbox
    except LostLease:
        raise
    except Exception as exc:
        # 已绑定的远端文件是唯一副本。连接出错时留下原身份供重试，避免创建空白替代环境。
        action = f"连接现有沙箱 {binding['sandbox_id']}" if binding else "创建 Workspace 沙箱"
        raise RuntimeError(f"E2B {action}失败（{type(exc).__name__}）") from None


def guest_command(operation, payload):
    """命令和路径只作为 Python 参数传入受信入口，不由宿主拼进 Bash 程序。"""
    return shlex.join(["python3", "-I", "-B", "-c", GUEST, operation, json.dumps(payload)])


def cancellation_requested(job):
    """读取该认领代次的取消请求。命令结算前作业仍持有同一 Workspace 的队首。"""
    with job.lease.store.connection() as db:
        job.lease.check(db)
        return db.execute("SELECT error FROM jobs WHERE id=?", (job.id,)).fetchone()[0] is not None


def request_cancel(sandbox, job_id):
    """根用户写入单作业取消标记。发送失败时允许仍持有该命令的工具进程重试。"""
    try:
        sandbox.files.write((CANCEL_DIR / job_id).as_posix(), "cancel", user="root", request_timeout=5)
        return True
    except Exception as exc:
        LOGGER.warning("E2B 作业取消信号未确认（%s）", type(exc).__name__)
        return False


def watch_cancel(job, sandbox, stopped):
    """仅向对应作业发送取消信号，等受信入口清理进程后释放工作区队列。"""
    while not stopped.wait(0.25):
        try:
            cancelled = cancellation_requested(job)
        except LostLease:
            cancelled = True
        if cancelled:
            if request_cancel(sandbox, job.id) or stopped.wait(1):
                return


def run_shell(job, args):
    """Bash 的远端副作用直接留在 Workspace，结果未知时暂停该队列等待核对。"""
    if cancellation_requested(job):
        return None
    seconds = math.ceil(args["timeout_ms"] / 1000)
    sandbox = workspace_sandbox(job, seconds + 60)
    if cancellation_requested(job):
        return None
    progress = {"phase": "starting", "sandbox_id": sandbox.sandbox_id}
    job.checkpoint(progress)
    stopped = threading.Event()
    watcher = threading.Thread(target=watch_cancel, args=(job, sandbox, stopped), daemon=True)
    watcher.start()
    try:
        command = guest_command("bash", {**args, "job_id": job.id})
        process = sandbox.commands.run(
            command, user="root", background=True, timeout=seconds + 45, request_timeout=seconds + 60,
        )
        job.checkpoint({**progress, "phase": "running", "pid": process.pid})
        result = json.loads(process.wait().stdout)
        fields = {"exit_code": int, "timed_out": bool, "stdout": str, "stderr": str}
        if not isinstance(result, dict) or (
            not isinstance(result.get("error"), str)
            and any(type(result.get(name)) is not kind for name, kind in fields.items())
        ):
            raise ValueError("E2B 返回了无效的作业结果")
    except LostLease:
        # 派发成功但还未来得及保存 PID 时也能终止原作业，取消信号只影响此 Job ID。
        request_cancel(sandbox, job.id)
        raise
    except Exception as exc:
        raise ReviewJob(f"E2B 作业结果未知，请核对沙箱 {sandbox.sandbox_id}（{type(exc).__name__}）") from None
    finally:
        stopped.set()
        watcher.join()
    if "error" in result:
        raise RuntimeError(result["error"])
    return result


def workspace_file(job, file_path, limit):
    """在同一个沙箱解析并读取业务文件，文件字节仅用于构造这次工具响应。"""
    sandbox = workspace_sandbox(job, REQUEST_TIMEOUT * 2)
    try:
        response = sandbox.commands.run(
            guest_command("inspect", {"file_path": file_path, "limit": limit}),
            user="root", timeout=10, request_timeout=REQUEST_TIMEOUT,
        )
        inspected = json.loads(response.stdout)
        if "error" in inspected:
            raise ValueError(inspected["error"])
        return sandbox.files.read(inspected["path"], format="bytes", user=USER, request_timeout=REQUEST_TIMEOUT)
    except ValueError:
        raise
    except Exception as exc:
        raise RuntimeError(f"E2B 文件读取失败（{type(exc).__name__}）") from None


def read_text(job, args):
    """读取真实远端文件，并在本机按统一游标格式分页。"""
    try:
        content = workspace_file(job, args["file_path"], TEXT_BYTES)
        return page_text(content, **args)
    except (ValueError, OSError, RuntimeError) as exc:
        return {"error": str(exc)}


def read_image(job, args):
    """读取真实远端图片，缩放只在本机内存中执行。"""
    try:
        content = workspace_file(job, args["file_path"], IMAGE_BYTES)
        return format_image(content, args["file_path"])
    except (ValueError, OSError, RuntimeError) as exc:
        return {"error": str(exc)}


# GitHub Job 由 Worker 的持久步骤安排，模型工具表不会直接暴露这些宿主操作。
TOOLS = {"analyze_text": analyze_text, "bash": run_shell, "read": read_text, "read_image": read_image,
         **dict.fromkeys(STAGES, run_github_job)}
