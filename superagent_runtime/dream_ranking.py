"""按 OpenClaw memory-core 的 Light、REM 和 Deep 规则评估 Markdown 候选。

评分规则来源见 README 的固定版本链接。使用当前项目的 Markdown 和验证过的交互证据。
"""

import math
from collections import defaultdict
from datetime import datetime, timezone

from .memory import memory_key, normalized, read_marker, read_text


def freeze_queries(db):
    """冻结已结算的交互检索指针。模型自造的多个查询不能代替不同的人类输入。"""
    return [dict(row) for row in db.execute(
        """SELECT m.id AS trigger, json_extract(s.value,'$.signal_file') AS file
           FROM steps s JOIN turns t ON t.id=s.turn JOIN sessions w ON w.id=t.sid
           JOIN messages m ON m.id=json_extract(t.prompt,'$.trigger_id') AND m.task_sid=t.sid
           WHERE s.key GLOB 'memory.signal.*' AND s.state='done' AND w.role='worker'
           AND m.direction='in' AND m.state='done' AND t.state='done'
           AND coalesce(json_extract(t.output,'$.handed_back'),0)=0
           AND json_extract(t.prompt,'$.job_notification') IS NULL AND json_extract(t.prompt,'$.context_only') IS NULL
           AND json_extract(t.prompt,'$.message.message_id')=m.message_id
           AND json_extract(s.value,'$.signal_file') IS NOT NULL ORDER BY s.rowid""")]


def query_hits(store, signals, ids):
    """同一用户消息的自动召回与多次工具调用只计一次，取其中最相关的命中。"""
    hits = defaultdict(dict)
    with store.connection() as db:
        for signal in signals:
            row = db.execute("""SELECT json_extract(payload,'$.text'),json_extract(body,'$.received_ns')
                                FROM messages WHERE id=?""", (signal["trigger"],)).fetchone()
            if not row or not row[1]:
                continue
            try:
                data = read_marker(read_text(store.memory_dir / signal["file"]).splitlines()[1])
            except (OSError, ValueError, IndexError):
                continue
            if not isinstance(data.get("hits"), dict):
                continue
            for cid, quality in data["hits"].items():
                if cid in ids and type(quality) in (int, float) and 0 < quality <= 1:
                    key = (signal["trigger"], normalized(row[0]), row[1])
                    hits[cid][key] = max(hits[cid].get(key, 0), quality)
    return hits


def collect_light(records, hits):
    """以事项、结论和条件归组，冻结本次 Light 的真实证据和检索统计。"""
    groups = defaultdict(list)
    for observed, candidate, evidence, *_ in records:
        key = (memory_key(candidate.note), normalized(candidate.note.claim), normalized(candidate.note.conditions))
        groups[key].append((observed, candidate, tuple(evidence.values())))

    staged = []
    for group in groups.values():
        queries, grounds, tags = {}, {}, set()
        representatives, duplicates = {}, {}
        for observed, candidate, evidence in group:
            grounds[evidence] = observed
            if evidence in representatives:
                duplicates[candidate.id] = representatives[evidence]
            else:
                representatives[evidence] = candidate.id
            tags.update(normalized(word) for word in (candidate.note.entity, candidate.note.attribute, *candidate.note.keywords))
            for query, quality in hits[candidate.id].items():
                queries[query] = max(queries.get(query, 0), quality)
        times = [*grounds.values(), *(at for _, _, at in queries)]
        days = {datetime.fromtimestamp(at / 1e9, timezone.utc).date() for at in times}
        staged.append({"ids": [candidate.id for _, candidate, _ in group], "duplicates": duplicates, "sources": sorted(grounds),
                       "tags": sorted(tags), "signals": len(times), "queries": len({q[1] for q in queries}),
                       "relevance": (len(grounds) + sum(queries.values())) / len(times),
                       "latest": max(times), "days": len(days), "span": (max(days) - min(days)).days})
    return staged


def reflect_themes(groups):
    """从 Light 已验真的来源中提取重复主题，同一原始证据只计一次。"""
    themes = defaultdict(set)
    for group in groups:
        for tag in group["tags"]:
            themes[tag].update(tuple(source) for source in group["sources"])
    recurring = sorted(((tag, len(refs)) for tag, refs in themes.items() if len(refs) >= 2),
                       key=lambda item: (-item[1], item[0]))
    return dict(recurring[:10])


def rank_candidates(groups, reflections, now_ns, *, user_ids):
    """Deep 直接复核已验真的用户来源，执行经验先检查信号再按总分分配名额。"""
    scores = {}
    for group in groups:
        # 分数使用上游六项权重、14 天半衰期，以及有上限的 Light/REM 强化。
        # 信号年龄只影响新鲜度和阶段加分，证据充分的历史经验仍可凭总分进入复核。
        # 暂存已验真的独立来源作为 grounded signal。阶段强度只来自真实证据，重跑不会凭空加分。
        grounded, tags = len(group["sources"]), group["tags"]
        age = max(0, now_ns - group["latest"]) / 86_400_000_000_000
        decay = 2 ** (-age / 14)
        count, unique = group["signals"], group["queries"]
        spacing = min(1, math.log(group["days"]) / math.log(5))
        span = min(1, group["span"] / 7)
        recurrence = 0.2 if group["days"] == 1 else 0.55 * spacing + 0.45 * span
        components = {"relevance": group["relevance"], "frequency": min(1, math.log1p(count) / math.log(11)),
                      "diversity": min(1, unique / 5), "recency": decay,
                      "consolidation": max(recurrence, min(1, grounded / 3)), "conceptual": min(1, len(tags) / 6)}
        rem_hits = max((reflections.get(tag, 0) for tag in tags), default=0)
        boost = decay * (0.06 * min(1, math.log1p(grounded) / math.log(7))
                         + 0.09 * min(1, math.log1p(rem_hits) / math.log(7)))
        weights = {"relevance": .30, "frequency": .24, "diversity": .15, "recency": .15,
                   "consolidation": .10, "conceptual": .06}
        score = min(1, sum(weights[k] * value for k, value in components.items()) + boost)
        for cid in group["ids"]:
            # 用户候选的分数仅用于审计。用户原话是否支持长期结论，由后续的会话分支复核判断。
            # 执行经验达成信号要求后按分数排序，低分候选在名额充足时也可以复核。
            user_source = cid in user_ids
            scores[cid] = {"score": score, "signals": count, "queries": unique, "age_days": age,
                           "source": "user" if user_source else "experience", "duplicate_of": group["duplicates"].get(cid),
                           "components": components, "phase_boost": boost,
                           "eligible": user_source or (count >= 3 and unique >= 3)}
    # 用户事实和约定直接进入复核，经验的前十名额独立计算。两条路径都只复核同证据的代表项。
    representatives = {key for key, stats in scores.items() if stats["eligible"] and not stats["duplicate_of"]}
    ranked = sorted(representatives - user_ids,
                    key=lambda key: (-scores[key]["score"], -scores[key]["signals"], key))
    return scores, (representatives & user_ids) | set(ranked[:10])
