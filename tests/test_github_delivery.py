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
    from dotenv import set_key
    # 使用临时配置文件，模拟多个进程读取同一份动态绑定。
    set_key(tmp_path / ".env", "SUPERAGENT_GITHUB_BINDINGS", json.dumps({
        "oc_group": [{"repository": "team/demo", "verify_command": command}],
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
        issues = []
        lose_issue = False
        reject_issue = False
        reject_pr = False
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
            # 模拟远端成功写入但第一次响应丢失。查询必须排除同一账号的其他需求。
            if route.startswith("repos/team/demo/issues?"):
                return self.issues
            if route == "repos/team/demo/issues":
                if self.reject_issue:
                    raise GithubCommandError("Issues 已禁用")
                issue = {**payload, "number": 4, "html_url": "https://github.com/team/demo/issues/4",
                         "user": {"id": 7}, "state": "open"}
                self.issues.append(issue)
                if self.lose_issue:
                    raise GithubCommandError("模拟 Issue 响应丢失")
                return issue
            if route.startswith("repos/team/demo/pulls?"):
                return self.drafts
            assert route == "repos/team/demo/pulls" and payload["draft"] is True
            if self.reject_pr:
                raise GithubCommandError("模拟 PR 创建失败")
            sha = local_git(remote, "rev-parse", f"refs/heads/{payload['head']}").decode().strip()
            pull = {"number": 5, "html_url": "https://github.com/team/demo/pull/5", "head": {"sha": sha}}
            pull["body"] = payload["body"]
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


@pytest.mark.parametrize("mode", ["lost_responses", "conflict", "revoked", "stopped", "issue_failed", "pr_failed"])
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
        store.env_file.write_text("SUPERAGENT_GITHUB_BINDINGS={}", encoding="utf8")
    access.lose_push = access.lose_pr = True
    access.lose_issue = mode == "lost_responses"
    access.reject_issue = mode == "issue_failed"
    access.reject_pr = mode == "pr_failed"
    issue = {"summary": "修复优惠券", "criteria": ["满五十元可用", "空券不抵扣"]}
    result = claim_stage(store, turn, "github_publish", github_delivery.run_github_job, summary="已修复", issue=issue)
    if mode == "pr_failed":
        # GitHub 两次写入不能原子提交。PR 重试应沿用上次已成功创建的 Issue。
        assert "error" in result and result["issue_url"].endswith("/4") and not access.drafts
        access.reject_pr = False
        retried = claim_stage(store, turn, "github_publish", github_delivery.run_github_job,
                              summary="重试交付", issue=issue)
        assert retried["issue_url"] == result["issue_url"] and retried["url"].endswith("/5")
        assert len(access.issues) == len(access.drafts) == 1
        return
    if mode == "issue_failed":
        assert result["review"] and "error" in result and not access.drafts
        return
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
    assert result["issue_url"] == "https://github.com/team/demo/issues/4"
    assert len(access.issues) == 1
    assert all(text in access.issues[0]["body"] for text in ["修复优惠券", "满五十元可用", "空券不抵扣"])
    assert "Closes #4" in access.drafts[0]["body"].splitlines()
    head = result["commit"]
    assert local_git(remote, "show", f"{head}:tracked") == b"fixed\n"
    assert local_git(remote, "show", f"{head}:newfile") == b"\0binary\xff"
    assert local_git(remote, "diff", "--name-status", base, head).splitlines() == [
        b"A\tnewfile", b"D\tremoved", b"M\ttracked",
    ]
    # 模拟 PR 已存在但本机丢失确认，恢复后沿用原提交和已创建的 PR。
    with store.transaction() as db:
        db.execute("UPDATE github_deliveries SET pull_request=NULL,pushed=0 WHERE sid=?", (sid,))
    assert claim_stage(store, turn, "github_publish", github_delivery.run_github_job, summary="已修复", issue=issue) == result
    assert len(access.drafts) == len(access.issues) == 1


@pytest.mark.skipif(os.environ.get("SUPERAGENT_LIVE_GITHUB_WORKSPACE") != "1", reason="需要真实 Docker Sandboxes")
def test_repository_workspace_and_verification_use_real_sbx(repository_fixture, track_live_workspace):
    store, sid, turn, base, _, remote, _, _ = repository_fixture
    track_live_workspace(store.path)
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
    # 用真实工作区计算已审查的树，再核对冻结的补丁确实由该树生成。
    reviewed = claim_stage(store, turn, "review_snapshot", sandbox_tool.TOOLS["review_snapshot"],
                           base=tree, repository_base=base)
    assert "+fixed" in reviewed["diff"]
    verified = claim_stage(store, turn, "github_verify", github_delivery.run_github_job,
                           reviewed_tree=reviewed["tree"])
    assert verified.get("exit_code") == 0 and not verified.get("error"), verified
    with store.connection() as db:
        row = db.execute("SELECT patch,base_commit FROM github_deliveries").fetchone()
        assert row["base_commit"] == base and b"+fixed" in row["patch"] and b"newfile" in row["patch"]
    result = claim_stage(store, turn, "github_publish", github_delivery.run_github_job, summary="修复测试文档",
                         issue={"summary": "更新文档", "criteria": ["文档示例正确"]})
    assert result.get("url", "").endswith("/5"), result


def test_optional_command_requires_review_and_patch(monkeypatch):
    """不指定命令也必须先审查、冻结补丁。跳过命令不产生虚构的成功退出码。"""
    from types import SimpleNamespace
    from superagent_runtime.chat_agent import delivery_reply
    from superagent_runtime.github_access import RepositoryBinding

    for fields in ({}, {"verify_command": "   "}):
        assert RepositoryBinding(repository="team/demo", **fields).verify_command == ""
    row = dict(prepared=True, verification=None, verify_command="", patch=None)
    task = SimpleNamespace(row=row, check_authorized=lambda: None, save=row.update)
    monkeypatch.setattr(github_delivery, "workspace_sandbox", lambda job: None)
    task.job = None
    assert "error" in github_delivery.verify(task, {})
    monkeypatch.setattr(github_delivery, "freeze_patch", lambda *args: b"")
    assert "error" in github_delivery.verify(task, {"reviewed_tree": "tree"})
    row["patch"] = b"reviewed"
    assert not github_delivery.can_publish(row)
    result = github_delivery.verify(task, {"reviewed_tree": "tree"})
    assert "exit_code" not in result and github_delivery.can_publish(row)
    reply = delivery_reply({"url": "pr"}, summary="修复", verification=result)["reply"]
    assert "未配置" in reply and "退出码" not in reply
    # 跳过记录不能用于要求执行指定命令的绑定。
    row["verify_command"] = "pytest"
    assert not github_delivery.can_publish(row)
