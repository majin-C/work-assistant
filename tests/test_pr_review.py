"""真实队列与本地 Git 裸仓库，所有远端请求都由测试替代。"""

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from superagent_runtime import Store, chat_agent, llm, pr_review as pr, run_worker, sandbox_tool
from superagent_runtime.dashboard import task_detail
from superagent_runtime.github_access import GithubCommandError, RepositoryBinding


def fixture():
    # 正式关联集合由 GitHub 决定，描述中的普通编号不应被当作待验收需求。
    linked = {"number": 7, "state": "OPEN", "repository": {"databaseId": 42}, "title": "修正积分", "body": "应返回94"}
    pull = {"number": 8, "state": "OPEN", "headRefName": "feature", "baseRefName": "main",
            "headRefOid": "a"*40, "baseRefOid": "b"*40, "headRepository": {"databaseId": 42},
            "closingIssuesReferences": {"nodes": [linked], "pageInfo": {"hasNextPage": False}}}
    repo = {"databaseId": 42, "defaultBranchRef": {"name": "main"}, "pullRequest": pull,
            "pullRequests": {"nodes": [pull], "pageInfo": {"hasNextPage": False}}}
    return repo, pull, RepositoryBinding(repository="team/demo", verify_command="python3 -m unittest")


def test_monitor_scope_and_version_dedup(tmp_path):
    repo, pull, binding = fixture()
    for other in ({"headRepository": {"databaseId": 99}}, {"headRepository": None}, {"state": "CLOSED"},
                  {"headRefName": "main"}, {"closingIssuesReferences": {"nodes": [], "pageInfo": {"hasNextPage": False}}}):
        assert pr.candidate(repo, pull | other) is None
    store = Store(tmp_path / "test")
    access = SimpleNamespace(repository=lambda name: ({}, {"id": 42}),
                             api=lambda *a, **kw: {"data": {"repository": repo}})
    pr.scan(store, access, binding)
    pr.scan(store, access, binding)
    pull["headRefOid"] = "c"*40
    pr.scan(store, access, binding)
    with store.connection() as db:
        reviews = db.execute("SELECT * FROM pr_reviews ORDER BY turn").fetchall()
        assert len(reviews) == 2 and reviews[0]["sid"] != reviews[1]["sid"]
    assert task_detail(store, reviews[0]["sid"], None)["github_delivery"]["issue_numbers"] == [7]


def git(directory, *args, environment=None):
    # 本地测试禁止传输到网络，用户全局 Git 配置也不参与测试。
    env = dict(os.environ, GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return subprocess.check_output(["git", "-c", "user.name=QA", "-c", "user.email=qa@example.org",
                                    *args], cwd=directory, env=env | (environment or {}))


@pytest.mark.parametrize("changed", [False, True])
def test_push_only_appends_to_reviewed_head(tmp_path, changed):
    repo, pull, binding = fixture()
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", str(remote))
    git(tmp_path, "init", "-b", "feature", "git")
    bare = tmp_path / "git"
    git(bare, "commit", "--allow-empty", "-m", "original")
    base = git(bare, "rev-parse", "HEAD").decode().strip()
    git(bare, "push", str(remote), "HEAD:refs/heads/feature", "HEAD:refs/heads/main")
    pull["headRefOid"] = base
    row = dict(pr.candidate(repo, pull), repository=binding.repository, title="修复", head_commit=None,
               verify_command=binding.verify_command, verification='{"exit_code":0}', patch=b"diff --git a/a b/a\nnew file mode 100644\n--- /dev/null\n+++ b/a\n@@ -0,0 +1 @@\n+fixed\n")
    task = SimpleNamespace(row=row, branch="feature", directory=tmp_path, lease=SimpleNamespace(row={"epoch": 1}),
                           save=lambda **fields: row.update(fields), check_authorized=lambda: None)

    def local(directory, *args, environment=None, data=None, **kwargs):
        args = [str(remote) if item.startswith("https://") else item for item in args]
        if data:
            return subprocess.check_output(["git", *args], input=data, cwd=directory, env=os.environ | environment)
        return git(directory, *args, environment=environment)

    access = SimpleNamespace(git=local, repository=lambda name: ({"login": "test", "id": 7},
                                                               {"id": 42, "default_branch": "main"}))
    if changed:
        git(bare, "commit", "--allow-empty", "-m", "another developer")
        git(bare, "push", str(remote), "HEAD:feature")
        expected = git(bare, "rev-parse", "HEAD").decode().strip()
        with pytest.raises(GithubCommandError):
            pr.append_fix(task, access)
    else:
        expected = pr.append_fix(task, access)["commit"]
        assert git(remote, "rev-parse", "feature^").decode().strip() == base
        assert git(remote, "show", "feature:a").strip() == b"fixed"
        assert pr.append_fix(task, access)["commit"] == expected
    assert git(remote, "rev-parse", "feature").decode().strip() == expected
    assert git(remote, "rev-parse", "main").decode().strip() == base


@pytest.mark.parametrize("mode", ["not_confirmed", "fixed", "timeout", "verify_failed"])
def test_review_worker_only_repairs_confirmed_defect(tmp_path, monkeypatch, mode):
    store = Store(tmp_path / "db")
    repo, pull, binding = fixture()
    pr.enqueue(store, binding, pr.candidate(repo, pull))
    jobs = []
    decisions = []

    def model(messages, **kwargs):
        def tool(name, **args):
            return {"role": "assistant", "content": "", "tool_calls": [
                {"id": name, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
        names = {s["function"]["name"] for s in kwargs["tools"]}
        if "bash" in names:
            assert names <= {"bash", "read", "job_output", "compact"}
            if messages[-1]["role"] == "user":
                return tool("bash", command="fix", description="修复")
            return {"role": "assistant", "content": "已修复"}
        if len(messages) == 2:
            return tool("run_tests", command="check")
        decisions.append(len(jobs))
        verdict = {"approved": len(decisions) == 3, "report": "积分边界"}
        if len(decisions) == 2:
            verdict["confirmed_defect"] = mode != "not_confirmed"
        return {"role": "assistant", "content": json.dumps(verdict)}

    def execute(job, args):
        name = job.lease.row["name"]
        jobs.append(name)
        if name == "pr_prepare":
            return {"base_commit": "a"*40, "diff": "+93"}
        if name == "review_snapshot":
            return {"tree": str(len(jobs)), "diff": "+94"}
        if name == "run_tests" and mode == "timeout":
            return {"exit_code": -9, "timed_out": True}
        if name == "pr_verify" and mode == "verify_failed":
            return {"error": "仓库验收失败", "exit_code": 1}
        if name == "pr_push":
            return {"commit": "c"*40}
        return {"exit_code": 0, "timed_out": False}

    monkeypatch.setattr(llm, "request", model)
    for _ in range(15):
        assert run_worker(store, chat_agent.run_turn, once=True)
        if not run_worker(store, tools=dict.fromkeys(sandbox_tool.TOOLS, execute), once=True):
            break
    with store.connection() as db:
        row = db.execute("SELECT state,error FROM turns").fetchone()
        assert row["state"] == "done", row["error"]
    assert jobs[:3] == ["pr_prepare", "run_tests", "run_tests"]
    if mode == "verify_failed":
        assert jobs[-1] == "pr_verify" and "pr_push" not in jobs
    elif mode == "fixed":
        assert jobs[-3:] == ["run_tests", "pr_verify", "pr_push"] and jobs.count("bash") == 1
    else:
        assert len(jobs) == 3



def test_unlinked_issue_cancels_write(tmp_path, monkeypatch):
    """即使源分支未变化，维护者解除需求关联后也不再允许原修复写回。"""
    store = Store(tmp_path / "db")
    repo, pull, binding = fixture()
    version = pr.candidate(repo, pull)
    pull["closingIssuesReferences"]["nodes"].clear()
    monkeypatch.setattr(pr, "repositories", lambda store: {binding.repository: binding})
    monkeypatch.setattr(pr, "GithubAccess", lambda path: None)
    monkeypatch.setattr(pr, "query", lambda *a, **kw: repo)
    task = SimpleNamespace(row=dict(version, **binding.model_dump()), sid="review",
                           lease=SimpleNamespace(store=store, check=lambda db: None))
    with pytest.raises(GithubCommandError, match="需求已变化"):
        pr.ReviewDelivery.check_authorized(task)
