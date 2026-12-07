"""DSH 七项基础工具的 Python 实现，文件与 Shell 使用独立 Session 工作区。"""

import base64
import io
import json
import time
from pathlib import Path

from PIL import Image
from pydantic import Field

from .coordinator import Arguments
from .workspace_sync import path_kind, session_directory, windows_path_key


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

    def path(self, value):
        raw = value.removeprefix("/workspace/") if value.startswith("/workspace/") else value
        target = self.directory / raw
        if not target.is_relative_to(self.directory):
            raise ValueError("文件路径必须位于当前 Session 工作区")
        # 逐级检查原路径，避免 resolve 抹掉符号链接或 Windows 目录联接。
        path = self.directory
        for part in target.relative_to(self.directory).parts:
            windows_path_key(part)
            path /= part
            path_kind(path)
        return path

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
        if row["progress"]:
            value["progress"] = json.loads(row["progress"])
        if row["state"] in ("done", "failed"):
            self.completed_jobs.add(job_id)
        return value

    def execute(self, key, name, args):
        if name == "bash":
            directory = self.directory if args.workdir in (None, "/workspace") else self.path(args.workdir)
            if not directory.is_dir():
                raise ValueError("workdir 必须是工作区内已存在的目录")
            parameters = {"command": args.command, "description": args.description,
                          "workspace": str(self.directory), "cwd": directory.relative_to(self.directory).as_posix(),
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
                changed = db.execute("UPDATE jobs SET state='failed',epoch=epoch+1,error=? WHERE id=? AND state IN ('ready','running')",
                                     (args.reason or "已取消", args.job_id)).rowcount
                if changed:
                    self.ctx.store.notify_job(db, args.job_id)
            if changed and current["type"] == "bash":
                from .sandbox_tool import stop_shell

                # 先撤销本机写回权限，再按持久化身份终止远端沙箱。
                stop_shell(self.ctx.store, args.job_id)
            return self.job(args.job_id)
        if name == "read":
            target = self.path(args.file_path)
            if target.stat().st_size > 2 * 1024 * 1024:
                raise ValueError("read 的文本文件上限为 2 MiB")
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            index, column = args.offset - 1, args.column
            if column and (index >= len(lines) or column > len(lines[index])):
                raise ValueError("column 超过起始行的长度")
            remaining, parts = 64_000, []
            # 游标只跨过已返回的字符。即使一条 JSONL 记录超过整页，也可从同一行的列继续。
            while index < min(len(lines), args.offset - 1 + args.limit):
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
            return {"file_path": args.file_path, "text": "\n".join(parts), "total_lines": len(lines),
                    "next_offset": index + 1 if more else None, "next_column": column if more else None}
        if name == "read_image":
            target = self.path(args.file_path)
            if target.stat().st_size > 16 * 1024 * 1024:
                raise ValueError("图片文件上限为 16 MiB")
            with Image.open(target) as original:
                original.load()
                picture = original.convert("RGB")
                width, height = picture.size
                picture.thumbnail((1568, 1568))
                output = io.BytesIO()
                picture.save(output, format="JPEG", quality=85)
            return {"file_path": args.file_path, "width": width, "height": height,
                    "image": "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")}
        if name == "skill":
            base = Path(__file__).with_name("skills").resolve()
            target = (base / args.name / "SKILL.md").resolve()
            if not target.is_relative_to(base) or not target.is_file():
                raise ValueError("未知技能，可用技能为 workspace")
            return {"name": args.name, "text": target.read_text(encoding="utf-8")}
        raise ValueError("未知基础工具")


TOOLS = {
    "skill": (Skill, "加载技能完整说明，可用技能 workspace。"),
    "read": (Read, "读取当前 Session 工作区中的 UTF-8 文件，按行分页，返回行号。"),
    "read_image": (ReadImage, "读取当前 Session 工作区的图片，返回尺寸与模型可见图片。"),
    "bash": (Bash, "在 E2B Linux 沙箱执行 bash，同一 Session 的命令按序提交，前台最多等待五秒。"),
    "job_list": (Empty, "列出当前 Session 的前台与后台工具作业。"),
    "job_output": (JobOutput, "读取本 Session 的 Job 输出、状态与错误，可等待至多五秒。"),
    "job_kill": (JobKill, "取消当前 Session 的 Job，并请求销毁关联的 E2B 沙箱。"),
}
