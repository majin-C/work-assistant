"""基础工具的参数和回执。业务文件与 Bash 共用 Session 的远端 Workspace。"""

import base64
import io
import json
import time
from pathlib import Path, PurePosixPath

from PIL import Image
from pydantic import Field

from .coordinator import Arguments
from .session_archive import read_archive, session_directory


TEXT_BYTES = 2 * 1024 * 1024
IMAGE_BYTES = 16 * 1024 * 1024


def workspace_path(value):
    """先拒绝越界路径，符号链接的实际目标由 Linux 沙箱核实。"""
    path = PurePosixPath(value)
    if (not value or "\x00" in value or ".." in path.parts
            or path.is_absolute() and not path.is_relative_to("/workspace")):
        raise ValueError("路径必须位于当前 E2B 工作区")
    return path.as_posix()


def page_text(content, file_path, offset, column, limit):
    """对远端文本和本机归档使用同一分页协议，保留长行的列游标。"""
    if len(content) > TEXT_BYTES:
        raise ValueError("文本文件上限为 2 MiB")
    lines = content.decode("utf-8", errors="replace").splitlines()
    index = offset - 1
    if column and (index >= len(lines) or column > len(lines[index])):
        raise ValueError("column 超过起始行的长度")
    remaining, parts = 64_000, []
    while index < min(len(lines), offset - 1 + limit):
        prefix = f"{index + 1}: "
        room = remaining - len(prefix) - bool(parts)
        if room <= 0:
            break
        fragment = lines[index][column:column + room]
        parts.append(prefix + fragment)
        remaining = room - len(fragment)
        column += len(fragment)
        if column < len(lines[index]):
            break
        index, column = index + 1, 0
    more = index < len(lines)
    return {"file_path": file_path, "text": "\n".join(parts), "total_lines": len(lines),
            "next_offset": index + 1 if more else None, "next_column": column if more else None}


def format_image(content, file_path):
    """把远端图片字节转换为可发送给模型的图像，保留原图尺寸。"""
    if len(content) > IMAGE_BYTES:
        raise ValueError("图片文件上限为 16 MiB")
    with Image.open(io.BytesIO(content)) as original:
        original.load()
        picture = original.convert("RGB")
        width, height = picture.size
        picture.thumbnail((1568, 1568))
        output = io.BytesIO()
        picture.save(output, format="JPEG", quality=85)
    return {"file_path": file_path, "width": width, "height": height,
            "image": "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")}


class Skill(Arguments):
    name: str


class Read(Arguments):
    file_path: str
    offset: int = Field(default=1, ge=1)
    column: int = Field(default=0, ge=0, description="首行已读取的字符数，续读超长行时传入 next_column")
    limit: int = Field(default=2000, ge=1, le=2000)


class ReadImage(Arguments):
    file_path: str


class Bash(Arguments):
    description: str = Field(min_length=1, max_length=200)
    command: str = Field(min_length=1, max_length=16_384)
    timeoutMs: int = Field(default=300_000, ge=1, le=300_000)
    workdir: str | None = None
    run_in_background: bool = False


class JobID(Arguments):
    job_id: str


class JobOutput(JobID):
    wait: bool = False
    timeout_ms: int = Field(default=5000, ge=0, le=5000)


class JobKill(JobID):
    reason: str | None = None


class Empty(Arguments):
    pass


class Builtins:
    def __init__(self, ctx):
        self.ctx = ctx
        self.directory = session_directory(ctx.store.path, ctx.session_id)
        self.completed_jobs = set()

    def job(self, job_id):
        with self.ctx.store.connection() as db:
            row = db.execute("SELECT j.* FROM jobs j JOIN turns t ON t.id=j.turn WHERE j.id=? AND t.sid=?",
                             (job_id, self.ctx.session_id)).fetchone()
        if row is None:
            raise ValueError("该 Job 不属于当前 Session")
        value = {"job_id": job_id, "type": row["name"], "state": row["state"]}
        if row["result"]:
            value["result"] = json.loads(row["result"])
        if row["error"]:
            value["error"] = row["error"]
            if row["state"] == "running" and row["name"] == "bash":
                value["cancel_requested"] = True
        if row["progress"]:
            value["progress"] = json.loads(row["progress"])
        if row["state"] in ("done", "failed"):
            self.completed_jobs.add(job_id)
        return value

    def execute(self, key, name, args):
        if name == "bash":
            parameters = {"command": args.command, "description": args.description,
                          "cwd": workspace_path(args.workdir if args.workdir is not None else "."),
                          "timeout_ms": args.timeoutMs}
            started = self.ctx.start_job(key, "bash", parameters, replay="never", notify=args.run_in_background)
            if args.run_in_background:
                return self.job(started["job_id"])
            # 前台只等待五秒，长命令交还 Job ID，由工具进程继续执行并通知原 Session。
            deadline = time.monotonic() + 5
            while True:
                value = self.job(started["job_id"])
                if value["state"] in ("done", "failed", "review") or time.monotonic() >= deadline:
                    break
                time.sleep(0.1)
            if value["state"] not in ("done", "failed", "review"):
                with self.ctx.lease.write() as db:
                    db.execute("UPDATE jobs SET notify=1 WHERE id=? AND notify=0", (started["job_id"],))
                    self.ctx.store.notify_job(db, started["job_id"])
            return value
        if name == "job_output":
            deadline = time.monotonic() + (args.timeout_ms / 1000 if args.wait else 0)
            while True:
                value = self.job(args.job_id)
                if value["state"] in ("done", "failed", "review") or time.monotonic() >= deadline:
                    return value
                time.sleep(0.1)
        if name == "job_list":
            with self.ctx.store.connection() as db:
                ids = [row[0] for row in db.execute("SELECT j.id FROM jobs j JOIN turns t ON t.id=j.turn WHERE t.sid=? ORDER BY j.rowid", (self.ctx.session_id,))]
            return {"items": [self.job(job_id) for job_id in ids]}
        if name == "job_kill":
            current = self.job(args.job_id)
            # review 已无法确定副作用，取消不能把未知结果改写成明确失败。
            if current["state"] in ("done", "failed", "review"):
                return current
            with self.ctx.lease.write() as db:
                reason = args.reason or "已取消"
                changed = db.execute("UPDATE jobs SET state='failed',epoch=epoch+1,error=? WHERE id=? AND state='ready' AND background=1",
                                     (reason, args.job_id)).rowcount
                if changed:
                    self.ctx.store.notify_job(db, args.job_id)
                # 运行中的 Bash 继续占队首，由工具进程确认远端子进程停止后再结算。
                db.execute("UPDATE jobs SET error=? WHERE id=? AND name='bash' AND state='running' AND error IS NULL",
                           (reason, args.job_id))
            return self.job(args.job_id)
        if name in ("read", "read_image"):
            workspace_path(args.file_path)
            return self.ctx.run_job(key, name, args.model_dump(), replay="safe")
        if name == "read_archive":
            return page_text(read_archive(self.directory, args.file_path), **args.model_dump())
        if name == "skill":
            base = Path(__file__).with_name("skills").resolve()
            target = (base / args.name / "SKILL.md").resolve()
            if not target.is_relative_to(base) or not target.is_file():
                raise ValueError("未知技能，可用技能为 workspace")
            return {"name": args.name, "text": target.read_text(encoding="utf-8")}
        raise ValueError("未知基础工具")


TOOLS = {
    "skill": (Skill, "加载技能完整说明，可用技能 workspace。"),
    "read": (Read, "读取当前 E2B Workspace 中的 UTF-8 文件，按行分页，返回行号。"),
    "read_image": (ReadImage, "读取当前 E2B Workspace 中的图片，返回尺寸与模型可见图片。"),
    "read_archive": (Read, "按系统提供的归档相对路径分页读取当前 Session 的对话或工具原文。"),
    "bash": (Bash, "在 E2B Linux 沙箱执行 bash，同一 Session 的命令按序提交，前台最多等待五秒。"),
    "job_list": (Empty, "列出当前 Session 的前台与后台工具作业。"),
    "job_output": (JobOutput, "读取本 Session 的 Job 输出、状态与错误，可等待至多五秒。"),
    "job_kill": (JobKill, "取消当前 Session 的 Bash Job。运行中的 Job 停止后结算，工作区文件保留。"),
}
