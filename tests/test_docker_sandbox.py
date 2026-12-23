"""Workspace 测试使用真实工具队列与 SQLite，只替换本地 sbx 命令边界。"""

import base64
import io
import json
import os
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from superagent_runtime import Store, chat_agent, llm, router_agent, run_worker, runtime, sandbox_tool
from superagent_runtime.api import create_app
from superagent_runtime.builtin_tools import Bash, Builtins, JobOutput, JobKill, Read, ReadImage
from superagent_runtime.runtime import Lease, Turn, finish_turn
from superagent_runtime.sandbox_guest import CANCEL_DIR, USER
from superagent_runtime.store import Suspend
from superagent_runtime import docker_sandbox


def image_bytes():
    image = io.BytesIO()
    Image.new("RGB", (20, 10), "blue").save(image, format="PNG")
    return image.getvalue()


class FakeSandbox:
    """每个虚拟机有独立的客体文件、执行记录和取消信号。"""

    def __init__(self):
        self.disk = {}
        self.marks = set()
        self.commands_run = []
        self.bootstrap_count = 0
        self.execute = lambda payload: self.success()
        self.cancelled = threading.Event()

    @staticmethod
    def success(stdout="", exit_code=0):
        return {"stdout": stdout, "stderr": "", "exit_code": exit_code, "timed_out": False}

    def run(self, args, data):
        if "/bin/sh" in args:
            assert f"useradd --create-home --shell /bin/bash {USER}" in args[-1]
            self.bootstrap_count += 1
            return b""
        if "/usr/bin/touch" in args:
            assert args[-1].startswith(CANCEL_DIR.as_posix() + "/")
            self.marks.add(args[-1].rsplit("/", 1)[-1])
            self.cancelled.set()
            return b""
        operation, payload = args[-1], json.loads(data)
        assert "-i" in args and "-t" not in args and sandbox_tool.GUEST in args
        self.commands_run.append((operation, payload))
        if operation == "read":
            assert f"--reuid={USER}" in args
            requested = payload["file_path"]
            path = requested if requested.startswith("/") else "/workspace/" + requested
            if path not in self.disk:
                reply = {"error": "工作区文件不存在"}
            elif len(self.disk[path]) > payload["limit"]:
                reply = {"error": "文件超过工具大小上限"}
            else:
                reply = {"content": base64.b64encode(self.disk[path]).decode()}
        else:
            assert operation == "bash" and payload["command"] not in args
            reply = self.execute(payload)
        return json.dumps(reply).encode()


@pytest.fixture
def local(monkeypatch):
    """保留生产 CLI 参数、SQLite 租约和进程调度。仅替换真正访问 sbx 的函数。"""
    state = SimpleNamespace(instances={}, creates=[], denied=[], secrets=b"", rules=[
        {"id": "default-deny-all", "decision": "deny", "status": "active", "resources": ["**"]},
        {"id": "balanced", "decision": "allow", "status": "active",
         "resources": [*docker_sandbox.GITHUB, "pypi.org:443", "example.com:443"]},
    ])

    def command(*args, data=None, timeout=60):
        if args == ("ls", "-q"):
            return "\n".join(state.instances).encode()
        if args[0] == "create":
            assert args[1:3] == ("shell", "--name")
            # 禁止从远端拉取同名模板，避免不同机器默默使用不同的开发环境。
            assert args[args.index("--template") + 1] == "superagent-base:v2"
            assert args[args.index("--pull") + 1] == "never"
            name = args[3]
            assert name not in state.instances and "--cloud" not in args and "--mount" not in args
            state.creates.append(name)
            state.instances[name] = FakeSandbox()
            return b""
        if args[0] == "secret":
            return state.secrets
        if args[:2] == ("policy", "ls"):
            return json.dumps({"rules": state.rules}).encode()
        if args[:4] == ("policy", "deny", "network", "--sandbox"):
            state.denied.append((args[4], args[5]))
            return b""
        assert args[0] == "exec" and args[2:4] == ("-u", "root")
        name = next(arg for arg in args if arg in state.instances)
        return state.instances[name].run(args, data)

    monkeypatch.setattr(docker_sandbox, "sbx", command)
    return state


def toolbox(store, sid=None):
    store.submit(sid or store.create_session(), {"request": "Workspace 测试"})
    return claim_box(store)


def claim_box(store):
    # 手动认领没有生产 Worker 的心跳线程，给真实虚拟机首次下载模板留出时间。
    return Builtins(Turn(Lease(store, "turns", store.claim("turns", 900), 900)))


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
def test_bash_fast_wait_preserves_job_and_turn(tmp_path, local, monkeypatch, settle_at):
    """在实际 SQLite 登记与到点复查之间控制结算顺序，仅替换虚拟机 CLI 调用。"""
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
    [sandbox] = local.instances.values()
    assert len(sandbox.commands_run) == 1
    scheduling = [event["kind"] for event in store.events("chat") if event["data"].get("job_id") == job_id]
    assert scheduling == (["task.waiting_tool", "task.progress", "task.progress", "task.queued"]
                          if settle_at is None else ["task.progress", "task.progress"])


def test_dashboard_follows_http_message_through_router_worker_and_sbx_job(tmp_path, local, monkeypatch):
    """只替换模型和 sbx，实际运行消息入口、角色循环、作业和看板查询。"""
    # 此用例的虚拟命令只有 pwd 或 printf，前后版本一致；真实快照和队列由子 Agent 联调覆盖。
    monkeypatch.setattr("superagent_runtime.review_gate.snapshot", lambda *a, **kw: {"tree": "same", "diff": ""})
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
        [sandbox] = local.instances.values()
        assert sandbox.commands_run[0][1]["command"] == "printf OK"


def test_bash_text_and_image_use_one_workspace_after_restarting_workers(tmp_path, local):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    sid = box.ctx.session_id
    first = enqueue_bash(box, "first")
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    sandbox_id = binding(store, sid)
    sandbox = local.instances[sandbox_id]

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

    # 完成原轮后，从新 Store 实例提交下一轮。虚拟机内的文件仍可被原 Workspace 的两个读取工具访问。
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
    assert len(local.creates) == 1
    assert local.creates == [sandbox_id]
    assert local.denied[0] == (sandbox_id, "example.com:443,pypi.org:443")

    # 不同 Session 可以创建自己的沙箱，即使试读同名文件也无法看到上一题的文件。
    finish_turn(box.ctx, {"reply": "已读取"})
    other = toolbox(Store(store.path))
    other, missing = run_file_tool(store, other, "missing", "read", Read(file_path="说明.txt"))
    assert missing == {"error": "工作区文件不存在"}
    assert binding(store, other.ctx.session_id) != sandbox_id


def test_connection_failure_keeps_binding_instead_of_creating_empty_workspace(tmp_path, local, monkeypatch):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    enqueue_bash(box)
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    sid = box.ctx.session_id
    sandbox_id = binding(store, sid)

    # 模拟已初始化的虚拟机被外部移除；读取不能触发空白重建。
    local.instances.clear()
    box, value = run_file_tool(store, box, "unavailable", "read", Read(file_path="result.txt"))
    assert sandbox_id in value["error"] and len(local.creates) == 1
    assert binding(store, sid) == sandbox_id


def test_bootstrap_interruption_retries_in_the_original_workspace(tmp_path, local, monkeypatch):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    original = docker_sandbox.initialize

    def first_bootstrap(name):
        monkeypatch.setattr(docker_sandbox, "initialize", original)
        raise RuntimeError("初始化响应中断")

    monkeypatch.setattr(docker_sandbox, "initialize", first_bootstrap)
    first = enqueue_bash(box, "init")
    second = enqueue_bash(box, "retry")
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    assert box.job(first)["state"] == "failed"
    sandbox_id = binding(store, box.ctx.session_id)
    assert run_worker(Store(store.path), tools=sandbox_tool.TOOLS, once=True)
    assert box.job(second)["state"] == "done" and len(local.creates) == 1
    assert local.instances[sandbox_id].bootstrap_count == 1


def test_cancel_waits_for_guest_exit_and_keeps_workspace(tmp_path, local):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    enqueue_bash(box, "warm")
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    sandbox_id = binding(store, box.ctx.session_id)
    sandbox = local.instances[sandbox_id]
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
    assert len(local.creates) == 1


def test_uncertain_bash_blocks_reads_only_in_its_workspace(tmp_path, local):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    enqueue_bash(box, "warm")
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    sandbox_id = binding(store, box.ctx.session_id)

    def lost_stream(payload):
        local.instances[sandbox_id].disk["/workspace/partial.txt"] = b"effect already exists"
        raise ConnectionError("stream lost")

    local.instances[sandbox_id].execute = lost_stream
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
    # 人工确认虚拟机内的作业已结束后，读取结果以虚拟机磁盘上的实际文件为准。
    store.resolve(box.ctx.id, "uncertain", {"stdout": "已确认"})
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    restored = claim_box(store)
    assert restored.execute("read", "read", Read(file_path="partial.txt"))["text"] == "1: effect already exists"


def test_read_errors_do_not_use_local_business_files(tmp_path, local):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    sid = box.ctx.session_id
    (box.directory / "sample.txt").write_text("旧本机副本", encoding="utf-8")
    box, missing = run_file_tool(store, box, "missing", "read", Read(file_path="sample.txt"))
    assert missing == {"error": "工作区文件不存在"}
    sandbox = local.instances[binding(store, sid)]
    sandbox.disk["/workspace/bad.png"] = b"not an image"
    _, invalid = run_file_tool(store, box, "invalid", "read_image", ReadImage(file_path="bad.png"))
    assert invalid["error"]


def test_missing_sbx_returns_actionable_tool_error(tmp_path, monkeypatch):
    monkeypatch.setattr(docker_sandbox.shutil, "which", lambda _: None)
    store = Store(tmp_path / "db")
    box = toolbox(store)
    _, result = run_file_tool(store, box, "read", "read", Read(file_path="a.txt"))
    assert "未找到 Docker Sandboxes" in result["error"]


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


def test_cli_keeps_payload_and_credentials_out_of_command_line(monkeypatch):
    """Windows 上超长中文输入不进入命令行。宿主密钥和监督器的 stdin 也不能传入客体。"""
    payload = ("文件名" * 15000).encode() + b"\0\xff"
    monkeypatch.setattr(docker_sandbox, "require_sbx", lambda: "sbx")
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "FEISHU_APP_SECRET", "DEEPSEEK_API_KEY", "MEMORY_EMBEDDING_API_KEY"):
        monkeypatch.setenv(key, "private")

    def run(command, **options):
        assert command[:3] == ["sbx", "--no-input", "exec"]
        assert not options.get("shell") and len(" ".join(command)) < 1024
        assert "private" not in options["env"].values()
        assert options["input"] == payload and options["timeout"] == 90
        return SimpleNamespace(returncode=0, stdout=payload)

    monkeypatch.setattr(docker_sandbox.subprocess, "run", run)
    assert docker_sandbox.execute("example", "cat", data=payload, timeout=90) == payload


@pytest.mark.parametrize("reason", ["credentials", "policy"])
def test_unsafe_configuration_fails_before_execution(tmp_path, local, reason):
    """缺少隐式拒绝或发现可注入的令牌时，不能交付任何用户输入。"""
    if reason == "credentials":
        local.secrets = b"github\n"
    else:
        local.rules.pop(0)
    store = Store(tmp_path / "db")
    box = toolbox(store)
    job = enqueue_bash(box)
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    assert box.job(job)["state"] == "failed"
    assert not next(iter(local.instances.values())).commands_run


def test_network_rechecks_new_hosts_and_avoids_duplicate_denials(local):
    """已覆盖 TCP/UDP 的域名无需重复修改，新增的非 GitHub 例外会被阻断。"""
    local.rules.append({"id": "deny-pypi", "decision": "deny", "status": "active",
                        "actions": ["net:connect:tcp", "net:connect:udp"], "resources": ["pypi.org:443"]})
    docker_sandbox.restrict_network("test")
    assert local.denied == [("test", "example.com:443")]


@pytest.mark.skipif(os.getenv("SUPERAGENT_TEST_SBX") != "1", reason="真实本地 sbx 联调需显式开启")
def test_live_workspace_files_survive_stop_and_resumed_tools(tmp_path, track_live_workspace):
    store = Store(tmp_path / "db")
    track_live_workspace(store.path)
    box = toolbox(store)
    sid = box.ctx.session_id
    encoded = base64.b64encode(image_bytes()).decode("ascii")
    command = f"printf 'first\nsecond\n' > report.txt; printf %s {encoded} | base64 -d > figure.png; id -u"
    job = enqueue_bash(box, command=command)
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    written = box.execute("output", "job_output", JobOutput(job_id=job))
    assert written["state"] == "done", written
    assert written["result"]["exit_code"] == 0 and int(written["result"]["stdout"].strip()) > 0
    sandbox_id = binding(store, sid)
    docker_sandbox.sbx("stop", sandbox_id, timeout=90)
    box, report = run_file_tool(store, box, "text", "read", Read(file_path="report.txt"))
    box, figure = run_file_tool(store, box, "figure", "read_image", ReadImage(file_path="figure.png"))
    assert report["text"] == "1: first\n2: second"
    assert (figure["width"], figure["height"]) == (20, 10)
    assert binding(store, sid) == sandbox_id
    assert not (box.directory / "report.txt").exists()


@pytest.mark.skipif(os.getenv("SUPERAGENT_TEST_SBX") != "1", reason="真实本地 sbx 联调需显式开启")
def test_live_cancel_does_not_remove_files_or_expose_credentials(tmp_path, track_live_workspace):
    """观察到文件落盘才发停止信号，避免仅测试到排队取消。"""
    store = Store(tmp_path / "db")
    track_live_workspace(store.path)
    box = toolbox(store)
    command = 'test -z "$GH_TOKEN$GITHUB_TOKEN$DEEPSEEK_API_KEY" && printf ready > marker && sleep 90'
    job = enqueue_bash(box, command=command)
    thread = threading.Thread(target=run_worker, args=(store,), kwargs={"tools": sandbox_tool.TOOLS, "once": True})
    thread.start()
    try:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and thread.is_alive():
            progress = box.job(job).get("progress", {})
            if progress.get("phase") == "running":
                name = progress["sandbox_id"]
                if docker_sandbox.execute(name, "/bin/sh", "-c", "test -f marker && cat marker || :") == b"ready":
                    break
            time.sleep(0.3)
        else:
            pytest.fail("沙箱未确认开始执行")
        box.execute("cancel", "job_kill", JobKill(job_id=job, reason="测试取消"))
    finally:
        thread.join(30)
    assert not thread.is_alive()
    assert box.job(job)["state"] == "failed" and box.job(job)["error"] == "测试取消"
    assert docker_sandbox.execute(name, "cat", "marker") == b"ready"
    # 核对本机实际策略，无需依赖第三方站点是否在线。
    for host, allowed in (("github.com", True), ("api.github.com", True), ("raw.githubusercontent.com", True),
                          ("pypi.org", False), ("example.com", False)):
        # 与业务执行不同，policy check 明确拒绝时会返回 1。还要核对 JSON 以排除 CLI 故障。
        check = subprocess.run([docker_sandbox.require_sbx(), "--no-input", "policy", "check", "network",
                                "--sandbox", name, "--json", host], capture_output=True, timeout=30)
        assert check.returncode == (0 if allowed else 1)
        assert json.loads(check.stdout)["allowed"] is allowed


@pytest.mark.skipif(os.getenv("SUPERAGENT_TEST_SBX") != "1", reason="需要本机开发模板")
def test_live_base_toolchains(tmp_path, track_live_workspace):
    """通过真实 Job 检查普通用户的 PATH、Python 依赖和编译执行，避免只验证构建机的 root。"""
    store = Store(tmp_path / "db")
    track_live_workspace(store.path)
    box = toolbox(store)
    command = r"""set -eo pipefail
test "$(id -u)" != 0
python -c 'import sys,requests,fastapi,uvicorn;print(sys.version);assert sys.version_info[:2]==(3,12)'
python3 -c 'import pytest'
pip --version
printf 'def test_env():\n    assert 1+1 == 2\n' > test_env.py
pytest -q
node --version; npm -v; pnpm --version; tsc -v
echo 'const x: number = 42; console.log(x)' > test.ts
tsc test.ts; node test.js
echo 'int main(){return 0;}' > hello.cpp
g++ hello.cpp -o hello; ./hello
gcc --version | head -1; cmake --version | head -1
echo PASS"""
    job = enqueue_bash(box, command=command)
    assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    result = box.job(job)
    assert result["state"] == "done", result
    assert result["result"]["exit_code"] == 0 and result["result"]["stdout"].endswith("PASS\n"), result
