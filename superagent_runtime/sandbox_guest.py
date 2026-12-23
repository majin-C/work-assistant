"""Docker Sandboxes 虚拟机中的受信入口，校验工作区路径并以受限用户执行单个 Bash Job。"""

import base64
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path


WORKSPACE = Path("/workspace")
CANCEL_DIR = Path("/root/superagent-cancel")
USER = "superagent-job"
OUTPUT_CHARS = 64_000


def workspace_path(value):
    """使用 Linux 路径规则，解析符号链接后仍须留在当前工作区。"""
    raw = Path(value)
    if ".." in raw.parts:
        raise ValueError("路径必须位于当前沙箱工作区")
    path = (WORKSPACE / raw).resolve()
    if not path.is_relative_to(WORKSPACE):
        raise ValueError("路径必须位于当前沙箱工作区")
    return path


def inspect_file(payload):
    """读取前确认真实路径和文件类型，文本与图片共用同一大小限制检查。"""
    path = workspace_path(payload["file_path"])
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("只能读取工作区里的普通文件")
    if info.st_size > payload["limit"]:
        raise ValueError("文件超过工具大小上限")
    return {"path": path.as_posix()}


def collect_output(pipe, tail):
    """持续排空管道，只保留足够恢复 UTF-8 文本尾部的字节。"""
    with pipe:
        for chunk in iter(lambda: pipe.read1(65_536), b""):
            tail.extend(chunk)
            del tail[:-4 * OUTPUT_CHARS]


def stop_user_processes(uid):
    """同一沙箱一次只运行一个作业。收尾时结束该作业用户的子进程。"""
    deadline = time.monotonic() + 3
    while True:
        active = False
        for process in Path("/proc").iterdir():
            if not process.name.isdecimal():
                continue
            try:
                status = (process / "status").read_text(errors="replace").splitlines()
                fields = dict(line.split(":", 1) for line in status if line.startswith(("Uid:", "State:")))
                if str(uid) in fields.get("Uid", "").split() and fields.get("State", "").strip()[:1] not in {"Z", "X"}:
                    os.kill(int(process.name), signal.SIGKILL)
                    active = True
            except (FileNotFoundError, ProcessLookupError):
                continue
        if not active:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("无法确认作业子进程已停止")
        time.sleep(0.02)


def run_command(payload, account, cancellation):
    cwd = workspace_path(payload["cwd"])
    if not cwd.is_dir():
        raise ValueError("workdir 必须是当前工作区内的目录")
    if cancellation.exists():
        return {"exit_code": -signal.SIGKILL, "timed_out": False, "stdout": "", "stderr": ""}
    # 每次命令用独立进程和干净的环境。工作区及 HOME 文件留在同一个沙箱里。
    command = ["/usr/bin/setpriv", "--no-new-privs", "/bin/bash", "--noprofile", "--norc", "-c", payload["command"]]
    environment = {"HOME": account.pw_dir, "USER": USER, "LANG": "C.UTF-8",
                   "PATH": f"{account.pw_dir}/.local/bin:/usr/local/bin:/usr/bin:/bin"}
    if payload.get("read_only"):
        # 先降权再由 Bubblewrap 建立私有命名空间。源码及其符号链接目标统一只读，
        # 临时缓存随本次命令销毁。隔离工具不可用时直接失败，绝不回退到可写 Bash。
        environment.update(HOME="/tmp", PYTHONDONTWRITEBYTECODE="1", XDG_CACHE_HOME="/tmp")
        command = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
                   "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run",
                   "--chdir", "/workspace", "--", *command]
    with subprocess.Popen(command, cwd=cwd, env=environment, user=account.pw_uid, group=account.pw_gid,
                          extra_groups=[], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True) as process:
        stdout, stderr = bytearray(), bytearray()
        readers = [threading.Thread(target=collect_output, args=(pipe, tail), daemon=True)
                   for pipe, tail in ((process.stdout, stdout), (process.stderr, stderr))]
        for reader in readers:
            reader.start()
        timed_out = False
        deadline = time.monotonic() + payload["timeout_ms"] / 1000
        try:
            while process.poll() is None and not cancellation.exists():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    process.wait(timeout=min(remaining, 0.1))
                except subprocess.TimeoutExpired:
                    continue
        finally:
            # 同时处理超时、取消和正常退出后的脱离进程组子进程。
            # 清理失败时不发送正常结果，宿主会把该作业标记为待核对。
            try:
                stop_user_processes(account.pw_uid)
            except OSError as exc:
                raise RuntimeError("无法确认作业子进程已停止") from exc
            process.wait()
        for reader in readers:
            reader.join()
    return {"exit_code": process.returncode, "timed_out": timed_out,
            "stdout": stdout.decode("utf-8", errors="replace")[-OUTPUT_CHARS:],
            "stderr": stderr.decode("utf-8", errors="replace")[-OUTPUT_CHARS:]}


def main():
    import pwd

    # 用户输入只从标准输入读取，避免 Windows 命令行长度限制和命令拼接。
    operation = sys.argv[1]
    payload = json.load(sys.stdin.buffer)
    try:
        if operation == "read":
            # 读取由非特权用户执行。限制实际读取字节数，禁止文件增长造成无界输出。
            path = Path(inspect_file(payload)["path"])
            with path.open("rb") as stream:
                content = stream.read(payload["limit"] + 1)
            if len(content) > payload["limit"]:
                raise ValueError("文件超过工具大小上限")
            result = {"content": base64.b64encode(content).decode("ascii")}
        elif operation == "bash":
            cancellation = CANCEL_DIR / payload["job_id"]
            try:
                result = run_command(payload, pwd.getpwnam(USER), cancellation)
            finally:
                cancellation.unlink(missing_ok=True)
        else:
            raise ValueError("未知的 Workspace 操作")
    except (OSError, ValueError) as exc:
        result = {"error": str(exc)}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
