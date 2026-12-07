"""通过真实 Router、SQLite 和 Worker 归属校验测量路由决策。"""

import argparse
import json
import os
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dotenv import load_dotenv

from superagent_runtime import Store, chat_agent, llm, router_agent, run_worker
from superagent_runtime.pi_harness import MODEL
from superagent_runtime.router import Router

from .dataset import cases


WORK_ACTIONS = {"new", "attach"}
CHAT = "routing-eval"


def message(case, mid, text, *, mention, sender):
    return {"message_id": mid, "text": text, "sender_id": sender,
            "chat_type": case.chat_type, "chat_id": CHAT, "mentions_agent": mention}


def seed_tasks(router, case):
    """预置两个已进入正常任务队列的任务，固定测试前置状态，避免用模型生成题面。"""
    tasks = {}
    for label, (title, scope) in zip(("A", "B"), case.tasks, strict=True):
        incoming = router.accept(message(case, f"seed-{label}", scope, mention=True, sender="发起人"))
        with router.store.transaction() as db:
            assigned = router.assign(db, incoming["trigger_id"], title=title, scope=scope)
            db.execute("UPDATE turns SET state='done',output='{}' WHERE id IN (?,?)",
                       (incoming["routing_turn"], assigned["turn_id"]))
        tasks[label] = assigned["ticket_id"]
    return tasks


def decisions(store, trigger, chat_sid, tasks, accepted):
    """从已提交状态还原动作和目标，并核对本轮是否真的通过了 Worker 归属校验。"""
    with store.connection() as db:
        row = db.execute("SELECT routing_state,task_sid,decision,excluded FROM messages WHERE id=?", (trigger,)).fetchone()
        replies = [json.loads(event["body"])["text"] for event in db.execute(
            "SELECT body FROM events WHERE sid=? AND kind='message.reply' AND json_extract(body,'$.trigger_id')=? ORDER BY id",
            (chat_sid, trigger),
        )]
        task_turns = [dict(item) for item in db.execute(
            "SELECT id,sid,state,error FROM turns WHERE json_extract(prompt,'$.trigger_id')=? ORDER BY id", (trigger,),
        )]
        decision = json.loads(row["decision"] or "{}")
        labels = {sid: label for label, sid in tasks.items()}
        routed = [labels.get(target, "NEW") for event in db.execute(
            "SELECT body FROM events WHERE sid=? AND kind='message.routed' AND json_extract(body,'$.trigger_id')=? ORDER BY id",
            (chat_sid, trigger),
        ) if (target := json.loads(event["body"]).get("ticket_id"))]
        target, stopped, delivered = None, False, False
        action = row["routing_state"]
        if action == "assigned":
            target = labels.get(row["task_sid"])
            action = "attach" if target else "new"
            delivered = row["task_sid"] in accepted
        elif action == "ignored":
            action = decision.get("kind", "ignore")
            if action == "stop":
                sid = decision.get("ticket_id")
                target = labels.get(sid)
                state = db.execute("SELECT state FROM sessions WHERE id=?", (sid,)).fetchone()
                stopped = state is not None and state[0] == "stopped"
        return {"action": action, "target": target, "delivered": delivered, "stopped": stopped,
                "replies": replies, "routed_to": routed,
                "handbacks": [labels.get(sid, "NEW") for sid in json.loads(row["excluded"])],
                "turns": task_turns}


def is_correct(case, actual):
    if (actual["action"], actual["target"]) != (case.expected, case.target):
        return False
    if case.expected in WORK_ACTIONS:
        return actual["delivered"] and (case.category != "wrong-reference" or actual["handbacks"] == ["A"])
    if case.expected == "stop":
        return actual["stopped"]
    return not case.reply_required or bool(actual["replies"])


def run_case(task):
    case, output = task
    accepted, calls = set(), []
    production_request = llm.request

    def request(messages, **options):
        # 只计数并标注调用阶段。请求正文、工具 schema、模型结果和结构化校验都走生产实现。
        calls.append("worker_scope" if options.get("schema") is not None else "router_model")
        return production_request(messages, **options)

    def stop_at_business(ctx, *_args, **_kwargs):
        # 路由评测终点是通过真实 Worker 的归属判断。后续业务执行不调用模型或外部工具。
        accepted.add(ctx.session_id)
        return {"reply": "路由验收已到达业务执行边界"}

    with TemporaryDirectory(dir=output, prefix=case.id + "-") as directory:
        root = Path(directory)
        store = Store(root / "routing.sqlite3", memory_dir=root / "memory")
        router = Router(store)
        tasks = seed_tasks(router, case)
        incoming = message(case, "probe", case.text, mention=case.category != "group-observed", sender="跟进人")
        if case.reference:
            incoming.update(reply_to_task_id=tasks[case.reference], meta={"parentId": f"seed-{case.reference}"})
        intake = router.accept(incoming)
        with store.connection() as db:
            row = db.execute("SELECT id,sid FROM messages WHERE message_id='probe'").fetchone()
            trigger, chat_sid = row["id"], row["sid"]
        with patch.object(llm, "request", request), patch.object(chat_agent, "run_loop", stop_at_business):
            # 有错误引用时，Worker 的真实归属判断可以退回消息，下一步再由 Router 重新分派。
            for _ in range(6):
                if run_worker(store, router_agent.run_turn, queue="router", once=True, lease_seconds=30):
                    continue
                if not run_worker(store, chat_agent.run_turn, once=True, lease_seconds=30):
                    break
        actual = decisions(store, trigger, chat_sid, tasks, accepted)
        return {"id": case.id, "category": case.category, "chat_type": case.chat_type, "text": case.text,
                "tasks": case.tasks, "reference": case.reference, "intake": intake["action"],
                "expected": case.expected, "expected_target": case.target, "reply_required": case.reply_required,
                "actual": actual, "model_calls": calls, "correct": is_correct(case, actual)}


def ratio(hits, total):
    return {"hits": hits, "n": total, "rate": hits / total if total else None}


def measure(rows):
    """路由准确率核对动作和目标。任务触发 Precision 单独按二分类计算。"""
    predicted = [row for row in rows if row["actual"]["delivered"] and row["actual"]["action"] in WORK_ACTIONS]
    expected = [row for row in rows if row["expected"] in WORK_ACTIONS]
    trigger_hits = sum(row["expected"] in WORK_ACTIONS for row in predicted)
    exact_routes = sum(row["correct"] for row in predicted)
    actions = sorted({row["expected"] for row in rows} | {row["actual"]["action"] for row in rows})
    matrix = {action: dict(Counter(row["actual"]["action"] for row in rows if row["expected"] == action))
              for action in actions}
    return {
        "accuracy": ratio(sum(row["correct"] for row in rows), len(rows)),
        "action_only_accuracy": ratio(sum(row["expected"] == row["actual"]["action"] for row in rows), len(rows)),
        "task_trigger_precision": ratio(trigger_hits, len(predicted)),
        "task_trigger_recall": ratio(trigger_hits, len(expected)),
        "exact_dispatch_precision": ratio(exact_routes, len(predicted)),
        "wrong_target_cases": [row["id"] for row in rows if row["expected_target"]
                               and row["expected"] == row["actual"]["action"]
                               and row["expected_target"] != row["actual"]["target"]],
        "failed_cases": [row["id"] for row in rows if any(turn["state"] == "failed" for turn in row["actual"]["turns"])],
        "confusion": matrix,
    }


def report(rows):
    groups = {"all": rows, "router_model": [r for r in rows if "router_model" in r["model_calls"]],
              "model_involved": [r for r in rows if r["model_calls"]], "rule_only": [r for r in rows if not r["model_calls"]]}
    return {"model": MODEL.id, "groups": {name: measure(group) for name, group in groups.items()},
            "by_category": {kind: measure([r for r in rows if r["category"] == kind])
                            for kind in sorted({r["category"] for r in rows})}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    load_dotenv()
    if not os.getenv("DEEPSEEK_API_KEY", "").strip():
        parser.error("真实路由评测需要 DEEPSEEK_API_KEY")
    if args.workers < 1:
        parser.error("workers 至少为 1")
    args.output.mkdir(parents=True, exist_ok=False)
    fixtures = cases()
    rows = []
    tasks = [(case, args.output.resolve()) for case in fixtures]
    with (args.output / "results.jsonl").open("x", encoding="utf-8") as stream:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            for row in pool.map(run_case, tasks):
                stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
                stream.flush()
                rows.append(row)
                print(f"{row['id']} {'ok' if row['correct'] else 'incorrect'}", flush=True)
    (args.output / "summary.json").write_text(json.dumps(report(rows), ensure_ascii=False, indent=2) + "\n",
                                             encoding="utf-8")


if __name__ == "__main__":
    main()
