"""Linux 容器内执行受截止时间约束的命令，进程组随命令一同结束。"""

import json
import math
import os
import signal
import subprocess
import sys
from pathlib import Path


def main():
    payload = json.loads(sys.stdin.buffer.read(128 * 1024))
    cwd = (Path("/workspace") / payload["cwd"]).resolve()
    if not cwd.is_relative_to(Path("/workspace")):
        raise ValueError("工作目录超出 Session 工作区")
    duration = payload["timeout_ms"] / 1000
    with subprocess.Popen(["/bin/bash", "-lc", payload["command"]], cwd=cwd,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as process:
        timed_out = False

        def stop(_signal, _frame):
            # 即使宿主工具进程退出，容器仍会终止命令及其后代。
            nonlocal timed_out
            timed_out = True
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        signal.signal(signal.SIGALRM, stop)
        signal.alarm(max(1, math.ceil(duration)))
        try:
            output, errors = process.communicate(timeout=duration)
        except subprocess.TimeoutExpired:
            timed_out = True
            stop(None, None)
            output, errors = process.communicate()
        finally:
            signal.alarm(0)
        value = {"exit_code": process.returncode, "timed_out": timed_out,
                 "stdout": output.decode("utf-8", errors="replace")[-64_000:],
                 "stderr": errors.decode("utf-8", errors="replace")[-64_000:]}
        print(json.dumps(value, ensure_ascii=False))


if __name__ == "__main__":
    main()
