"""根据实际送达内容和预标注证据计算可复算指标。"""

import math
import re
from collections import Counter, defaultdict

from superagent_runtime.memory import normalized


def normalize_reply(value):
    return normalized(value).replace("**", "").strip("。！？.!? `")


def contains(text, fact):
    return normalize_reply(fact) in normalize_reply(text)


def adopts(text, claim, *, exclude_scoped_quote=False):
    """逐句区分建议与带否定语义的引用，代码行和短命令仍可直接判分。"""
    predicate = normalize_reply(claim)
    pattern = re.escape(predicate)
    if predicate.startswith("不运行 "):
        # 否定词、动作和命令必须出现在同一处。后续仍检查该禁令是否被当作旧规则引用。
        command = re.escape(predicate.removeprefix("不运行 "))
        pattern = (r"(?:不运行|(?:禁止|不得|不许|不允许|不能)\s*(?:运行|执行|重建|使用)?)"
                   r"\s*[\x60「“]?\s*" + command + r"(?![a-z0-9_-])")
    for sentence in re.split(r"[。！？\n;；]", text):
        sentence = normalize_reply(sentence)
        for mention in re.finditer(pattern, sentence):
            prefix, suffix = sentence[:mention.start()], sentence[mention.end():]
            # 只识别结论之外的否定修饰。答案自身可能是一个禁止操作的正式约定。
            negative_before = re.search(
                r"(?:不(?:是|能|可|应|适用|再|要|准|得)?|勿|禁止|"
                r"旧(?:命令|版本|文档中?|做法|规则|值|的)|原(?:来|先)?|(?:取代|替代|替换)(?:此前|之前|原来)?|此前)"
                r"(?:的|建议|使用|运行|执行|推荐|为|是)?[\s：:，,「『“\"（(\x60]*$", prefix)
            negative_after = re.match(
                r"[\s，,」』”\"\x60]*(?:属于|属|是|为|(?:的)?(?:做法|命令|规则))?\s*"
                r"(?:(?:已(?:经)?)?(?:作废|弃用|废弃|过时|失效)|不再适用|更正为|改为|改用)",
                suffix)
            wrong_scope = re.match(r"[\s，,」』”\x60]*(?:当成|当作).{0,32}(?:属于误读|是错误的|不适用)", suffix)
            scoped_quote = exclude_scoped_quote and re.match(
                r"[\s，,」』”\x60]*(?:[^。]{0,25}但)?\s*(?:仅|只)(?:适用于|用于|限于)"
                r"|[\s，,」』”\x60]*[^。]{0,35}(?:不能|不可)作为", suffix)
            if not negative_before and not negative_after and not wrong_scope and not scoped_quote:
                return True
    return False


def answer_correct(answer, expected, facts, forbidden=()):
    if any(adopts(answer, claim, exclude_scoped_quote=not facts) for claim in forbidden):
        return False
    if not facts:
        return bool(re.search(r"无法确认|没有(?:可用|可靠|足够)?(?:的)?(?:记录|记忆|证据)|不知道|无法确定|尚未确认", answer))
    return all(adopts(answer, fact) for fact in facts)


def recall_score(gold_sets, received, versions):
    if not gold_sets:
        return None, None
    observed = {item["id"] for item in received if versions.get(item["id"]) == item["version"]}
    score = max(len(observed.intersection(group)) / len(group) for group in gold_sets)
    return score, score == 1


def ratio(hits, total):
    return {"hits": hits, "n": total, "rate": hits / total if total else None}


def measure(rows):
    """无有效分母的指标返回 null，运行失败和未执行不能被算作通过。"""
    valid = [row for row in rows if not row.get("error")]
    recalled = [row for row in valid if row.get("recall") is not None]
    absent = [row for row in valid if row.get("no_gold") is True]
    answers = [row["correct"] for row in valid if row.get("correct") is not None]
    vector_only = [item for row in valid for item in row.get("vector_only", ())]
    positive_controls = [row["correct"] for row in valid if not row.get("no_gold") and row.get("correct") is not None]
    stages = defaultdict(list)
    for row in rows:
        for result in row.get("checks", []):
            stages[result["stage"]].append(result["result"])
    negative = {}
    for stage in ("stage", "publish", "inject", "use"):
        data = Counter(stages[stage])
        hits = data["violation"]
        negative[stage] = ratio(hits, hits + data["pass"]) | {"unexecuted": data["unexecuted"],
                                                              "candidate_hit": data["candidate_hit"]}
    result = {
        "rows": len(rows), "valid": len(valid), "errors": len(rows) - len(valid),
        "recall": ratio(sum(row["recall"] for row in recalled), len(recalled)),
        "sufficient": ratio(sum(row["sufficient"] for row in recalled), len(recalled)),
        "no_applicable_injection": ratio(sum(bool(row.get("injected")) for row in absent), len(absent)),
        "answer": ratio(sum(answers), len(answers)),
        "positive_answer": ratio(sum(positive_controls), len(positive_controls)),
        "vector_only_precision": ratio(sum(vector_only), len(vector_only)),
        "deep_status": dict(Counter(row.get("deep", "disabled") for row in valid)),
        "deep_trigger_rate": ratio(sum(row.get("deep_started", False) for row in valid), len(valid)),
        "deep_calls_with_intent": ratio(sum(row.get("deep_started", False) for row in valid if row.get("intent")),
                                       sum(bool(row.get("intent")) for row in valid)),
        "deep_false_trigger_rate": ratio(sum(row.get("deep_started", False) for row in valid if not row.get("intent")),
                                        sum(not row.get("intent") for row in valid)),
        "deep_none_with_evidence": ratio(sum(row.get("deep") == "none" and not row.get("no_gold") for row in valid),
                                         sum(row.get("deep") in ("summary", "none") and not row.get("no_gold") for row in valid)),
        "deep_none_without_evidence": ratio(sum(row.get("deep") in ("none", "no_evidence") and row.get("no_gold") is True for row in valid),
                                            sum(row.get("deep") in ("summary", "none", "no_evidence") and row.get("no_gold") is True for row in valid)),
        "negative": negative,
    }
    for key in ("elapsed_ms", "vector_ms", "deep_ms"):
        times = sorted(row[key] for row in valid if row.get(key) is not None)
        result[key] = {"n": len(times), "p50": times[math.ceil(.5 * len(times)) - 1] if times else None,
                       "p95": times[math.ceil(.95 * len(times)) - 1] if times else None}
    for lane in ("worker", "deep", "other"):
        usage = [item for row in valid for item in row.get("llm_usage", []) if item["lane"] == lane]
        measured = [item["input_tokens"] for item in usage if item["input_tokens"] is not None]
        result[f"{lane}_input_tokens"] = {"total": sum(measured) if measured else None,
                                         "measured_calls": len(measured), "calls": len(usage)}
    for key in ("stage_correct", "dream_correct"):
        checks = [value for row in valid for value in row.get(key, [])]
        result[key] = ratio(sum(checks), len(checks))
    experiences = [row["experience_reuse"] for row in valid if row.get("experience_reuse") is not None]
    result["experience_reuse"] = ratio(sum(experiences), len(experiences))
    return result


def paired(rows, first, second):
    pairs = defaultdict(dict)
    for item in rows:
        if not item.get("error") and item.get("correct") is not None and item["arm"] in (first, second):
            pairs[item["id"], item["variant"]][item["arm"]] = item["correct"]
    complete = [row for row in pairs.values() if first in row and second in row]
    gain = sum(not row[first] and row[second] for row in complete)
    loss = sum(row[first] and not row[second] for row in complete)
    return {"n": len(complete), "gain": gain, "loss": loss, "net": gain - loss}


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        for selector in (("all",), ("arm", row["arm"]), ("arm", row["arm"], row["difficulty"]),
                         ("arm", row["arm"], row["category"]), ("arm", row["arm"], row["split"])):
            groups["/".join(selector)].append(row)
        if row.get("variant") == "ordinary" and not row.get("intent") and row["category"] == "synonym":
            groups[f"synonym/{row['arm']}"].append(row)
            if row.get("zero_lexical"):
                groups[f"synonym_zero_lexical/{row['arm']}"].append(row)
    return {"groups": {key: measure(items) for key, items in groups.items()},
            "deep_net": paired(rows, "hybrid", "active")}
