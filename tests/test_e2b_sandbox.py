"""Workspace 测试使用真实工具队列与 SQLite，只替换 E2B SDK 的网络边界。"""

import base64
import io
import json
import os
import shlex
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from superagent_runtime import Store, chat_agent, llm, router_agent, run_worker, runtime, sandbox_tool
from superagent_runtime.api import create_app
from superagent_runtime.builtin_tools import Bash, Builtins, JobID, JobKill, Read, ReadImage
from superagent_runtime.runtime import Lease, Turn, finish_turn
from superagent_runtime.sandbox_guest import CANCEL_DIR, USER
from superagent_runtime.store import Suspend
from superagent_runtime.supervisor import demo_slots


def image_bytes():
    image = io.BytesIO()
    Image.new("RGB", (20, 10), "blue").save(image, format="PNG")
    return image.getvalue()


class FakeSandbox:
    """一个 SDK 沙箱对象代表一块独立磁盘，重连时返回同一个对象。"""

    def __init__(self, sandbox_id):
        self.sandbox_id = sandbox_id
        self.commands = SimpleNamespace(run=self.run)
        self.files = SimpleNamespace(read=self.read, write=self.write)
        self.disk = {}
        self.marks = set()
        self.commands_run = []
        self.bootstrap_count = 0
        self.execute = lambda payload: self.success()
        self.cancelled = threading.Event()

    @staticmethod
    def success(stdout="", exit_code=0):
        return {"stdout": stdout, "stderr": "", "exit_code": exit_code, "timed_out": False}

    def run(self, command, *, user, **options):
        assert user == "root"
        if command.startswith("(id -u "):
            self.bootstrap_count += 1
            return SimpleNamespace()
        operation, raw = shlex.split(command)[-2:]
        payload = json.loads(raw)
        self.commands_run.append((operation, payload, options))
        if operation == "inspect":
            requested = payload["file_path"]
            path = requested if requested.startswith("/") else "/workspace/" + requested
            if path not in self.disk:
                reply = {"error": "工作区文件不存在"}
            elif len(self.disk[path]) > payload["limit"]:
                reply = {"error": "文件超过工具大小上限"}
            else:
                reply = {"path": path}
            return SimpleNamespace(stdout=json.dumps(reply))
        assert operation == "bash" and options["background"]
        return SimpleNamespace(pid=123, wait=lambda: SimpleNamespace(stdout=json.dumps(self.execute(payload))))

    def read(self, path, *, format, user, **_):
        assert format == "bytes" and user == USER
        return self.disk[path]

    def write(self, path, value, *, user, **_):
        # 唯一直接写入是传给受信命令的取消标记，业务文件不会从主机上传。
        assert path.startswith(CANCEL_DIR.as_posix() + "/") and user == "root" and value == "cancel"
        self.marks.add(path.rsplit("/", 1)[-1])
        self.cancelled.set()


@pytest.fixture
def cloud(monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "fixture")
    instances, creates, connects = {}, [], []

    def create(**options):
        creates.append(options)
        sandbox = FakeSandbox(f"e2b-{len(creates)}")
        instances[sandbox.sandbox_id] = sandbox
        return sandbox

    def connect(sandbox_id, **options):
        connects.append((sandbox_id, options))
        return instances[sandbox_id]

    sdk = SimpleNamespace(create=create, connect=connect)
    monkeypatch.setitem(sys.modules, "e2b", SimpleNamespace(Sandbox=sdk))
    return SimpleNamespace(instances=instances, creates=creates, connects=connects, sdk=sdk)


def toolbox(store, sid=None):
    store.submit(sid or store.create_session(), {"request": "Workspace 测试"})
    return claim_box(store)


def claim_box(store):
    return Builtins(Turn(Lease(store, "turns", store.claim("turns", 60), 60)))


def enqueue_bash(box, key="bash", command="printf OK"):
    args = Bash(description="测试工作区", command=command, run_in_background=True)
    return box.execute(key, "bash", args)["job_id"]


def run_file_tool(store, box, key, name, args):
    """读文件先挂起当前轮，再由工具进程执行。新 Worker 从同一 SQLite 轮次恢复。"""
    with pytest.raises(Suspend):
        box.execute(key, name, args)
    fresh_store = Store(store.path)
    assert run_worker(fresh_store, tools=sandbox_tool.TOOLS, once=True)
    resumed = claim_box(fresh_store)
    value = resumed.execute(key, name, args)
    return resumed, value


def binding(store, sid):
    with store.connection() as db:
        return db.execute("SELECT sandbox_id FROM workspace_sandboxes WHERE sid=?", (sid,)).fetchone()[0]


@pytest.mark.parametrize("settle_at", [0.1, 1.0, None], ids=["short", "at-deadline", "after-park"])
def test_bash_fast_wait_preserves_job_and_turn(tmp_path, cloud, monkeypatch, settle_at):
    """在实际 SQLite 登记与到点复查之间控制结算顺序，E2B 仅替换网络调用。"""
    store = Store(tmp_path / "db")
    with store.transaction() as db:
        store.new_session(db, "chat", None, role="router")
        store.new_session(db, "task", "chat")
    turn = store.submit("task", "检查工作区")
    tool_store = Store(store.path)
    args = Bash(description="检查工作区", command="printf OK")
    clock = 0.0
    finished = False

    def sleep(seconds):
        nonlocal clock, finished
        clock += seconds
        if settle_at is not None and clock >= settle_at and not finished:
            # 工具进程必须在 Agent 持有原轮次期间就能确认结果。
            assert run_worker(tool_store, tools=sandbox_tool.TOOLS, once=True)
            finished = True

    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: clock, sleep=sleep,
                                                        time=time.time, time_ns=time.time_ns))

    def agent(ctx):
        return Builtins(ctx).execute("pi.tool.0.0", "bash", args)

    assert run_worker(store, agent, once=True)
    with store.connection() as db:
        origin = db.execute("SELECT state,epoch FROM turns WHERE id=?", (turn,)).fetchone()
        job_id = db.execute("SELECT id FROM jobs WHERE turn=?", (turn,)).fetchone()[0]
    assert tuple(origin) == ("waiting" if settle_at is None else "done", 1)
    assert clock == pytest.approx(1.0 if settle_at is None else settle_at)

    if settle_at is None:
        # 超出窗口后 Agent 可领取其他 Session，之后原轮次只恢复一次。
        store.submit(store.create_session(), "另一条任务")
        assert run_worker(store, lambda ctx: {"reply": ctx.prompt}, once=True)
        assert run_worker(tool_store, tools=sandbox_tool.TOOLS, once=True)
        assert run_worker(store, agent, once=True)

    with store.connection() as db:
        origin = db.execute("SELECT state,epoch,output FROM turns WHERE id=?", (turn,)).fetchone()
        [job] = db.execute("SELECT id,state,epoch,background FROM jobs WHERE turn=?", (turn,)).fetchall()
    assert (origin["state"], origin["epoch"]) == ("done", 2 if settle_at is None else 1)
    assert tuple(job) == (job_id, "done", 1, 0)
    result = json.loads(origin["output"])
    assert result["job_id"] == job_id and result["result"]["exit_code"] == 0
    [sandbox] = cloud.instances.values()
    assert len(sandbox.commands_run) == 1
    scheduling = [event["kind"] for event in store.events("chat") if event["data"].get("job_id") == job_id]
    assert scheduling == (["task.waiting_tool", "task.progress", "task.progress", "task.queued"]
                          if settle_at is None else ["task.progress", "task.progress"])


def test_dashboard_follows_http_message_through_router_worker_and_e2b_job(tmp_path, cloud, monkeypatch):
    """只替换模型和 SDK，实际运行消息入口、角色循环、作业和看板查询。"""
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")

    def model(messages, **options):
        if messages[-1]["role"] == "tool":
            return {"role": "assistant", "content": "已完成此轮"}
        context = json.loads(messages[1]["content"])
        if "related_tickets" in context:
            name, args = "orchestrator_route", {"decisions": [{"trigger_id": context["trigger_id"],
                          "kind": "accept", "title": "检查 Workspace"}]}
        else:
            name, args = "bash", {"command": "printf OK", "description": "检查 Workspace"}
        return {"role": "assistant", "content": "", "tool_calls": [{"id": "call", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}]}

    monkeypatch.setattr(llm, "request", model)
    with TestClient(create_app(store)) as client:
        overview = "/api/dashboard/tasks"
        response = client.post("/messages", json={"chat_type": "direct", "chat_id": "local", "message_id": "1",
                                                   "sender_id": "tester", "text": "检查 Workspace"})
        assert response.status_code == 202 and response.json()["action"] == "routing"
        assert client.get(overview).json()["tasks"] == []
        assert run_worker(store, router_agent.run_turn, queue="router", once=True)
        [task] = client.get(overview).json()["tasks"]
        assert task["state"] == "ready"
        url, turn = f"{overview}/{task['task_id']}", task["current_turn"]

        assert run_worker(store, chat_agent.run_turn, once=True)
        steps = client.get(url, params={"turn": turn}).json()["steps"]
        assert [(step["kind"], step["state"]) for step in steps] == [
            ("routing", "done"), ("model", "done"), ("tool", "ready"),
        ]
        assert steps[2]["name"] == "bash" and steps[2]["duration_ms"] is None

        assert run_worker(Store(store.path), tools=sandbox_tool.TOOLS, once=True)
        assert run_worker(Store(store.path), chat_agent.run_turn, once=True)
        completed = client.get(url, params={"turn": turn}).json()["steps"]
        assert completed[2]["state"] == "done"
        assert completed[2]["queue_ms"] >= 0 and completed[2]["duration_ms"] >= 0
        assert [step["kind"] for step in completed] == ["routing", "model", "tool", "model"]
        assert client.get(url).json()["turns"] == [{"turn_id": turn, "state": "done"}]
        [sandbox] = cloud.instances.values()
        assert sandbox.commands_run[0][1]["command"] == "printf OK"


def test_bash_text_and_image_use_one_workspace_after_restarting_workers(tmp_path, cloud):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    sid = box.ctx.session_id
    first = enqueue_bash(box, "first")
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    sandbox_id = binding(store, sid)
    sandbox = cloud.instances[sandbox_id]

    def edit(payload):
        if payload["command"] == "write":
            sandbox.disk["/workspace/说明.txt"] = b"first\nsecond"
            sandbox.disk["/workspace/figure.png"] = image_bytes()
        return sandbox.success()

    sandbox.execute = edit
    job_id = enqueue_bash(box, "write", command="write")
    assert run_worker(Store(store.path), tools=sandbox_tool.TOOLS, once=True)
    assert box.job(first)["progress"]["sandbox_id"] == box.job(job_id)["progress"]["sandbox_id"] == sandbox_id
    assert sandbox.bootstrap_count == 1

    # 完成原轮后，从新 Store 实例提交下一轮。远端文件仍可被原 Workspace 的两个读取工具访问。
    finish_turn(box.ctx, {"reply": "已写入"})
    assert not run_worker(store, lambda ctx: {"silent": True}, once=True)
    box = toolbox(Store(store.path), sid)
    box, note = run_file_tool(store, box, "note", "read", Read(file_path="说明.txt", offset=2))
    box, image = run_file_tool(store, box, "image", "read_image", ReadImage(file_path="/workspace/figure.png"))
    assert note["text"] == "2: second"
    assert (image["width"], image["height"]) == (20, 10)
    assert image["image"].startswith("data:image/jpeg;base64,")
    assert not (box.directory / "说明.txt").exists() and not (box.directory / "figure.png").exists()
    assert not (tmp_path / "sandbox-jobs").exists()
    assert len(cloud.creates) == 1
    assert cloud.creates[0]["metadata"] == {"workspace_id": sid}
    assert cloud.creates[0]["idempotency_key"] == sid
    assert cloud.creates[0]["lifecycle"] == {"on_timeout": "pause"}
    assert cloud.creates[0]["allow_internet_access"] is False
    assert cloud.creates[0]["network"] == {"allow_public_traffic": False}
    assert [identifier for identifier, _ in cloud.connects] == [sandbox_id] * 3

    # 不同 Session 可以创建自己的沙箱，即使试读同名文件也无法看到上一题的文件。
    finish_turn(box.ctx, {"reply": "已读取"})
    other = toolbox(Store(store.path))
    other, missing = run_file_tool(store, other, "missing", "read", Read(file_path="说明.txt"))
    assert missing == {"error": "工作区文件不存在"}
    assert binding(store, other.ctx.session_id) != sandbox_id


def test_connection_failure_keeps_binding_instead_of_creating_empty_workspace(tmp_path, cloud, monkeypatch):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    enqueue_bash(box)
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    sid = box.ctx.session_id
    sandbox_id = binding(store, sid)

    def unavailable(*args, **kwargs):
        raise TimeoutError("连接失败")

    monkeypatch.setattr(cloud.sdk, "connect", unavailable)
    box, value = run_file_tool(store, box, "unavailable", "read", Read(file_path="result.txt"))
    assert sandbox_id in value["error"] and len(cloud.creates) == 1
    assert binding(store, sid) == sandbox_id


def test_bootstrap_interruption_retries_in_the_original_workspace(tmp_path, cloud, monkeypatch):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    original = cloud.sdk.create

    def create(**options):
        sandbox = original(**options)

        def first_bootstrap(command, **kwargs):
            sandbox.commands.run = sandbox.run
            raise ConnectionError("初始化响应中断")

        sandbox.commands.run = first_bootstrap
        return sandbox

    monkeypatch.setattr(cloud.sdk, "create", create)
    first = enqueue_bash(box, "init")
    second = enqueue_bash(box, "retry")
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    assert box.job(first)["state"] == "failed"
    sandbox_id = binding(store, box.ctx.session_id)
    assert run_worker(Store(store.path), tools=sandbox_tool.TOOLS, once=True)
    assert box.job(second)["state"] == "done" and len(cloud.creates) == 1
    assert cloud.connects[0][0] == sandbox_id


def test_cancel_waits_for_remote_exit_and_keeps_workspace(tmp_path, cloud):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    enqueue_bash(box, "warm")
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    sandbox_id = binding(store, box.ctx.session_id)
    sandbox = cloud.instances[sandbox_id]
    started, can_finish = threading.Event(), threading.Event()

    def write_and_wait(payload):
        if payload["command"] == "slow":
            sandbox.disk["/workspace/item.txt"] = b"written before cancel"
            started.set()
            assert sandbox.cancelled.wait(8)
            assert can_finish.wait(8)
        else:
            assert sandbox.disk["/workspace/item.txt"] == b"written before cancel"
        return sandbox.success()

    sandbox.execute = write_and_wait
    slow = enqueue_bash(box, "slow", command="slow")
    later = enqueue_bash(box, "later", command="later")
    worker = threading.Thread(target=run_worker, args=(store,), kwargs={"tools": sandbox_tool.TOOLS, "once": True})
    worker.start()
    try:
        assert started.wait(8)
        cancelled = box.execute("cancel", "job_kill", JobKill(job_id=slow, reason="取消测试"))
        assert cancelled["state"] == "running" and cancelled["cancel_requested"]
        assert sandbox.cancelled.wait(8) and sandbox.marks == {slow}
        # 即使已经发出取消信号，上一条命令确认退出前也不能推进下一个 Job。
        assert not run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    finally:
        can_finish.set()
        worker.join(10)
    assert not worker.is_alive()
    assert box.job(slow)["state"] == "failed" and box.job(slow)["error"] == "取消测试"
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    assert box.job(later)["progress"]["sandbox_id"] == sandbox_id and box.job(later)["state"] == "done"
    assert len(cloud.creates) == 1


def test_uncertain_bash_blocks_reads_only_in_its_workspace(tmp_path, cloud):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    enqueue_bash(box, "warm")
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    sandbox_id = binding(store, box.ctx.session_id)

    def lost_stream(payload):
        cloud.instances[sandbox_id].disk["/workspace/partial.txt"] = b"effect already exists"
        raise ConnectionError("stream lost")

    cloud.instances[sandbox_id].execute = lost_stream
    uncertain = enqueue_bash(box, "uncertain")
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    job = box.job(uncertain)
    assert job["state"] == "review" and job["progress"]["sandbox_id"] == sandbox_id
    with pytest.raises(Suspend):
        box.execute("read", "read", Read(file_path="partial.txt"))
    assert not run_worker(store, tools=sandbox_tool.TOOLS, once=True)

    other = toolbox(store)
    other_job = enqueue_bash(other)
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    assert other.job(other_job)["state"] == "done"
    # 人工确认远端作业已结束后，是该远端磁盘上的实际文件决定读取结果。
    store.resolve(box.ctx.id, "uncertain", {"stdout": "已确认"})
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    restored = claim_box(store)
    assert restored.execute("read", "read", Read(file_path="partial.txt"))["text"] == "1: effect already exists"


def test_read_errors_do_not_use_local_business_files(tmp_path, cloud):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    sid = box.ctx.session_id
    (box.directory / "sample.txt").write_text("旧本机副本", encoding="utf-8")
    box, missing = run_file_tool(store, box, "missing", "read", Read(file_path="sample.txt"))
    assert missing == {"error": "工作区文件不存在"}
    sandbox = cloud.instances[binding(store, sid)]
    sandbox.disk["/workspace/bad.png"] = b"not an image"
    _, invalid = run_file_tool(store, box, "invalid", "read_image", ReadImage(file_path="bad.png"))
    assert invalid["error"]


def test_missing_credentials_returns_actionable_tool_error(tmp_path, monkeypatch):
    monkeypatch.delenv("E2B_API_KEY", raising=False)
    store = Store(tmp_path / "db")
    box = toolbox(store)
    _, result = run_file_tool(store, box, "read", "read", Read(file_path="a.txt"))
    assert "E2B_API_KEY" in result["error"]


def test_guest_rejects_escape_and_caps_files(tmp_path, monkeypatch):
    from superagent_runtime import sandbox_guest

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    file = workspace / "报告.txt"
    file.write_bytes(b"abc")
    monkeypatch.setattr(sandbox_guest, "WORKSPACE", workspace)
    assert sandbox_guest.inspect_file({"file_path": "报告.txt", "limit": 3})["path"] == file.as_posix()
    with pytest.raises(ValueError, match="上限"):
        sandbox_guest.inspect_file({"file_path": "报告.txt", "limit": 2})
    with pytest.raises(ValueError, match="工作区"):
        sandbox_guest.inspect_file({"file_path": "../private.txt", "limit": 3})


def test_guest_keeps_bounded_unicode_tail():
    from superagent_runtime import sandbox_guest

    output = "丢弃" * 30_000 + "\n" + "读取📄" * 48_000
    tail = bytearray()
    sandbox_guest.collect_output(io.BufferedReader(io.BytesIO(output.encode())), tail)
    assert len(tail) == 4 * sandbox_guest.OUTPUT_CHARS
    assert tail.decode("utf-8", errors="replace")[-sandbox_guest.OUTPUT_CHARS:] == output[-sandbox_guest.OUTPUT_CHARS:]


def test_only_tool_processes_receive_sandbox_credentials(monkeypatch):
    from superagent_runtime import supervisor

    slots = demo_slots("example.db", 8000, 10, feishu=True)
    received = {}
    monkeypatch.setenv("E2B_API_KEY", "fixture")

    def launch(command, **kwargs):
        slot = next(slot for slot in slots if slot.command is command)
        received[slot.name] = "E2B_API_KEY" in kwargs["env"]
        return SimpleNamespace(stdin=io.BytesIO(), pid=1, wait=lambda timeout: 0)

    def stop_after_start(_delay):
        raise KeyboardInterrupt

    monkeypatch.setattr(supervisor.subprocess, "Popen", launch)
    monkeypatch.setattr(supervisor.time, "sleep", stop_after_start)
    with pytest.raises(KeyboardInterrupt):
        supervisor.supervise(slots)
    assert set(received) == {s.name for s in slots}
    assert {name for name, has_key in received.items() if has_key} == {"tool-1", "tool-2"}


@pytest.mark.skipif(os.getenv("SUPERAGENT_TEST_E2B") != "1", reason="真实 E2B 联调需显式开启")
def test_live_workspace_files_survive_pause_and_resumed_tools(tmp_path, track_live_workspace):
    from dotenv import load_dotenv
    from e2b import Sandbox

    load_dotenv()
    sandbox_tool.require_e2b_key()
    store = Store(tmp_path / "db")
    track_live_workspace(store.path)
    box = toolbox(store)
    sid = box.ctx.session_id
    encoded = base64.b64encode(image_bytes()).decode("ascii")
    command = f"printf 'first\nsecond\n' > report.txt; printf %s {encoded} | base64 -d > figure.png; id -u"
    job = enqueue_bash(box, command=command)
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    written = box.execute("output", "job_output", JobID(job_id=job))
    assert written["state"] == "done", written
    assert written["result"]["exit_code"] == 0 and int(written["result"]["stdout"].strip()) > 0
    sandbox_id = binding(store, sid)
    assert Sandbox.pause(sandbox_id, request_timeout=30)
    box, report = run_file_tool(store, box, "text", "read", Read(file_path="report.txt"))
    box, figure = run_file_tool(store, box, "figure", "read_image", ReadImage(file_path="figure.png"))
    assert report["text"] == "1: first\n2: second"
    assert (figure["width"], figure["height"]) == (20, 10)
    assert binding(store, sid) == sandbox_id
    assert not (box.directory / "report.txt").exists()
