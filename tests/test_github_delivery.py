"""验证宿主 Git、专用身份隔离及 GitHub 写入的可恢复交付。"""

import json
import os
import shutil
import subprocess
import uuid

import pytest

from superagent_runtime import Store, run_worker, sandbox_tool
from superagent_runtime.github_access import GithubAccess, GithubCommandError
from superagent_runtime import github_delivery


@pytest.mark.parametrize("failure", ["ok", "missing_cli", "wrong_identity", "no_write"])
def test_github_access_isolated_identity(monkeypatch, tmp_path, failure):
    monkeypatch.setenv("SUPERAGENT_GH_CONFIG_DIR", str(tmp_path / "agent-gh"))
    monkeypatch.setenv("SUPERAGENT_GH_LOGIN", "test-agent")
    profile = tmp_path / "agent-gh"
    profile.mkdir()
    (profile / "superagent-login").write_text("test-agent\n", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "personal-token")
    monkeypatch.setenv("GITHUB_TOKEN", "environment-token")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "personal-config")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "credential.helper")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:19091")
    monkeypatch.setattr(shutil, "which", lambda program: None if failure == "missing_cli" else str(tmp_path / program))

    def process(args, *, env, stdin, stdout, stderr, creationflags, **kwargs):
        assert env["GH_CONFIG_DIR"] == str(tmp_path / "agent-gh")
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert not {"GH_TOKEN", "GITHUB_TOKEN", "GIT_CONFIG_KEY_0"} & env.keys()
        # 显式代理优先，并同时传给 gh 和 Git。
        assert env["HTTPS_PROXY"] == "http://127.0.0.1:19091"
        # 后台命令需脱离监督器输入，输出写到可独立读取的普通文件。
        assert stdin == stderr == subprocess.DEVNULL
        assert creationflags == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if args[-1] == "user":
            value = {"login": "personal" if failure == "wrong_identity" else "test-agent", "id": 3}
        elif args[1] == "api":
            value = {"id": 11, "full_name": "team/demo", "default_branch": "main",
                     "permissions": {"push": failure != "no_write"}}
        else:
            assert "credential.helper=" in args
            assert any("credential.https://github.com.helper=!" in arg and "auth git-credential" in arg for arg in args)
            value = {}
        stdout.write(json.dumps(value).encode())
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", process)
    if failure == "ok":
        access = GithubAccess(tmp_path / "db")
        assert access.repository("team/demo")[0]["login"] == "test-agent"
        access.git(tmp_path, "fetch")
    else:
        with pytest.raises(GithubCommandError, match={
            "missing_cli": "找不到", "wrong_identity": "身份", "no_write": "写权限",
        }[failure]):
            GithubAccess(tmp_path / "db").repository("team/demo")


def local_git(directory, *args):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_SYSTEM=os.devnull)
    result = subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "core.autocrlf=false", *args], cwd=directory, env=env, capture_output=True,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.stdout


@pytest.fixture
def repository_fixture(tmp_path, monkeypatch):
    """用真实 Git 对象和 file 远端验证流程，只替换 GitHub 服务请求。"""
    git = shutil.which("git")
    if git is None:
        pytest.skip("此测试需要 Git")
    monkeypatch.setenv("SUPERAGENT_GH_EXECUTABLE", git)
    monkeypatch.setenv("SUPERAGENT_GH_CONFIG_DIR", str(tmp_path / "agent-gh"))
    monkeypatch.setenv("SUPERAGENT_GH_LOGIN", "test-agent")
    command = "python3 -c 'from pathlib import Path; assert Path(\"tracked\").read_text() == \"fixed\\n\"'"
    monkeypatch.setenv("SUPERAGENT_GITHUB_BINDINGS", json.dumps({
        "oc_group": {"repository": "team/demo", "verify_command": command},
    }))
    source = tmp_path / "source"
    source.mkdir()
    local_git(source, "init", "-b", "main")
    (source / "tracked").write_bytes(b"buggy\n")
    (source / "removed").write_bytes(b"old\n")
    local_git(source, "add", ".")
    local_git(source, "commit", "-m", "baseline")
    base = local_git(source, "rev-parse", "HEAD").decode().strip()
    remote = tmp_path / "remote.git"
    local_git(tmp_path, "init", "--bare", str(remote))
    shutil.copytree(source / ".git" / "objects", remote / "objects", dirs_exist_ok=True)
    local_git(remote, "update-ref", "refs/heads/main", base)
    (source / "tracked").write_bytes(b"fixed\n")
    (source / "removed").unlink()
    (source / "newfile").write_bytes(b"\0binary\xff")
    local_git(source, "add", "-A")
    patch = local_git(source, "diff", "--cached", "--binary", base)

    # 路由授权由飞书专项测试覆盖，此处建立已绑定的持久任务记录。
    store = Store(tmp_path / "state")
    # 交付测试只模拟已经在看板通过设备授权、持有本机绑定的工作区。
    profile = tmp_path / "agent-gh"
    profile.mkdir()
    (profile / "superagent-login").write_text("test-agent\n", encoding="utf-8")
    sid = uuid.uuid4().hex
    with store.transaction() as db:
        store.new_session(db, sid, None)
        db.execute("UPDATE sessions SET title='修复项目' WHERE id=?", (sid,))
        turn = store.new_turn(db, sid, {})
        db.execute("""INSERT INTO messages(id, source, chat_type, chat_id, raw, task_sid)
                      VALUES('origin','feishu','group','oc_group','{}',?)""", (sid,))
        db.execute("""INSERT INTO github_deliveries(sid,turn,origin,repository,verify_command)
                      VALUES(?,?,'origin','team/demo',?)""", (sid, turn, command))

    class LocalGithub(GithubAccess):
        drafts = []
        lose_push = False
        lose_pr = False

        def git(self, cwd, *args, **kwargs):
            # 只替换 Git 的远端传输。宿主创建 COMMIT 和验证补丁仍走真实 Git。
            if args[0] == "fetch":
                shutil.copytree(remote / "objects", cwd / "objects", dirs_exist_ok=True)
                selected = base if args[-1] == base else local_git(remote, "rev-parse", args[-1]).decode().strip()
                (cwd / "FETCH_HEAD").write_text(selected + "\n", encoding="utf-8")
                return b""
            if args[0] == "ls-remote":
                return local_git(remote, "for-each-ref", "--format=%(objectname) %(refname)", args[-1])
            if args[0] == "push":
                commit, ref = args[-1].split(":", 1)
                assert args[1] == f"--force-with-lease={ref}:"
                # Git 对象不可变，真实 push 也只发送远端缺少的对象。
                for item in (cwd / "objects").rglob("*"):
                    target = remote / "objects" / item.relative_to(cwd / "objects")
                    if item.is_file() and not target.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(item, target)
                local_git(remote, "update-ref", ref, commit, "0" * 40)
                if self.lose_push:
                    raise GithubCommandError("模拟 push 已完成但响应丢失")
                return b""
            return super().git(cwd, *args, **kwargs)

        def api(self, route, error, *, payload=None):
            if route == "user":
                return {"login": "test-agent", "id": 7}
            if route == "repos/team/demo":
                return {"id": 42, "full_name": "team/demo", "default_branch": "main", "permissions": {"push": True}}
            if route.startswith("repos/team/demo/pulls?"):
                return self.drafts
            assert route == "repos/team/demo/pulls" and payload["draft"] is True
            sha = local_git(remote, "rev-parse", f"refs/heads/{payload['head']}").decode().strip()
            pull = {"number": 5, "html_url": "https://github.com/team/demo/pull/5", "head": {"sha": sha}}
            self.drafts.append(pull)
            if self.lose_pr:
                raise GithubCommandError("模拟 PR 已创建但响应丢失")
            return pull

    monkeypatch.setattr(github_delivery, "GithubAccess", LocalGithub)
    return store, sid, turn, base, patch, remote, LocalGithub, command


def claim_stage(store, turn, name, fn, **args):
    """通过实际持久队列创建作业，然后把已认领的租约交给待验证阶段。"""
    key = uuid.uuid4().hex
    with store.transaction() as db:
        db.execute("UPDATE turns SET state='waiting' WHERE id=?", (turn,))
        db.execute(
            "INSERT INTO jobs(id,turn,key,name,args,policy,state) VALUES(?,?,?,?,?,'safe','ready')",
            (key, turn, key, name, json.dumps(args)),
        )
    assert run_worker(store, tools={name: fn}, once=True, lease_seconds=30)
    with store.connection() as db:
        return json.loads(db.execute("SELECT result FROM jobs WHERE id=?", (key,)).fetchone()[0])


@pytest.mark.parametrize("mode", ["lost_responses", "conflict", "revoked", "stopped"])
def test_publish_reconciles_existing_git_changes(repository_fixture, monkeypatch, mode):
    store, sid, turn, base, patch, remote, access, command = repository_fixture

    def stage(job, args):
        task = github_delivery.Delivery(job)
        client = access(store.path)
        github_delivery.obtain_base(task, client, client.repository("team/demo")[1])
        task.save(prepared=1, patch=patch, verification=json.dumps({"command": command, "exit_code": 0}))
        return {}

    claim_stage(store, turn, "github_prepare", stage)
    # 模拟模型在验收前报告 ready，并覆盖 Router 停止任务后的行为。
    with store.transaction() as db:
        db.execute("UPDATE sessions SET state=? WHERE id=?", ("stopped" if mode == "stopped" else "ready", sid))
    if mode == "conflict":
        local_git(remote, "update-ref", f"refs/heads/superagent/{sid}", base)
    if mode == "revoked":
        monkeypatch.delenv("SUPERAGENT_GITHUB_BINDINGS")
    access.lose_push = access.lose_pr = True
    result = claim_stage(store, turn, "github_publish", github_delivery.run_github_job, summary="已修复")
    if mode != "lost_responses":
        assert "error" in result and not access.drafts
        remote_refs = local_git(remote, "for-each-ref", "--format=%(refname)").decode()
        if mode == "conflict":
            assert result["review"] is True
            assert local_git(remote, "rev-parse", f"refs/heads/superagent/{sid}").decode().strip() == base
            with store.connection() as db:
                assert db.execute("SELECT review FROM github_deliveries").fetchone()[0]
        else:
            assert "superagent/" not in remote_refs
        return
    assert result.get("url", "").endswith("/5") and len(access.drafts) == 1, result
    head = result["commit"]
    assert local_git(remote, "show", f"{head}:tracked") == b"fixed\n"
    assert local_git(remote, "show", f"{head}:newfile") == b"\0binary\xff"
    assert local_git(remote, "diff", "--name-status", base, head).splitlines() == [
        b"A\tnewfile", b"D\tremoved", b"M\ttracked",
    ]
    # 模拟 PR 已存在但本机丢失确认，恢复后沿用原提交和已创建的 PR。
    with store.transaction() as db:
        db.execute("UPDATE github_deliveries SET pull_request=NULL,pushed=0 WHERE sid=?", (sid,))
    assert claim_stage(store, turn, "github_publish", github_delivery.run_github_job, summary="已修复") == result
    assert len(access.drafts) == 1


@pytest.mark.skipif(os.environ.get("SUPERAGENT_LIVE_GITHUB_WORKSPACE") != "1", reason="需要真实 E2B")
def test_repository_workspace_and_verification_use_real_e2b(repository_fixture):
    from e2b import Sandbox

    store, sid, turn, base, _, remote, _, _ = repository_fixture
    try:
        prepared = claim_stage(store, turn, "github_prepare", github_delivery.run_github_job)
        assert prepared.get("base_commit") == base, prepared
        # 远端默认分支在准备后移动，Worker 仍使用先前确定的 Git 对象。
        tree = local_git(remote, "rev-parse", f"{base}^{{tree}}").decode().strip()
        later = local_git(remote, "commit-tree", tree, "-p", base, "-m", "upstream moved").decode().strip()
        local_git(remote, "update-ref", "refs/heads/main", later)
        bash = claim_stage(
            store, turn, "bash", sandbox_tool.run_shell, timeout_ms=15_000, cwd=".",
            command="test \"$(cat tracked)\" = buggy && printf 'fixed\\n' > tracked && rm removed && printf 'new\\n' > newfile",
        )
        assert bash["exit_code"] == 0, bash
        # 重启采用同一 SQLite，重新准备不会覆盖 Worker 已写的内容。
        store = Store(store.path)
        assert claim_stage(store, turn, "github_prepare", github_delivery.run_github_job) == prepared
        verified = claim_stage(store, turn, "github_verify", github_delivery.run_github_job)
        assert verified.get("exit_code") == 0 and not verified.get("error"), verified
        with store.connection() as db:
            row = db.execute("SELECT patch,base_commit FROM github_deliveries").fetchone()
            assert row["base_commit"] == base and b"+fixed" in row["patch"] and b"newfile" in row["patch"]
        result = claim_stage(store, turn, "github_publish", github_delivery.run_github_job, summary="修复测试文档")
        assert result.get("url", "").endswith("/5"), result
    finally:
        # 仅清理由本测试在独立数据库内创建的沙箱。
        with store.connection() as db:
            sandbox = db.execute("SELECT sandbox_id FROM workspace_sandboxes WHERE sid=?", (sid,)).fetchone()
        if sandbox is not None:
            Sandbox.kill(sandbox["sandbox_id"], request_timeout=10)
