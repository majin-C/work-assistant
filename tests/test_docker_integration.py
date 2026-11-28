"""用真实 Linux 容器核对工具结果。可选的第二个用例同时访问 DeepSeek。"""

import os
from pathlib import Path

import pytest
from dotenv import load_dotenv

from superagent_runtime import Store, chat_agent, docker_tool, llm, router_agent, run_worker
from superagent_runtime.router import Router


@pytest.mark.parametrize("real_model", [False, True], ids=["docker", "docker-deepseek"])
def test_segment_analysis_in_real_containers(tmp_path, monkeypatch, real_model):
    # 显式开启的联调依赖必须工作；镜像或服务失败会让该次验收失败。
    flag = "SUPERAGENT_TEST_DEEPSEEK" if real_model else "SUPERAGENT_TEST_DOCKER"
    if os.getenv(flag) != "1":
        pytest.skip(f"设置 {flag}=1 可运行此联调")
    if real_model:
        # 显式开启实机联调时，使用与 CLI 一致的项目凭证文件。
        load_dotenv(Path(__file__).resolve().parents[1] / ".env")
        assert os.getenv("DEEPSEEK_API_KEY", "").strip(), "真实模型联调需要 DEEPSEEK_API_KEY"
    else:
        def model(messages, **options):
            import json

            context = json.loads(messages[1]["content"])
            if messages[-1]["role"] == "tool":
                return {"role": "assistant", "content": "共 3 个非空行"}
            if "related_tickets" in context:
                name = "orchestrator_route"
                args = {"decisions": [{"trigger_id": context["trigger_id"], "kind": "accept", "title": "统计非空行"}]}
            else:
                name, args = "analyze_text", {}
            return {"role": "assistant", "content": "", "tool_calls": [{"id": "call", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}]}

        monkeypatch.setattr(llm, "request", model)

    docker_tool.prepare_image()
    store = Store(tmp_path / "chat.db")
    router = Router(store)
    accepted = router.accept({
        "chat_type": "direct", "chat_id": "local", "message_id": "1", "sender_id": "tester",
        "text": "请调用 analyze_text 工具，统计所给分段的非空行总数。",
        "segments": ["\t \r\n\u3000", "甲\r\n\r\n乙\u2028丙", ""],
    })
    assert run_worker(store, router_agent.run_turn, queue="router", once=True)
    with store.connection() as db:
        task = db.execute("SELECT task_sid FROM routing_inputs WHERE id=?", (accepted["trigger_id"],)).fetchone()[0]
    assert task
    # 模拟每个阶段由重新打开数据库的进程领取，实际容器输入包含空段和 Unicode 分行符。
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert run_worker(Store(store.path), tools=docker_tool.TOOLS, once=True)
    assert run_worker(Store(store.path), chat_agent.run_turn, once=True)
    events = store.events(router.conversation("direct", "local"))
    # Worker 的协调报告也使用任务级进度事件；这里只核对工具检查点的数值进度。
    progress = [e["data"]["progress"] for e in events
                if e["kind"] == "task.progress" and "progress" in e["data"]]
    assert progress == [{"completed_segments": n, "non_empty_lines": lines}
                        for n, lines in [(1, 0), (2, 3), (3, 3)]]
    [terminal] = [e for e in events if e["kind"] in ("task.failed", "task.succeeded")]
    assert terminal["kind"] == "task.succeeded", terminal["data"]
    assert terminal["data"]["task_id"] == task
    assert terminal["data"]["result"]["reply"].strip()
    assert terminal["data"]["result"]["analysis"] == {"completed_segments": 3, "non_empty_lines": 3}
