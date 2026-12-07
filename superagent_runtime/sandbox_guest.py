"""由本机上传到 E2B 的可信入口，以受限用户运行 Bash 并回收其进程。"""

import json
import os
import signal
import stat
import subprocess
import threading
import time
from pathlib import Path
from zipfile import ZipFile


ROOT = Path("/root")
WORKSPACE = Path("/workspace")
USER = "superagent-job"
OUTPUT_CHARS = 64_000


def collect_output(pipe, tail):
    """持续读取管道，只保留够恢复 UTF-8 文本尾部的字节。"""
    with pipe:
        for chunk in iter(lambda: pipe.read1(65_536), b""):
            tail.extend(chunk)
            del tail[:-4 * OUTPUT_CHARS]


def stop_user_processes(uid):
    """每台虚拟机只有一个作业用户，收尾时连脱离进程组的子进程也结束。"""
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
            raise RuntimeError("无法确认后台子进程已经停止")
        time.sleep(0.02)


def run_command(payload, account):
    cwd = (WORKSPACE / payload["cwd"]).resolve()
    if not cwd.is_relative_to(WORKSPACE) or not cwd.is_dir():
        raise ValueError("workdir 必须是当前 Session 工作区内的目录")
    # 用独立用户执行，保留干净的环境。setpriv 阻断 setuid 程序的提权。
    command = ["/usr/bin/setpriv", "--no-new-privs", "/bin/bash", "--noprofile", "--norc", "-c", payload["command"]]
    environment = {"HOME": account.pw_dir, "USER": USER, "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
    with subprocess.Popen(command, cwd=cwd, env=environment, user=account.pw_uid, group=account.pw_gid,
                          extra_groups=[], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True) as process:
        stdout, stderr = bytearray(), bytearray()
        readers = [threading.Thread(target=collect_output, args=(pipe, tail), daemon=True)
                   for pipe, tail in ((process.stdout, stdout), (process.stderr, stderr))]
        for reader in readers:
            reader.start()
        timed_out = False
        try:
            process.wait(timeout=payload["timeout_ms"] / 1000)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        finally:
            stop_user_processes(account.pw_uid)
        for reader in readers:
            reader.join()
        return {"exit_code": process.returncode, "timed_out": timed_out,
                "stdout": stdout.decode("utf-8", errors="replace")[-OUTPUT_CHARS:],
                "stderr": stderr.decode("utf-8", errors="replace")[-OUTPUT_CHARS:]}


def export_workspace(destination):
    """只在作业用户进程结束后读取普通文件和目录，排除链接和设备。"""
    pending = [WORKSPACE]
    with ZipFile(destination, "w", strict_timestamps=False) as archive:
        while pending:
            for path in pending.pop().iterdir():
                info = path.lstat()
                directory = stat.S_ISDIR(info.st_mode)
                if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1):
                    raise ValueError(f"工作区包含链接或特殊文件：{path.relative_to(WORKSPACE)}")
                archive.write(path, path.relative_to(WORKSPACE).as_posix())
                if directory:
                    pending.append(path)


def main():
    # 用户与权限只在 Linux 客体入口设置。宿主可以独立验证相同的归档和输出处理代码。
    import pwd

    try:
        subprocess.run(["useradd", "--create-home", "--shell", "/bin/bash", USER], check=True)
        account = pwd.getpwnam(USER)
        WORKSPACE.mkdir()
        # 输入归档由宿主校验和生成，且与本脚本一起保存在仅 root 可达的目录。
        with ZipFile(ROOT / "superagent-input.zip") as archive:
            archive.extractall(WORKSPACE)
        for path in (WORKSPACE, *WORKSPACE.rglob("*")):
            os.chown(path, account.pw_uid, account.pw_gid)
        payload = json.loads((ROOT / "superagent-parameters.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": f"E2B 工作区初始化失败：{exc}"}))
        return
    try:
        result = run_command(payload, account)
        export_workspace(ROOT / "superagent-output.zip")
    except ValueError as exc:
        # 路径验证失败时没有本机提交。其它运行失败交由宿主作为结果未知处理。
        result = {"error": str(exc)}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
