"""按飞书任务准备仓库、验收固定补丁，并由宿主创建 Draft PR。"""

import json
import re
import shlex
import tarfile

from .docker_sandbox import execute, workspace_sandbox
from .github_access import COMMIT, GithubAccess, GithubCommandError, chat_repositories
from .runtime import ReviewJob
from .session_archive import path_kind, session_directory
from .store import LostLease, pack


MAX_PATCH_BYTES = 8 * 1024 * 1024
VERIFY_TIMEOUT_MS = 300_000


class GithubConflict(GithubCommandError):
    """远端已有内容无法归属于本任务，保留现场等待核对。"""


class Delivery:
    """任务所属仓库和原始飞书消息来自数据库，作业参数无法更改它们。"""

    def __init__(self, job):
        self.job = job
        self.lease = job.lease
        with self.lease.store.connection() as db:
            self.lease.check(db)
            row = db.execute(
                """SELECT d.*, m.chat_id, s.title FROM github_deliveries d
                   JOIN messages m ON m.id=d.origin JOIN sessions s ON s.id=d.sid
                   WHERE d.turn=? AND m.task_sid=d.sid AND m.source='feishu' AND m.raw IS NOT NULL""",
                (self.lease.row["turn"],),
            ).fetchone()
        if row is None or not re.fullmatch(r"[0-9a-f]{32}", row["sid"]):
            raise GithubCommandError("工具作业没有已授权的飞书仓库任务。")
        self.row = dict(row)
        self.sid = row["sid"]
        self.branch = f"superagent/{self.sid}"
        self.directory = session_directory(self.lease.store.path, self.sid) / ".github-delivery"
        self.directory.mkdir(exist_ok=True)
        if path_kind(self.directory) != "dir":
            raise GithubCommandError("任务的宿主检出目录无效。")

    def save(self, **fields):
        """每个外部步骤完成后，持有当前租约的进程才可落盘。字段由内部调用固定给出。"""
        with self.lease.write() as db:
            columns = ",".join(f"{column}=?" for column in fields)
            db.execute(f"UPDATE github_deliveries SET {columns} WHERE sid=?", (*fields.values(), self.sid))
        self.row.update(fields)

    def check_authorized(self):
        """写入前按当前部署授权复核，配置改动不会让旧任务发到另一个仓库。"""
        # 任务创建时固定目标。新增或撤销同会话其他仓库不会改变本次交付。
        binding = chat_repositories(self.row["chat_id"], self.lease.store.env_file).get(
            self.row["repository"].casefold())
        with self.lease.store.connection() as db:
            self.lease.check(db)
            if db.execute("SELECT 1 FROM events WHERE sid=? AND kind='github.revoked'", (self.sid,)).fetchone():
                raise GithubCommandError("该任务的仓库授权已撤销，请重新派活。")
            state = db.execute("SELECT state FROM sessions WHERE id=?", (self.sid,)).fetchone()[0]
        # Worker 使用 progress 和 ready 更新看板；两者仍属于已授权的运行状态。
        if (state not in {"active", "progress", "ready"} or binding is None
                or binding.repository.casefold() != self.row["repository"].casefold()
                or binding.verify_command != self.row["verify_command"]):
            raise GithubCommandError("原飞书会话的仓库授权已变化，或任务已停止。")

    @property
    def attempt(self):
        """每个认领代次使用独立的沙箱临时目录，恢复时不会复用未核实的输出。"""
        return f"/tmp/superagent-github-{self.job.id}-{self.lease.row['epoch']}"


def repo_url(repository):
    return f"https://github.com/{repository}.git"


def obtain_base(task, access, repo):
    """用专属裸仓库取得固定 Git 对象，不在 Windows 检出或执行项目代码。"""
    bare = task.directory / "git"
    if not (bare / "HEAD").exists():
        access.git(task.directory, "init", "--bare", "--template=", str(bare))
    selected = task.row["base_commit"]
    branch = task.row["base_branch"] or repo["default_branch"]
    ref = f"refs/heads/{branch}"
    access.git(bare, "check-ref-format", ref, error="GitHub 返回了无效的默认分支。")
    if selected is None:
        access.git(bare, "fetch", "--depth=1", "--no-tags", repo_url(task.row["repository"]), ref,
                   error="从 GitHub 获取默认分支失败。")
        selected = access.git(bare, "rev-parse", "FETCH_HEAD").decode().strip()
        if not COMMIT.fullmatch(selected):
            raise GithubCommandError("Git 未返回有效的基准提交。")
        task.save(repository_id=repo["id"], base_branch=branch, base_commit=selected)
    # 基准一旦入库，恢复只能使用该 Git 对象。对象缺失时也按提交取回。
    try:
        access.git(bare, "cat-file", "-e", f"{selected}^{{commit}}")
    except GithubCommandError:
        access.git(bare, "fetch", "--depth=1", "--no-tags", repo_url(task.row["repository"]), selected,
                   error="无法取回任务已固定的基准提交。")
    return bare


def checkout(sandbox, bundle, root, base, *, retain_worktree=False):
    """从宿主裸仓库只传 Git 对象。通过标准输入传递原始 tar，不挂载宿主仓库或凭证目录。"""
    target = shlex.quote(root)
    if retain_worktree:
        # 作业重放时先单独检查 HEAD，已检出的工作区无需再接收可能很大的归档。
        head = execute(sandbox, "/bin/sh", "-c", f"git -C {target} rev-parse --verify HEAD 2>/dev/null || :")
        if head.strip() == base.encode():
            return
    command = (
        f"mkdir -p -- {target} && git -C {target} init -q --template= "
        f"&& tar -xf - -C {shlex.quote(root + '/.git')} "
        f"&& git -C {target} checkout -q --detach {shlex.quote(base)}"
    )
    with bundle.open("rb") as stream:
        execute(sandbox, "/bin/sh", "-c", command, data=stream, timeout=180)


def prepare(task, _args):
    """领取后才读取 GitHub，在源码可用前保持 Worker 等待。"""
    task.check_authorized()
    access = GithubAccess(task.lease.store.path)
    _, repo = access.repository(task.row["repository"])
    if task.row["repository_id"] is not None and task.row["repository_id"] != repo["id"]:
        raise GithubCommandError("仓库身份已变化，无法继续准备原任务。")
    if not task.row["prepared"]:
        bare = obtain_base(task, access, repo)
        bundle = task.directory / "source.tar"
        with tarfile.open(bundle, "w") as archive:
            archive.add(bare / "objects", arcname="objects")
            if (bare / "shallow").is_file():
                archive.add(bare / "shallow", arcname="shallow")
        sandbox = workspace_sandbox(task.job)
        checkout(sandbox, bundle, "/workspace", task.row["base_commit"], retain_worktree=True)
        task.save(prepared=1)
    return {"repository": task.row["repository"], "base_commit": task.row["base_commit"],
            "base_branch": task.row["base_branch"]}


def freeze_patch(task, sandbox, reviewed_tree):
    """在临时索引比较固定基准和工作区，捕获新增、删除、模式与二进制改动。"""
    q = shlex.quote
    scratch = q(task.attempt)
    patch_path = f"{task.attempt}/changes.diff"
    # 先检查补丁大小再通过 stdout 传回，禁止让超限二进制补丁占用宿主内存。
    patch = execute(sandbox, "/bin/sh", "-c",
        f"mkdir -p -- {scratch} && export GIT_INDEX_FILE={q(task.attempt + '/index')} "
        f"&& git read-tree {q(task.row['base_commit'])} && git add -A "
        # 必须验证实际发布的暂存树，阻止审查完成后替换补丁。
        f'&& test "$(git write-tree)" = {q(reviewed_tree)} '
        f"&& git diff --cached --no-ext-diff --no-textconv --binary {q(task.row['base_commit'])} -- > {q(patch_path)} "
        f'&& test "$(wc -c < {q(patch_path)})" -le {MAX_PATCH_BYTES} && cat -- {q(patch_path)}',
        timeout=90,
    )
    task.save(patch=patch)
    return patch


def verify(task, args):
    """对已冻结的补丁运行管理员指定命令，测试目录的写入不会进入待发布补丁。"""
    from .sandbox_tool import run_shell

    # 配置可能在开发期间变更，旧任务不能继续按已撤销的指令运行验收。
    task.check_authorized()
    if not task.row["prepared"]:
        raise GithubCommandError("仓库尚未准备完成。")
    if task.row["verification"] is not None:
        return json.loads(task.row["verification"])
    sandbox = workspace_sandbox(task.job)
    if not args.get("reviewed_tree"):
        return {"error": "没有通过独立审查的代码版本。"}
    patch = task.row["patch"] if task.row["patch"] is not None else freeze_patch(task, sandbox, args["reviewed_tree"])
    if not patch:
        return {"error": "工作区没有可提交的变更。"}
    # 只有独立审查已通过且补丁已冻结，才能跳过额外命令。不要伪造退出码。
    if not task.row["verify_command"]:
        result = {"skipped": True}
        task.save(verification=pack(result))
        return result
    target = f"{task.attempt}/verify"
    checkout(sandbox, task.directory / "source.tar", target, task.row["base_commit"])
    # 只对重新检出的干净副本验收。补丁保持原始字节，不经过 Windows 文本换行转换。
    execute(sandbox, "git", "apply", "--index", "-", cwd=target, data=patch)
    result = run_shell(task.job, {
        "command": f"cd {shlex.quote(target)} || exit\n{task.row['verify_command']}",
        "cwd": ".", "description": "运行仓库验收命令", "timeout_ms": VERIFY_TIMEOUT_MS,
    })
    if result is None or result.get("timed_out") or result.get("exit_code") != 0:
        issue = "验收超时。" if result and result.get("timed_out") else "验收命令未通过。"
        result = (result or {}) | {"error": issue}
    result["command"] = task.row["verify_command"]
    task.save(verification=pack(result))
    return result


def can_publish(row):
    """首次交付和追加修复使用同一规则。未执行验收阶段与明确跳过命令必须区分。"""
    result = json.loads(row["verification"] or "{}")
    if not row["patch"] or result.get("error"):
        return False
    if not row["verify_command"]:
        return result == {"skipped": True}
    return result.get("exit_code") == 0 and not result.get("skipped")


def verification_note(result):
    """飞书与 PR 使用同一份实际执行说明，区别于 Agent 自己运行的测试。"""
    if result.get("skipped"):
        return "未配置额外验收命令。"
    return f"验收命令 `{result['command']}`，退出码 0。"


def make_commit(task, access, account):
    """使用宿主独立索引应用补丁，提交的文件树恰好是通过验收的候选。"""
    bare = task.directory / "git"
    index = str(task.directory / f"publish-{task.lease.row['epoch']}.index")
    login = account["login"]
    email = f"{account['id']}+{login}@users.noreply.github.com"
    options = {"GIT_INDEX_FILE": index, "GIT_AUTHOR_NAME": login, "GIT_AUTHOR_EMAIL": email,
               "GIT_COMMITTER_NAME": login, "GIT_COMMITTER_EMAIL": email}
    base = task.row["base_commit"]
    access.git(bare, "read-tree", base, environment=options)
    access.git(bare, "apply", "--cached", "--binary", "-", environment=options, data=task.row["patch"],
               error="已验收的补丁无法应用到宿主的固定基准。")
    tree = access.git(bare, "write-tree", environment=options).decode().strip()
    subject = (task.row["title"] or "飞书改码任务").splitlines()[0][:160]
    commit = access.git(bare, "commit-tree", tree, "-p", base, "-m", subject, environment=options).decode().strip()
    if not COMMIT.fullmatch(commit):
        raise GithubCommandError("Git 未返回有效的待发布提交。")
    task.save(head_commit=commit)
    return commit


def remote_commit(task, access):
    """空结果代表分支尚未创建，失败的查询不会被解释为不存在。"""
    result = access.git(task.directory / "git", "ls-remote", "--refs", repo_url(task.row["repository"]),
                        f"refs/heads/{task.branch}", error="无法核对 GitHub 上的任务分支。")
    return result.decode().split()[0] if result.strip() else None


def push(task, access, commit):
    existing = remote_commit(task, access)
    if existing and existing != commit:
        raise GithubConflict("远端任务分支已有不同提交，需人工核对。")
    if existing is None:
        ref = f"refs/heads/{task.branch}"
        task.check_authorized()
        try:
            # 空预期值仅允许创建分支。核对与写入间若有其他提交到达，Git 会拒绝更新。
            access.git(task.directory / "git", "push", f"--force-with-lease={ref}:",
                       repo_url(task.row["repository"]), f"{commit}:{ref}",
                       error="任务分支 push 未得到成功确认。")
        except GithubCommandError:
            reconciled = remote_commit(task, access)
            if reconciled and reconciled != commit:
                raise GithubConflict("远端任务分支已有不同提交，需人工核对。") from None
            if reconciled != commit:
                raise
    task.save(pushed=1)


def existing_pull(task, access, route, commit):
    from urllib.parse import urlencode

    owner = task.row["repository"].split("/")[0]
    query = urlencode({"state": "all", "head": f"{owner}:{task.branch}", "base": task.row["base_branch"]})
    matches = access.api(f"{route}?{query}", "无法核对 GitHub 上是否已有本任务的 PR。")
    if not isinstance(matches, list):
        raise GithubCommandError("GitHub PR 核对结果无效。")
    if not matches:
        return None
    pull = matches[0]
    if len(matches) != 1 or pull.get("head", {}).get("sha") != commit:
        raise GithubConflict("发现已存在或内容不同的任务 PR，需人工核对。")
    return pull


def ensure_issue(task, access, account, requirement):
    """先登记创建意图。崩溃或响应丢失时按作者和任务标记核对，绝不盲目重发 POST。"""
    with task.lease.write() as db:
        created = db.execute("INSERT OR IGNORE INTO github_issues(sid) VALUES(?)", (task.sid,)).rowcount
        saved = db.execute("SELECT number,url FROM github_issues WHERE sid=?", (task.sid,)).fetchone()
    if saved["number"]:
        return dict(saved)

    route = f"repos/{task.row['repository']}/issues"
    marker = f"<!-- superagent-requirement:{task.sid} -->"
    issue = None
    if created:
        task.check_authorized()
        body = "## 需求摘要\n\n" + requirement["summary"] + "\n\n## 验收条件\n\n"
        body += "\n".join("- " + line for line in requirement["criteria"])
        try:
            issue = access.api(route, "无法确认需求 Issue 是否创建成功。",
                               payload={"title": task.row["title"] or "飞书改码需求",
                                        "body": f"{body}\n\n{marker}"})
        except GithubCommandError:
            # POST 可能已经送达，下一步只读核对。已关闭的 Issue 也要识别，不能重复创建。
            issue = None
    if issue is None:
        matches = []
        page = 1
        while True:
            rows = access.api(f"{route}?creator={account['login']}&state=all&per_page=100&page={page}",
                              "无法核对已提交的需求 Issue。")
            if not isinstance(rows, list):
                raise GithubConflict("Issue 查询结果异常，请人工核对。")
            matches.extend(row for row in rows if "pull_request" not in row and marker in (row.get("body") or "")
                           and row.get("user", {}).get("id") == account["id"])
            if len(rows) < 100:
                break
            page += 1
        if len(matches) != 1:
            raise GithubConflict("无法确认唯一的需求 Issue，已暂停创建 PR，请检查 Issues 权限及创建记录。")
        issue = matches[0]

    number = issue.get("number")
    url = issue.get("html_url")
    expected = f"{repo_url(task.row['repository']).removesuffix('.git')}/issues/{number}"
    if (type(number) is not int or number <= 0 or not isinstance(url, str) or url.casefold() != expected.casefold()
            or issue.get("state") != "open" or "pull_request" in issue):
        raise GithubConflict("需求 Issue 已关闭或链接无效，请人工核对。")
    # 在创建 PR 前独立落盘，后续失败也能在看板和飞书回执中定位已创建的 Issue。
    with task.lease.write() as db:
        db.execute("UPDATE github_issues SET number=?,url=? WHERE sid=?", (number, url, task.sid))
    return {"number": number, "url": url}


def publish(task, args):
    """只发布验收通过的固定提交，按任务分别核对分支、需求 Issue 和 Draft PR。"""
    if task.row["pull_request"] is not None:
        return json.loads(task.row["pull_request"])
    task.check_authorized()
    verification = json.loads(task.row["verification"] or "{}")
    if not can_publish(task.row):
        raise GithubCommandError("当前任务没有通过验收的非空补丁。")
    access = GithubAccess(task.lease.store.path)
    account, repo = access.repository(task.row["repository"])
    if repo["id"] != task.row["repository_id"]:
        raise GithubCommandError("仓库身份已变化，验收产物留待核对。")
    if repo["default_branch"] != task.row["base_branch"] or repo.get("has_issues") is False:
        raise GithubConflict("默认分支已变更或仓库未开启 Issues，无法自动关联需求。")
    if not args.get("issue"):
        raise GithubCommandError("缺少需求摘要和验收条件，未发布。")
    commit = task.row["head_commit"] or make_commit(task, access, account)
    push(task, access, commit)
    issue = ensure_issue(task, access, account, args["issue"])
    closing = f"Closes #{issue['number']}"
    route = f"repos/{task.row['repository']}/pulls"
    pull = existing_pull(task, access, route, commit)
    if pull is None:
        task.check_authorized()
        payload = {
            "title": task.row["title"] or "飞书改码任务",
            "head": task.branch, "base": task.row["base_branch"], "draft": True,
            "body": f"{closing}\n\n{args['summary']}\n\n基准提交 `{task.row['base_commit']}`"
                    f"\n验收提交 `{commit}`\n\n{verification_note(verification)}",
        }
        try:
            pull = access.api(route, "未能确认 Draft PR 已创建。", payload=payload)
        except GithubCommandError:
            pull = existing_pull(task, access, route, commit)
            if pull is None:
                raise
    if closing not in (pull.get("body") or "").splitlines():
        raise GithubConflict("PR 未包含预期的需求 Issue 关联，请人工核对。")
    number, url = pull.get("number"), pull.get("html_url")
    if type(number) is not int or number <= 0 or not isinstance(url, str) or (
        url.casefold() != f"{repo_url(task.row['repository']).removesuffix('.git')}/pull/{number}".casefold()
    ):
        raise GithubCommandError("GitHub 未返回本仓库可用的 PR 链接。")
    result = {"number": number, "url": url, "branch": task.branch, "commit": commit,
              "issue_number": issue["number"], "issue_url": issue["url"]}
    task.save(pull_request=pack(result))
    return result


STAGES = {"github_prepare": ("源码准备", prepare), "github_verify": ("验收", verify),
          "github_publish": ("GitHub 发布", publish)}


def run_github_job(job, args):
    """为等待中的 Worker 提供实际阶段结果，保留已确认发布的远端分支。"""
    stage, handler = STAGES[job.lease.row["name"]]
    task = None
    needs_review = False
    try:
        task = Delivery(job)
        return handler(task, args)
    except LostLease:
        raise
    except GithubConflict as exc:
        task.save(review=str(exc))
        needs_review = True
        error = str(exc)
    except (GithubCommandError, ValueError, ReviewJob) as exc:
        error = str(exc)
    except Exception as exc:
        # 平台错误输出可能含内部路径或请求头，用户只需知道故障所在阶段。
        error = f"操作未完成（{type(exc).__name__}）。"
    result = {"error": f"{stage}：{error}"}
    if needs_review:
        result["review"] = True
    if task and task.row["pushed"]:
        result["branch"] = task.branch
        with task.lease.store.connection() as db:
            issue = db.execute("SELECT url FROM github_issues WHERE sid=?", (task.sid,)).fetchone()
        if issue and issue["url"]:
            result["issue_url"] = issue["url"]
    return result
