"""只为正式 Markdown 条目派生词法和向量分，供自动召回和只读搜索共用。"""

import json
import math
import os
import re
import sqlite3
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

import regex
from openai import APIError, APITimeoutError, OpenAI

from .memory import Entry, MAX_RECALL_CHARS, inactive_note, note_lines

MAX_RECALL_ENTRIES = 8
CANDIDATES_PER_LANE = 24
STRONG_SCORE = 0.65
WORD = regex.compile(r"[\p{L}\p{N}_]+")
FTS_WORD = regex.compile(r"[\p{L}\p{N}_][\p{L}\p{M}\p{N}_]*")
UNSPACED = regex.compile(r"[\p{Han}\p{Hiragana}\p{Katakana}\p{Hangul}]")
PHRASE_SEPARATOR = regex.compile(r"[\n;|]+")
INACTIVE = re.compile(r"(?:旧(?:流程|版本|规则)[，, ]*)?(?:已(?:经)?(?:失效|弃用|废弃|作废)|不再有效)[。.]?"
                      r"|(?:仅|只)(?:适用于)?旧环境[，, ]*当前(?:环境|规则)(?:不适用|不用)[。.]?")
ENVIRONMENT = {
    "local": r"本地(?:环境|开发)?|开发机|开发环境|\blocal(?: development)?\b",
    "production": r"生产(?:环境)?|线上(?:环境)?|\bprod(?:uction)?\b",
    "ci": r"持续集成|\bci\b",
    "staging": r"预发(?:环境)?|灰度(?:环境)?|\bstaging\b",
}

# 只缓存少量项目的当前正式版本，Markdown 仍是重启和更正时的唯一正文来源。
_VECTOR_CACHE = OrderedDict()
_CACHE_LOCK = Lock()


class EmbeddingUnavailable(RuntimeError):
    """嵌入端点未配齐或没有可用向量。"""


@dataclass(frozen=True)
class EmbeddingEndpoint:
    url: str
    model: str
    threshold: float | None
    revision: str = field(default="", kw_only=True)

    @classmethod
    def from_environment(cls):
        """生产只使用明确配置且绑定当前模型的校准阈值。"""
        url = os.getenv("MEMORY_EMBEDDING_BASE_URL", "").strip().rstrip("/")
        model = os.getenv("MEMORY_EMBEDDING_MODEL", "").strip()
        revision = os.getenv("MEMORY_EMBEDDING_MODEL_REVISION", "").strip()
        report_path = os.getenv("MEMORY_EMBEDDING_CALIBRATION", "").strip()
        if not all((url, model, revision, report_path)):
            raise EmbeddingUnavailable("embedding_configuration_missing")
        try:
            report = json.loads(Path(report_path).read_text(encoding="utf-8"))
            threshold = report["threshold"]
            # 严格区分 JSON 布尔值、数值和字符串；只允许实际服务的同版本标定报告。
            if (report["model"] != model or report["revision"] != revision or report["controlled_embedding"] is not False
                    or type(threshold) not in (int, float) or not 0 < threshold <= 1):
                raise EmbeddingUnavailable("embedding_calibration_mismatch")
        except (OSError, ValueError, KeyError, TypeError):
            raise EmbeddingUnavailable("embedding_calibration_unavailable") from None
        return cls(url, model, threshold, revision=revision)

    def embed(self, values, timeout):
        # urlsplit 延迟到读取 port 时才校验端口。配置错误统一交由上层记录为不可用。
        try:
            parsed = urlsplit(self.url)
            _ = parsed.port
        except ValueError as exc:
            raise EmbeddingUnavailable("embedding_endpoint_invalid") from exc
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        key = os.getenv("MEMORY_EMBEDDING_API_KEY", "").strip()
        if not parsed.hostname or parsed.scheme not in {"http", "https"} or parsed.username:
            raise EmbeddingUnavailable("embedding_endpoint_invalid")
        if not local and (not key or parsed.scheme != "https"):
            raise EmbeddingUnavailable("embedding_credentials_missing")
        try:
            with OpenAI(api_key=key or "local", base_url=self.url, timeout=timeout, max_retries=0) as client:
                response = client.embeddings.create(model=self.model, input=values, encoding_format="float")
            data = sorted(response.data, key=lambda item: item.index)
            if [item.index for item in data] != list(range(len(values))):
                raise ValueError
            return [normalize_vector(item.embedding) for item in data]
        except APITimeoutError:
            raise TimeoutError from None
        except (APIError, ValueError, TypeError):
            raise EmbeddingUnavailable("embedding_request_failed") from None


def normalize_vector(values):
    """非法和零长度向量一律拒绝，避免静默改变混合分。"""
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm == 0:
        raise ValueError("无效的嵌入向量")
    return tuple(value / norm for value in values)


def cosine(unit_left, unit_right):
    return min(1.0, max(0.0, math.fsum(a * b for a, b in zip(unit_left, unit_right, strict=True))))


def entry_text(entry):
    return f"## {entry.entity} · {entry.attribute}\n{note_lines(entry)}"


def excluded_entries(entries, query):
    """明确失效的条目不入上下文。只在条件明示「仅适用」时拒绝另一个已知环境。"""
    queried = {key for key, names in ENVIRONMENT.items() if re.search(names, query, re.IGNORECASE)}
    excluded = set()
    for entry in entries:
        if INACTIVE.fullmatch(entry.conditions) or inactive_note(entry):
            excluded.add(entry.id)
            continue
        if not queried:
            continue
        wording = entry.conditions + "。" + entry.claim
        scopes = {key for key, names in ENVIRONMENT.items() if re.search(
            rf"(?:仅|只|only\s+)(?:能|可|适用于|用于|限于|限|指|在|for\s+|in\s+)?\s*(?:{names})",
            wording, re.IGNORECASE)}
        # 结论和适用条件都保留用户的环境限定。模型提炼时即使写宽了某一栏，
        # 另一栏给出的明确禁用仍然生效。
        forbidden = {key for key, names in ENVIRONMENT.items() if re.search(
            rf"(?:不能|不得|不可|不应|禁止)(?:用于|在|适用于)?\s*(?:{names})"
            rf"|(?:{names})\s*(?:禁用|禁止使用|不适用|不得使用|不能使用|不可用)",
            wording, re.IGNORECASE)}
        allowed = queried - forbidden
        if not allowed or (scopes and scopes.isdisjoint(allowed)):
            excluded.add(entry.id)
    return excluded


def vector_scores(root, entries, query, endpoint, *, timeout=8):
    """用 ID、版本和精确嵌入文本匹配缓存，同时用端点和模型分区。"""
    key = (root.resolve(), endpoint.url, endpoint.model, endpoint.revision)
    texts = {entry.id: (entry.version, entry_text(entry)) for entry in entries}
    with _CACHE_LOCK:
        cached = _VECTOR_CACHE.get(key, {})
        current = {key: cached[key][2] for key, state in texts.items()
                   if key in cached and cached[key][:2] == state}
    missing = [entry_id for entry_id in texts if entry_id not in current]
    deadline = monotonic() + timeout
    # 首批包含查询向量，一次传输通常能同时完成新条目和当前查询。
    batch = [query, *(texts[entry_id][1] for entry_id in missing[:63])]
    query_vector, *new = endpoint.embed(batch, timeout)
    current.update(zip(missing[:63], new, strict=True))
    for start in range(63, len(missing), 64):
        ids = missing[start:start + 64]
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        new = endpoint.embed([texts[entry_id][1] for entry_id in ids], remaining)
        current.update(zip(ids, new, strict=True))
    try:
        scores = {entry_id: cosine(query_vector, vector) for entry_id, vector in current.items()}
    except ValueError:
        with _CACHE_LOCK:
            _VECTOR_CACHE.pop(key, None)
        raise EmbeddingUnavailable("embedding_dimension_changed") from None
    with _CACHE_LOCK:
        _VECTOR_CACHE[key] = {entry_id: (*texts[entry_id], vector) for entry_id, vector in current.items()}
        _VECTOR_CACHE.move_to_end(key)
        if len(_VECTOR_CACHE) > 8:
            _VECTOR_CACHE.popitem(last=False)
    return scores, {"embedded_entries": len(missing), "cached_entries": len(entries) - len(missing)}


def trigger_scorer(query):
    """按 OpenClaw 的独立短语取最高分，东亚无空格文字允许子串匹配。"""
    lower = query.lower()
    query_words = set(WORD.findall(lower))
    def score(entry):
        best = 0.0
        for value in (entry.entity, entry.attribute, *entry.keywords):
            for phrase in PHRASE_SEPARATOR.split(value.lower()):
                words = {word for word in WORD.findall(phrase) if len(word) > 1}
                overlap = sum(word in query_words or bool(UNSPACED.search(word) and word in lower)
                              for word in words)
                if overlap:
                    coverage = overlap / len(words)
                    best = max(best, 0.85 if len(words) == 1 else
                               0.8 * coverage + 0.2 * min(1, overlap / 2))
        return best
    return score


def bm25_score(rank):
    """沿用 OpenClaw Memory Core 对带负号 SQLite BM25 分值的归一化。"""
    if not math.isfinite(rank):
        return 1 / 1000
    return -rank / (1 - rank) if rank < 0 else 1 / (1 + rank)


def lexical_scores(entries, query):
    """在一次正式快照上执行 FTS5，词法查询之外的条目仍可按触发词入选。"""
    terms = list(dict.fromkeys(FTS_WORD.findall(query.lower())))
    relevance = {}
    if terms and entries:
        # 引号内只放 Unicode 字词，多个词用 OR 保留对自然语言长问句的部分相关条目。
        match = " OR ".join(f'"{term}"' for term in terms)
        db = sqlite3.connect(":memory:")
        try:
            db.execute("CREATE VIRTUAL TABLE tokens USING fts5(id UNINDEXED, body, tokenize='unicode61')")
            db.executemany("INSERT INTO tokens VALUES(?,?)", (
                (entry.id, f"{entry.entity} {entry.attribute} {entry.claim} {entry.conditions} {' '.join(entry.keywords)}")
                for entry in entries
            ))
            rows = db.execute("SELECT id,bm25(tokens) FROM tokens WHERE tokens MATCH ? "
                              "ORDER BY 2,id LIMIT ?", (match, CANDIDATES_PER_LANE))
            relevance = {entry_id: bm25_score(rank) for entry_id, rank in rows}
        finally:
            db.close()
    trigger = trigger_scorer(query)
    scores = {}
    for entry in entries:
        hit = trigger(entry)
        if hit or entry.id in relevance:
            scores[entry.id] = 0.8 * hit + 0.2 * relevance.get(entry.id, 0)
    return scores


@dataclass(frozen=True)
class Hit:
    entry: Entry
    lexical: float
    vector: float
    score: float
    strong: str | None


def rank_hits(entries, lexical, vectors=None, threshold=None):
    """正式条目 ID 在同一视图内唯一。两路先合并再评分，统一排序并稳定打破平分。"""
    hybrid = vectors is not None
    vectors = vectors or {}
    top_vectors = sorted(vectors, key=lambda entry_id: (-vectors[entry_id], entry_id))[:CANDIDATES_PER_LANE]
    candidates = lexical.keys() | set(top_vectors)
    hits = []
    for entry in entries:
        if entry.id not in candidates:
            continue
        lscore, vscore = lexical.get(entry.id, 0), vectors.get(entry.id, 0)
        score = (lscore + vscore) / 2 if hybrid else lscore
        reason = "combined" if hybrid and score >= STRONG_SCORE else None
        if not hybrid and score >= STRONG_SCORE:
            reason = "lexical"
        if reason is None and threshold is not None and vscore >= threshold:
            reason = "vector"
        hits.append(Hit(entry, lscore, vscore, score, reason))
    return sorted(hits, key=lambda hit: (-hit.score, hit.entry.id))


def select_hits(hits, *, k=MAX_RECALL_ENTRIES, chars=MAX_RECALL_CHARS, minimum=None, excluded=()):
    """预算按实际给模型的 Markdown 计量，长条目超限时仍检查后续短条目。"""
    blocks, included, decisions = [], [], []
    size = 0
    for hit in hits:
        block = entry_text(hit.entry)
        width = len(block) + (2 if blocks else 0)
        reason = "injected"
        if hit.entry.id in excluded:
            reason = "inapplicable"
        elif not hit.strong and (minimum is None or hit.score <= minimum):
            reason = "weak"
        elif len(blocks) >= k:
            reason = "count_budget"
        elif size + width > chars:
            reason = "character_budget"
        else:
            blocks.append(block)
            included.append({"id": hit.entry.id, "version": hit.entry.version})
            size += width
        decisions.append({"id": hit.entry.id, "version": hit.entry.version,
                          "L": hit.lexical, "V": hit.vector, "S": hit.score, "strong": hit.strong,
                          "block_chars": len(block), "decision": reason})
    return "\n\n".join(blocks), included, decisions
