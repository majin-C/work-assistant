"""让真实 Pi 循环在同一批历史上回答三轮问题，对照默认压缩和保留原文。"""

import argparse
import json
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dotenv import load_dotenv

from superagent_runtime import Store, llm, pi_harness, run_worker
from superagent_runtime.builtin_tools import TOOLS, Builtins
from superagent_runtime.context_compact import ContextCompactor
from superagent_runtime.store import pack

from .dataset import QUESTIONS, cases


INSTRUCTION = (
    "你负责根据当前会话的原始资料复核合成项目的事实。直接输出一个 JSON 对象，只含当前问题列出的键，"
    "值为记录中的原始标识（字符串），未确认时填 JSON null。采用最后一次已明确确认的事实、对应环境和最终工具结果。"
    "如当前上下文缺少证据，可以使用 read_archive 分页查看归档。"
)


class ArchiveReader:
    """两组都使用生产 read_archive，只读独立的本机对话归档。"""

    registry = {"read_archive": TOOLS["read_archive"]}
    compact_requested = False
    handed_back = False

    def __init__(self, ctx, reads):
        self.ctx, self.reads = ctx, reads
        self.builtins = Builtins(ctx)

    def schemas(self):
        schema, description = self.registry["read_archive"]
        return [{"type": "function", "function": {"name": "read_archive", "description": description,
                "parameters": schema.model_json_schema()}}]

    def filter_steers(self, index, bodies):
        return bodies

    def execute(self, key, name, arguments):
        data = json.loads(arguments)
        args = self.registry[name][0].model_validate(data)
        self.reads.append(data)

        def read():
            try:
                return self.builtins.execute(key, name, args)
            except (OSError, ValueError) as exc:
                return {"error": str(exc)}

        return self.ctx.effect(key, read, inputs=[name, data], replay="safe")


def score_reply(reply, expected, fields):
    """要求 JSON 键和值均正确。显式 null 与漏填字段区分开。"""
    reply = reply.strip()
    if reply.startswith("\x60" * 3) and reply.endswith("\x60" * 3):
        _, _, reply = reply.partition("\n")
        reply = reply[:-3].strip()
    try:
        data = json.loads(reply)
    except ValueError:
        data = None
    valid = isinstance(data, dict) and set(data) == set(fields)
    return {"valid_json": valid, "observed": data, "checks": {
        key: valid and data[key] == expected[key] for key in fields
    }}


def paired_usage(rows):
    """汇总同题同轮的完成结果和供应商计量值，额外请求开销一并计入。"""
    before, after = ([row[arm] for row in rows] for arm in ("baseline", "compressed"))
    correct = {}
    for name, results in (("baseline", before), ("compressed", after)):
        values = [ok for result in results for turn in result["turns"] for ok in turn["checks"].values()]
        correct[name] = sum(values)
    old, new = ([value for result in results for turn in result["turns"] for value in turn["checks"].values()]
                for results in (before, after))
    kept = sum(a and b for a, b in zip(old, new, strict=True))
    cost_pairs = [row for row in rows if both_have_usage(row)]
    fields = ("prompt_tokens", "completion_tokens", "total_tokens", "summary_tokens")
    costs = {
        arm: {key: sum(total_usage(row[arm])[key] for row in cost_pairs) for key in fields}
        for arm in ("baseline", "compressed")
    }
    base, compact = costs["baseline"]["total_tokens"], costs["compressed"]["total_tokens"]
    return {"cases": len(rows), "fields": len(old), "correct": correct,
            "baseline_correct_kept": kept, "baseline_correct_lost": correct["baseline"] - kept,
            "baseline_wrong_recovered": correct["compressed"] - kept,
            "token_pairs": len(cost_pairs), "tokens": costs, "net_saved": base - compact,
            "net_savings": (base - compact) / base if base else None}


def both_have_usage(row):
    return all(result["usage"] and all(all(type(item.get(key)) is int for key in
                                           ("prompt_tokens", "completion_tokens", "total_tokens"))
                                       for item in result["usage"])
               for result in (row["baseline"], row["compressed"]))


def total_usage(result):
    usage = result["usage"]
    return {**{key: sum(item[key] for item in usage) for key in ("prompt_tokens", "completion_tokens", "total_tokens")},
            "summary_tokens": sum(item["total_tokens"] for item in usage if item["kind"] == "summary")}


def run_arm(case, root, enabled):
    store = Store(root / "runtime.sqlite3", memory_dir=root / "memory")
    sid = store.create_session()
    reads, calls, transforms, turns = [], [], [], []
    mode = "answer"
    production_request = llm.request

    class MeasuredCompactor(ContextCompactor):
        def prepare(self, messages, active_request, *, manual=False):
            initial = len(messages), self.estimate_chars(messages)
            result = super().prepare(messages, active_request, manual=manual) if enabled else messages
            transforms.append({"messages_before": initial[0], "chars_before": initial[1],
                               "messages_after": len(result), "chars_after": self.estimate_chars(result)})
            return result

        def summarize(self, messages):
            nonlocal mode
            mode = "summary"
            try:
                return super().summarize(messages)
            finally:
                mode = "answer"

        def reactive_compact(self, messages, active_request):
            if not enabled:
                raise llm.ContextTooLong("完整上下文基线超过模型窗口")
            return super().reactive_compact(messages, active_request)

    def measured_request(messages, **kwargs):
        def record(usage):
            # 回调在校验回复之前执行。即使供应商返回无效内容后重试，两次已计量请求也都记账。
            names = ("prompt_tokens", "completion_tokens", "total_tokens", "prompt_cache_hit_tokens")
            calls.append({"turn": len(turns) + 1, "kind": mode,
                          **{key: getattr(usage, key, None) for key in names}})

        size_before = len(calls)
        try:
            return production_request(messages, **kwargs, on_usage=record)
        except (RuntimeError, ValueError):
            if len(calls) == size_before:
                calls.append({"turn": len(turns) + 1, "kind": mode, "prompt_tokens": None,
                              "completion_tokens": None, "total_tokens": None, "prompt_cache_hit_tokens": None})
            raise

    def agent(ctx):
        # 与生产共用 Pi 循环，模型自行结束读档。摘要和读档都经过真实模型调用。
        return pi_harness.run_loop(ctx, INSTRUCTION, ctx.prompt, ArchiveReader(ctx, reads),
                                   active_request=ctx.prompt["message"])

    error = None
    with patch.object(pi_harness, "ContextCompactor", MeasuredCompactor), patch.object(llm, "request", measured_request):
        for fields in QUESTIONS:
            turn = store.submit(sid, {"message": case.prompt(fields)})
            if not turns:
                # 固定已提交的 Session 历史。两组从相同快照开始，后续均由真实 Pi 写回。
                with store.transaction() as db:
                    db.execute("INSERT INTO agent_contexts(sid,turn,messages) VALUES(?,?,?)",
                               (sid, turn, pack(case.history)))
            run_worker(store, agent, once=True, lease_seconds=20)
            with store.connection() as db:
                row = db.execute("SELECT state,output,error FROM turns WHERE id=?", (turn,)).fetchone()
            if row["state"] != "done":
                error = row["error"] or row["state"]
                break
            reply = json.loads(row["output"])["reply"]
            turns.append({"reply": reply, "fields": fields, **score_reply(reply, case.expected, fields)})

    return {"turns": turns, "usage": calls, "reads": reads, "transforms": transforms, "error": error,
            "transcripts": len(list(root.glob("workspaces/*/.transcripts/*.jsonl"))),
            "tool_archives": len(list(root.glob("workspaces/*/.task_outputs/tool-results/*.txt")))}


def run_pair(task):
    case, output, index = task
    row = {"id": case.id, "workload": case.workload, "expected": case.expected, "distractors": case.distractors}
    # 交替两组的运行顺序。通过独立进程让测试钩子与供应商计量不会跨用例串联。
    arms = (("baseline", False), ("compressed", True))
    for arm, enabled in (arms if index % 2 == 0 else reversed(arms)):
        with TemporaryDirectory(dir=output, prefix=f"{case.id}-{arm}-") as directory:
            row[arm] = run_arm(case, Path(directory), enabled)
    return row


def report(rows):
    complete = [row for row in rows if not any(row[arm]["error"] for arm in ("baseline", "compressed"))]
    # 失败轮及未继续执行的字段按未通过处理，和只看两组完成用例的成对结果一同报告。
    overall = {arm: sum(ok for row in rows for turn in row[arm]["turns"] for ok in turn["checks"].values())
               for arm in ("baseline", "compressed")}
    observed_tokens = {arm: sum(call["total_tokens"] or 0 for row in rows for call in row[arm]["usage"])
                       for arm in ("baseline", "compressed")}
    return {"model": pi_harness.MODEL.id, "attempted_pairs": len(rows), "completed_pairs": len(complete),
            "failed_pairs": [row["id"] for row in rows if row not in complete],
            "attempted_fields_per_arm": len(rows) * sum(map(len, QUESTIONS)), "attempted_correct": overall,
            "observed_tokens_including_failed_pairs": observed_tokens,
            "all": paired_usage(complete),
            "compression_workloads": paired_usage([row for row in complete if row["workload"] != "short"]),
            "workloads": {kind: paired_usage([row for row in complete if row["workload"] == kind])
                          for kind in sorted({row["workload"] for row in rows})}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="新的结果目录")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--case", action="append", help="指定用例 ID，可重复。默认执行全部用例")
    args = parser.parse_args(argv)
    fixtures = cases()
    requested = set(args.case or (case.id for case in fixtures))
    if not requested <= {case.id for case in fixtures} or args.workers < 1:
        parser.error("用例 ID 无效，或 workers 小于 1")
    load_dotenv()
    if not os.getenv("DEEPSEEK_API_KEY", "").strip():
        parser.error("真实评测需要 DEEPSEEK_API_KEY")
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    tasks = [(case, args.output, i) for i, case in enumerate(fixtures) if case.id in requested]
    rows = []
    with (args.output / "results.jsonl").open("x", encoding="utf-8") as file:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            for row in pool.map(run_pair, tasks):
                file.write(pack(row) + "\n")
                file.flush()
                rows.append(row)
                errors = {arm: row[arm]["error"] for arm in ("baseline", "compressed") if row[arm]["error"]}
                print(row["id"], errors or "paired", flush=True)
    summary = report(rows)
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"{summary['completed_pairs']}/{len(rows)} pairs completed. {args.output}", flush=True)
    return 0 if summary["completed_pairs"] == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
