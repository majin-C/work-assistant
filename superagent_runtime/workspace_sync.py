"""在本机准备 E2B 文件快照，并在持锁的提交阶段应用差异。"""

import json
import os
import shutil
import stat
from contextlib import contextmanager
from pathlib import Path
from zipfile import ZipFile

from filelock import FileLock, Timeout


_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
_RESERVED.update(f"{prefix}{suffix}" for prefix in ("COM", "LPT") for suffix in "123456789¹²³")


class WorkspaceConflict(ValueError):
    """待提交路径在本机已发生修改。"""


def windows_path_key(name):
    """按路径段校验 Windows 名称，同时生成保守的大小写不敏感键。"""
    parts = name.split("/")
    for part in parts:
        if (not part or part in (".", "..") or part.endswith((" ", "."))
                or part.split(".", 1)[0].upper().rstrip() in _RESERVED
                or any(char in '\\:*?"<>|' or ord(char) < 32 for char in part)):
            raise ValueError(f"无效的 Windows 工作区路径：{name!r}")
    return name.casefold()


def path_kind(path):
    """lstat 保留链接本身；Windows junction 与符号链接一起拒绝。"""
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"工作区不允许链接或重解析点：{path}")
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    if stat.S_ISREG(info.st_mode):
        if info.st_nlink > 1:
            raise ValueError(f"工作区不允许硬链接：{path}")
        return "file"
    raise ValueError(f"工作区不允许特殊文件：{path}")


def session_directory(db_path, session_id):
    """从数据库目录构造专属工作区，检查两层目录没有被重定向。"""
    parent = Path(db_path).parent / "workspaces"
    parent.mkdir(exist_ok=True)
    if path_kind(parent) != "dir":
        raise ValueError("workspaces 必须是目录")
    workspace = parent / session_id
    workspace.mkdir(exist_ok=True)
    if path_kind(workspace) != "dir":
        raise ValueError("Session 工作区必须是目录")
    return workspace


def workspace_file_lock(workspace):
    """所有同机写入者共用真实工作区旁的 FileLock 文件。"""
    if path_kind(workspace.parent) != "dir" or path_kind(workspace) != "dir":
        raise ValueError("Session 工作区必须是目录")
    lock_path = workspace.parent.resolve() / f".{workspace.name.casefold()}.lock"
    return FileLock(lock_path, timeout=10)


@contextmanager
def workspace_lock(workspace, lease):
    """等待期间轮询租约，避免已取消的作业继续占用工具进程。"""
    lock = workspace_file_lock(workspace)
    while True:
        # 定期观察取消或过期，等待跨进程锁期间不占用 SQLite 写事务。
        with lease.store.connection() as db:
            lease.check(db)
        try:
            lock.acquire(timeout=0.25)
        except Timeout:
            continue
        break
    try:
        with lease.store.connection() as db:
            lease.check(db)
        yield
    finally:
        lock.release()


def workspace_entries(root):
    """列出明确的常规文件与目录，包含空目录并保留原路径大小写。"""
    if path_kind(root) != "dir":
        raise ValueError("Session 工作区必须是目录")
    entries = {}
    pending = [root]
    while pending:
        for entry in pending.pop().iterdir():
            relative = entry.relative_to(root).as_posix()
            key = windows_path_key(relative)
            if key in entries:
                raise ValueError(f"Windows 工作区路径重名：{relative!r}")
            kind = path_kind(entry)
            entries[key] = (relative, kind)
            if kind == "dir":
                pending.append(entry)
    return entries


def write_snapshot(workspace, destination):
    """将宿主当前已提交的文件打包，后续以同一归档作为原文比较依据。"""
    entries = workspace_entries(workspace)
    with ZipFile(destination, "w", strict_timestamps=False) as archive:
        for name, _kind in entries.values():
            archive.write(workspace / name, name)


def archive_entries(archive):
    """先校验云端归档所有条目，然后才允许读取待提交文件。"""
    entries = {}
    for info in archive.infolist():
        name = info.filename.removesuffix("/")
        if info.orig_filename != info.filename:
            raise ValueError(f"归档路径包含无效字符：{info.orig_filename!r}")
        key = windows_path_key(name)
        kind = "dir" if info.is_dir() else "file"
        expected_mode = stat.S_IFDIR if kind == "dir" else stat.S_IFREG
        if key in entries or stat.S_IFMT(info.external_attr >> 16) not in (0, expected_mode):
            raise ValueError(f"归档包含重复路径或特殊文件：{name!r}")
        entries[key] = (name, kind)
    for name, _kind in entries.values():
        parent = name.rpartition("/")[0]
        if parent and entries.get(parent.casefold()) != (parent, "dir"):
            raise ValueError(f"归档缺少有效的父目录：{name!r}")
    return entries


def streams_equal(first, second):
    """按块比较真实字节，避免以时间戳代替原文校验。"""
    while True:
        left, right = first.read(1024 * 1024), second.read(1024 * 1024)
        if left != right:
            return False
        if not left:
            return True


def changes_between(before, after):
    """只返回命令自己改变的路径，本机对其他文件的改动不参与回写。"""
    original, final = archive_entries(before), archive_entries(after)
    changes = {}
    for key in sorted(original.keys() | final.keys()):
        old, new = original.get(key), final.get(key)
        if old == new:
            if old[1] == "dir":
                continue
            with before.open(old[0]) as first, after.open(new[0]) as second:
                if streams_equal(first, second):
                    continue
        changes[key] = (old, new)
    return changes


def verify_baseline(workspace, before, changes):
    """先校验所有目标及其父目录，任何冲突均发生在首次替换之前。"""
    current = workspace_entries(workspace)
    original = archive_entries(before)
    for key, (old, new) in changes.items():
        name = (old or new)[0]
        if current.get(key) != old:
            raise WorkspaceConflict(f"本机工作区已修改：{name}")
        parent = key.rpartition("/")[0]
        while parent:
            if current.get(parent) != original.get(parent):
                raise WorkspaceConflict(f"本机工作区的父目录已修改：{name}")
            parent = parent.rpartition("/")[0]
        if old and old[1] == "file":
            with before.open(old[0]) as first, (workspace / old[0]).open("rb") as second:
                if not streams_equal(first, second):
                    raise WorkspaceConflict(f"本机工作区已修改：{name}")
        if old and old[1] == "dir" and old != new:
            if any(child.startswith(key + "/") and child not in original for child in current):
                raise WorkspaceConflict(f"本机工作区的目录新增了内容：{name}")


def prepare_files(stage, archive, changes):
    """在同一文件系统准备完整内容，SQLite 提交期间只做目录项变更。"""
    files = stage / "files"
    files.mkdir()
    staged = {}
    for index, (_old, new) in enumerate(changes.values()):
        if new and new[1] == "file":
            name = new[0]
            temporary = files / str(index)
            with archive.open(name) as source, temporary.open("xb") as target:
                shutil.copyfileobj(source, target)
                target.flush()
                os.fsync(target.fileno())
            staged[name] = temporary
    return staged


def apply_changes(workspace, staged, changes):
    """先从叶节点删除，再由根向内创建，以支持文件与目录互换。"""
    removals = [old for old, new in changes.values() if old and old != new]
    for name, kind in sorted(removals, key=lambda entry: entry[0].count("/"), reverse=True):
        target = workspace / name
        if kind == "dir":
            target.rmdir()
        else:
            target.unlink()
    additions = [new for _old, new in changes.values() if new]
    for name, kind in sorted(additions, key=lambda entry: (entry[0].count("/"), entry[0])):
        if kind == "dir":
            (workspace / name).mkdir()
        else:
            os.replace(staged[name], workspace / name)


def publish_workspace(job, workspace, stage, result):
    """持文件锁比较原文；持租约提交文件和最终的本机作业状态。"""
    with ZipFile(stage / "input.zip") as before, ZipFile(stage / "output.zip") as after:
        changes = changes_between(before, after)
        # 清单先刷盘，崩溃后可对照输入、产物和实际本机版本核对每个路径。
        with (stage / "changes.json").open("x", encoding="utf-8") as stream:
            json.dump({"changes": list(changes.values()), "result": result}, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        staged = prepare_files(stage, after, changes)
        with workspace_lock(workspace, job.lease):
            verify_baseline(workspace, before, changes)
            with job.completion(result):
                apply_changes(workspace, staged, changes)
