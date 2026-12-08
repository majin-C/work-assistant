"""统一启动器的真实端到端验收，避免仅直接调用 Python 函数而漏掉角色队列配置。"""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import pytest
from dotenv import load_dotenv

from superagent_runtime import Store


@pytest.mark.skipif(
    os.getenv("SUPERAGENT_TEST_E2B") != "1" or os.getenv("SUPERAGENT_TEST_DEEPSEEK") != "1",
    reason="完整服务联调需要同时开启真实 E2B 和 DeepSeek 测试",
)
def test_demo_processes_route_execute_and_reply(tmp_path, track_live_workspace):
    project = Path(__file__).resolve().parents[1]
    load_dotenv(project / ".env")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    database = tmp_path / "process.sqlite3"
    track_live_workspace(database)
    log_path = tmp_path / "service.log"
    # --supervised 让此临时启动器也受测试进程的 stdin 管道约束，失败时不会遗留后台服务。
    with log_path.open("w", encoding="utf-8") as log, subprocess.Popen([
        sys.executable, "-m", "superagent_runtime.cli", "demo", "--db", str(database),
        "--port", str(port), "--supervised",
    ], cwd=project, stdin=subprocess.PIPE, stdout=log, stderr=log) as process:
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5) as client:
                deadline = time.monotonic() + 30
                while True:
                    try:
                        if client.get("/openapi.json").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    assert time.monotonic() < deadline, "临时 API 未能启动"
                    time.sleep(0.1)
                accepted = client.post("/messages", json={
                    "message_id": "process-1", "chat_type": "direct", "chat_id": "process-test", "sender_id": "tester",
                    "text": "这是一个独立的工具验收任务。请调用 bash 执行 printf 'SANDBOX_OK'，等工具完成后回复实际输出。",
                })
                assert accepted.status_code == 202 and accepted.json()["action"] == "routing"
                trigger = accepted.json()["trigger_id"]
                store = Store(database)
                deadline = time.monotonic() + 150
                while True:
                    with store.connection() as db:
                        routed = db.execute("SELECT task_sid FROM messages WHERE id=?", (trigger,)).fetchone()[0]
                        terminal = db.execute("SELECT state,output,error FROM turns WHERE sid=? AND state IN ('done','failed') ORDER BY id", (routed,)).fetchone()
                    if terminal:
                        assert terminal["state"] == "done", terminal["error"]
                        assert "SANDBOX_OK" in json.loads(terminal["output"])["reply"]
                        break
                    assert time.monotonic() < deadline, "真实服务未在时限内完成工具任务"
                    time.sleep(0.2)
                with store.connection() as db:
                    job = db.execute("SELECT state,result FROM jobs WHERE name='bash'").fetchone()
                    result = json.loads(job["result"])
                    # 模型可能追加退出码说明，验证真实命令成功并产出标记，而不约束额外说明。
                    assert job["state"] == "done" and result["exit_code"] == 0 and not result["timed_out"]
                    assert "SANDBOX_OK" in result["stdout"]
                    # 确认 CLI 启动的 Router 与 Worker 都实际使用 Pi，并提交了各自的上下文。
                    assert db.execute("SELECT count(*) FROM agent_contexts").fetchone()[0] == 2
                    assert db.execute("SELECT count(*) FROM steps WHERE key LIKE 'pi.model.%' AND state='done'").fetchone()[0] >= 2
                # 六个独立角色均由真实 CLI 启动；飞书投递另由离线适配器测试覆盖。
                assert all(f"[{role}]" in log_path.read_text(encoding="utf-8", errors="replace")
                           for role in ("router", "router-agent", "agent-1", "agent-2", "tool-1", "tool-2"))
        finally:
            process.stdin.close()
            process.wait(timeout=15)
