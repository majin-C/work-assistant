"""本地 Docker Sandboxes 生命周期与 CLI 边界。一个 Session 对应一台持久微型虚拟机。"""

import json
import os
import re
import shutil
import subprocess
import uuid
from urllib.request import getproxies

from .sandbox_guest import CANCEL_DIR, USER


def require_sbx():
    """只有使用工作区的进程需要 sbx。禁止将命令转交宿主 PowerShell 或普通容器。"""
    executable = shutil.which("sbx")
    if not executable:
        raise RuntimeError("未找到 Docker Sandboxes，请安装 sbx 并在服务账号下运行 sbx login")
    return executable


def sbx(*args, data=None, timeout=60):
    """直接执行 CLI，不经宿主 Shell。标准输入传递二进制文件或 JSON，禁止读取监督器管道。"""
    # 限定传给 CLI 的环境，尤其不能让模型、飞书、GitHub 凭证成为虚拟机的环境变量。
    # Windows 上保留登录凭证与守护进程所需的用户目录，首次拉取模板沿用本机系统代理。
    allowed = {"PATH", "HOME", "USER", "USERPROFILE", "USERNAME", "APPDATA", "LOCALAPPDATA",
               "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "COMSPEC", "PATHEXT", "PROGRAMDATA",
               "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "XDG_DATA_HOME"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    if os.name == "nt" and "HTTPS_PROXY" not in env:
        if proxy := getproxies().get("https"):
            env["HTTPS_PROXY"] = proxy
    # 源码包用文件句柄直接传输，避免整个仓库在 Python 内存中复制。所有输出均按字节接收。
    stream = {"input": data} if isinstance(data, bytes) else {"stdin": data if data is not None else subprocess.DEVNULL}
    try:
        result = subprocess.run([require_sbx(), "--no-input", *args], **stream, capture_output=True,
                                env=env, timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise RuntimeError("Docker Sandboxes 命令超时") from None
    except OSError:
        raise RuntimeError("无法启动 Docker Sandboxes 命令") from None
    if result.returncode:
        # CLI 错误可能包含代理、凭证、文件路径或业务命令，模型和看板只接收固定诊断。
        if b"sbx login" in result.stderr:
            raise RuntimeError("请在运行服务的账号下执行 sbx login")
        if b"sbx policy init" in result.stderr:
            raise RuntimeError("请先运行 sbx policy init balanced 初始化网络策略")
        raise RuntimeError(f"Docker Sandboxes {args[0]} 失败（退出码 {result.returncode}）")
    return result.stdout


# 本地快照只用于首次创建，已绑定的工作区始终按原名称恢复。
BASE_TEMPLATE = "superagent-base:v2"


def create_sandbox(name):
    """不给 shell 传入宿主路径。每个沙箱独享文件系统，不暴露目录、共享技能或 MCP 服务。"""
    sbx("create", "shell", "--name", name, "--no-progress", "--pull", "never", "--template", BASE_TEMPLATE,
        "--cpus", "2", "--memory", "2g", "--skills", "off", "--static-mcp", "none",
        timeout=600)


def execute(name, *command, data=None, timeout=60, root=False, cwd="/workspace"):
    """仅初始化、受信入口和取消信号需要 root。Git 和业务文件操作一律使用受限账号。"""
    # sbx 的 -u 只识别模板预置账号。通过虚拟机内的 setpriv 切换至初始化后创建的 UID。
    args = ["exec", "--no-progress", "-u", "root", "-w", cwd]
    if data is not None:
        args.append("-i")
    args.append(name)
    if not root:
        # shell 模板默认用户可管理虚拟机，业务账号不得继承其代理、Docker 或 Git 配置。
        args.extend(["/usr/bin/setpriv", f"--reuid={USER}", f"--regid={USER}", "--clear-groups",
                     "--no-new-privs", "/usr/bin/env", "-i", f"HOME=/home/{USER}",
                     f"USER={USER}", "PATH=/usr/local/bin:/usr/bin:/bin", "LANG=C.UTF-8"])
    return sbx(*args, *command, data=data, timeout=timeout)


# balanced 的三个 HTTPS 域名模式分别覆盖仓库网页、API/源码包和 raw/附件。
# 不放行 github.io、包管理器、镜像仓库或任意 IP。Git 凭据只由宿主交付步骤持有。
GITHUB = {"github.com:443", "**.github.com:443", "**.githubusercontent.com:443"}


def restrict_network(name):
    """在执行任何工作区命令前核对有效规则。只改本 Session，不改变其他沙箱的默认权限。"""
    if sbx("secret", "ls", "--service", "github", "-q").strip():
        raise RuntimeError("检测到 sbx GitHub 凭证绑定，工作区仅允许匿名访问")
    rules = json.loads(sbx("policy", "ls", name, "--type", "network", "--wide", "--json"))["rules"]
    active = [r for r in rules if r["status"] == "active"]
    # 显式 deny ** 的优先级高于 github.com 的 allow。因此保留系统的隐式拒绝，
    # 从继承的允许列表中逐个屏蔽非 GitHub 目的地。全局策略发生变更时也会重新核对。
    if not any(r["id"] == "default-deny-all" and r["decision"] == "deny" for r in active):
        raise RuntimeError("本地沙箱需要默认拒绝未匹配流量的网络策略")
    allowed = {host for r in active if r["decision"] == "allow" for host in r["resources"]}
    blocked = {host for r in active if r["decision"] == "deny" and r["id"] != "default-deny-all"
               and {"net:connect:tcp", "net:connect:udp"} <= set(r["actions"]) for host in r["resources"]}
    missing = allowed - GITHUB - blocked
    if missing:
        sbx("policy", "deny", "network", "--sandbox", name, ",".join(sorted(missing)), timeout=120)


def initialize(name):
    """受限账号与工作区初始化可重试，不能清空上次已经写入的文件。"""
    execute(name, "/bin/sh", "-ec",
            f"id -u {USER} >/dev/null 2>&1 || useradd --create-home --shell /bin/bash {USER}\n"
            f"install -d -m 0750 -o {USER} -g {USER} /workspace\n"
            f"install -d -m 0700 {CANCEL_DIR.as_posix()}\n"
            "for tool in python3 git tar setpriv bash; do command -v \"$tool\" >/dev/null; done",
            root=True, cwd="/")


def workspace_sandbox(job):
    """用队首 Job 的租约登记唯一名称。只在首次初始化阶段允许创建，丢失的已用沙箱必须核对。"""
    with job.lease.write() as db:
        sid = db.execute("SELECT sid FROM turns WHERE id=?", (job.lease.row["turn"],)).fetchone()[0]
        binding = db.execute("SELECT sandbox_id,initialized FROM workspace_sandboxes WHERE sid=?", (sid,)).fetchone()
        if binding:
            name, initialized = binding
        else:
            # 先登记再创建。进程在 CLI 成功后崩溃时，接管者仍能找到同一台虚拟机。
            name, initialized = "sa-" + uuid.uuid4().hex, False
            db.execute("INSERT INTO workspace_sandboxes(sid,sandbox_id) VALUES(?,?)", (sid, name))
    if not re.fullmatch(r"sa-[0-9a-f]{32}", name):
        raise RuntimeError("当前 Session 的本地沙箱绑定无效，请核对工作区")
    try:
        if name.encode() not in sbx("ls", "-q").splitlines():
            if initialized:
                raise RuntimeError("已绑定的本地沙箱不存在，请核对工作区")
            create_sandbox(name)
        restrict_network(name)
        if not initialized:
            initialize(name)
            with job.lease.write() as db:
                db.execute("UPDATE workspace_sandboxes SET initialized=1 WHERE sid=? AND sandbox_id=?", (sid, name))
    except RuntimeError as exc:
        raise RuntimeError(f"本地沙箱 {name} 不可用，{exc}") from None
    return name
