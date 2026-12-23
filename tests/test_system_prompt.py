"""验证 Worker 提示词以 AGENTS.md 为唯一来源，并会被下一个真实轮次读取。"""

from fastapi.testclient import TestClient

from superagent_runtime import Store, chat_agent, system_prompt
from superagent_runtime.api import create_app
from superagent_runtime.router import Router
from superagent_runtime.runtime import Lease, Turn, finish_turn


def _assign_next(store, message_id):
    """通过真实 Router 创建并指派 Worker 轮次，避免用假上下文跳过队列接线。"""

    router = Router(store)
    receipt = router.accept({"message_id": message_id, "chat_type": "direct", "chat_id": "prompt-room",
                             "sender_id": "tester", "text": "执行任务"})
    with store.transaction() as db:
        return router.assign(db, receipt["trigger_id"])


def _claim(store):
    """按 Worker 调度器的方式领取下一个轮次，给被测 chat_agent.run_turn 使用。"""

    row = store.claim("turns", 30, queue="worker")
    assert row
    return Turn(Lease(store, "turns", row, 30))


def test_dashboard_edits_agents_file_without_creating_database_config(tmp_path):
    """看板保存直接替换 AGENTS.md，GET 回读同一文件，非法请求不污染正文。"""

    prompt_file = tmp_path / "AGENTS.md"
    prompt_file.write_text("初始制度\n", encoding="utf-8")
    store = Store(tmp_path / "chat.sqlite3")
    with store.connection() as db:
        tables_before = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    with TestClient(create_app(store, system_prompt_file=prompt_file), base_url="http://127.0.0.1:8000") as client:
        path = "/api/dashboard/system-prompt"
        original = client.get(path)
        assert original.status_code == 200 and original.headers["Cache-Control"] == "no-store"
        assert original.json()["content"] == "初始制度" and original.json()["updated_at"] > 0
        assert client.get(path, headers={"Origin": "https://foreign.example"}).status_code == 403
        assert client.post(path, content="{}", headers={"Content-Type": "text/plain"}).status_code == 415

        # 空正文、超长正文和额外字段都由服务端校验；错误响应不回显用户输入。
        assert client.post(path, json={"content": "   "}).status_code == 422
        too_long = client.post(path, json={"content": "规" * 100001})
        assert too_long.status_code == 422 and "规规" not in too_long.text
        assert client.post(path, json={"content": "有效规则", "role": "router"}).status_code == 422
        assert prompt_file.read_text(encoding="utf-8") == "初始制度\n"

        saved = client.post(path, json={"content": "  新约束\n第二行  "})
        assert saved.status_code == 200 and saved.headers["Cache-Control"] == "no-store"
        assert saved.json()["content"] == "新约束\n第二行"
        assert prompt_file.read_text(encoding="utf-8") == "新约束\n第二行\n"
        assert client.get(path).json() == saved.json()

    with store.connection() as db:
        tables_after = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables_after == tables_before


def test_reclaimed_worker_keeps_original_prompt(tmp_path, monkeypatch):
    """等待工具后重建 Turn，必须复用首次提示词，否则模型步骤无法通过输入核对。"""
    prompt_file = tmp_path / "AGENTS.md"
    prompt_file.write_text("原始约束", encoding="utf8")
    monkeypatch.setattr(system_prompt, "WORKER_PROMPT_PATH", prompt_file)
    store = Store(tmp_path / "chat.sqlite3", memory_dir=tmp_path / "memory")
    _assign_next(store, "reclaim")
    first = _claim(store)
    monkeypatch.setattr(chat_agent, "run_loop", lambda ctx, instruction, *a, **kw: {"reply": instruction})
    assert chat_agent.run_turn(first)["reply"] == "原始约束"
    system_prompt.save_worker_prompt("已变更", prompt_file)
    assert chat_agent.run_turn(Turn(first.lease))["reply"] == "原始约束"


def test_next_worker_turn_reads_saved_agents_text(tmp_path, monkeypatch):
    """同一进程先跑旧轮次、保存文件再跑新轮次；模型收到的是新文件正文。"""

    prompt_file = tmp_path / "AGENTS.md"
    prompt_file.write_text("第一版约束\n", encoding="utf-8")
    monkeypatch.setattr(system_prompt, "WORKER_PROMPT_PATH", prompt_file)
    store = Store(tmp_path / "chat.sqlite3", memory_dir=tmp_path / "memory")
    received = []

    def capture(ctx, instruction, *args, **kwargs):
        received.append(instruction)
        return {"reply": "完成"}

    # 只替换外部模型循环，轮次队列、归属校验、上下文冻结和提示词读取仍走真实路径。
    monkeypatch.setattr(chat_agent, "run_loop", capture)
    _assign_next(store, "message-one")
    first = _claim(store)
    finish_turn(first, chat_agent.run_turn(first))
    assert received == ["第一版约束"]

    system_prompt.save_worker_prompt("第二版约束", prompt_file)
    _assign_next(store, "message-two")
    second = _claim(store)
    finish_turn(second, chat_agent.run_turn(second))
    assert received == ["第一版约束", "第二版约束"]
