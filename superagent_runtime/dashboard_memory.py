"""本机 Memory 管理。正式记忆和候选仍由项目共享的 Markdown 存储。"""

import json
import re
import time
from typing import Literal

from filelock import FileLock
from pydantic import field_serializer

from .dream import settled
from .memory import (
    CANDIDATE_ID,
    MAX_PUBLISHED_CHARS,
    Entry,
    MemoryModel,
    evidence_for,
    existing_memory_key,
    inactive_note,
    manually_published,
    memory_key,
    normalized,
    parse_published,
    published_text,
    read_candidate,
    read_marker,
    read_published,
    read_text,
    replace_published,
    revise_entry,
)


class PublicationPreview(MemoryModel):
    revision: str | None
    action: Literal["add", "merge", "replace"]
    before: Entry | None
    after: Entry

    @field_serializer("before", "after", when_used="json")
    def serialize_entry(self, entry):
        # 纳秒时间超过浏览器整数精度。用十进制字符串返回，以便确认请求原样回传。
        return None if entry is None else entry.model_dump(mode="json") | {"observed": str(entry.observed)}


def _active_dream(db):
    # 与 Dream 认领顺序一致，手动触发重复提交时返回全局队首。
    return db.execute("""SELECT s.id AS sid,t.id AS turn,t.state,t.until
                         FROM turns t JOIN sessions s ON s.id=t.sid
                         WHERE s.role='dream' AND t.state NOT IN ('done','failed') ORDER BY t.id LIMIT 1""").fetchone()


def _dream_status(row):
    if row is None:
        return None
    return {"sid": row["sid"], "turn": row["turn"],
            "state": "interrupted" if row["state"] == "running" and row["until"] <= time.time() else row["state"]}


def enqueue_dream(store):
    """有整理任务时复用队首；否则在现有 Dream 队列中追加一次本机请求。"""
    with store.transaction() as db:
        active = _active_dream(db)
        if active:
            return _dream_status(active)
        sid, turn = store.new_dream(db)
        return {"sid": sid, "turn": turn, "state": "ready"}


def _archive(root, candidate_id):
    return root / "manual" / candidate_id


def memory_overview(store):
    """读取正式记忆、候选及 Dream 审查理由，来源附件的原始工具输出不进入看板。"""
    root = store.memory_dir
    revision, entries = parse_published(read_published(root))
    candidates = {}
    for path in sorted((root / "candidates").glob("*.md")):
        if not re.fullmatch(CANDIDATE_ID, path.stem):
            continue
        # 若上一次发布在文件替换后中断，候选已生效；重试发布只需补完归档。
        if manually_published(root, revision, path.stem):
            continue
        try:
            candidate = read_candidate(path)
        except (FileNotFoundError, ValueError):
            continue
        candidates[candidate.id] = {"candidate": candidate, "outcome": None}
    with store.connection() as db:
        db.execute("BEGIN")
        active = _dream_status(_active_dream(db))
        last = db.execute(
            """SELECT s.id AS sid,t.id AS turn,t.state,t.output,
                      json_extract(e.body,'$.completed_ns') AS completed_ns
               FROM turns t JOIN sessions s ON s.id=t.sid
               LEFT JOIN events e ON e.sid=s.id AND e.kind IN ('turn.done','turn.failed')
                 AND json_extract(e.body,'$.turn')=t.id
               WHERE s.role='dream' AND t.state IN ('done','failed') ORDER BY e.id DESC,t.id DESC LIMIT 1"""
        ).fetchone()
        recent = None
        if last:
            output = json.loads(last["output"] or "null")
            recent = {"sid": last["sid"], "turn": last["turn"], "state": last["state"],
                      "completed_ms": last["completed_ns"] // 1_000_000 if last["completed_ns"] is not None else None,
                      "counts": output.get("counts") if isinstance(output, dict) else None}
        for row in candidates.values():
            row["settled"] = settled(db, row["candidate"])
        if candidates:
            pending = set(candidates)
            for dream in db.execute("SELECT id FROM sessions WHERE role='dream' ORDER BY rowid DESC"):
                path = root / "dream" / dream["id"] / "plan.md"
                try:
                    plan = read_marker(read_text(path).splitlines()[1])
                except (FileNotFoundError, ValueError, IndexError):
                    continue
                for outcome in plan.get("outcomes", []):
                    candidate_id = outcome["candidate_id"]
                    if candidate_id in pending:
                        candidates[candidate_id]["outcome"] = {"action": outcome["action"], "reason": outcome["reason"]}
                        pending.remove(candidate_id)
                if not pending:
                    break
    return {"entries": entries, "candidates": list(candidates.values()), "active": active, "last": recent}


def _plan(db, path, current):
    """在预览和提交时重算同一变更，验证已结算来源、证据、版本和正文容量。"""
    candidate = read_candidate(path)
    if not settled(db, candidate):
        raise ValueError("候选来源轮次尚未结算，或不属于当前实例")
    observed, evidence, proof = evidence_for(db, candidate)
    if inactive_note(candidate.note, proof.get("quote", "")):
        raise ValueError("来源明确要求暂不采纳，或该条目只适用于历史追溯")
    revision, entries = parse_published(current)
    by_key = {memory_key(entry): entry for entry in entries}
    key = existing_memory_key(candidate.note, by_key)
    old = by_key.get(key)
    action = "add"
    if old:
        same = (normalized(old.claim) == normalized(candidate.note.claim)
                and normalized(old.conditions) == normalized(candidate.note.conditions))
        if not same and old.observed >= observed:
            raise ValueError("正式条目已有较新的来源证据")
        action = "merge" if same else "replace"
    entry = revise_entry(candidate, old, action, observed, evidence)
    by_key[key] = entry
    content = published_text(by_key.values(), f"manual-{candidate.id}")
    if len(content) > MAX_PUBLISHED_CHARS:
        raise ValueError("正式记忆超过 10,000 字符预算")
    return PublicationPreview(revision=revision, action=action, before=old, after=entry), content


def preview_candidate(store, candidate_id):
    with store.connection() as db:
        db.execute("BEGIN")
        draft, _ = _plan(db, store.memory_dir / "candidates" / f"{candidate_id}.md", read_published(store.memory_dir))
        return draft


def publish_candidate(store, candidate_id, expected):
    """发布与 Dream 使用相同的锁顺序。正文标记是落盘后的恢复点，归档可安全重试。"""
    root = store.memory_dir
    path = root / "candidates" / f"{candidate_id}.md"
    archive = _archive(root, candidate_id)
    with store.transaction() as db, FileLock(root / ".publish.lock", timeout=5):
        if (archive / path.name).exists():
            return
        current = read_published(root)
        revision, _ = parse_published(current)
        if not manually_published(root, revision, candidate_id):
            draft, content = _plan(db, path, current)
            if draft != expected or read_published(root) != current:
                raise ValueError("正式记忆或候选已变化，请重新预览")
            replace_published(root, revision, content)
        archive.mkdir(parents=True, exist_ok=True)
        path.replace(archive / path.name)
