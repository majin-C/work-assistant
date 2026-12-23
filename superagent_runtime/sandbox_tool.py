"""工具进程管理每个 Session 的本地 Docker Sandboxes 虚拟机，并在本机统计消息原文。"""

import base64
import json
import logging
import math
import threading
from pathlib import Path

from .builtin_tools import IMAGE_BYTES, TEXT_BYTES, format_image, page_text
from .github_delivery import STAGES, run_github_job
from .pr_review import run_pr_job
from .runtime import ReviewJob
from .review_snapshot import review_snapshot
from .docker_sandbox import execute, workspace_sandbox
from .sandbox_guest import CANCEL_DIR
from .store import LostLease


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


def guest(name, operation, payload, timeout):
    """只把受信 Python 入口放到命令行。用户的命令、路径和非 ASCII 数据由标准输入传输。"""
    response = execute(name, "/usr/bin/python3", "-I", "-B", "-c", GUEST, operation,
                       data=json.dumps(payload).encode(), root=operation == "bash", timeout=timeout)
    return json.loads(response)


def cancellation_requested(job):
    """读取该认领代次的取消请求。命令结算前作业仍持有同一 Workspace 的队首。"""
    with job.lease.store.connection() as db:
        job.lease.check(db)
        return db.execute("SELECT error FROM jobs WHERE id=?", (job.id,)).fetchone()[0] is not None


def request_cancel(sandbox, job_id):
    """根用户写入单作业取消标记。发送失败时允许仍持有该命令的工具进程重试。"""
    try:
        execute(sandbox, "/usr/bin/touch", "--", (CANCEL_DIR / job_id).as_posix(), root=True, cwd="/", timeout=10)
        return True
    except Exception as exc:
        LOGGER.warning("本地沙箱作业取消信号未确认（%s）", type(exc).__name__)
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


def run_tests(job, args):
    """内部作业固定使用只读模式，模型不能指定运行身份、路径或切回普通 Bash。"""
    return run_shell(job, {"command": args["command"], "cwd": ".", "timeout_ms": 300_000,
                           "read_only": True})


def run_shell(job, args):
    """Bash 的副作用留在虚拟机工作区，结果未知时暂停该队列等待核对。"""
    if cancellation_requested(job):
        return None
    seconds = math.ceil(args["timeout_ms"] / 1000)
    sandbox = workspace_sandbox(job)
    if cancellation_requested(job):
        return None
    progress = {"phase": "starting", "sandbox_id": sandbox}
    job.checkpoint(progress)
    stopped = threading.Event()
    watcher = threading.Thread(target=watch_cancel, args=(job, sandbox, stopped), daemon=True)
    watcher.start()
    try:
        # sbx exec 等待客体结束；取消线程用另一个 exec 发送当前 Job 专属的停止信号。
        # 命令的实际时间预算由客体计时，外层还要给已停止的虚拟机留出启动时间。
        job.checkpoint({**progress, "phase": "running"})
        result = guest(sandbox, "bash", {**args, "job_id": job.id}, seconds + 90)
        fields = {"exit_code": int, "timed_out": bool, "stdout": str, "stderr": str}
        if not isinstance(result, dict) or (
            not isinstance(result.get("error"), str)
            and any(type(result.get(name)) is not kind for name, kind in fields.items())
        ):
            raise ValueError("本地沙箱返回了无效的作业结果")
    except LostLease:
        # 失去执行权后及时终止原作业，取消信号只影响此 Job ID。
        request_cancel(sandbox, job.id)
        raise
    except Exception as exc:
        raise ReviewJob(f"本地沙箱作业结果未知，请核对沙箱 {sandbox}（{type(exc).__name__}）") from None
    finally:
        stopped.set()
        watcher.join()
    if "error" in result:
        raise RuntimeError(result["error"])
    return result


def workspace_file(job, file_path, limit):
    """在同一个沙箱解析并读取业务文件，文件字节仅用于构造这次工具响应。"""
    sandbox = workspace_sandbox(job)
    try:
        reply = guest(sandbox, "read", {"file_path": file_path, "limit": limit}, 90)
        if "error" in reply:
            raise ValueError(reply["error"])
        return base64.b64decode(reply["content"], validate=True)
    except (KeyError, TypeError, RuntimeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"本地沙箱文件读取失败（{type(exc).__name__}）") from None


def read_text(job, args):
    """读取沙箱内的文件，并在本机按统一游标格式分页。"""
    try:
        content = workspace_file(job, args["file_path"], TEXT_BYTES)
        return page_text(content, **args)
    except (ValueError, OSError, RuntimeError) as exc:
        return {"error": str(exc)}


def read_image(job, args):
    """读取沙箱内的图片，缩放只在本机内存中执行。"""
    try:
        content = workspace_file(job, args["file_path"], IMAGE_BYTES)
        return format_image(content, args["file_path"])
    except (ValueError, OSError, RuntimeError) as exc:
        return {"error": str(exc)}


# GitHub Job 由 Worker 的持久步骤安排，模型工具表不会直接暴露这些宿主操作。
TOOLS = {"pr_prepare": run_pr_job, "pr_verify": run_pr_job, "pr_push": run_pr_job,
         "review_snapshot": review_snapshot,
         "run_tests": run_tests, "analyze_text": analyze_text, "bash": run_shell, "read": read_text, "read_image": read_image,
         **dict.fromkeys(STAGES, run_github_job)}
