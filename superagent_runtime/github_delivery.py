"""按飞书任务准备仓库、验收固定补丁，并由宿主创建 Draft PR。"""

import json
import re
import shlex
import tarfile

from .github_access import COMMIT, GithubAccess, GithubCommandError, repository_binding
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
        binding = repository_binding(self.row["chat_id"])
        with self.lease.store.connection() as db:
            self.lease.check(db)
            state = db.execute("SELECT state FROM sessions WHERE id=?", (self.sid,)).fetchone()[0]
        # Worker 使用 progress 和 ready 更新看板；两者仍属于已授权的运行状态。
        if (state not in {"active", "progress", "ready"} or binding is None
                or binding.repository.casefold() != self.row["repository"].casefold()):
            raise GithubCommandError("原飞书群的仓库授权已变化，或任务已停止。")

    @property
    def attempt(self):
        """每个认领代次使用独立的远端临时目录，恢复时不会复用未核实的输出。"""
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


def checkout(sandbox, bundle, root, base, scratch, *, retain_worktree=False):
    """仅传输宿主 Git 对象。配置与钩子由远端的全新 Git 初始化生成。"""
    from .sandbox_guest import USER

    q = shlex.quote
    sandbox.commands.run(f"mkdir -p -- {q(scratch)}", user=USER, timeout=20, request_timeout=30)
    with bundle.open("rb") as stream:
        sandbox.files.write(f"{scratch}/source.tar", stream, user=USER, request_timeout=100)
    command = (
        f"mkdir -p -- {q(root)} && git -C {q(root)} init -q --template= "
        f"&& tar -xf {q(scratch + '/source.tar')} -C {q(root + '/.git')} "
        f"&& git -C {q(root)} checkout -q --detach {q(base)}"
    )
    if retain_worktree:
        # 若上次已完成检出、尚未提交准备结果，确认 HEAD 后沿用已有文件。
        command = f"if test \"$(git -C {q(root)} rev-parse --verify HEAD 2>/dev/null)\" = {q(base)}; " \
                  f"then :; else {command}; fi"
    sandbox.commands.run(command, user=USER, timeout=90, request_timeout=110)


def prepare(task, _args):
    """领取后才读取 GitHub，在源码可用前保持 Worker 等待。"""
    from .sandbox_tool import workspace_sandbox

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
        sandbox = workspace_sandbox(task.job, 230)
        checkout(sandbox, bundle, "/workspace", task.row["base_commit"], task.attempt, retain_worktree=True)
        task.save(prepared=1)
    return {"repository": task.row["repository"], "base_commit": task.row["base_commit"],
            "base_branch": task.row["base_branch"]}


def freeze_patch(task, sandbox):
    """在临时索引比较固定基准和工作区，捕获新增、删除、模式与二进制改动。"""
    from .sandbox_guest import USER

    q = shlex.quote
    scratch = q(task.attempt)
    patch_path = f"{task.attempt}/changes.diff"
    sandbox.commands.run(
        f"mkdir -p -- {scratch} && export GIT_INDEX_FILE={q(task.attempt + '/index')} "
        f"&& git read-tree {q(task.row['base_commit'])} && git add -A "
        f"&& git diff --cached --no-ext-diff --no-textconv --binary {q(task.row['base_commit'])} -- > {q(patch_path)} "
        f"&& test \"$(wc -c < {q(patch_path)})\" -le {MAX_PATCH_BYTES}",
        cwd="/workspace", user=USER, timeout=45, request_timeout=65,
    )
    # E2B 读取返回 bytearray，重新上传必须传不可变 bytes，否则会被当作字节块迭代器。
    patch = bytes(sandbox.files.read(patch_path, format="bytes", user=USER, request_timeout=45))
    task.save(patch=patch)
    return patch


def verify(task, _args):
    """对已冻结的补丁运行管理员指定命令，测试目录的写入不会进入待发布补丁。"""
    from .sandbox_guest import USER
    from .sandbox_tool import run_shell, workspace_sandbox

    if not task.row["prepared"]:
        raise GithubCommandError("仓库尚未准备完成。")
    if task.row["verification"] is not None:
        return json.loads(task.row["verification"])
    sandbox = workspace_sandbox(task.job, 510)
    patch = task.row["patch"] if task.row["patch"] is not None else freeze_patch(task, sandbox)
    if not patch:
        return {"error": "工作区没有可提交的变更。"}
    target = f"{task.attempt}/verify"
    checkout(sandbox, task.directory / "source.tar", target, task.row["base_commit"], task.attempt)
    patch_path = f"{task.attempt}/verified.diff"
    sandbox.files.write(patch_path, patch, user=USER, request_timeout=60)
    sandbox.commands.run(shlex.join(["git", "apply", "--index", patch_path]),
                         cwd=target, user=USER, timeout=30, request_timeout=45)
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


def publish(task, args):
    """只发布验收通过的固定提交，以任务分支核对两阶段外部写入。"""
    if task.row["pull_request"] is not None:
        return json.loads(task.row["pull_request"])
    task.check_authorized()
    verification = json.loads(task.row["verification"] or "{}")
    if not task.row["patch"] or verification.get("exit_code") != 0 or verification.get("error"):
        raise GithubCommandError("当前任务没有通过验收的非空补丁。")
    access = GithubAccess(task.lease.store.path)
    account, repo = access.repository(task.row["repository"])
    if repo["id"] != task.row["repository_id"]:
        raise GithubCommandError("仓库身份已变化，验收产物留待核对。")
    commit = task.row["head_commit"] or make_commit(task, access, account)
    push(task, access, commit)
    route = f"repos/{task.row['repository']}/pulls"
    pull = existing_pull(task, access, route, commit)
    if pull is None:
        task.check_authorized()
        payload = {
            "title": task.row["title"] or "飞书改码任务",
            "head": task.branch, "base": task.row["base_branch"], "draft": True,
            "body": f"{args['summary']}\n\n基准提交 `{task.row['base_commit']}`"
                    f"\n验收提交 `{commit}`\n\n验收命令 `{verification['command']}`，退出码 0。",
        }
        try:
            pull = access.api(route, "未能确认 Draft PR 已创建。", payload=payload)
        except GithubCommandError:
            pull = existing_pull(task, access, route, commit)
            if pull is None:
                raise
    number, url = pull.get("number"), pull.get("html_url")
    if type(number) is not int or number <= 0 or not isinstance(url, str) or (
        url.casefold() != f"{repo_url(task.row['repository']).removesuffix('.git')}/pull/{number}".casefold()
    ):
        raise GithubCommandError("GitHub 未返回本仓库可用的 PR 链接。")
    result = {"number": number, "url": url, "branch": task.branch, "commit": commit}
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
    return result
