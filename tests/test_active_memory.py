"""校验混合分数、证据权限、首轮预算及不可用状态。"""

import json
import math
import time

import pytest

from superagent_runtime import active_memory, llm, memory
from superagent_runtime.memory_retrieval import (
    EmbeddingEndpoint, EmbeddingUnavailable, bm25_score, cosine, excluded_entries, lexical_scores, normalize_vector, rank_hits,
    select_hits, trigger_scorer, vector_scores,
)
from superagent_runtime.recall_intent import has_recall_intent


def entry(key, *, attribute="入口", entity="星桥", claim="make smoke", revision=1, keywords=()):
    return memory.Entry(kind="project_fact", entity=entity, attribute=attribute, claim=claim,
                        conditions="本地验证", keywords=list(keywords), id=key, version=revision,
                        observed=0, evidence=[])


@pytest.mark.parametrize("url", ["http://[::1", "http://localhost:bad/v1", "file:///local/index"])
def test_invalid_embedding_endpoint_yields_unavailable_recall(tmp_path, url):
    """配置错误应在建立网络连接前产生可核查的召回状态。"""
    endpoint = EmbeddingEndpoint(url, "fixture", .9)
    text, trace = active_memory.recall(tmp_path, [entry("a")], "上次的入口", "上次的入口", endpoint=endpoint)
    assert text == "" and trace["fast"] == "unavailable"
    assert trace["reason"] == "embedding_endpoint_invalid" and not trace["deep_started"]


@pytest.mark.parametrize("bad", [
    {"threshold": True}, {"controlled_embedding": 0}, {"controlled_embedding": None},
    {"threshold": "0.90"}, {"threshold": 0}, {"threshold": 1.01},
])
def test_invalid_calibration_cannot_enable_strong_vector_hits(tmp_path, monkeypatch, bad):
    """生产校准来自 JSON 报告；须含真实测得的数值阈值和布尔模式标记。"""
    report = tmp_path / "calibration.json"
    report.write_text(json.dumps({"model": "m", "revision": "r", "controlled_embedding": False,
                                  "threshold": .9, **bad}), encoding="utf-8")
    for key, value in {"BASE_URL": "http://localhost/v1", "MODEL": "m", "MODEL_REVISION": "r",
                       "CALIBRATION": str(report)}.items():
        monkeypatch.setenv("MEMORY_EMBEDDING_" + key, value)
    with pytest.raises(EmbeddingUnavailable):
        EmbeddingEndpoint.from_environment()


def tool(name, args):
    return {"role": "assistant", "content": "", "tool_calls": [{"id": name, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}]}


def test_trigger_score_and_normalization_match_openclaw_examples():
    note = entry("a", entity="test", attribute="runtime cache queue", keywords=["部署 部署", "x"])
    assert trigger_scorer("footest x")(note) == 0
    assert trigger_scorer("test")(note) == 0.85
    assert trigger_scorer("当前部署流程")(note) == 0.85
    assert trigger_scorer("cache RUNTIME")(note) == pytest.approx(0.8 * 2 / 3 + 0.2)
    assert trigger_scorer("runtime cache queue")(note) == 1
    assert bm25_score(-4) == 0.8
    assert bm25_score(4) == 0.2
    assert bm25_score(math.inf) == 0.001
    assert cosine(normalize_vector([1, 0]), normalize_vector([-1, 0])) == 0
    assert cosine(normalize_vector([1, 0]), normalize_vector([1, 1])) == pytest.approx(2 ** -0.5)
    assert lexical_scores([note], "smoke")["a"] > 0


def test_union_ranks_both_paths_and_preserves_strong_reason_and_budget():
    notes = [entry(chr(ord("a") + i), attribute=f"流程 {i}", claim="命" * 120) for i in range(12)]
    vectors = {note.id: .99 for note in notes}
    vectors.update(a=.1, b=.92, c=.88)
    scores = dict(a=.95, b=0, c=.73)
    hits = rank_hits(notes, scores, vectors, .90)
    assert len(hits) == 12
    assert [hit.entry.id for hit in hits][-1:] == ["b"]
    assert next(item for item in hits if item.entry.id == "a").strong is None
    assert next(item for item in hits if item.entry.id == "b").strong == "vector"
    assert hits[0].entry.id == "c" and hits[0].strong == "combined"
    assert [item.entry.id for item in hits[2:5]] == ["d", "e", "f"]
    body, received, choices = select_hits(hits)
    assert len(received) == 8 and len(body) <= 1600
    assert {item["decision"] for item in choices} >= {"weak", "count_budget", "injected"}
    _, received, choices = select_hits(hits, k=12, chars=200)
    assert len(received) == 1 and any(choice["decision"] == "character_budget" for choice in choices)


def test_vector_index_rebuilds_per_project_entry_and_model(tmp_path, monkeypatch):
    batches = []

    def embed(self, values, timeout):
        batches.append((self.model, list(values)))
        return [(1, 0) if "v2" not in text else (0, 1) for text in values]

    monkeypatch.setattr(EmbeddingEndpoint, "embed", embed)
    model = EmbeddingEndpoint("http://localhost/v1", "first", .8)
    first = entry("a", claim="v1")
    revised = entry("a", claim="v2", revision=2)
    a, b = tmp_path / "a", tmp_path / "b"
    assert vector_scores(a, [first], "request", model)[0] == {"a": 1.0}
    assert vector_scores(a, [first], "request", model)[1]["cached_entries"] == 1
    assert vector_scores(a, [revised], "request", model)[0] == {"a": 0.0}
    assert vector_scores(b, [first], "request", model)[1]["embedded_entries"] == 1
    changed = EmbeddingEndpoint(model.url, "second", .8)
    assert vector_scores(a, [first], "request", changed)[1]["embedded_entries"] == 1
    assert [len(batch) for _, batch in batches] == [2, 1, 2, 2, 2]


@pytest.mark.parametrize("query,expected", [
    ("上次天气不错", False), ("上次讨论的数据库是什么？", True),
    ("你还记得明天提醒我提交吗？", False), ("上次我们讨论了明天的安排，还记得吗？", True),
    ("Please run the test.", False), ("What did we decide?", True),
    ("前回話したことは何ですか？", True), ("너 기억나?", True),
])
def test_openclaw_recall_intent(query, expected):
    assert has_recall_intent(query) is expected


@pytest.mark.parametrize("output,expected", [
    ("NONE", "none"),
    ('{"summary":"make smoke","sources":["a"]}', "summary"),
    ('{"summary":"错误来源","sources":["outside"]}', "invalid_evidence"),
    ('{"summary":"缺少来源","sources":[]}', "invalid_evidence"),
])
def test_deep_summary_sources_must_come_from_readonly_lookup(tmp_path, monkeypatch, output, expected):
    endpoint = EmbeddingEndpoint("http://localhost/v1", "controlled", .99)
    monkeypatch.setattr(EmbeddingEndpoint, "embed", lambda self, values, timeout: [(1.0,)] * len(values))
    requested = []

    def request(messages, **kwargs):
        requested.append(set(item["function"]["name"] for item in kwargs["tools"]))
        return tool("memory_search", {"query": "部署"}) if len(messages) == 2 else {
            "role": "assistant", "content": output}
    monkeypatch.setattr(llm, "request", request)
    body, sources, state = active_memory.deep_lookup(tmp_path, [entry("a")], "上次我们讨论了什么？", (), endpoint)
    assert all(items == {"memory_get", "memory_search"} for items in requested)
    assert state == expected
    assert bool(body) == bool(sources) == (expected == "summary")


def test_fewer_than_eight_and_conditions_for_escalation(tmp_path, monkeypatch):
    calls = []

    def deep(*args, **kwargs):
        calls.append(args)
        return "", [], "none"

    monkeypatch.setattr(active_memory, "deep_lookup", deep)
    endpoint = EmbeddingEndpoint("http://localhost/v1", "controlled", .95)

    def embed(self, texts, timeout):
        return [(1, 0) if "make smoke" in text or text == "literal" else (0, 1) for text in texts]

    monkeypatch.setattr(EmbeddingEndpoint, "embed", embed)
    entries = [entry("a")]
    _, strong = active_memory.recall(tmp_path, entries, "literal", "上次讨论了什么？", endpoint=endpoint)
    _, ordinary = active_memory.recall(tmp_path, entries, "no overlap", "运行检查", endpoint=endpoint)
    _, historical = active_memory.recall(tmp_path, entries, "no overlap", "上次讨论了什么？", endpoint=endpoint)
    assert len(strong["injected"]) == 1 and strong["deep"] == "strong_fast"
    assert not ordinary["injected"] and ordinary["deep"] == "no_intent"
    assert historical["deep"] == "none" and len(calls) == 1


def test_deep_timeout_does_not_block_worker(tmp_path, monkeypatch):
    def request(*args, **kwargs):
        time.sleep(.2)
        return {"role": "assistant", "content": "NONE"}

    monkeypatch.setattr(llm, "request", request)
    now = time.monotonic()
    assert active_memory.deep_lookup(tmp_path, [entry("a")], "历史", (), timeout=.01) == ("", [], "timeout")
    assert time.monotonic() - now < .15


def test_active_version_and_explicit_environment_are_checked_before_injection():
    local = entry("local").model_copy(update={"conditions": "仅适用于本地开发"})
    old = entry("old").model_copy(update={"conditions": "旧版本，已作废"})
    ci = entry("ci").model_copy(update={"conditions": "仅用于 CI"})
    mixed = entry("mixed", claim="代理为 proxy-local，仅用于本地开发，不能用于生产。",
                  attribute="网络配置").model_copy(update={"conditions": "该项目部署时适用。"})
    assert excluded_entries([local, old, ci], "线上怎么做？") == {"local", "old", "ci"}
    assert excluded_entries([local, old, ci], "在 CI 怎么做？") == {"local", "old"}
    assert excluded_entries([local, old, ci], "怎样跑一次检查？") == {"old"}
    assert excluded_entries([mixed], "线上环境使用哪个代理？") == {"mixed"}


def test_production_threshold_is_read_from_matching_calibration(tmp_path, monkeypatch):
    report = tmp_path / "calibration.json"
    report.write_text(json.dumps({"model": "test-embedding", "revision": "version-1", "threshold": .82,
                                  "controlled_embedding": False}), encoding="utf-8")
    monkeypatch.setenv("MEMORY_EMBEDDING_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("MEMORY_EMBEDDING_MODEL", "test-embedding")
    monkeypatch.setenv("MEMORY_EMBEDDING_MODEL_REVISION", "version-1")
    monkeypatch.setenv("MEMORY_EMBEDDING_CALIBRATION", str(report))
    assert EmbeddingEndpoint.from_environment().threshold == .82
    monkeypatch.setenv("MEMORY_EMBEDDING_MODEL_REVISION", "version-2")
    with pytest.raises(EmbeddingUnavailable):
        EmbeddingEndpoint.from_environment()


def test_deep_rejects_a_write_tool_even_if_requested(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "request", lambda *args, **kwargs: tool("memory_stage", {}))
    assert active_memory.deep_lookup(tmp_path, [entry("a")], "历史", ()) == ("", [], "tool_error")
