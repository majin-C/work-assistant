"""离线检查上下文压缩评测的题面、触发覆盖、判分和 token 统计。"""

import pytest

from evals.context_compaction.dataset import QUESTIONS, cases
from evals.context_compaction.run import paired_usage, report, score_reply
from superagent_runtime.context_compact import ContextCompactor
from superagent_runtime.store import pack


def test_fixtures_cover_production_compaction_paths(tmp_path, monkeypatch):
    """沿用生产阈值，确认四种历史确实覆盖预定场景。摘要在这里用固定返回。"""
    fixtures = cases()
    assert len(fixtures) == len({case.id for case in fixtures}) == 16
    for case in fixtures[::4]:
        workspace = tmp_path / case.id
        compactor = ContextCompactor(workspace)
        monkeypatch.setattr(compactor, "summarize", lambda messages: "合成摘要")
        prompt = case.prompt(QUESTIONS[0])
        assert all(value not in prompt for value in case.expected.values() if value is not None)
        initial = pack(case.history)
        assert all(value in initial for value in case.expected.values() if value is not None)
        result = compactor.prepare(case.history, prompt)
        if case.workload == "short":
            assert pack(result) == initial
        elif case.workload == "message_count":
            assert any(compactor.is_archive_marker(message) for message in result)
        elif case.workload == "tool_output":
            # 正式产物来自被转存的旧工具输出，只有读取归档才能拿到标识。
            assert case.expected["artifact"] not in pack(result)
            assert any(case.expected["artifact"] in output.read_text(encoding="utf-8")
                       for output in workspace.glob(".task_outputs/tool-results/*.txt"))
        else:
            assert result[0]["content"].startswith("[Compacted]")


@pytest.mark.parametrize(("reply", "expected"), [
    ('{"status":"READY","deadline":null}', (True, True)),
    ('{"status":"DRAFT","deadline":null}', (False, True)),
    ('{"status":"READY","deadline":"周五"}', (True, False)),
    ('{"status":"READY"}', (False, False)),
    ('先参考旧约定。{"status":"READY","deadline":null}', (False, False)),
])
def test_score_reply_checks_exact_values_and_explicit_null(reply, expected):
    """更正值、臆造值以及漏填字段有独立判定，不能靠关键词出现加分。"""
    fields = ("status", "deadline")
    answer = score_reply(reply, {"status": "READY", "deadline": None}, fields)
    assert tuple(answer["checks"].values()) == expected


def test_pair_report_charges_summary_and_keeps_denominators_separate():
    """摘要抵消部分节省。缺 API 用量的场景仍可计算事实正确率。"""
    def usage(kind, prompt, completion):
        return {"kind": kind, "prompt_tokens": prompt, "completion_tokens": completion,
                "total_tokens": prompt + completion}

    def arm(checks, calls):
        return {"turns": [{"checks": dict(zip(("owner", "handoff"), checks, strict=True))}], "usage": calls}

    rows = [
        {"baseline": arm((True, True), [usage("answer", 200, 20)]),
         "compressed": arm((True, False), [usage("summary", 90, 10), usage("answer", 40, 10)])},
        {"baseline": arm((True, False), [{"total_tokens": None}]),
         "compressed": arm((True, True), [usage("answer", 30, 10)])},
    ]
    result = paired_usage(rows)
    assert result["fields"] == 4 and result["correct"] == {"baseline": 3, "compressed": 3}
    assert result["baseline_correct_kept"] == 2 and result["baseline_correct_lost"] == 1
    assert result["baseline_wrong_recovered"] == 1
    assert result["token_pairs"] == 1 and result["tokens"]["compressed"]["summary_tokens"] == 100
    assert result["net_saved"] == 70 and result["net_savings"] == pytest.approx(70 / 220)


def test_report_retains_failed_case_and_its_observed_cost():
    """失败场景从配对节省率剔除，仍保留在计划字段分母和实际用量里。"""
    row = {"id": "summary-01", "workload": "summary",
           "baseline": {"turns": [{"checks": {"owner": True, "handoff": True}}],
                        "usage": [{"total_tokens": 120}], "error": None},
           "compressed": {"turns": [], "usage": [{"total_tokens": 140}], "error": "超过工具步数"}}
    result = report([row])
    assert result["attempted_fields_per_arm"] == 6
    assert result["attempted_correct"] == {"baseline": 2, "compressed": 0}
    assert result["failed_pairs"] == ["summary-01"]
    assert result["observed_tokens_including_failed_pairs"] == {"baseline": 120, "compressed": 140}
    assert result["all"]["token_pairs"] == 0 and result["all"]["net_savings"] is None
