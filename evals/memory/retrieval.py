"""固定快照检索对照和向量阈值校准，复用生产排序与注入预算。"""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from time import monotonic

from superagent_runtime import active_memory, llm
from superagent_runtime.memory import Entry, normalized
from superagent_runtime.memory_retrieval import (MAX_RECALL_ENTRIES, EmbeddingEndpoint, Hit,
    excluded_entries, lexical_scores, normalize_vector, rank_hits, select_hits, vector_scores)
from superagent_runtime.recall_intent import has_recall_intent

from .dataset import VERSION, questions
from .metrics import recall_score


ARMS = ("off", "substring", "lexical", "hybrid", "active", "index")


@dataclass(frozen=True)
class ControlledEmbedding(EmbeddingEndpoint):
    """协议测试用重叠字符特征。报告明确记录为受控模拟。"""

    def embed(self, values, timeout):
        vectors = []
        for value in values:
            text = normalized(value)
            counts = [0] * 512
            counts[0] = 1
            for first, second in zip(text, text[1:]):
                counts[(ord(first) * 97 + ord(second)) % 511 + 1] += 1
            vectors.append(normalize_vector(counts))
        return vectors


@dataclass(frozen=True)
class FlowEmbedding(ControlledEmbedding):
    """完整流程以固定已知同义关系验收从发布到首次请求的运输协议。"""

    question: str
    answer: str

    def embed(self, values, timeout):
        return [(1.0, 0.0) if value == self.question or f"结论：{self.answer}\n" in value
                else (0.0, 1.0) for value in values]


def endpoints(mode, url, model, threshold, revision=""):
    if url and model:
        return EmbeddingEndpoint(url, model, threshold, revision=revision)
    if mode == "controlled":
        return ControlledEmbedding("http://localhost", "controlled-bigram", threshold)
    raise ValueError("真实向量需要 --embedding-url 和 --embedding-model，或对应环境变量")


def score_query(root, item, question, endpoint):
    entries = [Entry.model_validate(item) for item in item["snapshot"]]
    query = question["question"]
    start = monotonic()
    lexical = lexical_scores(entries, query)
    vector_start = monotonic()
    project = root / item["snapshot_id"]
    vectors, stats = vector_scores(project, entries, query, endpoint, timeout=60) if entries and endpoint else ({}, {
        "embedded_entries": 0, "cached_entries": 0})
    return {"query": query, "L": lexical, "V": vectors, "vector_ms": round((monotonic() - vector_start) * 1000, 3),
            "embedding_calls": int(bool(entries and endpoint)) + (max(0, stats["embedded_entries"] - 63) + 63) // 64,
            "score_ms": round((monotonic() - start) * 1000, 3),
            "entries": entries, "project": project}


def calibrate(root, probes, endpoint, *, revision, workers=1):
    """只查看开发集。逐题保留原始得分表，使所有阈值结果可脱离模型重算。"""
    tasks = [(probe, question) for probe in probes if probe["split"] == "development" for question in questions(probe)]
    if not tasks:
        raise ValueError("没有开发集查询，无法选档")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        data = list(pool.map(lambda pair: score_query(root, *pair, endpoint), tasks))
    baseline = []
    records = []
    for (probe, question), row in zip(tasks, data, strict=True):
        zero = all(entry not in row["L"] for group in probe["gold_sets"] for entry in group)
        record = {key: value for key, value in row.items() if key not in ("entries", "project")}
        record.update(id=probe["id"], variant=question["variant"], zero_lexical=zero,
                      gold_sets=probe["gold_sets"], versions={entry.id: entry.version for entry in row["entries"]},
                      focus=probe["category"] == "synonym" and probe["difficulty"] == "hard"
                      and question["variant"] == "ordinary" and not question["recall_intent"],
                      snapshot=probe["snapshot"], intent=question["recall_intent"])
        records.append(record)
        if not probe["gold_sets"]:
            hits = rank_hits(row["entries"], row["L"])
            baseline.append(bool(select_hits(hits, excluded=excluded_entries(row["entries"], row["query"]))[1]))
    table = []
    thresholds = (.55, .60, .65, .70, .75, .80, .82, .84, .86, .88, .90, .92, .94, .96, .98, 1.0)
    for threshold in thresholds:
        false, sufficient, focus, vector_only, vector_correct = 0, 0, 0, 0, 0
        for record, row in zip(records, data, strict=True):
            hits = rank_hits(row["entries"], row["L"], row["V"], threshold)
            _, received, decisions = select_hits(hits, excluded=excluded_entries(row["entries"], row["query"]))
            if not record["gold_sets"]:
                false += bool(received)
            if record["focus"]:
                focus += 1
                sufficient += bool(recall_score(record["gold_sets"], received, record["versions"])[1])
            gold = {entry for group in record["gold_sets"] for entry in group}
            for candidate in decisions:
                if candidate["strong"] == "vector" and candidate["decision"] == "injected":
                    vector_only += 1
                    vector_correct += candidate["id"] in gold
        table.append({"threshold": threshold, "false_injections": false, "no_gold_n": len(baseline),
                      "hard_synonym_sufficient": sufficient, "hard_synonym_n": focus,
                      "vector_only_correct": vector_correct, "vector_only_n": vector_only})
    eligible = [item for item in table if baseline and item["hard_synonym_n"]
                and item["false_injections"] <= sum(baseline)]
    choice = max(eligible, key=lambda item: (item["hard_synonym_sufficient"], item["threshold"]), default=None)
    return {"model": endpoint.model, "revision": revision, "k": MAX_RECALL_ENTRIES, "dataset": VERSION,
            "controlled_embedding": isinstance(endpoint, ControlledEmbedding),
            "threshold": choice["threshold"] if choice else None, "matched_hard_synonym": bool(choice and choice["hard_synonym_sufficient"]),
            "baseline_false": sum(baseline), "baseline_n": len(baseline), "grid": table, "queries": records,
            "evidence_gap": "开发集困难同义题暂无充分证据命中" if not choice or not choice["hard_synonym_sufficient"] else None}


def substring_hits(entries, query):
    """保留变更前子串计数规则，供评测对照。"""
    hits = []
    terms_in_query = normalized(query)
    for entry in entries:
        terms = {normalized(word) for word in (entry.entity, entry.attribute, *entry.keywords)}
        score = sum(len(term) >= 2 and term in terms_in_query for term in terms)
        if score:
            hits.append(Hit(entry, score, 0, score, "substring"))
    return sorted(hits, key=lambda hit: (-hit.score, -hit.entry.observed, hit.entry.id))


def index_hits(entries, query, k, controlled, gold):
    """参考组按模型挑选的 ID 读取正文，同样受条数和字符约束。"""
    indexed = {entry.id: entry for entry in entries}
    if not indexed:
        return []
    if controlled:
        ids = [key for group in gold for key in group]
    else:
        reply = llm.request([
            {"role": "system", "content": "根据简短索引选能直接回答查询的 ID，留意适用范围。只返回 JSON 数组。"},
            {"role": "user", "content": json.dumps({"query": query, "k": k, "index": [
                {"id": entry.id, "title": f"{entry.entity} {entry.attribute}", "conditions": entry.conditions}
                for entry in entries]}, ensure_ascii=False)},
        ], max_tokens=200)
        fence = chr(96) * 3
        ids = json.loads(reply["content"].strip().removeprefix(fence + "json").removesuffix(fence).strip())
        if not isinstance(ids, list) or not all(isinstance(key, str) for key in ids):
            raise ValueError("索引参考组返回了无效 ID 数组")
    return [Hit(indexed[key], 0, 0, 0, "index") for key in dict.fromkeys(ids) if key in indexed]


def compare(row, probe, endpoint, arm, k, *, controlled):
    entries, query = row["entries"], row["query"]
    start = monotonic()
    trace = {"fast": "ok", "deep": "disabled", "deep_started": False, "intent": has_recall_intent(query),
             "vector_ms": 0, "deep_ms": 0, "embedding_calls": 0}
    if arm in ("active", "hybrid"):
        hits = rank_hits(entries, row["L"], row["V"], endpoint.threshold)
        trace.update(vector_ms=row["vector_ms"], embedding_calls=row["embedding_calls"])
    elif arm == "lexical":
        hits = rank_hits(entries, row["L"])
    elif arm == "substring":
        hits = substring_hits(entries, query)
    elif arm in ("index", "oracle"):
        hits = index_hits(entries, query, k, controlled or arm == "oracle", probe["gold_sets"][:1])
        trace["index_calls"] = int(not controlled and arm == "index" and bool(entries))
        trace["index_selection"] = [hit.entry.id for hit in hits]
    else:
        hits = []
    text, trace = active_memory.finish_recall(hits, row["project"], entries, query, (),
                                            endpoint=endpoint, k=k, trace=trace, deep=arm == "active",
                                            excluded=excluded_entries(entries, query)
                                            if arm in ("hybrid", "active", "lexical") else ())
    elapsed = monotonic() - start
    trace.update(k=k, elapsed_ms=round(elapsed * 1000, 3) +
                 (row["score_ms"] if arm in ("hybrid", "active") else row["score_ms"] - row["vector_ms"] if arm == "lexical" else 0))
    return text, trace
