"""E2B Bash 作业和工具进程中的固定文本统计。"""

import json
import logging
import math
import os
import shutil
import threading
from pathlib import Path

from .runtime import ReviewJob
from .store import LostLease
from .workspace_sync import path_kind, publish_workspace, session_directory, workspace_lock, write_snapshot


REQUEST_TIMEOUT = 15
GUEST = Path(__file__).with_name("sandbox_guest.py")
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


def destroy(kill, *args, **options):
    """清理接口不可用时，沙箱本身的有限寿命仍会回收实例。"""
    try:
        kill(*args, request_timeout=5, **options)
    except Exception as exc:
        LOGGER.warning("E2B 沙箱销毁请求失败（%s）", type(exc).__name__)


def stop_shell(store, job_id):
    """按已保存的远端身份取消，尚未创建沙箱的作业无需访问 E2B。"""
    with store.connection() as db:
        row = db.execute("SELECT progress FROM jobs WHERE id=? AND name='bash'", (job_id,)).fetchone()
    progress = json.loads(row["progress"] or "{}") if row else {}
    if sandbox_id := progress.get("sandbox_id"):
        key = os.environ.get("E2B_API_KEY", "").strip()
        if key:
            from e2b import Sandbox

            destroy(Sandbox.kill, sandbox_id, api_key=key)


def watch_lease(job, sandbox, stopped):
    """远端请求在阻塞时，独立观察取消或租约失效并停止该实例。"""
    while not stopped.wait(0.25):
        try:
            with job.lease.store.connection() as db:
                job.lease.check(db)
        except LostLease:
            destroy(sandbox.kill)
            return


def collect_result(stdout):
    """只有可信入口产生的完整结构化结果可以驱动文件提交。"""
    result = json.loads(stdout)
    if not isinstance(result, dict):
        raise ValueError("E2B 返回了无效的命令结果")
    if isinstance(result.get("error"), str):
        return result
    fields = {"exit_code": int, "timed_out": bool, "stdout": str, "stderr": str}
    if any(type(result.get(name)) is not kind for name, kind in fields.items()):
        raise ValueError("E2B 返回了无效的命令结果")
    return result


def run_shell(job, args):
    """执行一次 Bash 作业；未知结果保留原沙箱身份和本机暂存目录。"""
    key = require_e2b_key()
    from e2b import Sandbox

    store = job.lease.store
    with store.connection() as db:
        sid = db.execute("SELECT sid FROM turns WHERE id=?", (job.lease.row["turn"],)).fetchone()[0]
    # 工作区由本机持久记录的 Session 决定，不接受工具携带的任意宿主目录。
    workspace = session_directory(store.path, sid)
    staging_root = Path(store.path).parent / "sandbox-jobs"
    staging_root.mkdir(exist_ok=True)
    if path_kind(staging_root) != "dir":
        raise ValueError("sandbox-jobs 必须是本机目录")
    stage = staging_root / job.id
    stage.mkdir()
    progress = {"phase": "snapshot", "artifacts": f"sandbox-jobs/{job.id}"}
    retain = False
    dispatched = False
    sandbox = None
    watcher = None
    stopped = threading.Event()
    try:
        job.checkpoint(progress.copy())
        with workspace_lock(workspace, job.lease):
            write_snapshot(workspace, stage / "input.zip")
        progress["phase"] = "create"
        job.checkpoint(progress.copy())

        seconds = math.ceil(args["timeout_ms"] / 1000)
        try:
            # 创建幂等键只覆盖创建请求。Shell 始终只派发一次。
            sandbox = Sandbox.create(
                template="base", api_key=key, idempotency_key=job.id,
                allow_internet_access=False, network={"allow_public_traffic": False},
                timeout=seconds + 120, request_timeout=REQUEST_TIMEOUT,
            )
            progress.update(phase="upload", sandbox_id=sandbox.sandbox_id)
            job.checkpoint(progress.copy())
            watcher = threading.Thread(target=watch_lease, args=(job, sandbox, stopped), daemon=True)
            watcher.start()
            remote = {"user": "root", "request_timeout": REQUEST_TIMEOUT}
            sandbox.files.write("/root/superagent-guest.py", GUEST.read_bytes(), **remote)
            payload = {name: args[name] for name in ("cwd", "command", "timeout_ms")}
            sandbox.files.write("/root/superagent-parameters.json", json.dumps(payload), **remote)
            with (stage / "input.zip").open("rb") as source:
                sandbox.files.write("/root/superagent-input.zip", source, **remote)
        except LostLease:
            raise
        except Exception as exc:
            raise RuntimeError(f"E2B 沙箱准备失败（{type(exc).__name__}）") from None

        progress["phase"] = "starting"
        job.checkpoint(progress.copy())
        dispatched = True
        process = sandbox.commands.run(
            "python3 -I -B /root/superagent-guest.py", user="root", background=True,
            timeout=seconds + 60, request_timeout=seconds + 75,
        )
        progress.update(phase="running", pid=process.pid)
        job.checkpoint(progress.copy())
        result = collect_result(process.wait().stdout)
        if "error" in result:
            # 可信入口确认拒绝初始化或输出。该协议结果无需本机核对。
            dispatched = False
            raise RuntimeError(result["error"])

        progress["phase"] = "download"
        job.checkpoint(progress.copy())
        # 下载断开时人工核对可以保留已收到的字节。只有流正常关闭并刷盘后才发布完整归档名。
        partial = stage / "output.zip.part"
        with sandbox.files.read("/root/superagent-output.zip", format="stream", **remote) as source:
            with partial.open("xb") as target:
                for chunk in source:
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
        partial.replace(stage / "output.zip")
        progress["phase"] = "publish"
        job.checkpoint(progress.copy())
        # 输出暂存完成即可释放云端资源，跨进程锁只影响本机提交。
        destroy(sandbox.kill)
        sandbox = None
        publish_workspace(job, workspace, stage, result)
        return result
    except LostLease:
        retain = dispatched
        raise
    except Exception as exc:
        if not dispatched:
            raise
        retain = True
        # 远端异常只记录类型，避免提供方错误把鉴权头写入聊天记录。
        detail = str(exc) if progress["phase"] == "publish" else type(exc).__name__
        raise ReviewJob(f"E2B 作业需要核对（{progress['phase']}）：{detail}。产物：{stage}") from None
    finally:
        stopped.set()
        if sandbox is not None:
            destroy(sandbox.kill)
        if watcher is not None:
            watcher.join(timeout=6)
        if not retain:
            shutil.rmtree(stage, ignore_errors=True)


TOOLS = {"analyze_text": analyze_text, "bash": run_shell}
