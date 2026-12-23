"""本地演练三个独立工作区交付与合并。无需登录，不连接远端，不修改项目所在的 Git 仓库。"""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def run(folder, *args):
    """任一单测、合并或集成检查失败时立即停止，避免误报交付成功。"""
    subprocess.run(args, cwd=folder, check=True)


def git(folder, *args):
    # 只给本次本地提交设置演练身份，不读写全局用户配置。
    run(folder, "git", "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid",
        "-c", "commit.gpgsign=false", *args)


def rehearse():
    # 保留现场供面试时打开分支历史。每次新建目录，重复演练不会覆盖原文件。
    root = Path(tempfile.mkdtemp(prefix="shopdemo-"))
    repo = root / "shop"
    print(f"本地演练目录 {repo}", flush=True)
    shutil.copytree(ROOT / "starter", repo)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "shopdemo")
    git(repo, "commit", "-qm", "固定接口和跨模块验收用例")
    modules = ("coupon", "delivery", "points")
    for module in modules:
        # 所有分支都从同一个 main 创建，使用独立工作区。参考答案仅用于离线彩排。
        workspace = root / module
        git(repo, "worktree", "add", "-q", "-b", module, str(workspace), "main")
        for filename in (f"{module}.py", f"check_{module}.py"):
            shutil.copyfile(ROOT / "reference" / "shopdemo" / filename, workspace / "shopdemo" / filename)
        git(workspace, "add", "shopdemo")
        run(workspace, sys.executable, "-B", "-m", "shopdemo.verify")
        git(workspace, "commit", "-qm", f"实现并验证 {module}")

    # 模拟维护者逐一合并，再对合并结果做回归。真实演示由维护者在 GitHub 审核。
    for module in modules:
        git(repo, "merge", "--no-ff", "-q", "-m", f"合并 {module}", module)
    git(repo, "log", "--graph", "--oneline", "--all")
    run(repo, sys.executable, "-B", "-m", "unittest", "-v",
        *(f"shopdemo.check_{module}" for module in modules), "shopdemo.integration")
    run(repo, sys.executable, "-B", "-m", "shopdemo.checkout")


if __name__ == "__main__":
    rehearse()
