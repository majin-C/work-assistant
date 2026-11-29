"""聊天工具循环与故障注入，模型服务和 Docker 命令分别受控。"""

import json
import multiprocessing
import os
import socket
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from superagent_runtime import Store, chat_agent, docker_tool, llm, run_worker
from superagent_runtime.agent_tools import ScopeJudgment
from superagent_runtime.examples.demo import stop, wait
from superagent_runtime.router import Router
from superagent_runtime.runtime import Job, Lease
from superagent_runtime.store import LostLease


def message(message_id, *, chat_id="room", chat_type="group", text=None, **fields):
    return {
        "message_id": str(message_id), "chat_type": chat_type, "chat_id": chat_id,
        "sender_id": "user", "text": text or str(message_id), **fields,
    }


def routed_task(router, request):
    """Worker 专项测试先通过协调入口指定目标，主会话模型另有闭环测试。"""
    accepted = router.accept(request)
    with router.store.transaction() as db:
        assigned = router.assign(db, accepted["trigger_id"], title=request["text"][:160])
        db.execute("UPDATE turns SET state='done',output=? WHERE id=?",
                   (json.dumps({"silent": True}), accepted["routing_turn"]))
    return assigned["ticket_id"]


def assistant(text="", tool=None, args=None):
    if tool:
        return {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call-test", "type": "function",
            "function": {"name": tool, "arguments": json.dumps(args or {})},
        }]}
    return {"role": "assistant", "content": text}


def model_context(messages):
    # Pi 保留此前轮次的完整对话；按本轮 ticket_id 输入定位边界，随后才是当前插话/工具结果。
    start = max(index for index, item in enumerate(messages)
                if item["role"] == "user" and isinstance(item["content"], str)
                and "ticket_id" in json.loads(item["content"]))
    context = json.loads(messages[start]["content"])
    context["steering"] = [json.loads(item["content"])["message"] for item in messages[start + 1:]
                           if item["role"] == "user"]
    tool_outputs = [json.loads(item["content"]) for item in messages[start + 1:] if item["role"] == "tool"]
    if tool_outputs:
        context["analysis"] = tool_outputs[-1]
    return context


def test_router_rolls_back_and_accepts_redelivery(tmp_path):
    store = Store(tmp_path / "db")
    router = Router(store)
    request = message("trigger", mentions_agent=True)
    with store.transaction() as db:
        db.execute("""CREATE TRIGGER reject_message BEFORE INSERT ON messages
                      BEGIN SELECT RAISE(ABORT, 'test interruption'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="test interruption"):
        router.accept(request)
    with store.transaction() as db:
        for table in ("sessions", "turns", "inbox", "events", "messages"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, table
        db.execute("DROP TRIGGER reject_message")
    reopened = Router(Store(store.path))
    response = reopened.accept(request)
    assert response["action"] == "routing" and reopened.accept(request) == response
    assert [e["kind"] for e in store.events(reopened.conversation("group", "room"))] == [
        "message.routing", "message.accepted",
    ]


def test_follow_up_after_initial_failure_keeps_original_group_history(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    router.accept(message("background", text="碰头会定在周四"))
    target = routed_task(router, message("trigger", mentions_agent=True))
    contexts = []

    def model(messages, **options):
        if options.get("schema") is ScopeJudgment:
            return {"belongs": True, "reason": "继续原任务"}
        contexts.append(model_context(messages))
        if len(contexts) == 1:
            raise RuntimeError("模型暂时不可用")
        return assistant("收到")

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, chat_agent.run_turn, once=True)
    router.accept(message("unrelated", text="另一个活动定在周五"))
    router.accept(message("retry", reply_to_task_id=target))
    assert run_worker(store, chat_agent.run_turn, once=True)
    terminal = [e for e in store.events(router.conversation("group", "room"))
                if e["kind"] in ("task.succeeded", "task.failed")]
    assert [e["kind"] for e in terminal] == ["task.failed", "task.succeeded"]
    assert all(e["data"]["task_id"] == target for e in terminal)
    assert [m["message_id"] for m in contexts[1]["group_history"]] == ["background"]


def test_failed_segment_settles_once_and_unblocks_follow_up(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    target = routed_task(router, message("first", mentions_agent=True, segments=["ok", "bad", "unreached"]))
    attempts, decisions = [], []

    def model(messages, **options):
        if options.get("schema") is ScopeJudgment:
            return {"belongs": True, "reason": "继续"}
        context = model_context(messages)
        decisions.append(context["message"]["message_id"])
        if context["message"]["message_id"] == "first":
            return assistant(tool="analyze_text")
        return assistant("下一轮已执行")

    def count(segment):
        attempts.append(segment)
        if segment == "bad":
            raise docker_tool.SegmentFailure("工具执行失败")
        return 1

    monkeypatch.setattr(llm, "request", model)
    monkeypatch.setattr(docker_tool, "count_segment", count)
    assert run_worker(store, chat_agent.run_turn, once=True)
    store.submit(target, {"message": {"message_id": "next", "sender_id": "user", "text": "next"},
                         "group_history": [], "segments": None}, kind="follow_up")
    assert not run_worker(store, chat_agent.run_turn, once=True)
    assert run_worker(store, tools=docker_tool.TOOLS, once=True)
    with store.connection() as db:
        job = db.execute("SELECT state,progress,turn,key FROM jobs").fetchone()
        step = db.execute("SELECT state FROM steps WHERE turn=? AND key=?", (job["turn"], job["key"])).fetchone()
        turn = db.execute("SELECT state FROM turns WHERE id=?", (job["turn"],)).fetchone()
    assert (job["state"], step[0], turn[0]) == ("failed", "failed", "ready")
    assert json.loads(job["progress"]) == {"completed_segments": 1, "non_empty_lines": 1}
    assert attempts == ["ok", "bad", "bad"]
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert not run_worker(store, chat_agent.run_turn, once=True)
    assert decisions == ["first", "next"]
    terminal = [e for e in store.events(router.conversation("group", "room"))
                if e["kind"] in ("task.succeeded", "task.failed")]
    assert [e["kind"] for e in terminal] == ["task.failed", "task.succeeded"]


def test_context_waiting_queue_and_steering(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    for index in range(13):
        assert router.accept(message(index)) == {"action": "stored"}
    router.accept(message(0, chat_id="elsewhere", text="irrelevant"))
    first = routed_task(router, message("trigger", mentions_agent=True, segments=["a\n\n b", "\t\nc"]))
    router.accept(message("later"))
    second = routed_task(router, message("direct", chat_type="direct"))
    calls = []

    def model(messages, **options):
        if options.get("schema") is ScopeJudgment:
            return {"belongs": True, "reason": "继续"}
        context = model_context(messages)
        calls.append(context)
        if "analysis" in context:
            router.accept(message("late", reply_to_task_id=first))
            return assistant("counted")
        if context["message"]["message_id"] == "trigger":
            return assistant(tool="analyze_text")
        return assistant("answer")

    monkeypatch.setattr(llm, "request", model)
    monkeypatch.setattr(docker_tool, "count_segment", lambda text: sum(bool(s.strip()) for s in text.splitlines()))
    queued = store.submit(first, {"message": {"message_id": "second", "sender_id": "user", "text": "second"},
                                  "group_history": [], "segments": None}, kind="follow_up")
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert [x["message_id"] for x in calls[0]["group_history"]] == [str(i) for i in range(3, 13)]
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert calls[1]["message"]["message_id"] == "direct"
    assert not run_worker(store, chat_agent.run_turn, once=True)
    assert router.accept(message("steer", reply_to_task_id=first))["action"] == "replied"
    assert run_worker(store, tools=docker_tool.TOOLS, once=True)
    while run_worker(store, chat_agent.run_turn, once=True):
        pass
    assert [x["message_id"] for x in calls[2]["steering"]] == ["steer"], calls
    assert calls[2]["analysis"] == {"completed_segments": 2, "non_empty_lines": 3}
    assert [call["message"]["message_id"] for call in calls] == ["trigger", "direct", "trigger", "second", "late"]
    assert calls[3]["group_history"] == calls[4]["group_history"] == calls[0]["group_history"]
    events = store.events(router.conversation("group", "room"))
    final = [e["data"] for e in events if e["kind"] == "task.succeeded"]
    assert [e["turn_id"] for e in final][:2] != [queued, queued]
    assert all(e["task_id"] != second for e in final)
    assert len(final) == 3
    assert final[0]["result"]["analysis"]["non_empty_lines"] == 3


def interrupt_tool(path, crash_after):
    calls = 0

    def count(_segment):
        nonlocal calls
        if calls == crash_after:
            os._exit(42)
        calls += 1
        return 1

    docker_tool.count_segment = count
    run_worker(Store(path), tools=docker_tool.TOOLS, once=True, lease_seconds=0.4)


@pytest.mark.parametrize("crash_after", [0, 1])
def test_sandbox_job_recovers_after_process_dies(tmp_path, monkeypatch, crash_after):
    store = Store(tmp_path / "db")
    router = Router(store)
    task = routed_task(router, message("trigger", mentions_agent=True))

    def agent(ctx):
        return ctx.run_job("long", "analyze_text", {"segments": ["a", "b"]}, replay="safe")

    run_worker(store, agent, once=True)
    process = multiprocessing.get_context("spawn").Process(target=interrupt_tool, args=(store.path, crash_after))
    process.start()
    try:
        process.join(10)
        assert process.exitcode == 42
    finally:
        if process.is_alive():
            process.kill()
            process.join()
    with store.connection() as db:
        old = dict(db.execute("SELECT * FROM jobs").fetchone())
    assert (json.loads(old["progress"])["completed_segments"] if old["progress"] else 0) == crash_after

    called = []

    def count(segment):
        called.append(segment)
        return 1

    monkeypatch.setattr(docker_tool, "count_segment", count)
    time.sleep(max(0, old["until"] - time.time()) + 0.03)
    assert run_worker(Store(store.path), tools=docker_tool.TOOLS, once=True)
    assert called == ["a", "b"][crash_after:]
    with pytest.raises(LostLease):
        Job(Lease(store, "jobs", old, 0.4)).checkpoint({"completed_segments": 99})
    assert run_worker(store, agent, once=True)
    with store.connection() as db:
        [settled] = db.execute("SELECT id,epoch,state FROM jobs").fetchall()
    assert tuple(settled) == (old["id"], 2, "done")
    events = store.events(router.conversation("group", "room"))
    progress = [e["data"]["progress"]["completed_segments"] for e in events if e["kind"] == "task.progress"]
    assert progress == [1, 2]
    assert [e["data"]["task_id"] for e in events if e["kind"] == "task.succeeded"] == [task]


def test_docker_limits_and_known_timeout(monkeypatch):
    calls = []

    def docker(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return SimpleNamespace(stdout=b'{"non_empty_lines":1}')

    monkeypatch.setattr(docker_tool.subprocess, "run", docker)
    segment = "one\n"
    saved = []
    job = SimpleNamespace(progress=None, checkpoint=saved.append)
    assert docker_tool.analyze_text(job, {"segments": [segment]}) == saved[0]
    first, cleanup, retry = [c for c, _ in calls]
    assert cleanup == ["docker", "rm", "--force", first[first.index("--name") + 1]]
    assert first[first.index("--name") + 1] != retry[retry.index("--name") + 1]
    for flag in ("--rm", "--network=none", "--user=65534:65534", "--memory=128m",
                 "--pids-limit=16", "--cpus=0.5", "--read-only"):
        assert flag in retry
    assert json.loads(calls[-1][1]["input"]) == {"text": segment} and segment not in retry


def test_model_calls_retry_invalid_json_once(monkeypatch):
    from openai import OpenAI

    returned = iter(["  ", '{"belongs":true,"reason":"same task"}'])
    calls = []

    def create(**params):
        calls.append(params)
        return SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(content=next(returned), tool_calls=None)
        )])

    class Client(OpenAI):
        def __init__(self, **kwargs):
            assert kwargs["max_retries"] == 0
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))

        def close(self):
            pass

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-only")
    monkeypatch.setattr(llm, "OpenAI", Client)
    monkeypatch.setattr(llm.time, "sleep", lambda _: None)
    assert llm.request([{"role": "user", "content": "json"}], schema=ScopeJudgment)["belongs"]
    assert len(calls) == 2 and calls[0] == calls[1]
    assert calls[0]["model"] == "deepseek-flash"


def supervisor_agent(path):
    from superagent_runtime.supervisor import watch_parent

    watch_parent()

    def agent(ctx):
        def model(steers):
            if ctx.lease.row["epoch"] == 1:
                os._exit(42)  # 冻结了插话，尚未保存模型结果时退出。
            return {"steering": steers, "reply": "recovered"}

        return ctx.model("call", model, inputs=ctx.prompt)

    run_worker(Store(path), agent, lease_seconds=0.5)


def test_supervisor_respawns_agent_and_shuts_down_after_parent_exit(tmp_path):
    store = Store(tmp_path / "db")
    router = Router(store)
    task = routed_task(router, message("direct", chat_type="direct"))
    router.accept(message("steer", chat_type="direct", reply_to_task_id=task))
    sid = router.conversation("direct", "room")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    # 使用实际的五个进程槽位。两个 Agent 的模型回调改为在首次认领时退出。
    driver = """
import sys
from superagent_runtime.supervisor import demo_slots, supervise
db, source, port = sys.argv[1:]
slots = demo_slots(db, int(port), 0.5)
agent = 'import runpy, sys; runpy.run_path(sys.argv[1])["supervisor_agent"](sys.argv[2])'
for slot in slots:
    if slot.name.startswith('agent-'):
        slot.command = [sys.executable, '-c', agent, source, db]
supervise(slots)
"""

    def listening():
        with socket.socket() as sock:
            sock.settimeout(0.2)
            return sock.connect_ex(("127.0.0.1", port)) == 0

    log = tmp_path / "supervisor.log"
    with log.open("wb") as output:
        proc = subprocess.Popen(
            [sys.executable, "-c", driver, store.path, __file__, str(port)],
            stdout=output, stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        try:
            wait(listening, seconds=15)
            events = wait(
                lambda: [e for e in store.events(sid) if e["kind"] == "task.succeeded"], seconds=15
            )
            assert len(events) == 1
            assert events[0]["data"]["result"]["steering"][0]["message"]["message_id"] == "steer"
            wait(lambda: log.read_text(encoding="utf-8", errors="replace").count("已启动 PID") >= 7, seconds=10)
            running = [e["data"]["turn_id"] for e in store.events(sid) if e["kind"] == "task.running"]
            assert running == [events[0]["data"]["turn_id"]] * 2
        finally:
            stop(proc)  # 强制结束父进程，子进程通过专用管道收到 EOF。
    wait(lambda: not listening(), seconds=10)
