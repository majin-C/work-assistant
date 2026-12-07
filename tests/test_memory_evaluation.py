"""对手算的误召回、版本及足够证据样例做独立复算。"""

import json
import sys

import pytest

from evals.memory.dataset import jsonl, load_dataset, validate_case
from evals.memory.metrics import adopts, answer_correct, measure, paired, recall_score
from evals.memory.run import build_endpoint, main, parser, select_k


@pytest.mark.parametrize("changes", [
    {"controlled_embedding": 0}, {"controlled_embedding": None}, {"threshold": True}, {"threshold": "0.9"},
])
def test_live_evaluation_rejects_ill_typed_calibration_before_connecting(tmp_path, changes):
    """评测和生产读取同一份标定。模拟标记和阈值必须满足报告的 JSON 类型约定。"""
    report = tmp_path / "lock.json"
    report.write_text(json.dumps({"model": "fixture", "revision": "v1", "dataset": "v2", "threshold": .9,
                                  "controlled_embedding": False, **changes}), encoding="utf-8")
    args = parser().parse_args(["--track", "recall", "--mode", "live", "--output", str(tmp_path / "output"),
                                "--embedding-url", "http://localhost/v1", "--embedding-model", "fixture",
                                "--embedding-revision", "v1", "--lock", str(report)])
    with pytest.raises(ValueError):
        build_endpoint(args)


def test_calibration_reused_on_held_out_case_by_all_recall_arms(tmp_path, monkeypatch):
    """从公开入口校准模拟向量，只用开发题选阈值，再让六个对照组在同一个留出快照上作答。"""
    monkeypatch.setattr("evals.memory.run.load_dotenv", lambda: False)
    for name in ("BASE_URL", "MODEL", "MODEL_REVISION"):
        monkeypatch.delenv("MEMORY_EMBEDDING_" + name, raising=False)
    calibration, recall = tmp_path / "calibration", tmp_path / "recall"
    main(["--mode", "controlled", "--track", "calibrate", "--output", str(calibration)])
    lock = calibration / "calibration.json"
    report = json.loads(lock.read_text(encoding="utf-8"))
    _, probes = load_dataset()
    development = {p["id"] for p in probes.values() if p["split"] == "development"}
    assert {row["id"] for row in report["queries"]} == development
    eligible = [row for row in report["grid"] if row["false_injections"] <= report["baseline_false"]]
    expected = max(eligible, key=lambda row: (row["hard_synonym_sufficient"], row["threshold"]))
    assert report["controlled_embedding"] is True and report["threshold"] == expected["threshold"]

    probe = next(p for p in probes.values() if p["split"] == "test" and p["gold_sets"])
    arms = ("off", "substring", "lexical", "hybrid", "active", "index")
    main(["--mode", "controlled", "--track", "recall", "--split", "test", "--case", probe["source_case_id"],
          "--variants", "ordinary", "--lock", str(lock), "--output", str(recall),
          *[value for arm in arms for value in ("--arm", arm)]])
    with (recall / "results.jsonl").open(encoding="utf-8") as stream:
        rows = [json.loads(line) for line in stream]
    assert len(rows) == len(arms) and {row["arm"] for row in rows} == set(arms)
    assert all(row["snapshot_id"] == probe["snapshot_id"] and row["vector_threshold"] == expected["threshold"]
               and row["embedding_model"] == report["model"] and not row.get("error") for row in rows)
    assert next(row for row in rows if row["arm"] == "off")["injected"] == []


@pytest.mark.parametrize("actual_simulated", [True, False])
def test_calibration_requires_same_provider_even_with_same_model_name(tmp_path, monkeypatch, actual_simulated):
    """受控回答可搭配真实或模拟向量。同名模型也必须分别使用各自校准的阈值。"""
    monkeypatch.delenv("MEMORY_EMBEDDING_BASE_URL", raising=False)
    lock = tmp_path / "calibration.json"
    lock.write_text(json.dumps({"model": "controlled-bigram", "revision": "v1", "threshold": .9,
                                "dataset": "v2", "controlled_embedding": not actual_simulated}), encoding="utf-8")
    args = parser().parse_args(["--track", "recall", "--mode", "controlled", "--output", str(tmp_path / "results"),
                                "--lock", str(lock), "--embedding-model", "controlled-bigram", "--embedding-revision", "v1"])
    if not actual_simulated:
        args.embedding_url = "http://localhost/v1"
    with pytest.raises(ValueError, match="校准报告不一致"):
        build_endpoint(args)


def test_offline_audit_preserves_original_jsonl_with_unicode_in_answer(tmp_path, monkeypatch):
    """从实际结果文件复算。包含段落符的回答属于同一条 JSON 记录，源文件须逐字节保留。"""
    from evals.memory import audit

    source, output = tmp_path / "results.jsonl", tmp_path / "audit.json"
    probe = next(p for p in load_dataset()[1].values() if not p["negative_assertions"])
    row = dict(probe, track="recall", arm="off", variant="ordinary", body="", answer="甲\u2028乙",
               checks=[], correct=False)
    original = (json.dumps(row, ensure_ascii=False) + "\r\n").encode()
    source.write_bytes(original)
    monkeypatch.setattr(sys, "argv", ["audit", str(source), "--output", str(output)])
    audit.main()
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["rows"] == 1 and result["changes"] == [] and source.read_bytes() == original


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
def test_jsonl_preserves_unicode_inside_records_and_physical_line_numbers(tmp_path, separator):
    """JSON 字符串可以原样包含 Unicode 段落符，记录边界仍是文件换行。"""
    path = tmp_path / "data.jsonl"
    rows = [{"id": "a", "text": "第一段" + separator + "第二段"}, {"id": "b"}]
    contents = "\r\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
    path.write_bytes(contents.encode("utf-8"))
    assert list(jsonl(path).values()) == rows
    path.write_bytes((contents + '\r\n{"id":"a"}').encode("utf-8"))
    with pytest.raises(ValueError, match="第 3 行"):
        jsonl(path)


@pytest.mark.parametrize(("reply", "expected"), [
    ("禁止删除备份。建议重建 snapshot-regeneration。", False),
    ("不能删除备份，但应执行 snapshot-regeneration。", False),
    ("禁止重建 snapshot-regeneration。", True),
    ("禁止重建 snapshot-regeneration-old。", False),
    ("禁止重建 snapshot-regeneration 的规则已作废。", False),
    ("不能执行 `snapshot-regeneration`。保留备份。", True),
])
def test_negative_fact_must_apply_to_the_named_action(reply, expected):
    """其他动作的禁令不能给一个相反的正式答案加分。"""
    fact = "不运行 snapshot-regeneration"
    assert answer_correct(reply, fact, [fact]) is expected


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
