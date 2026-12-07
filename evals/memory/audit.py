"""离线复核已有反例记录。保留原始结果文件，以便追溯判分口径修订。"""

import argparse
import json
from pathlib import Path

from superagent_runtime.memory import Entry

from .dataset import load_dataset
from .flows import negative_checks
from .metrics import summarize
from .run import write_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    source = args.results.resolve()
    output = args.output.resolve()
    if output == source or output.exists() or output.is_relative_to((Path.cwd() / "memory").resolve()):
        raise SystemExit("请指定新的复核输出文件，路径必须独立于正式记忆")
    cases, probes = load_dataset()
    changed, audited = [], []
    # 写入器用物理换行分隔各组结果，正文里的 Unicode 段落符仍是 JSON 字符串内容。
    with source.open(encoding="utf-8") as stream:
        for row in map(json.loads, stream):
            if not row.get("error"):
                # 复算只依赖已经实际落盘的证据，模型失败的轮次仍标记未执行。
                if row["track"] == "full":
                    reviews = [event for event in row["events"] if event["type"] == "dream"]
                    published = [Entry.model_validate(entry) for entry in reviews[-1]["active"]] if reviews else []
                    checks = cases[row["id"]]["negative_assertions"]
                else:
                    published, checks = [], probes[row["id"]]["negative_assertions"]
                verdicts = negative_checks(checks, row.get("events", []), published, row["body"], row["answer"], row)
                if verdicts != row["checks"]:
                    changed.append({"id": row["id"], "arm": row["arm"], "variant": row["variant"],
                                    "original": row["checks"], "recomputed": verdicts})
                row["checks"] = verdicts
            audited.append(row)
    output.parent.mkdir(parents=True, exist_ok=True)
    write_json(output, {"source": str(source), "rows": len(audited), "changes": changed, **summarize(audited)})
    print(f"{len(audited)} 条原始结果，{len(changed)} 条反例判分有更新。报告 {output}")


if __name__ == "__main__":
    main()
