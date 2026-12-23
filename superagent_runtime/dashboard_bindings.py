"""本机仓库管理。绑定保存在各角色共同读取的 .env，修改时和模型设置共用一把锁。"""

import json
from io import StringIO

from dotenv.parser import parse_stream
from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field

from .github_access import BINDING_KEY, GithubAccess, GithubCommandError, RepositoryBinding, read_bindings
from .memory import atomic_write, read_text


class BindingChange(BaseModel):
    """携带编辑前的值，防止另一个标签页覆盖刚刚保存的绑定。"""

    model_config = ConfigDict(extra="forbid")
    chat_id: str = Field(pattern=r"^oc_[A-Za-z0-9_-]{1,200}$")
    previous: RepositoryBinding | None
    binding: RepositoryBinding | None


def chats(store):
    """只列出接收过真实飞书入站的群聊和私聊，排除模拟消息与内部会话。"""
    with store.connection() as db:
        # 私聊使用联系人姓名，群聊保留原名。显示名不参与授权，始终按飞书会话 ID 保存。
        result = {}
        for row in db.execute("""
            SELECT s.chat_id,s.title,s.chat_type FROM sessions s WHERE s.role='router' AND s.chat_type IN ('group','direct')
            AND EXISTS (SELECT 1 FROM messages m WHERE m.sid=s.id AND m.source='feishu'
                        AND m.direction='in' AND m.raw IS NOT NULL)
            ORDER BY s.title,s.chat_id"""):
            title = (row["title"] or "").strip()
            if title == row["chat_id"]:
                title = ""
            result[row["chat_id"]] = ("私聊 · " + (title or "未命名联系人")
                                      if row["chat_type"] == "direct" else title or "未命名群聊")
        return result


def overview(store):
    """历史配置也允许解绑，包括不再有本地消息的会话。"""
    bindings = read_bindings(store.env_file)
    return {"chats": {**dict.fromkeys(bindings, ""), **chats(store)},
            "bindings": {key: [item.model_dump() for item in values] for key, values in bindings.items()}}


def repository_choices(store):
    """仅在用户进入页面或手动刷新时分页读取专用账号可写、可创建 Issue 的仓库。"""
    access = GithubAccess(store.path, command_timeout=20)
    expected = access.expected_login()
    if not expected or access.account()["login"].casefold() != expected.casefold():
        raise GithubCommandError("请先在看板左下角登录已绑定的 GitHub 账号。")
    result = set()
    page = 1
    while True:
        items = access.api(f"user/repos?per_page=100&page={page}&sort=full_name", "读取仓库失败，请检查 GitHub 登录和网络。")
        if not isinstance(items, list):
            raise GithubCommandError("GitHub 仓库列表无效。")
        for item in items:
            if ((item.get("permissions") or {}).get("push") and item.get("has_issues")
                    and not item.get("archived") and not item.get("disabled")):
                result.add(item["full_name"])
        if len(items) < 100:
            return sorted(result, key=str.casefold)
        page += 1


def save_binding(store, change):
    """联网核验在锁外，写入前重新读取最新配置，解绑不依赖 GitHub 在线。"""
    path = store.env_file
    target = change.binding
    if target:
        if change.chat_id not in overview(store)["chats"]:
            raise ValueError("请先私聊机器人或在群里 @机器人。")
        if "\x00" in target.verify_command:
            raise ValueError("验收命令不能包含空字符。")
        _, repo = GithubAccess(store.path, command_timeout=20).repository(target.repository)
        if repo.get("archived") or repo.get("disabled") or not repo.get("has_issues") or not repo.get("pushed_at"):
            raise ValueError("请选择已提交代码、启用 Issues 且可写的仓库。")
        target.repository = repo["full_name"]
    with FileLock(path.with_name(path.name + ".lock"), timeout=3):
        entries = read_bindings(path)
        # 每次只对指定的一项做并发检查。其他标签页新增的不同仓库必须保留。
        current = entries.get(change.chat_id, [])
        old = change.previous
        if old is None and target is None:
            raise ValueError("请选择要解除的绑定。")
        if old is not None and old not in current:
            raise ValueError("此绑定已被修改，请刷新页面后重试。")
        remaining = [item for item in current if item != old]
        if target:
            if any(b.repository.casefold() == target.repository.casefold() for b in remaining):
                raise ValueError("该会话已绑定此仓库，请在列表中选择编辑。")
            # PR 监听按仓库去重，多个会话绑定同一仓库时使用相同验收标准。
            for chat, items in entries.items():
                if chat != change.chat_id and any(
                    other.repository.casefold() == target.repository.casefold()
                    and other.verify_command != target.verify_command for other in items
                ):
                    raise ValueError("此仓库还绑定了其他会话，请使用相同的验收命令。")
            remaining.insert(current.index(old) if old else len(current), target)
        if remaining:
            entries[change.chat_id] = remaining
        else:
            entries.pop(change.chat_id, None)
        source = read_text(path) if path.exists() else ""
        # 保留其余设置和注释，单引号及反斜杠按 dotenv 的单引号规则编码。
        content = "".join(item.original.string for item in parse_stream(StringIO(source)) if item.key != BINDING_KEY)
        raw = json.dumps({k: [b.model_dump() for b in items] for k, items in entries.items()}, ensure_ascii=False)
        escaped = raw.replace("\\", "\\\\").replace("'", "\\'")
        newline = "\r\n" if "\r\n" in source else "\n"
        if content and not content.endswith("\n"):
            content += newline
        # 在路由登记任务的同一数据库写锁下记录撤销，防止解绑后再绑定时旧任务恢复发布权限。
        with store.transaction() as db:
            if old and old != target:
                for row in db.execute("""SELECT d.sid FROM github_deliveries d JOIN messages m ON m.id=d.origin
                                         WHERE m.chat_id=? AND d.pull_request IS NULL
                                         AND d.repository=? COLLATE NOCASE""", (change.chat_id, old.repository)):
                    store.event(db, row["sid"], "github.revoked", {"repository": old.repository})
                # 另一个会话仍绑定同一仓库时，仓库级审查仍有授权。
                if not any(old in items for items in entries.values()):
                    for row in db.execute("SELECT sid FROM pr_reviews WHERE repository=? COLLATE NOCASE AND pushed=0",
                                          (old.repository,)):
                        store.event(db, row["sid"], "github.revoked", {"repository": old.repository})
            atomic_write(path, content + f"{BINDING_KEY}='{escaped}'{newline}", prefix=".env-")
    return overview(store)
