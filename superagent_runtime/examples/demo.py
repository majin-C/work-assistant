"""在独立子进程中运行演示，数据库和 Git 仓库均放在调用方指定的新目录。"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from ..store import Store
from .agents import git

PLUGIN = "superagent_runtime.examples.agents"


def worker(db, role, plugin=PLUGIN):
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "superagent_runtime.cli",
            role,
            "--db",
            str(db),
            "--app",
            plugin,
            "--lease",
            "2",
        ]
    )


def wait(check, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.05)
    raise TimeoutError("等待超时")


def stop(process):
    if process.poll() is None:
        process.kill()
    process.wait(timeout=10)


def fixture(root):
    repo = root / "repository"
    repo.mkdir()
    git(repo, "init")
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8"
    )
    (repo / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\nclass TestCalc(unittest.TestCase):\n    def test_sum(self):\n        self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Reproduce failing addition")
    return {
        "task": "coordinate",
        "repo": str(repo),
        "base": git(repo, "rev-parse", "HEAD"),
    }


def demonstrate(mode, root):
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    db = root / "session.sqlite3"
    if db.exists():
        raise FileExistsError("请使用新的演示目录，便于检查本次结果")
    store = Store(db)
    sid = store.create_session()
    processes = []
    try:
        if mode == "git":
            store.submit(sid, fixture(root))
            processes.append(worker(db, "agent"))
            processes.append(worker(db, "agent"))
        else:
            store.submit(sid, {"task": "count", "args": {"total": 15, "delay": 0.1}})
            agent = worker(db, "agent")
            processes.append(agent)
            processes.append(worker(db, "tool"))

            def has_progress():
                with store.connection() as conn:
                    return conn.execute(
                        "SELECT 1 FROM jobs WHERE progress IS NOT NULL AND state='running'"
                    ).fetchone()

            wait(has_progress)
            stop(agent)
            wait(lambda: any(e["kind"] == "job.done" for e in store.events(sid)))
            processes.append(worker(db, "agent"))

        def outcome():
            with store.connection() as conn:
                row = conn.execute(
                    "SELECT state,output,error FROM turns WHERE sid=?", (sid,)
                ).fetchone()
                if row["state"] == "failed":
                    raise RuntimeError(row["error"])
                if row["state"] == "done":
                    return json.loads(row["output"])

        return wait(outcome)
    finally:
        for process in processes:
            stop(process)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("recovery", "git"))
    parser.add_argument("directory")
    args = parser.parse_args()
    print(
        json.dumps(demonstrate(args.mode, args.directory), ensure_ascii=False, indent=2)
    )


if __name__ == "__main__":
    main()
