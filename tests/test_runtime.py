"""真实 SQLite/子进程/HTTP 验收，不需要外部任务服务或模型。"""

import json
import multiprocessing
import os
import socket
import subprocess
import sys
import time
import urllib.request
from types import SimpleNamespace

import pytest

from superagent_runtime import Store, run_worker, runtime
from superagent_runtime.examples.demo import demonstrate, stop, wait, worker
from superagent_runtime.router import Router
from superagent_runtime.runtime import Lease
from superagent_runtime.store import LostLease


@pytest.mark.parametrize("name", ["lease_seconds", "poll"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), 0, -1])
def test_worker_rejects_invalid_clock_before_claim(tmp_path, name, value):
    """参数错误不能消费待处理轮次，也不能留下永不过期的租约。"""
    store = Store(tmp_path / "db")
    turn = store.submit(store.create_session(), "work")
    with pytest.raises(ValueError):
        run_worker(store, lambda ctx: ctx.prompt, once=True, **{name: value})
    with store.connection() as db:
        assert tuple(db.execute("SELECT state,epoch FROM turns WHERE id=?", (turn,)).fetchone()) == ("ready", 0)


@pytest.mark.parametrize("prompt", ["普通字符串", [1, "二"], None, False, 42, {"request": "existing layout"}])
@pytest.mark.parametrize("outcome", ["done", "failed", "review"])
def test_background_job_settles_without_queuing_a_turn(tmp_path, prompt, outcome):
    """后台结果按 Job 保存，任意原始输入都只执行发起轮。"""
    from superagent_runtime.runtime import ReviewJob

    store = Store(tmp_path / "db")
    sid = store.create_session()
    turn = store.submit(sid, prompt)
    assert run_worker(store, lambda ctx: ctx.start_job("step", "example", {}), once=True)

    def perform(job, args):
        if outcome == "review":
            raise ReviewJob("需要人工核对")
        if outcome == "failed":
            raise ValueError("工具无法执行")
        return {"ok": True}

    reopened = Store(store.path)
    assert run_worker(reopened, tools={"example": perform}, once=True)
    assert not run_worker(reopened, tools={"example": perform}, once=True)
    with reopened.connection() as db:
        assert db.execute("SELECT state FROM jobs WHERE turn=?", (turn,)).fetchone()[0] == outcome
        [origin] = db.execute("SELECT id,prompt,state FROM turns WHERE sid=?", (sid,)).fetchall()
        assert (origin["id"], json.loads(origin["prompt"]), origin["state"]) == (turn, prompt, "done")


@pytest.mark.parametrize("interruption", ["agent-lease", "tool-lease", "tool-review"])
def test_fast_wait_recovers_original_job_after_interruption(tmp_path, monkeypatch, interruption):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    turn = store.submit(sid, "执行命令")
    operations = []

    def uncertain(job, args):
        operations.append(job.id)
        raise runtime.ReviewJob("命令执行结果未知")

    def interrupt(_):
        # 快速等待开始时，原 Job 已提交，原轮次暂时还持有 Agent 租约。
        if interruption == "agent-lease":
            with store.transaction() as db:
                db.execute("UPDATE turns SET until=0 WHERE id=?", (turn,))
            return
        if interruption == "tool-review":
            assert run_worker(store, tools={"bash": uncertain}, once=True)
            return
        job = store.claim("jobs", 10, ["bash"])
        operations.append(job["id"])
        with store.transaction() as db:
            db.execute("UPDATE jobs SET until=0 WHERE id=?", (job["id"],))
        assert not store.claim("jobs", 10, ["bash"])

    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=time.monotonic, sleep=interrupt,
                                                        time=time.time, time_ns=time.time_ns))

    def agent(ctx):
        return ctx.run_job("command", "bash", {}, fast_wait=True)

    assert run_worker(store, agent, once=True)
    with store.connection() as db:
        [original_id] = db.execute("SELECT id FROM jobs WHERE turn=?", (turn,)).fetchone()
    # 恢复已有步骤时跳过一秒窗口，工具认领失联则仅人工结算原 ID。
    def unexpected_wait(_):
        pytest.fail("恢复不应重新打开快速等待窗口")

    monkeypatch.setattr(runtime.time, "sleep", unexpected_wait)
    if interruption == "agent-lease":
        assert run_worker(store, agent, once=True)
        with store.connection() as db:
            assert db.execute("SELECT state FROM turns WHERE id=?", (turn,)).fetchone()[0] == "waiting"
        assert run_worker(store, tools={"bash": lambda job, _: operations.append(job.id) or "已确认"}, once=True)
    else:
        assert not run_worker(store, agent, once=True)
        with store.connection() as db:
            assert db.execute("SELECT state FROM turns WHERE id=?", (turn,)).fetchone()[0] == "review"
        store.resolve(turn, "command", "已确认")

    assert run_worker(store, agent, once=True)
    with store.connection() as db:
        [job] = db.execute("SELECT id,state FROM jobs WHERE turn=?", (turn,)).fetchall()
        row = db.execute("SELECT state,output FROM turns WHERE id=?", (turn,)).fetchone()
    assert tuple(job) == (original_id, "done") and operations == [original_id]
    assert row["state"] == "done" and json.loads(row["output"]) == "已确认"


def test_queue_steer_replay(tmp_path):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    first = store.submit(sid, "first", request_id="1")
    assert store.submit(sid, "first", request_id="1") == first
    with pytest.raises(ValueError):
        store.submit(sid, "changed", request_id="1")
    store.submit(sid, "second", kind="follow_up")
    store.submit(sid, "third")
    store.submit(sid, "before", kind="steer")
    called = []

    def agent(ctx):
        def model(messages):
            called.append(messages)
            if ctx.prompt == "first":
                store.submit(sid, "during", kind="steer")
            return messages

        a = ctx.model("a", model)
        b = ctx.model("b", lambda messages: messages)
        if ctx.prompt == "first":
            ctx.run_job("job", "ok", {}, replay="safe")
        return [ctx.prompt, a, b]

    run_worker(store, agent, once=True)
    store.submit(sid, "late", kind="steer")
    run_worker(store, tools={"ok": lambda job, args: 1}, once=True)
    while run_worker(store, agent, once=True):
        pass
    results = [
        e["data"]["result"] for e in store.events(sid) if e["kind"] == "turn.done"
    ]
    assert results == [
        ["first", ["before"], ["during"]],
        ["second", [], []],
        ["third", [], []],
        ["late", [], []],
    ]
    assert called == [["before"], [], [], []]


def test_git_and_job_demos(tmp_path):
    assert demonstrate("git", tmp_path / "git")["passed"]
    assert demonstrate("recovery", tmp_path / "job")["completed"] == 15


def test_example_validation_reads_updated_source_in_same_second(tmp_path):
    from superagent_runtime.examples.agents import tests as check_repository

    source = tmp_path / "calc.py"
    source.write_text("def add(a,b): return a-b\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n"
        "class Test(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(1,2),3)\n",
        encoding="utf-8",
    )
    timestamp = source.stat()
    assert not check_repository(tmp_path)
    # 强制保持相同长度与修改时间，复现 Git 快速检出后 Python 误读旧 .pyc 的条件。
    source.write_text("def add(a,b): return a+b\n", encoding="utf-8")
    os.utime(source, ns=(timestamp.st_atime_ns, timestamp.st_mtime_ns))
    assert check_repository(tmp_path)


def test_tool_crash_resumes_progress(tmp_path):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    store.submit(sid, {"task": "count", "args": {"total": 14, "delay": 0.15}})
    procs = []
    try:
        procs.append(worker(store.path, "agent"))
        procs.append(worker(store.path, "tool"))

        def job():
            with store.connection() as db:
                return db.execute("SELECT * FROM jobs").fetchone()

        wait(lambda: job() and job()["progress"])
        stop(procs[-1])
        saved = job()
        assert 0 < int(saved["progress"]) < 14
        procs.append(worker(store.path, "tool"))
        wait(lambda: any(e["kind"] == "turn.done" for e in store.events(sid)))
        assert job()["epoch"] == 2 and job()["id"] == saved["id"]
        assert len([e for e in store.events(sid) if e["kind"] == "job.done"]) == 1
    finally:
        for proc in procs:
            stop(proc)


def race(path, gate, results):
    # Windows spawn 模式重新打开数据库，验证独立进程争抢同一条会话。
    store = Store(path)
    gate.wait()
    row = store.claim("turns", 10)
    results.put(row)


def test_claim_and_fence(tmp_path):
    store = Store(tmp_path / "db")
    store.submit(store.create_session(), "run")
    mp = multiprocessing.get_context("spawn")
    gate, results = mp.Event(), mp.Queue()
    children = [
        mp.Process(target=race, args=(store.path, gate, results)) for _ in range(2)
    ]
    for child in children:
        child.start()
    gate.set()
    try:
        rows = [results.get(timeout=15), results.get(timeout=15)]
    finally:
        for child in children:
            child.join(10)
            if child.is_alive():
                child.kill()
                child.join()
    assert sum(bool(r) for r in rows) == 1
    old = next(r for r in rows if r)
    # 模拟租约到期，旧执行者迟到提交时必须被事务拒绝。
    with store.transaction() as db:
        db.execute("UPDATE turns SET until=0")
    new = store.claim("turns", 10)
    assert new["epoch"] > old["epoch"]
    with pytest.raises(LostLease), Lease(store, "turns", old, 10).write():
        pass


def test_unknown_job_needs_confirmation(tmp_path):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    turn = store.submit(sid, "charge")

    def agent(ctx):
        return ctx.run_job("charge", "charge", {})

    run_worker(store, agent, once=True)
    store.claim("jobs", 10, ["charge"])
    with store.transaction() as db:
        db.execute("UPDATE jobs SET until=0")
    assert not store.claim("jobs", 10, ["charge"])
    store.resolve(turn, "charge", "receipt")
    run_worker(store, agent, once=True)
    assert store.events(sid)[-1]["data"]["result"] == "receipt"


def test_real_http_reconnect(tmp_path):
    store = Store(tmp_path / "db")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    message = {
        "message_id": "hello", "chat_type": "direct", "chat_id": "room/demo",
        "sender_id": "user", "text": "hello",
    }
    path = base + "/conversations/direct/room/demo/events"

    def start():
        return subprocess.Popen([
            sys.executable, "-m", "superagent_runtime.cli", "api", "--db", store.path,
            "--port", str(port),
        ])

    def post(body):
        req = urllib.request.Request(
            base + "/messages",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=4) as response:
            assert response.status == 202
            return json.load(response)

    def ready():
        try:
            return post(message)
        except OSError:
            if proc.poll() is not None:
                raise RuntimeError("API 启动失败")

    def read(url, count, header=None):
        headers = {} if header is None else {"Last-Event-ID": str(header)}
        ids = []
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=5) as stream:
            for line in stream:
                if line.startswith(b"id: "):
                    ids.append(int(line[4:]))
                    if len(ids) == count:
                        break
        return ids

    proc = start()
    try:
        reply = wait(ready)
        assert post(message) == reply
        with store.transaction() as db:
            assigned = Router(store).assign(db, reply["trigger_id"], title="HTTP 测试")
        with pytest.raises(urllib.error.HTTPError) as conflict:
            post({**message, "text": "changed"})
        assert conflict.value.code == 409
        with pytest.raises(urllib.error.HTTPError) as unknown:
            post({**message, "chat_id": "another", "reply_to_task_id": assigned["ticket_id"]})
        assert unknown.value.code == 404

        snapshot_path = base + f"/conversations/direct/room/demo/tasks/{assigned['ticket_id']}/snapshot"
        with urllib.request.urlopen(snapshot_path, timeout=4) as response:
            snapshot = json.load(response)
        assert snapshot["state"] == "ready" and snapshot["current_turn"]["turn_id"] == assigned["turn_id"]

        # 客户端断线后关掉 Router，Worker 仍把状态和结果提交到同一数据库。
        first = read(path + "?after=0", 1)
        stop(proc)
        run_worker(store, lambda ctx: {"reply": "ok"}, once=True)
        sid = Router(store).conversation("direct", message["chat_id"])
        events = store.events(sid)
        assert [item["kind"] for item in events] == [
            "message.routing", "message.accepted", "task.queued", "message.routed", "task.running", "task.succeeded",
        ]
        proc = start()
        assert wait(ready) == reply
        expected = [item["id"] for item in events]
        assert first + read(path + "?after=bad", len(expected) - 1, header=first[-1]) == expected
        # 新客户端先拿排队快照，只补读之后的两个 SSE 状态变更；重查快照可以直接拿到结算结果。
        assert read(path, 2, header=snapshot["event_cursor"]) == expected[-2:]
        with urllib.request.urlopen(snapshot_path, timeout=4) as response:
            completed = json.load(response)
        assert completed["state"] == "done" and completed["current_turn"] is None
        assert completed["last_result"]["reply"] == "ok" and completed["event_cursor"] == str(expected[-1])
    finally:
        stop(proc)
