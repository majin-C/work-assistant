"""容器内的单段非空行工具。标准输入输出只传一份 JSON。"""

import json
import signal
import sys


def time_limit(_signal, _frame):
    # Tool Worker 被强制终止时，容器仍能按自己的截止时间退出。
    raise TimeoutError("单段分析超过容器执行时限")


def main():
    signal.signal(signal.SIGALRM, time_limit)
    signal.alarm(8)
    # 容许 16384 个字符经过 JSON 转义后的大小，并在解析前限制读取量。
    limit = 128 * 1024
    payload = sys.stdin.buffer.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("单段输入过大")
    text = json.loads(payload)["text"]
    if not isinstance(text, str) or len(text) > 16_384:
        raise ValueError("单段输入必须是最多 16384 字符的文本")
    print(json.dumps({"non_empty_lines": sum(bool(line.strip()) for line in text.splitlines())}))
    signal.alarm(0)


if __name__ == "__main__":
    main()
