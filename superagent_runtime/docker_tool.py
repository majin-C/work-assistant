"""固定 Docker 工具的镜像准备、分段执行和恢复。"""

import json
import subprocess
import time
import uuid
from pathlib import Path


# 修改容器入口时同步递增镜像版本。服务重启复用已构建的固定版本。
IMAGE = "superagent-tools:2"
SANDBOX = Path(__file__).with_name("sandbox")


def prepare_image():
    """演示启动前确认 Linux 引擎并构建包内的固定入口。"""
    try:
        info = subprocess.run(
            ["docker", "info", "--format", "{{.OSType}}"],
            check=True, capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("Docker Linux 引擎未就绪，请先启动 Docker Desktop") from None
    if info.stdout.strip() != "linux":
        raise RuntimeError("请切换到 Docker Linux 容器引擎")
    try:
        image = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, timeout=15)
        if image.returncode:
            subprocess.run(["docker", "build", "--tag", IMAGE, str(SANDBOX)], check=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("固定工具镜像构建失败，请检查 Docker 的构建输出") from None


class SegmentFailure(RuntimeError):
    """这次独立容器执行失败，可以为这一段重新启动容器。"""


def count_segment(segment):
    # 镜像、命令和资源限制都由应用决定。聊天文本只进入标准输入。
    name = f"superagent-analyze-{uuid.uuid4().hex}"
    command = [
        "docker", "run", "--rm", "--interactive", "--pull=never", "--name", name,
        "--user=65534:65534", "--network=none", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--cpus=0.5", "--memory=128m",
        "--memory-swap=128m", "--pids-limit=16", IMAGE,
    ]
    try:
        output = subprocess.run(
            command, input=json.dumps({"text": segment}, ensure_ascii=False).encode("utf-8"),
            capture_output=True, check=True, timeout=12,
        ).stdout
    except subprocess.TimeoutExpired:
        # 结束 Docker 客户端不能保证容器退出。用本次执行的唯一名称强制清理。
        try:
            subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass  # 引擎失联时，容器内仍有独立截止时间。
        raise SegmentFailure("文本统计容器超时") from None
    except subprocess.CalledProcessError as exc:
        raise SegmentFailure(f"文本统计容器执行失败（退出码 {exc.returncode}）") from None
    except OSError:
        raise RuntimeError("无法启动 Docker 命令") from None
    try:
        result = json.loads(output)
        count = result["non_empty_lines"]
        if type(count) is not int or not 0 <= count <= len(segment):
            raise ValueError("行数越界")
    except (KeyError, TypeError, ValueError):
        raise SegmentFailure("文本统计容器返回了无效的行数") from None
    return count


def analyze_text(job, args):
    """每段成功后提交累计结果，接管时从尚未提交的第一段继续。"""
    segments = args["segments"]
    progress = job.progress or {"completed_segments": 0, "non_empty_lines": 0}
    for index in range(progress["completed_segments"], len(segments)):
        try:
            count = count_segment(segments[index])
        except SegmentFailure:
            count = count_segment(segments[index])  # 每段共享一次已知失败的重试预算。
        progress = {
            "completed_segments": index + 1,
            "non_empty_lines": progress["non_empty_lines"] + count,
        }
        job.checkpoint(progress)
    return progress


def stop_shell(job_id):
    """容器名称只由稳定 Job ID 产生，取消时不会误停其他任务的容器。"""
    try:
        subprocess.run(["docker", "rm", "--force", "superagent-shell-" + job_id],
                       capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        pass  # 容器内独立截止时间负责引擎失联时的最终退出。


def run_shell(job, args):
    """作业租约与容器执行分离；失去执行权时主动结束自己的容器。"""
    command = [
        "docker", "run", "--rm", "--interactive", "--pull=never", "--name", "superagent-shell-" + job.id,
        "--user=65534:65534", "--network=none", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--cpus=0.5", "--memory=128m", "--memory-swap=128m",
        "--pids-limit=32", "--mount", f"type=bind,source={args['workspace']},target=/workspace",
        "--entrypoint", "python", IMAGE, "-I", "-B", "/shell.py",
    ]
    payload = json.dumps({key: args[key] for key in ("command", "cwd", "timeout_ms")}).encode("utf-8")
    deadline = time.monotonic() + args["timeout_ms"] / 1000 + 15
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            while True:
                with job.lease.store.connection() as db:
                    job.lease.check(db)
                try:
                    output, errors = process.communicate(payload, timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    payload = None  # communicate 在后续轮询中继续收集同一次请求的输出。
                    if time.monotonic() > deadline:
                        raise RuntimeError("Shell 容器超过执行截止时间")
            if process.returncode not in (0, 124):
                return {"exit_code": process.returncode, "stdout": output.decode("utf-8", errors="replace")[-64_000:],
                        "stderr": errors.decode("utf-8", errors="replace")[-64_000:]}
            return json.loads(output)
        finally:
            if process.poll() is None:
                stop_shell(job.id)
                process.kill()
                process.communicate()


TOOLS = {"analyze_text": analyze_text, "bash": run_shell}
