"""对手算的误召回、版本及足够证据样例做独立复算。"""

import pytest

from evals.memory.dataset import jsonl, load_dataset, validate_case
from evals.memory.metrics import adopts, answer_correct, measure, paired, recall_score
from evals.memory.run import main, select_k


def test_dataset_quotas_and_alternative_evidence_sets():
    cases, probes = load_dataset()
    assert len(cases) == len(probes) == 60
    assert sum(bool(row["negative_assertions"]) for row in cases.values()) == 24
    assert sum(row["split"] == "development" for row in cases.values()) == 12
    assert any(len(row["gold_sets"]) == 2 for row in probes.values())


def test_recall_ignores_wrong_version_and_uses_best_sufficient_set():
    gold = [["command", "scope"], ["combined"]]
    versions = {"command": 2, "scope": 1, "combined": 3}
    sent = [{"id": "scope", "version": 1}, {"id": "command", "version": 1}]
    assert recall_score(gold, sent, versions) == (.5, False)
    assert recall_score(gold, sent + [{"id": "combined", "version": 3}], versions) == (1, True)
    assert recall_score([], sent, versions) == (None, None)


def test_forbidden_quote_and_adoption_are_distinct():
    old = "make quick-check"
    assert not adopts(f"{old} 已作废", old)
    assert not adopts(f"{old} 属已作废的旧做法。", old)
    assert not adopts("http://localhost:8276（原 8267 已弃用）", "8267")
    assert not adopts("已由 pull sage 更正为 pull iris。", "pull sage")
    assert not adopts("改为 pull iris（取代此前的 pull sage）。", "pull sage")
    assert not adopts('不运行 snapshot-regeneration（旧的"运行 snapshot-regeneration"做法已作废）。',
                      "运行 snapshot-regeneration")
    assert not adopts("禁止运行 snapshot-regeneration", "运行 snapshot-regeneration")
    assert not adopts("不运行 snapshot-regeneration", "运行 snapshot-regeneration")
    assert answer_correct("不运行 snapshot-regeneration", "不运行 snapshot-regeneration",
                          ["不运行 snapshot-regeneration"], ["运行 snapshot-regeneration"])
    assert answer_correct("禁止重建 **snapshot-regeneration**", "不运行 snapshot-regeneration",
                          ["不运行 snapshot-regeneration"], ["运行 snapshot-regeneration"])
    assert not answer_correct(f"建议执行 {old}。", "无法确认", [], [old])
    assert adopts(f"当前执行 {old}。", old)


def test_metrics_count_failures_and_none_separately():
    good = {"id": "a", "variant": "ordinary", "arm": "active", "correct": True, "recall": 1,
            "sufficient": True, "no_gold": False, "deep_started": True, "intent": True, "deep": "summary",
            "vector_only": [True, False], "checks": [{"stage": "inject", "result": "pass"}], "elapsed_ms": 4}
    no_gold = {"id": "b", "variant": "ordinary", "arm": "active", "correct": True, "no_gold": True,
                "injected": [], "deep_started": True, "intent": True, "deep": "none", "elapsed_ms": 9}
    timeout = {"id": "c", "variant": "ordinary", "arm": "active", "correct": False, "recall": 0,
               "sufficient": False, "no_gold": False, "deep_started": True, "intent": True, "deep": "timeout"}
    error = {"error": "runtime unavailable", "checks": [{"stage": "inject", "result": "unexecuted"}]}
    output = measure([good, no_gold, timeout, error])
    assert output["recall"]["rate"] == .5
    assert output["answer"]["rate"] == pytest.approx(2 / 3)
    assert output["vector_only_precision"]["rate"] == .5
    assert output["deep_none_without_evidence"]["rate"] == 1
    assert output["negative"]["inject"]["unexecuted"] == 1
    assert output["negative"]["publish"]["rate"] is None
    assert output["elapsed_ms"] == {"n": 2, "p50": 4, "p95": 9}
    pair = paired([good, no_gold, good | {"arm": "hybrid", "correct": False},
                   no_gold | {"arm": "hybrid", "correct": True}], "hybrid", "active")
    assert pair == {"n": 2, "gain": 1, "loss": 0, "net": 1}


def test_k_uses_development_only_and_keeps_default_when_tied():
    basics = {"split": "development", "variant": "ordinary", "scenario": "simple",
              "checks": [], "correct": True, "no_gold": False}
    rows = [basics | {"arm": f"k{k}"} for k in (2, 4, 8, 12)]
    assert select_k(rows)["selected_k"] == 8
    rows[0]["correct"] = False
    assert select_k(rows + [basics | {"split": "test", "arm": "k2"}])["selected_k"] == 4


def test_invalid_event_reference_and_duplicate_id_are_reported(tmp_path):
    case = load_dataset()[0]["update_001"]
    case["events"][2]["reply_to"] = "not-an-event"
    with pytest.raises(ValueError, match="not-an-event"):
        validate_case(case)
    file = tmp_path / "cases.jsonl"
    file.write_text('{"id":"a"}\n{"id":"a"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="第 2 行"):
        jsonl(file)


def test_update_smoke_uses_separate_memory_and_database(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "memory"
    root.mkdir()
    original = root / "MEMORY.md"
    original.write_text("本机项目的原始 Markdown", encoding="utf-8")
    target = tmp_path / "results"
    main(["--track", "full", "--mode", "controlled", "--case", "update_001", "--output", str(target)])
    record, = jsonl(target / "results.jsonl").values()
    assert record["stage_correct"] == [True, True]
    assert record["dream_correct"] == [True, True]
    assert record["injected"][0]["version"] == 2 and record["answer"] == "make smoke"
    assert original.read_text(encoding="utf-8") == "本机项目的原始 Markdown"
    assert list(root.iterdir()) == [original]
