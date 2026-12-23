"""从飞书会话绑定取得仓库，并在 Windows 宿主使用专用 GitHub CLI。"""

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryFile
from urllib.request import getproxies, proxy_bypass

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from .memory import atomic_write


class RepositoryBinding(BaseModel):
    """仓库和验收命令来自管理员配置，不从模型输出生成。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    repository: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+$")
    # 表单留空、只输入空白及配置省略字段统一保存为空串，任务快照仍为非空值类型。
    verify_command: str = Field(default="", max_length=4000)


BINDINGS = TypeAdapter(dict[str, list[RepositoryBinding]])
REPOSITORY_LINK = re.compile(
    r"https?://(?:www\.)?github\.com/([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)", re.IGNORECASE
)
COMMIT = re.compile(r"[0-9a-f]{40}")
LOGIN = re.compile(r"(?=.{1,39}$)[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")


BINDING_KEY = "SUPERAGENT_GITHUB_BINDINGS"


def read_bindings(path):
    """路由、验收与推送前读取最新文件。禁止展开验收命令中形如美元符号加花括号的变量。"""
    raw = dotenv_values(path, interpolate=False).get(BINDING_KEY)
    try:
        return BINDINGS.validate_json(raw) if raw else {}
    except ValidationError:
        raise ValueError("SUPERAGENT_GITHUB_BINDINGS 格式错误，请检查飞书会话绑定。") from None


def repository_request(row, payload):
    """Router 提示和实际派发共用入口条件，模拟消息不能获得仓库权限。"""
    return (row["source"] == "feishu" and row["raw"] is not None
            and (row["chat_type"] == "direct" or
                 (row["chat_type"] == "group" and bool(payload.get("mentions_agent")))))


def chat_repositories(chat_id, path):
    """按 GitHub 不区分大小写的规则查找本会话授权，禁止同仓库命令相互覆盖。"""
    bindings = read_bindings(path).get(chat_id, [])
    indexed = {b.repository.casefold(): b for b in bindings}
    if len(indexed) != len(bindings):
        raise ValueError("同一会话不能重复绑定同一仓库。")
    return indexed


def linked_repositories(text):
    """从当前派活消息提取仓库链接，Issue、PR 和文件链接都只取仓库部分。"""
    return {match.casefold().removesuffix(".git") for match in REPOSITORY_LINK.findall(text)}


class GithubCommandError(RuntimeError):
    """已知命令失败或调用结果未知，调用方可按任务记录核对。"""


class GithubAccess:
    """限制 GitHub 操作的进程配置、凭证和固定仓库参数。"""

    def __init__(self, db_path, *, command_timeout=90):
        self.gh = shutil.which(os.environ.get("SUPERAGENT_GH_EXECUTABLE") or "gh")
        self.git_executable = shutil.which("git")
        if not self.gh or not self.git_executable:
            raise GithubCommandError("找不到 Git 或 GitHub CLI，请配置 GitHub CLI 可执行文件。")
        directory = os.environ.get("SUPERAGENT_GH_CONFIG_DIR", "").strip()
        database = Path(db_path).resolve()
        if directory and not Path(directory).is_absolute():
            raise GithubCommandError("专用 gh 配置目录须为绝对路径。")
        self.directory = Path(directory).resolve() if directory else database.parent / ".superagent-github" / database.name
        self.login_file = self.directory / "superagent-login"
        # 看板查询使用短超时，仓库访问保留原有的 Git 命令时限。
        self.command_timeout = command_timeout

        # GH_TOKEN 等变量会覆盖 gh 的文件登录。Git 也只读取本次命令指定的凭证助手。
        self.environment = {
            key: value for key, value in os.environ.items()
            if not key.upper().startswith(("GH_", "GIT_"))
            and key.upper() not in {"GITHUB_TOKEN", "GITHUB_ENTERPRISE_TOKEN"}
        }
        # Windows 的系统代理不会自动出现在子进程环境里。让 gh 和 Git 共用
        # 系统设置，同时保留显式代理以及系统对 GitHub 两个域名的直连规则。
        if not (self.environment.get("HTTPS_PROXY") or self.environment.get("https_proxy")):
            if proxy := getproxies().get("https"):
                self.environment["HTTPS_PROXY"] = proxy
                excluded = [host for host in ("github.com", "api.github.com") if proxy_bypass(host)]
                if excluded:
                    self.environment["NO_PROXY"] = ",".join(excluded)
        self.environment.update(
            GH_CONFIG_DIR=str(self.directory), GH_HOST="github.com", GH_PROMPT_DISABLED="1",
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_ALLOW_PROTOCOL="https",
        )
        self.git_options = (
            "-c", "credential.helper=",
            "-c", f"credential.https://github.com.helper=!{shlex.quote(Path(self.gh).as_posix())} auth git-credential",
        )

    def expected_login(self, *, for_authorization=False):
        """已绑定才允许使用登录。部署限定的用户名也用于核对新的授权。"""
        configured = os.environ.get("SUPERAGENT_GH_LOGIN", "").strip()
        try:
            bound = self.login_file.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            bound = None
        except (OSError, UnicodeError):
            raise GithubCommandError("无法读取 GitHub 登录记录。") from None
        if bound is None and not (for_authorization and configured):
            return None
        login = configured or bound
        if not LOGIN.fullmatch(login):
            raise GithubCommandError("GitHub 登录用户名无效。")
        return login

    def confirm_login(self):
        """首次授权以 GitHub 返回的身份绑定，重新授权遵守已有绑定。"""
        login = self.account()["login"]
        expected = self.expected_login(for_authorization=True)
        if expected and login.casefold() != expected.casefold():
            return login, expected
        atomic_write(self.login_file, login + "\n")
        return login, None

    def command(self, args, error, *, cwd=None, environment=None, data=None):
        """参数用结构化数组传递，错误不回显可能含凭证的命令输出。"""
        try:
            # 后台 Git 不继承监督器的 stdin 或 Windows 控制台。stdout 用临时文件，
            # 使超时后的 Python 清理不会等待 Git 派生进程关闭继承的输出管道。
            with TemporaryFile() as output:
                result = subprocess.run(
                    args, cwd=cwd, env=self.environment | (environment or {}), input=data,
                    stdin=subprocess.DEVNULL if data is None else None, stdout=output,
                    stderr=subprocess.DEVNULL, timeout=self.command_timeout, check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if result.returncode:
                    raise GithubCommandError(error)
                output.seek(0)
                return output.read()
        except (OSError, subprocess.TimeoutExpired):
            raise GithubCommandError(error) from None

    def api(self, route, error, *, payload=None):
        """GitHub REST 调用由已隔离的 gh 执行，写入参数通过标准输入传入。"""
        args = [self.gh, "api", "--hostname", "github.com", route]
        data = None
        if payload is not None:
            args += ["--method", "POST", "--input", "-"]
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            return json.loads(self.command(args, error, data=data))
        except (ValueError, UnicodeError):
            raise GithubCommandError(error) from None

    def git(self, directory, *args, error="宿主 Git 操作失败。", environment=None, data=None):
        """调用 Git 内置操作。仓库配置仅由宿主在任务目录内创建。"""
        return self.command([self.git_executable, *self.git_options, *args], error, cwd=directory,
                            environment=environment, data=data)

    def account(self):
        """读取隔离配置中的可验证身份，供看板显示和仓库操作共用。"""
        account = self.api("user", "专用 GitHub 用户未登录，或无法识别当前登录。")
        login = account.get("login") if isinstance(account, dict) else None
        if not isinstance(login, str) or not LOGIN.fullmatch(login) or type(account.get("id")) is not int:
            raise GithubCommandError("GitHub 未返回有效的专用账号标识。")
        return account

    def repository(self, name):
        """校验专用账号及可写仓库，返回用于固定会话身份的服务端元数据。"""
        expected = self.expected_login()
        if expected is None:
            raise GithubCommandError("请先在本机看板登录 GitHub。")
        account = self.account()
        if account["login"].casefold() != expected.casefold():
            raise GithubCommandError("GitHub 登录身份与配置的专用账号不一致。")
        repo = self.api(f"repos/{name}", "专用 GitHub 用户无法读取指定仓库。")
        if not isinstance(repo, dict) or str(repo.get("full_name", "")).casefold() != name.casefold():
            raise GithubCommandError("GitHub 返回的仓库与飞书会话绑定不一致。")
        if (repo.get("permissions") or {}).get("push") is not True:
            raise GithubCommandError("专用 GitHub 用户没有目标仓库的写权限。")
        branch = repo.get("default_branch")
        if type(repo.get("id")) is not int or not isinstance(branch, str) or not branch:
            raise GithubCommandError("目标 GitHub 仓库没有可用的默认分支。")
        return account, repo
