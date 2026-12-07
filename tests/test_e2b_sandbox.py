"""用真实工具队列和本机文件，替换 E2B 的网络边界。"""

import io
import json
import os
import stat
import subprocess
import sys
import threading
from types import SimpleNamespace
from zipfile import ZipFile, ZipInfo

import pytest

from superagent_runtime import Store, run_worker
from superagent_runtime.builtin_tools import Bash, Builtins, JobKill
from superagent_runtime.examples.demo import wait
from superagent_runtime.runtime import Lease, Turn
from superagent_runtime.supervisor import demo_slots
from superagent_runtime.workspace_sync import archive_entries


def test_supervised_roles_can_cancel_their_own_cloud_jobs(monkeypatch):
    """用实际 demo 槽位检查启动参数，两个能调用 job_kill 的角色都需能终止原沙箱。"""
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
    assert {name for name, has_key in received.items() if has_key} == {
        "router-agent", "agent-1", "agent-2", "tool-1", "tool-2",
    }


def test_interrupted_download_preserves_partial_artifact_without_publishing(tmp_path, simulate_e2b):
    """中断的归档单独命名，人工核对时能区分完整下载和部分字节。"""
    from contextlib import contextmanager

    sandbox = simulate_e2b()
    store = Store(tmp_path / "db")
    box = toolbox(store)
    job_id = queue(box)
    target = box.directory / "input.txt"
    target.write_bytes(b"original")

    @contextmanager
    def broken_stream(*args, **kwargs):
        def chunks():
            yield b"partial"
            raise ConnectionError("transfer interrupted")
        yield chunks()

    sandbox.files.read = broken_stream
    assert run_worker(store, tools=sandbox_tools(store), once=True)
    assert box.job(job_id)["state"] == "review"
    stage = tmp_path / "sandbox-jobs" / job_id
    assert not (stage / "output.zip").exists()
    assert (stage / "output.zip.part").read_bytes() == b"partial"
    assert target.read_bytes() == b"original" and sandbox.killed


@pytest.mark.parametrize("direction", ["file-to-tree", "tree-to-file"])
def test_next_job_loads_committed_file_directory_replacement(tmp_path, simulate_e2b, direction):
    """两个已入队的独立 Job 依次处理同一位置，第二份输入必须来自第一次提交。"""
    store = Store(tmp_path / "db")
    box = toolbox(store)
    node = box.directory / "产物"
    if direction == "file-to-tree":
        node.write_bytes(b"first")
        final = {"产物/": b"", "产物/empty/": b"", "产物/data.bin": b"\x00\xff"}
    else:
        node.mkdir()
        (node / "nested").write_text("first", encoding="utf-8")
        final = {"产物": b"\x00\xff"}
    first, second = queue(box), queue(box, "next")
    simulate_e2b(lambda source: edit_archive(source, final))
    assert run_worker(store, tools=sandbox_tools(store), once=True)
    assert box.job(first)["state"] == "done"
    later = simulate_e2b()
    assert run_worker(Store(store.path), tools=sandbox_tools(store), once=True)
    assert box.job(second)["state"] == "done"
    with ZipFile(io.BytesIO(later.uploads["/root/superagent-input.zip"])) as archive:
        assert {name: archive.read(name) for name in archive.namelist()} == final


class FakeSandbox:
    """记录 SDK 输入，模拟隔离执行器发布输出归档。"""

    sandbox_id = "fake-e2b-sandbox"

    def __init__(self, work=None):
        self.files = SimpleNamespace(write=self.write, read=self.read)
        self.commands = SimpleNamespace(run=self.run)
        self.uploads = {}
        self.command = None
        self.killed = False
        self.launches = 0
        self.work = work
        self.result = {"exit_code": 0, "stdout": "OK", "stderr": "", "timed_out": False}

    def write(self, path, data, **options):
        assert options["user"] == "root"
        self.uploads[path] = data.read() if hasattr(data, "read") else data

    def run(self, command, **options):
        self.launches += 1
        self.command = command, options
        return SimpleNamespace(pid=123, wait=self.finish)

    def finish(self):
        self.output = self.uploads["/root/superagent-input.zip"]
        if self.work:
            self.output = self.work(self.output)
        return SimpleNamespace(stdout=json.dumps(self.result))

    def read(self, path, **options):
        assert options["user"] == "root"
        return io.BytesIO(self.output)

    def kill(self, **_options):
        self.killed = True


@pytest.fixture
def simulate_e2b(monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test-key")

    def install(work=None):
        sandbox = FakeSandbox(work)

        def create(**options):
            sandbox.options = options
            return sandbox

        def kill(sandbox_id, **options):
            assert sandbox_id == sandbox.sandbox_id
            sandbox.kill(**options)

        monkeypatch.setitem(sys.modules, "e2b", SimpleNamespace(Sandbox=SimpleNamespace(create=create, kill=kill)))
        return sandbox

    return install


def toolbox(store):
    """让 Bash 测试走真实的 Session 和 Tool Job 提交步骤。"""
    store.submit(store.create_session(), {"request": "sandbox test"})
    lease = Lease(store, "turns", store.claim("turns", 30), 30)
    return Builtins(Turn(lease))


def queue(box, key="first", **options):
    args = Bash(description="测试沙箱", command="printf OK", run_in_background=True, **options)
    return box.execute(key, "bash", args)["job_id"]


def sandbox_tools(store):
    """以 CLI 使用的模块为准，避免测试绕过真实的进程入口。"""
    from importlib import import_module

    slot = next(slot for slot in demo_slots(store.path, 0, 10) if slot.name == "tool-1")
    return import_module(slot.command[-1]).TOOLS


def test_public_bash_dispatch_uses_e2b_and_cleans_up(tmp_path, simulate_e2b):
    sandbox = simulate_e2b()
    store = Store(tmp_path / "db")
    box = toolbox(store)
    job_id = queue(box)

    assert run_worker(store, tools=sandbox_tools(store), once=True)
    assert box.job(job_id)["state"] == "done"
    assert box.job(job_id)["result"]["stdout"] == "OK"
    assert sandbox.options["idempotency_key"] == job_id
    assert sandbox.options["allow_internet_access"] is False
    assert sandbox.options["network"]["allow_public_traffic"] is False
    assert "envs" not in sandbox.options
    assert sandbox.command[0] == "python3 -I -B /root/superagent-guest.py"
    assert b"user=account.pw_uid" in sandbox.uploads["/root/superagent-guest.py"]
    assert b"--no-new-privs" in sandbox.uploads["/root/superagent-guest.py"]
    assert sandbox.killed


def test_bash_reports_missing_key_without_starting_sandbox(tmp_path, monkeypatch):
    monkeypatch.delenv("E2B_API_KEY", raising=False)
    store = Store(tmp_path / "db")
    box = toolbox(store)
    job_id = queue(box)

    assert run_worker(store, tools=sandbox_tools(store), once=True)
    assert box.job(job_id)["state"] == "failed"
    assert "E2B_API_KEY" in box.job(job_id)["error"]


def test_upload_failure_releases_sandbox_and_allows_next_job(tmp_path, simulate_e2b):
    """工作区上传失败时命令尚未派发，记录已知失败后同一 Session 的下一项仍可运行。"""
    store = Store(tmp_path / "db")
    box = toolbox(store)
    first, second = queue(box), queue(box, "second")
    sandbox = simulate_e2b()

    def reject_input(path, data, **options):
        if path.endswith("input.zip"):
            raise ConnectionError("fixture-provider-detail")
        sandbox.write(path, data, **options)

    sandbox.files.write = reject_input
    assert run_worker(store, tools=sandbox_tools(store), once=True)
    status = box.job(first)
    assert status["state"] == "failed" and "fixture-provider-detail" not in status["error"]
    assert sandbox.killed and sandbox.launches == 0
    assert not (tmp_path / "sandbox-jobs" / first).exists()
    simulate_e2b()
    assert run_worker(store, tools=sandbox_tools(store), once=True)
    assert box.job(second)["state"] == "done"


def test_guest_exports_empty_dirs_and_binary_for_host_publication(tmp_path, monkeypatch):
    """运行真实客体的打包函数，使用宿主的归档解析器核对中文路径、空目录和二进制字节。"""
    from superagent_runtime import sandbox_guest

    workspace = tmp_path / "work"
    (workspace / "层" / "空目录").mkdir(parents=True)
    data = bytes(range(256))
    (workspace / "层" / "附件.bin").write_bytes(data)
    monkeypatch.setattr(sandbox_guest, "WORKSPACE", workspace)
    output = tmp_path / "output.zip"
    sandbox_guest.export_workspace(output)
    with ZipFile(output) as archive:
        assert set(archive_entries(archive)) == {"层", "层/空目录", "层/附件.bin"}
        assert archive.read("层/附件.bin") == data


def test_guest_drains_long_output_and_keeps_complete_unicode_tail():
    """客体必须持续消费多批输出。混合宽度的 UTF-8 字符覆盖字节与字符上限的差异。"""
    from superagent_runtime import sandbox_guest

    output = ("🙂汉A" * 100_000) + "\n末行"
    tail = bytearray()
    sandbox_guest.collect_output(io.BufferedReader(io.BytesIO(output.encode())), tail)
    assert len(tail) == 4 * sandbox_guest.OUTPUT_CHARS
    assert tail.decode("utf-8", errors="replace")[-sandbox_guest.OUTPUT_CHARS:] == output[-sandbox_guest.OUTPUT_CHARS:]


def test_foreground_timeout_returns_job_id_and_enqueues_one_notification(tmp_path, monkeypatch, simulate_e2b):
    from superagent_runtime import builtin_tools

    store = Store(tmp_path / "db")
    box = toolbox(store)
    ticks = iter((10, 15))
    monkeypatch.setattr(builtin_tools, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    simulate_e2b()

    queued = box.execute("foreground", "bash", Bash(description="前台命令", command="printf OK"))
    assert queued["state"] == "ready"
    assert run_worker(store, tools=sandbox_tools(store), once=True)
    assert box.job(queued["job_id"])["state"] == "done"
    with store.connection() as db:
        turns = db.execute("SELECT prompt FROM turns WHERE sid=? AND id>?", (box.ctx.session_id, box.ctx.id)).fetchall()
    assert [json.loads(row["prompt"])["job_notification"] for row in turns] == [
        {"job_id": queued["job_id"], "state": "done"},
    ]


def test_lost_e2b_response_retains_identity_for_review(tmp_path, simulate_e2b):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    job_id = queue(box)

    def disconnect(_source):
        raise ConnectionError("模拟远端结果未送达")

    sandbox = simulate_e2b(disconnect)
    assert run_worker(store, tools=sandbox_tools(store), once=True)
    outcome = box.job(job_id)
    assert outcome["state"] == "review"
    assert outcome["progress"]["sandbox_id"] == sandbox.sandbox_id
    assert outcome["progress"]["pid"] == 123
    assert (tmp_path / "sandbox-jobs" / job_id / "input.zip").is_file()
    assert sandbox.killed and sandbox.launches == 1
    assert not run_worker(store, tools=sandbox_tools(store), once=True)


def test_same_workspace_jobs_wait_while_other_workspace_is_claimable(tmp_path):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    other = toolbox(store)
    first = queue(box)
    second = queue(box, "second")
    independent = queue(other)

    assert store.claim("jobs", 30, ("bash",))["id"] == first
    assert store.claim("jobs", 30, ("bash",))["id"] == independent
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='review' WHERE id=?", (first,))
    assert store.claim("jobs", 30, ("bash",)) is None
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='done' WHERE id=?", (first,))
    assert store.claim("jobs", 30, ("bash",))["id"] == second


def test_e2b_file_changes_round_trip(tmp_path, simulate_e2b):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    (box.directory / "输入.bin").write_bytes(b"\xff\x00")
    (box.directory / "原目录").mkdir()
    sandbox = simulate_e2b(lambda source: edit_archive(source, {"改名.bin": b"\xff\x00", "空目录/": b""}))
    job_id = queue(box, workdir="/workspace/原目录")

    assert run_worker(store, tools=sandbox_tools(store), once=True)
    assert box.job(job_id)["state"] == "done"
    assert (box.directory / "改名.bin").read_bytes() == b"\xff\x00"
    assert (box.directory / "空目录").is_dir()
    assert not (box.directory / "输入.bin").exists()
    assert not (box.directory / "原目录").exists()
    assert json.loads(sandbox.uploads["/root/superagent-parameters.json"])["cwd"] == "原目录"


def edit_archive(source, files):
    """模拟云端命令产生的工作区快照。"""
    with ZipFile(io.BytesIO(source)) as original:
        assert original.testzip() is None
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_cloud_changes_do_not_overwrite_locally_updated_file(tmp_path, simulate_e2b):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    target = box.directory / "same.txt"
    target.write_bytes(b"original")

    def work(source):
        target.write_bytes(b"new local input")
        return edit_archive(source, {"same.txt": b"cloud edit", "new.txt": b"another change"})

    simulate_e2b(work)
    job_id = queue(box)

    assert run_worker(store, tools=sandbox_tools(store), once=True)
    assert box.job(job_id)["state"] == "review"
    assert "same.txt" in box.job(job_id)["error"]
    assert target.read_bytes() == b"new local input"
    assert not (box.directory / "new.txt").exists()
    with ZipFile(tmp_path / "sandbox-jobs" / job_id / "output.zip") as retained:
        assert retained.read("same.txt") == b"cloud edit"


@pytest.mark.parametrize("names", [
    ["../escape"], ["/absolute"], ["C:drive"], ["a\\b"], ["disk.txt:stream"], ["nul.txt"],
    ["hello.txt", "HELLO.txt"], ["wrong-parent/child"], ["link"],
])
def test_archive_refuses_unpublishable_windows_paths(names):
    """路径和链接检测必须覆盖归档中所有条目。"""
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name in names:
            info = ZipInfo(name)
            if name == "link":
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, b"target")
    with ZipFile(buffer) as archive, pytest.raises(ValueError):
        archive_entries(archive)


def test_nonzero_result_preserves_command_output_and_local_edits(tmp_path, simulate_e2b):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    unrelated = box.directory / "unrelated.txt"
    unrelated.write_bytes(b"input")

    def work(source):
        unrelated.write_bytes(b"local update")
        return edit_archive(source, {"unrelated.txt": b"input", "cloud.txt": b"cloud output"})

    sandbox = simulate_e2b(work)
    sandbox.result.update(exit_code=7, stderr="error")
    job_id = queue(box)

    assert run_worker(store, tools=sandbox_tools(store), once=True)
    outcome = box.job(job_id)
    assert outcome["state"] == "done"
    assert outcome["result"]["exit_code"] == 7 and outcome["result"]["stderr"] == "error"
    assert unrelated.read_bytes() == b"local update"
    assert (box.directory / "cloud.txt").read_bytes() == b"cloud output"


def test_partial_publish_failure_keeps_manifest_and_blocks_later_job(tmp_path, simulate_e2b, monkeypatch):
    from superagent_runtime import workspace_sync

    store = Store(tmp_path / "db")
    box = toolbox(store)
    job_id = queue(box)
    later = queue(box, "later")
    simulate_e2b(lambda source: edit_archive(source, {"one.txt": b"1", "two.txt": b"2"}))
    replace = os.replace

    def fail_second(source, target):
        if target.name == "two.txt":
            raise PermissionError("two.txt 被另一个程序打开")
        replace(source, target)

    monkeypatch.setattr(workspace_sync.os, "replace", fail_second)
    assert run_worker(store, tools=sandbox_tools(store), once=True)
    assert box.job(job_id)["state"] == "review"
    assert (box.directory / "one.txt").read_bytes() == b"1"
    assert not (box.directory / "two.txt").exists()
    stage = tmp_path / "sandbox-jobs" / job_id
    manifest = json.loads((stage / "changes.json").read_text(encoding="utf-8"))
    assert manifest["changes"] == [[None, ["one.txt", "file"]], [None, ["two.txt", "file"]]]
    assert box.job(later)["state"] == "ready"
    assert not run_worker(store, tools=sandbox_tools(store), once=True)
    store.resolve(box.ctx.id, "first", {"verified": True})
    assert store.claim("jobs", 30, ("bash",))["id"] == later


@pytest.mark.parametrize("cancel", [False, True], ids=["compare-under-lock", "cancel-while-waiting"])
def test_second_windows_process_holds_same_workspace_lock(tmp_path, simulate_e2b, cancel):
    """用独立进程持锁，确保跨 SQLite 连接的本机提交者遵守同一个写回顺序。"""
    store = Store(tmp_path / "db")
    box = toolbox(store)
    target = box.directory / "same.txt"
    target.write_bytes(b"before")
    ready = tmp_path / "locked"
    lock_file = box.directory.parent / f".{box.directory.name.casefold()}.lock"
    writer = """
import sys
from pathlib import Path
from filelock import FileLock
sys.stdin.readline()
with FileLock(sys.argv[1]):
    Path(sys.argv[2]).write_bytes(b'other process')
    Path(sys.argv[3]).touch()
    sys.stdin.readline()
"""
    job_id = queue(box)
    with subprocess.Popen([sys.executable, "-c", writer, str(lock_file), str(target), str(ready)],
                          stdin=subprocess.PIPE) as child:
        def work(source):
            # 先让 Bash 得到原始快照，再让另一个进程提交并继续持锁。
            child.stdin.write(b"commit\n")
            child.stdin.flush()
            wait(ready.is_file, seconds=8)
            return edit_archive(source, {"same.txt": b"cloud"})

        simulate_e2b(work)
        runner = threading.Thread(target=run_worker, args=(store,),
                                  kwargs={"tools": sandbox_tools(store), "once": True}, daemon=True)
        runner.start()
        try:
            staged = tmp_path / "sandbox-jobs" / job_id / "changes.json"
            wait(staged.is_file, seconds=10)
            assert box.job(job_id)["state"] == "running"
            if cancel:
                assert box.execute("cancel", "job_kill", JobKill(job_id=job_id))["state"] == "failed"
                runner.join(5)
                assert not runner.is_alive()  # 锁还在另一进程手里，作业已能退出。
        finally:
            child.stdin.close()
            assert child.wait(timeout=5) == 0
            runner.join(5)
    assert not runner.is_alive()
    assert box.job(job_id)["state"] == ("failed" if cancel else "review")
    assert target.read_bytes() == b"other process"


def test_expired_remote_job_is_reviewed_without_replaying_or_publishing(tmp_path, simulate_e2b):
    store = Store(tmp_path / "db")
    box = toolbox(store)
    job_id = queue(box)
    running, finish = threading.Event(), threading.Event()

    def work(source):
        running.set()
        assert finish.wait(10)
        return edit_archive(source, {"would-write.txt": b"late cloud result"})

    sandbox = simulate_e2b(work)
    runner = threading.Thread(target=run_worker, args=(store,),
                              kwargs={"tools": sandbox_tools(store), "once": True, "lease_seconds": 60}, daemon=True)
    runner.start()
    try:
        assert running.wait(5)
        with store.transaction() as db:
            db.execute("UPDATE jobs SET until=0 WHERE id=?", (job_id,))
        assert not run_worker(store, tools=sandbox_tools(store), once=True)
        job = box.job(job_id)
        assert job["state"] == "review"
        assert job["progress"]["sandbox_id"] == sandbox.sandbox_id
        assert job["progress"]["pid"] == 123
        wait(lambda: sandbox.killed, seconds=4)
    finally:
        finish.set()
        runner.join(5)
    assert sandbox.launches == 1
    assert not (box.directory / "would-write.txt").exists()
