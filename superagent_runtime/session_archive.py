"""本机持久化模型轨迹和工具原文，并限制模型可读取的归档位置。"""

import stat
from pathlib import Path, PurePosixPath

from filelock import FileLock


def path_kind(path):
    """用 lstat 识别实际文件，拒绝链接和 Windows 重解析点。"""
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"归档不允许链接或重解析点：{path}")
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        return "file"
    raise ValueError(f"归档不允许硬链接或特殊文件：{path}")


def session_directory(db_path, session_id):
    """沿用已记录的归档目录。业务文件由远端 Workspace 独立持有。"""
    parent = Path(db_path).parent / "workspaces"
    parent.mkdir(exist_ok=True)
    if path_kind(parent) != "dir":
        raise ValueError("归档根路径必须是目录")
    directory = parent / session_id
    directory.mkdir(exist_ok=True)
    if path_kind(directory) != "dir":
        raise ValueError("Session 归档路径必须是目录")
    return directory


def archive_lock(directory):
    """序列化同一 Session 的本机归档写入和自动召回。"""
    if path_kind(directory.parent) != "dir" or path_kind(directory) != "dir":
        raise ValueError("Session 归档路径必须是目录")
    lock_path = directory.parent.resolve() / f".{directory.name.casefold()}.lock"
    return FileLock(lock_path, timeout=10)


def read_archive(directory, file_path):
    """只读取当前 Session 生成的原文文件，拒绝任意本机路径。"""
    relative = PurePosixPath(file_path)
    if relative.parent.as_posix() not in (".transcripts", ".task_outputs/tool-results"):
        raise ValueError("只能读取当前 Session 的对话或工具归档")
    if "\\" in file_path or ":" in file_path or relative.suffix != (
        ".jsonl" if relative.parent.name == ".transcripts" else ".txt"
    ):
        raise ValueError("无效的归档文件路径")
    target = directory
    for part in relative.parts:
        target /= part
        if path_kind(target) != ("file" if target == directory / relative else "dir"):
            raise ValueError("无效的归档文件路径")
    with target.open("rb") as stream:
        return stream.read(2 * 1024 * 1024 + 1)
