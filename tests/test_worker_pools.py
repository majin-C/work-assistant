"""用临时队列验证两个池的独立扩容、回收、忙闲登记及看板可见范围。"""

import os
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from superagent_runtime import Store, run_worker
from superagent_runtime.api import create_app
from superagent_runtime.runtime import IDLE_SECONDS
from superagent_runtime.supervisor import Slot, demo_slots, dispatch, pool_status


def test_enqueue_wakes_only_after_commit(tmp_path):
    """用真实回环套接字验证跨连接通知。回滚、未提交的请求都不能唤醒进程。"""
    store = Store(tmp_path / "db")
    sid = store.create_session()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.setblocking(False)
        with store.transaction() as db:
            db.execute("INSERT INTO queue_wakeup VALUES(1,?,0)", (listener.getsockname()[1],))
        with pytest.raises(ValueError, match="放弃"):
            with store.transaction() as db:
                store.new_turn(db, sid, {})
                raise ValueError("放弃")
        with store.transaction() as db:
            assert not db.execute("SELECT pending FROM queue_wakeup").fetchone()[0]
            store.new_turn(db, sid, {})
            store.new_turn(db, sid, {})
            with pytest.raises(BlockingIOError):
                listener.recv(1)
        listener.settimeout(2)
        assert listener.recv(1) == b"1"
        listener.setblocking(False)
        with pytest.raises(BlockingIOError):
            listener.recv(1)


def test_warm_worker_receives_pipe_notification(tmp_path):
    """一个空闲进程可直接复用。排队两项时只需额外启动一个进程。"""
    slots, templates = demo_slots(str(tmp_path / "db"), 8000, 10)
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
        slots.append(Slot("agent-1", templates["agent"], process=SimpleNamespace(stdin=writer)))
        dispatch(slots, templates, {"agent": {"queued": 2, "busy": 0, "available": ["agent-1"], "max": 6}})
        assert slots[-1].name == "agent-2" and len(slots) == 5
        writer.close()
        assert reader.read() == b"1"


def test_growth_from_zero_and_honors_limits(tmp_path):
    """冷启动只创建有积压的池。启动中的进程占用名额，池回收后可再次从零启动。"""
    slots, templates = demo_slots(str(tmp_path / "db"), 8000, 10)
    assert [s.name for s in slots] == ["router", "router-agent", "dream"]
    demand = {"agent": {"busy": 0, "queued": 0, "available": [], "max": 6},
              "tool": {"busy": 0, "queued": 1, "available": [], "max": 8}}
    dispatch(slots, templates, demand)
    assert len(slots) == 4 and slots[-1].name == "tool-1"
    dispatch(slots, templates, demand)
    assert len(slots) == 4
    slots.pop()
    demand["agent"]["queued"] = 7
    demand["tool"]["queued"] = 30
    dispatch(slots, templates, demand)
    workers = {s.name: s.command for s in slots[3:]}
    assert len(workers) == 14
    assert workers["agent-6"][-1] == "superagent_runtime.chat_agent"
    assert workers["tool-8"][-1] == "superagent_runtime.sandbox_tool"
    # 编号不是永久身份。不同进程依次空闲后，下一次扩容应优先填补编号空缺。
    slots.remove(next(s for s in slots if s.name == "tool-4"))
    demand["tool"]["busy"] = 7
    dispatch(slots, templates, demand)
    assert slots[-1].name == "tool-4" and len(slots) == len({s.name for s in slots})


def test_queue_excludes_blocked_and_unsupported_work(tmp_path):
    """多个排队轮次只取同会话队首。沙箱工具受 Workspace 串行限制，本机统计可并行。"""
    store = Store(tmp_path / "db")
    sid = store.create_session()
    first = store.submit(sid, {})
    store.submit(sid, {})
    second = store.submit(store.create_session(), {})
    with store.transaction() as db:
        assert pool_status(db, time.time())["agent"]["queued"] == 2
        db.execute("UPDATE turns SET state='waiting' WHERE id=?", (first,))
        # 只可领取第二个会话的 read 和第一个会话的 analyze_text。
        for i, (turn, name, state) in enumerate([
            (first, "bash", "review"), (first, "github_verify", "ready"), (first, "analyze_text", "ready"),
            (second, "read", "ready"), (second, "bash", "ready"), (second, "unknown", "ready"),
            (second, "analyze_text", "running"),
        ]):
            db.execute("""INSERT INTO jobs(id,turn,key,name,args,policy,state)
                          VALUES(?,?,?,?,'{}','never',?)""", (str(i), turn, str(i), name, state))
        pools = pool_status(db, time.time())
        assert pools["agent"] == {"min": 0, "max": 6, "total": 0, "busy": 0, "idle": 0, "queued": 1}
        assert pools["tool"]["queued"] == 2 and pools["tool"]["max"] == 8
        db.execute("UPDATE jobs SET state='done' WHERE id='0'")
        assert pool_status(db, time.time())["tool"]["queued"] == 3


def test_elastic_start_failure_only_retries_its_own_slot(tmp_path, monkeypatch):
    """模拟操作系统拒绝创建额外进程，检查凭证隔离、等待重启状态和退避时间。"""
    store = Store(tmp_path / "db")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "private")
    monkeypatch.setenv("FEISHU_APP_SECRET", "private")

    def reject(command, *, env, **options):
        assert env["SUPERAGENT_SLOT"] == "tool-3"
        assert "DEEPSEEK_API_KEY" not in env and "FEISHU_APP_SECRET" not in env
        raise OSError("模拟启动失败")

    monkeypatch.setattr(subprocess, "Popen", reject)
    slot = Slot("tool-3", ["tool"])
    slot.launch(store, 10)
    assert slot.process is None and slot.start_after == 10.25
    with store.connection() as db:
        row = db.execute("SELECT state,pid FROM process_slots WHERE name='tool-3'").fetchone()
        assert tuple(row) == ("restarting", None)


def test_process_dashboard_tracks_real_claims_and_expires(tmp_path):
    """看板只显示受管进程的必要信息，任务结束后清空关联，心跳过期后隐藏旧 PID。"""
    store = Store(tmp_path / "db")
    now = time.time()
    with store.transaction() as db:
        store.new_session(db, "room", None, role="router")
        store.new_session(db, "task", "room", title="本机测试")
        for name in ("supervisor", "agent-1", "tool-3"):
            db.execute("INSERT INTO process_slots VALUES(?,?,'running',?,?,NULL,NULL)",
                       (name, os.getpid(), now - 15, now))
    turn = store.submit("task", {"message": "消息私有内容"})
    url = "/api/dashboard/processes"
    with TestClient(create_app(store), base_url="http://127.0.0.1:8000") as client:
        assert client.get(url, headers={"origin": "https://example.com"}).status_code == 403

        def inspect(name):
            response = client.get(url)
            assert response.headers["cache-control"] == "no-store" and "私有内容" not in response.text
            data = response.json()
            assert data["online"] and data["idle_seconds"] == 60
            row = next(p for p in data["processes"] if p["name"] == name)
            assert row["pid"] == os.getpid() and row["uptime"] >= 15
            return row

        def work(ctx):
            row = inspect("agent-1")
            assert row["state"] == "busy" and row["turn_id"] == turn and row["title"] == "本机测试"
            return ctx.start_job("check", "analyze_text", {"text": "参数私有内容"})

        def analyze(job, args):
            row = inspect("tool-3")
            assert row["elastic"] and row["task_id"] == "task" and row["tool"] == "analyze_text"
            return {"done": True}

        store.register_slot("agent-1")
        assert run_worker(store, work, once=True)
        assert inspect("agent-1")["state"] == "idle"
        store.register_slot("tool-3")
        assert run_worker(store, tools={"analyze_text": analyze}, once=True)
        assert inspect("tool-3")["turn_id"] is None
        with store.transaction() as db:
            # 运行库会把回调异常写为失败记录，这里必须确认回调中的状态断言都已执行成功。
            assert db.execute("SELECT state FROM turns WHERE id=?", (turn,)).fetchone()[0] == "done"
            assert db.execute("SELECT state FROM jobs WHERE turn=?", (turn,)).fetchone()[0] == "done"
            db.execute("UPDATE process_slots SET changed=0 WHERE name='supervisor'")
        assert client.get(url).json()["processes"] == []


def test_idle_timeout_restarts_after_work(tmp_path, monkeypatch):
    """长任务耗时不计入空闲窗口。即使有连续负载，也要等最后一项工作之后再计满 60 秒。"""
    from superagent_runtime import runtime

    store = Store(tmp_path / "db")
    store.submit(store.create_session(), {})
    elapsed = 0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def work(ctx):
        advance(120)
        return {"done": True}

    # 只替换运行循环使用的单调时钟，SQLite 租约和心跳线程沿用真实时间。
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=advance, time=time.time,
                                                        time_ns=time.time_ns))
    # 无工作时必须只等待一次派工信号，不能每隔 100 毫秒反复查询数据库。
    waits = []

    def wait(seconds):
        waits.append(seconds)
        advance(seconds)

    run_worker(store, work, wake=SimpleNamespace(clear=lambda: None, wait=wait))
    assert waits == [IDLE_SECONDS]
    assert elapsed == 180


def test_idle_worker_exits_cleanly_with_parent_pipe_open():
    """监督器仍在运行时，子进程必须能正常退出，否则会被误判为崩溃后重新拉起。"""
    code = ("from superagent_runtime.supervisor import watch_parent; "
            "import time; watch_parent(); time.sleep(.1)")
    with subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE) as child:
        try:
            assert child.wait(timeout=8) == 0
        finally:
            child.stdin.close()
