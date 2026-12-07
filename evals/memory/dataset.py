"""评测数据的读取与交叉校验。只读源用例，避免测试过程改写题面与标注。"""

import json
from collections import Counter
from pathlib import Path

from superagent_runtime.memory import Entry
DATA = Path(__file__).parent
VERSION = "v2"
CATEGORIES = {"fact", "merge", "update", "experience", "synonym", "none"}


def jsonl(path):
    records = {}
    number = 0
    try:
        # JSON 字符串允许原样包含 U+2028 等段落符。迭代文本流只识别文件的物理换行。
        with path.open(encoding="utf-8") as lines:
            for number, line in enumerate(lines, 1):
                if not line.strip():
                    continue
                row = json.loads(line)
                key = row["id"]
                if not isinstance(key, str) or not key or key in records:
                    raise ValueError(f"重复或无效编号 {key!r}")
                records[key] = row
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{path.name} 第 {number} 行：{exc}") from exc
    if not records:
        raise ValueError(f"{path.name} 为空")
    return records


def validate_case(row):
    events = {}
    pending = set()
    if not row["probe"]["text"] or not row["probe"]["expected_answer"]:
        raise ValueError("缺少探测题面或标准答案")
    if not row["difficulty_reason"] or not row["project_id"] or not row["source_group"]:
        raise ValueError("缺少难度依据、项目或来源组")
    if row["category"] not in CATEGORIES or row["difficulty"] not in ("easy", "hard") or row["split"] not in ("development", "test"):
        raise ValueError("类别、难度或划分无效")
    if not row["events"] or not any(event["type"] == "dream" for event in row["events"]):
        raise ValueError("事件流需要至少一个 Dream 检查点")
    for event in row["events"]:
        if event["type"] == "dream":
            if event["expect"]["action"] not in ("add", "replace", "merge", "hold", "empty", "stale"):
                raise ValueError("Dream 预期动作无效")
        elif event["type"] == "resume":
            if event["target"] not in pending:
                raise ValueError("没有可继续的已推迟事件")
            pending.remove(event["target"])
        elif event["type"] in ("user", "query"):
            if event["id"] in events or not event["text"] or event["chat"] == row["probe"]["chat"]:
                raise ValueError("事件编号重复、题面为空或暴露探测会话")
            target = event.get("reply_to")
            if target and (target not in events or target in pending or events[target]["chat"] != event["chat"]):
                raise ValueError(f"无效事件引用 {target}")
            if event.get("stage_from") and event["stage_from"] not in events:
                raise ValueError("候选的来源事件没有定义")
            events[event["id"]] = event
            if event.get("defer"):
                pending.add(event["id"])
        else:
            raise ValueError(f"未知事件 {event['type']}")
    if pending:
        raise ValueError("事件结束后仍存在未执行的推迟任务")
    for check in row["negative_assertions"]:
        if check["stage"] not in ("stage", "publish", "inject", "use"):
            raise ValueError("反例阶段无效")
        if not check["expected"] or check["evidence_ref"]["event"] not in events or not check["evidence_ref"]["reason"]:
            raise ValueError("反例缺少预期行为或可核对的原始事件")
        if not (check.get("forbidden_claim") or check.get("forbidden_entry") or check.get("max_evidence")):
            raise ValueError("反例缺少可判断的禁止结果")


def questions(probe):
    yield {"variant": "ordinary", "question": probe["question"], "recall_intent": probe["recall_intent"]}
    yield from probe["paired_questions"]


def validate_probe(row, source):
    for field in ("project_id", "source_group", "category", "split", "difficulty"):
        if row[field] != source[field]:
            raise ValueError(f"派生题的 {field} 与来源用例不同")
    entries = [Entry.model_validate(item) for item in row["snapshot"]]
    ids = {entry.id: entry.version for entry in entries}
    if len(ids) != len(entries) or not row["snapshot_id"]:
        raise ValueError("正式快照条目重复或快照编号为空")
    for group in row["gold_sets"]:
        if not group or len(group) != len(set(group)) or not set(group) <= ids.keys():
            raise ValueError("充分证据组为空、重复或包含无效条目 ID")
    if bool(row["gold_sets"]) != bool(row["expected_facts"]):
        raise ValueError("标准证据与答案所需事实不一致")
    for question in questions(row):
        if not question["question"] or type(question["recall_intent"]) is not bool:
            raise ValueError("无效的问法或回忆意图标注")
    for check in row["negative_assertions"]:
        if check["stage"] == "inject":
            item = check["forbidden_entry"]
            if ids.get(item["id"]) != item["version"]:
                raise ValueError("错误注入断言必须引用同一正式快照中的明确版本")


def load_dataset(directory=DATA, *, enforce_design=True):
    """冻结划分后校验全量配额，局部样例仍执行字段、引用和划分检查。"""
    cases, probes = jsonl(directory / "cases.jsonl"), jsonl(directory / "recall.jsonl")
    splits = {"project_id": {}, "source_group": {}, "source_text": {}, "question": {}}
    counts, negatives = Counter(), Counter()
    for case in cases.values():
        try:
            validate_case(case)
            for field in ("project_id", "source_group"):
                seen = splits[field].setdefault(case[field], case["split"])
                if seen != case["split"]:
                    raise ValueError(f"{field} 跨越开发和测试划分")
            for event in case["events"]:
                if event["type"] == "user":
                    seen = splits["source_text"].setdefault(event["text"], case["split"])
                    if seen != case["split"]:
                        raise ValueError("源事实题面跨越数据划分")
            counts[case["category"], case["difficulty"]] += 1
            if case["negative_assertions"]:
                negatives[case["category"], case["difficulty"]] += 1
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{case['id']}：{exc}") from exc
    sources = Counter()
    for probe in probes.values():
        try:
            source = cases[probe["source_case_id"]]
            validate_probe(probe, source)
            for query in questions(probe):
                key = query["question"]
                seen = splits["question"].setdefault(key, probe["split"])
                if seen != probe["split"]:
                    raise ValueError("查询改写跨越数据划分")
            sources[source["id"]] += 1
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{probe['id']}：{exc}") from exc
    if sources != Counter(cases.keys()):
        raise ValueError("固定快照题必须与来源用例一对一对应")
    if enforce_design:
        expected = {"fact": (1, 2), "merge": (1, 1), "update": (1, 2),
                    "experience": (2, 2), "synonym": (0, 2), "none": (5, 5)}
        if any(counts[cat, diff] != 5 or negatives[cat, diff] != expected[cat][i]
               for cat in CATEGORIES for i, diff in enumerate(("easy", "hard"))):
            raise ValueError("固定数据必须满足六类各 5 简单、5 困难及 24 个反例配额")
        if Counter(case["split"] for case in cases.values()) != {"development": 12, "test": 48}:
            raise ValueError("固定数据必须满足开发 12 题和独立测试 48 题")
    return cases, probes
