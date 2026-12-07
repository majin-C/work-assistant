"""在当前 Session 的本机归档里做有预算的原文字面检索。"""

import json
from heapq import nlargest

import regex
from filelock import Timeout

from .workspace_sync import path_kind, workspace_file_lock


MAX_HITS = 3
MAX_TEXT = 900
MAX_SCAN_BYTES = 4 * 1024 * 1024
MAX_FILE_BYTES = 2 * 1024 * 1024
QUERY_SOURCE_CHARS = 800
WORDS = regex.compile(r"\p{Han}+|[a-zA-Z0-9_][a-zA-Z0-9_./-]*")
HAN = regex.compile(r"\p{Han}")
ARCHIVE_MARKERS = ("[Compacted]", "[Reactive compact]", "[Earlier tool result saved at ",
                   "<persisted-output>")


def query_excerpt(text):
    """保留长输入两端的线索，查询检查点也使用同一份有限文本。"""
    if len(text) <= QUERY_SOURCE_CHARS:
        return text
    half = QUERY_SOURCE_CHARS // 2
    return text[:half] + "\n" + text[-half:]


def search_pattern(sources):
    """生成字面词。中文连续文字用二字和三字片段，允许问句和原文有少量措辞差异。"""
    terms = set()
    for source in sources:
        for word in WORDS.findall(source.lower()):
            if HAN.match(word):
                terms.update(word[i:i + size] for size in (2, 3) for i in range(len(word) - size + 1))
            else:
                literal = word.strip("._/-")
                if len(literal) >= 3:
                    terms.add(literal)
    if terms:
        # 长词优先，同一个文本位置先识别完整标识或较长的中文片段。
        return regex.compile("|".join(map(regex.escape, sorted(terms, key=lambda term: (-len(term), term)))),
                             regex.IGNORECASE)
    return None


def message_lines(message):
    """只取对话原文和工具文字，略过模型参数、二进制块和归档标记。"""
    role, content = message.get("role"), message.get("content")
    if role not in ("user", "assistant", "toolResult"):
        return
    values = [content] if isinstance(content, str) else (
        [block.get("text") for block in content if isinstance(block, dict) and block.get("type") == "text"]
        if isinstance(content, list) else [])
    for value in values:
        if isinstance(value, str) and not value.startswith(ARCHIVE_MARKERS):
            if role == "user" and regex.fullmatch(r"\[\d+ messages archived at .+\]", value):
                continue
            for line in value.splitlines():
                if line := line.strip():
                    yield line


def archive_lines(path, text):
    """行号是只读工具可定位的物理行号。JSONL 中每条消息的可搜正文可能分成多行。"""
    if path.suffix == ".txt" and text.lstrip().startswith("["):
        try:
            blocks = json.loads(text)
        except ValueError:
            blocks = None
        if isinstance(blocks, list) and all(isinstance(block, dict) and "type" in block for block in blocks):
            for line in message_lines({"role": "toolResult", "content": blocks}):
                yield 1, "toolResult", line
            return
    for number, line in enumerate(text.split("\n"), 1):
        if path.suffix == ".txt":
            if line := line.strip():
                yield number, "toolResult", line
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict):
            for body in message_lines(message):
                yield number, message["role"], body


def archive_files(compactor):
    """两种 glob 都从已知目录开始。排序优先使用新快照，避免反复发送旧副本。"""
    paths = []
    for directory, pattern in ((compactor.transcripts, "*.jsonl"), (compactor.outputs, "*.txt")):
        try:
            # 工具归档多一级目录，两层都须为当前工作区的实体目录。
            if path_kind(directory.parent) != "dir" or path_kind(directory) != "dir":
                continue
        except (OSError, ValueError):
            continue
        for path in directory.glob(pattern):
            try:
                if path_kind(path) == "file":
                    paths.append((path.stat().st_mtime_ns, path))
            except (OSError, ValueError):
                continue
    return sorted(paths, reverse=True)


def matched_excerpt(pattern, text):
    """围绕最具体的命中截取原文。至少有一个长匹配或两个不同的二字命中。"""
    best, words = None, set()
    for match in pattern.finditer(text, overlapped=True):
        words.add(match[0].lower())
        if best is None or len(match[0]) > len(best[0]):
            best = match
    score = sum(min(len(word), 8) - 1 for word in words)
    if score < 2:
        return 0, ""
    limit = MAX_TEXT // MAX_HITS - 2
    start = max(0, min(best.start() - 80, len(text) - limit))
    end = start + limit
    excerpt = ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
    return score, excerpt


def search_archive(compactor, sources, visible):
    """先 glob 出本 Session 的原文，再按相关度和新近性选出少量 grep 命中。"""
    pattern = search_pattern(sources)
    if pattern is None or not (compactor.transcripts.exists() or compactor.outputs.exists()):
        return []
    seen = {line for message in visible for line in message_lines(message)}
    hits = []
    remaining = MAX_SCAN_BYTES
    try:
        # 归档文件与 Bash 写回使用同一把工作区锁。忙时让主模型继续使用既有上下文。
        with workspace_file_lock(compactor.workspace).acquire(timeout=0):
            for timestamp, path in archive_files(compactor):
                try:
                    with path.open("rb") as stream:
                        data = stream.read(min(remaining, MAX_FILE_BYTES))
                except OSError:
                    continue
                remaining -= len(data)
                relative = path.relative_to(compactor.workspace).as_posix()
                for number, role, body in archive_lines(path, data.decode("utf-8", errors="replace")):
                    if body in seen:
                        continue
                    score, excerpt = matched_excerpt(pattern, body)
                    if score and excerpt not in seen:
                        seen.update((body, excerpt))
                        # 原始顺序作为可核对的来源，显示时按时间排列，方便识别后续更正。
                        hits.append((score, timestamp, len(hits),
                                     {"archive": relative, "line": number, "role": role, "text": excerpt}))
                if not remaining:
                    break
    except (OSError, ValueError, Timeout):
        return []
    selected = nlargest(MAX_HITS, hits, key=lambda hit: (hit[0], hit[1], -hit[2]))
    if selected:
        # 只有项目标题或通用词重合的行通常分低。保留支持当前问题的高相关片段。
        selected = [hit for hit in selected if hit[0] * 2 >= selected[0][0]]
    return [item[3] for item in sorted(selected, key=lambda hit: (hit[1], hit[2]))]
