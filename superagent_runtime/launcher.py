"""Windows 双击入口。只负责启动现有 demo 监督器和打开浏览器。"""

import json
import os
import socket
import subprocess
import sys
import time
import webbrowser
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from dotenv import load_dotenv
from filelock import FileLock

from .github_access import read_bindings


URL = "http://127.0.0.1:8000/dashboard"


class PortBusy(RuntimeError):
    """端口被占用但尚未确认服务就绪，只有已经启动子进程的等待循环可以重试。"""


def online():
    """只直连本机。端口已被其他应用占用时，不能再启动一份机器人。"""
    conn = HTTPConnection("127.0.0.1", 8000, timeout=2)
    try:
        conn.request("GET", "/api/dashboard/processes")
        response = conn.getresponse()
        if response.status == 200:
            data = json.loads(response.read())
            if isinstance(data, dict) and data.get("online") and "processes" in data:
                return True
        raise RuntimeError("8000 端口已有其他服务或监督器离线，请检查后重试。")
    except ConnectionRefusedError:
        return False
    except TimeoutError:
        # Windows 对空端口的连接重试可能超过 HTTP 超时。短暂尝试独占绑定，
        # 区分未启动和已有服务响应缓慢，退出 with 后再让监督器使用这个端口。
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if sys.platform == "win32":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                probe.bind(("127.0.0.1", 8000))
            except OSError as exc:
                raise PortBusy("8000 端口已占用或不可用，看板未响应，未重复启动。") from exc
        return False
    finally:
        conn.close()


def start():
    """沿用项目本地配置，日志落在 Git 忽略目录，后台进程独立于短暂的启动窗口。"""
    load_dotenv(".env")
    if not Path("chat.sqlite3").is_file():
        raise RuntimeError("没有找到原数据库 chat.sqlite3，已停止，避免误建空库。")
    # 首次启动及清空所有绑定后仍可打开看板配置仓库。
    read_bindings(Path(".env"))
    with open("eval-results/service.log", "ab") as log:
        process = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-m", "superagent_runtime.cli", "demo",
             "--db", "chat.sqlite3", "--feishu"],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW, env={**os.environ, "PYTHONUTF8": "1"},
        )
    # 监督器会给常驻子进程分配槽位。只有 API 已响应且监督器心跳有效时才打开页面。
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("后台服务启动失败，请查看 eval-results/service.log。")
        try:
            if online():
                return
        except PortBusy:
            # 首次连接超时期间 API 可能刚开始监听，继续在原来的 60 秒期限内检查。
            pass
        time.sleep(0.5)
    raise RuntimeError("60 秒内未等到看板就绪，请先检查 eval-results/service.log 和后台进程。")


def main():
    Path("eval-results").mkdir(exist_ok=True)
    # 锁覆盖检测、拉起和等待就绪，连续双击时第二个窗口只会复用同一服务。
    with FileLock("eval-results/launcher.lock", timeout=70):
        if not online():
            start()
    if not webbrowser.open(URL):
        raise RuntimeError(f"服务已启动，请手动打开 {URL}")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, HTTPException, ValueError) as exc:
        sys.exit(f"SuperAgent 启动提示：{exc}")
