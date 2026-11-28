"""示例插件：一个可续跑的计数工具和两个真实 Git Thread。"""

import subprocess
import sys
import time
from pathlib import Path


def count(job, args):
    # 数字代表已经完成的分段。即使工具进程被终止，下次从已提交段之后继续。
    for n in range((job.progress or 0) + 1, args["total"] + 1):
        time.sleep(args.get("delay", 0.1))
        job.checkpoint(n)
    return {"job": job.id, "completed": args["total"]}


TOOLS = {"count": count}


def git(repo, *args):
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=SuperAgent Demo",
            "-c",
            "user.email=demo@localhost",
            *args,
        ],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


def tests(repo):
    # 示例在同一工作区内快速切换两个等长源码版本。禁写字节码，避免同秒时间戳命中旧缓存。
    result = subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "discover"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def checkout(repo, name, revision):
    """相同工作区对应同一个子会话；工作区由示例临时仓库独占。"""
    path = Path(repo).parent / name
    if not path.exists():
        git(repo, "worktree", "add", "--detach", str(path), revision)
    return path


def meet_peer(repo, role, peer):
    """仅用于演示并行性：两个独立进程各自到达后再开始，标记在测试仓库外。"""
    directory = Path(repo).parent
    (directory / (role + ".started")).touch()
    deadline = time.monotonic() + 15
    while not (directory / (peer + ".started")).exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("Git 并行示例需要两个 Agent worker")
        time.sleep(0.05)


def run_turn(ctx):
    prompt = ctx.prompt
    task = prompt["task"]
    if task == "count":
        return ctx.run_job("count", "count", prompt["args"], replay="safe")
    if task == "echo":
        return ctx.model("answer", lambda steers: [prompt, *steers], inputs=prompt)
    repo, base = prompt["repo"], prompt["base"]
    if task == "coordinate":
        repair = ctx.spawn("repair", {"task": "repair", "repo": repo, "base": base})
        review = ctx.spawn(
            "review", {"task": "review", "repo": repo, "base": base, "repair": repair}
        )
        revision = ctx.join("fixed", repair)
        verdict = ctx.join("reviewed", review)
        if verdict["commit"] != revision or not verdict["passed"]:
            raise RuntimeError("目标提交未通过独立审查")
        return {"repair": repair, "review": review, **verdict}
    if task == "repair":

        def fix():
            meet_peer(repo, "repair", "review")
            work = checkout(repo, ctx.session_id, base)
            (work / "calc.py").write_text(
                "def add(a, b):\n    return a + b\n", encoding="utf-8"
            )
            if not tests(work):
                raise RuntimeError("修复测试失败")
            git(work, "add", "calc.py")
            # 如果提交已成功但结果未回写，重试复用该提交。
            if git(work, "rev-parse", "HEAD") == base:
                git(work, "commit", "-m", "Fix integer addition")
            return git(work, "rev-parse", "HEAD")

        return ctx.effect("commit-fix", fix, inputs=base, replay="safe")
    if task == "review":

        def reproduce():
            meet_peer(repo, "review", "repair")
            return not tests(checkout(repo, ctx.session_id, base))

        reproduced = ctx.effect("reproduce", reproduce, inputs=base, replay="safe")
        revision = ctx.join("candidate", prompt["repair"])

        def audit():
            work = checkout(repo, ctx.session_id, base)
            git(work, "checkout", "--detach", revision)
            # 除开发者测试外，独立检查变更范围及负数、零等输入。
            diff = git(work, "diff", "--name-only", base, revision)
            probe = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    "from calc import add; assert add(-2,0)==-2 and add(7,-4)==3",
                ],
                cwd=work,
            )
            return {
                "commit": revision,
                "changed": diff,
                "passed": reproduced
                and diff == "calc.py"
                and tests(work)
                and probe.returncode == 0,
            }

        return ctx.effect("audit", audit, inputs=revision, replay="safe")
    raise ValueError(f"未知示例任务 {task}")
