"""在同一次实测中比较完整历史、仅压缩、压缩加归档预加载。"""

import argparse
import json
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dotenv import load_dotenv

from superagent_runtime import pi_harness

from .dataset import QUESTIONS, cases
from .run import paired_usage, run_arm


ARMS = ("full_history", "compression_only", "with_preload")


def run_case(task):
    case, output, index = task
    row = {"id": case.id, "workload": case.workload, "expected": case.expected}
    # 三组轮流先跑，减少固定先后顺序带来的服务端缓存与时间偏差。
    first = index % len(ARMS)
    for arm in ARMS[first:] + ARMS[:first]:
        with TemporaryDirectory(dir=output, prefix=f"{case.id}-{arm}-") as directory:
            path = Path(directory)
            if arm == "compression_only":
                # 只关自动补入。保留同一版本的提示、压缩逻辑和模型自主读档能力。
                with patch.object(pi_harness, "search_archive", return_value=[]):
                    row[arm] = run_arm(case, path, enabled=True)
            else:
                row[arm] = run_arm(case, path, enabled=arm == "with_preload")
    return row


def compare(rows, first, second):
    matched = [{"baseline": row[first], "compressed": row[second]} for row in rows
               if not row[first]["error"] and not row[second]["error"]]
    return paired_usage(matched)


def summarize(rows):
    """失败轮的未答字段计为未通过，同时保留完成配对的对照与 token。"""
    groups = {}
    for name, group in (("all", rows), ("long", [r for r in rows if r["workload"] != "short"])):
        groups[name] = {
            "cases": len(group),
            "planned_fields": len(group) * sum(map(len, QUESTIONS)),
            "attempted": {
                arm: {
                    "correct": sum(value for row in group for turn in row[arm]["turns"]
                                   for value in turn["checks"].values()),
                    "failed_cases": [row["id"] for row in group if row[arm]["error"]],
                    "observed_tokens": sum(call["total_tokens"] or 0 for row in group for call in row[arm]["usage"]),
                } for arm in ARMS
            },
            "preload_vs_compression_only": compare(group, "compression_only", "with_preload"),
            "preload_vs_full_history": compare(group, "full_history", "with_preload"),
        }
    return {"model": pi_harness.MODEL.id, **groups}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--workers", default=3, type=int)
    args = parser.parse_args()
    load_dotenv()
    if not os.getenv("DEEPSEEK_API_KEY", "").strip():
        parser.error("真实评测需要 DEEPSEEK_API_KEY")
    if args.workers < 1:
        parser.error("workers 至少为 1")
    args.output.mkdir(parents=True, exist_ok=False)
    tasks = [(case, args.output.resolve(), i) for i, case in enumerate(cases())]
    rows = []
    with (args.output / "results.jsonl").open("x", encoding="utf-8") as stream:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            for row in pool.map(run_case, tasks):
                stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
                stream.flush()
                rows.append(row)
                print(row["id"], {arm: row[arm]["error"] or "done" for arm in ARMS}, flush=True)
    (args.output / "summary.json").write_text(json.dumps(summarize(rows), ensure_ascii=False, indent=2) + "\n",
                                              encoding="utf-8")


if __name__ == "__main__":
    main()
