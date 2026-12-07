"""离线核对路由评测的样例配额、纯规则入口和指标分母。"""

from collections import Counter

from evals.routing.dataset import cases
from evals.routing.run import WORK_ACTIONS, measure, run_case
from superagent_runtime import llm


def test_dataset_covers_route_intents_and_keeps_expected_targets():
    """四个项目各覆盖十类固定情形，其中 24 条应交给 Worker。"""
    fixtures = cases()
    assert len({case.id for case in fixtures}) == len(fixtures) == 40
    assert Counter(Counter(case.category for case in fixtures).values()) == {4: 10}
    assert sum(case.expected in WORK_ACTIONS for case in fixtures) == 24
    assert all(case.reference == "A" and case.target == "B" for case in fixtures
               if case.category == "wrong-reference")


def test_unmentioned_group_message_measures_the_real_intake_without_model(tmp_path, monkeypatch):
    """纯规则样例真实入库，普通群消息应停留在 observed。"""
    def forbidden(*_args, **_kwargs):
        raise AssertionError("普通群消息不应请求模型")

    monkeypatch.setattr(llm, "request", forbidden)
    case = next(item for item in cases() if item.category == "group-observed")
    row = run_case((case, tmp_path))
    assert row["correct"] and row["intake"] == "stored"
    assert row["actual"]["action"] == "observed" and not row["model_calls"]


def test_trigger_precision_and_target_accuracy_have_separate_denominators():
    """错投到别的任务仍是一次触发，但不能算正确分派。"""
    cases = [
        ("correct", "attach", "A", "attach", "A", True, True),
        ("wrong-target", "attach", "B", "attach", "A", True, False),
        ("false-positive", "ignore", None, "new", None, True, False),
        ("missed", "new", None, "review", None, False, False),
    ]
    rows = [{"id": name, "expected": expected, "expected_target": target, "correct": correct,
             "actual": {"action": action, "target": actual_target, "delivered": delivered, "turns": []}}
            for name, expected, target, action, actual_target, delivered, correct in cases]
    result = measure(rows)
    assert result["accuracy"] == {"hits": 1, "n": 4, "rate": .25}
    assert result["action_only_accuracy"]["hits"] == 2
    assert result["task_trigger_precision"]["hits"] == 2 and result["task_trigger_precision"]["n"] == 3
    assert result["exact_dispatch_precision"]["hits"] == 1 and result["exact_dispatch_precision"]["n"] == 3
    assert result["wrong_target_cases"] == ["wrong-target"]
