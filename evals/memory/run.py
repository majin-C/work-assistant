"""运行长期记忆评测。报告、隔离数据库和所有工作目录均位于指定输出目录。"""

import argparse
import json
import os
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import load_dotenv

from superagent_runtime import Store, memory
from superagent_runtime.sandbox_tool import require_e2b_key
from superagent_runtime.memory_retrieval import MAX_RECALL_ENTRIES, EmbeddingUnavailable

from .dataset import DATA, VERSION, load_dataset, questions
from .flows import Observer, full_flow, negative_checks, observe, run_probe
from .metrics import answer_correct, contains, paired, recall_score, summarize
from .retrieval import ARMS, ControlledEmbedding, FlowEmbedding, calibrate, compare, endpoints, score_query


def labels(source):
    return {key: source[key] for key in ("id", "category", "difficulty", "project_id", "source_group", "split")}


def negative_unexecuted(source):
    return [check | {"result": "unexecuted"} for check in source["negative_assertions"]]


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def json_lines(path, rows):
    with path.open("a", encoding="utf-8") as file:
        for row in rows:
            file.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")


def full_task(task):
    root, case, mode, endpoint, real_jobs, preflight = task
    row = labels(case) | {"track": "full", "arm": "production", "variant": "ordinary", "real_jobs": real_jobs}
    events = []
    try:
        if preflight and any(event.get("fixture") for event in case["events"]):
            raise RuntimeError(preflight)
        if type(endpoint) is ControlledEmbedding:
            probe = case["probe"]
            endpoint = FlowEmbedding(endpoint.url, "controlled-flow-equivalence", endpoint.threshold,
                                     probe["text"], probe["expected_answer"])
        observer = Observer(mode, endpoint)
        with TemporaryDirectory(dir=root) as directory, observe(observer):
            result = full_flow(Path(directory), case, observer, real_jobs=real_jobs, events=events)
        return [row | result | {"embedding_model": endpoint.model}]
    except (RuntimeError, ValueError, OSError, KeyError, TimeoutError) as exc:
        return [row | {"error": f"{type(exc).__name__}: {exc}", "checks": negative_unexecuted(case),
                       "events": events}]


def recall_row(root, probe, question, row, endpoint, arm, k, observer, *, tag=None):
    result = labels(probe) | {"track": "recall", "source_case_id": probe["source_case_id"],
        "snapshot_id": probe["snapshot_id"], "variant": question["variant"], "arm": tag or arm,
        "scenario": probe["scenario"], "expected_intent": question["recall_intent"], "question": row["query"],
        "expected_answer": probe["expected_answer"], "expected_facts": probe["expected_facts"],
        "gold_sets": probe["gold_sets"], "versions": {entry.id: entry.version for entry in row["entries"]}}
    observer.usage = []
    try:
        text, trace = compare(row, probe, endpoint, arm, k, controlled=observer.mode == "controlled")
        current = {"chat": "B", "text": row["query"], "expected_answer": probe["expected_answer"],
                   "expected_facts": probe["expected_facts"]}
        # 所有组具有完全相同的正式 Markdown 版本和工作目录可见性。
        with TemporaryDirectory(dir=root) as directory:
            path = Path(directory)
            store = Store(path / "run.sqlite3", memory_dir=path / "memory")
            memory.atomic_write(store.memory_dir / "MEMORY.md", memory.published_text(row["entries"], probe["snapshot_id"]))
            answer, body, seen, steps = run_probe(store, observer, current, "B", fixed=(text, trace), disable_tool=True)
        versions = result["versions"]
        entries = {entry.id: entry for entry in row["entries"]}
        declared = {key for group in probe["gold_sets"] for key in group}
        received = seen["injected"]
        if seen["deep"] == "summary":
            # 摘要正确保留指定条目的结论或适用范围才计作该条目送达。
            received = [item for item in received if contains(body, entries[item["id"]].claim)]
        score, sufficient = recall_score(probe["gold_sets"], received, versions)
        forbidden = [item["forbidden_claim"] for item in probe["negative_assertions"] if item["stage"] == "use"]
        correct = answer_correct(answer, probe["expected_answer"], probe["expected_facts"], forbidden)
        checks = negative_checks(probe["negative_assertions"], [], [], body, answer, seen)
        vector_only = [candidate["id"] in declared for candidate in seen["candidates"]
                       if candidate["decision"] == "injected" and candidate["strong"] == "vector"]
        return result | seen | {
            "answer": answer, "body": body, "correct": correct, "recall": score, "sufficient": sufficient,
            "scored_received": received, "checks": checks, "no_gold": not declared, "vector_only": vector_only,
            "zero_lexical": bool(declared) and not declared.intersection(row["L"]), "first_request_steps": list(steps),
            "llm_usage": observer.usage,
        }
    except (RuntimeError, ValueError, OSError, KeyError, TimeoutError) as exc:
        return result | {"error": f"{type(exc).__name__}: {exc}", "checks": negative_unexecuted(probe)}


def recall_task(task):
    root, probe, mode, endpoint, arms, values, variants, selected_k = task
    observer = Observer(mode, endpoint)
    result = []
    with observe(observer):
        for question in questions(probe):
            if variants == "ordinary" and question["variant"] != "ordinary":
                continue
            try:
                needs_vectors = any(arm in ("active", "hybrid") for arm in arms)
                scored = score_query(root, probe, question, endpoint if needs_vectors else None)
            except (EmbeddingUnavailable, ValueError, OSError, TimeoutError) as exc:
                row = {"track": "recall", "variant": question["variant"], **labels(probe),
                       "checks": negative_unexecuted(probe), "error": f"{type(exc).__name__}: {exc}"}
                # 缺少向量的运行错误不能阻止离线对照组；它们仍从同一快照计算词法分。
                scored = score_query(root, probe, question, None)
                result.extend(row | {"arm": arm} for arm in arms if arm in ("active", "hybrid"))
                regular = [arm for arm in arms if arm not in ("active", "hybrid")]
            else:
                regular = arms
            observer.entries = scored["entries"]
            standard = {arm: recall_row(root, probe, question, scored, endpoint, arm, MAX_RECALL_ENTRIES, observer)
                        for arm in regular}
            result.extend(standard.values())
            if values and question["variant"] == "ordinary" and "hybrid" in regular:
                for k in values:
                    if k == MAX_RECALL_ENTRIES:
                        result.append(standard["hybrid"] | {"arm": f"k{k}"})
                    else:
                        result.append(recall_row(root, probe, question, scored, endpoint, "hybrid", k, observer, tag=f"k{k}"))
                compare_rows = [row for row in result if row["variant"] == "ordinary" and row["arm"].startswith("k")]
                verdicts = {row.get("correct") for row in compare_rows}
                if verdicts == {False, True} and probe["gold_sets"]:
                    oracle = recall_row(root, probe, question, scored, endpoint, "oracle", MAX_RECALL_ENTRIES, observer)
                    oracle["diagnostic"] = "sufficient_evidence_too_long" if not oracle.get("sufficient") else (
                        "ranking_or_budget" if oracle.get("correct") else "answer_or_label")
                    result.append(oracle)
            if selected_k and question["variant"] == "ordinary" and "hybrid" in standard:
                result.append(standard["hybrid"] | {"arm": f"k{MAX_RECALL_ENTRIES}"} if selected_k == MAX_RECALL_ENTRIES
                              else recall_row(root, probe, question, scored, endpoint, "hybrid", selected_k,
                                              observer, tag=f"k{selected_k}"))
    return result


def select_k(rows):
    """优先按日常场景答对数选档，同时约束过期和不适用记忆导致的错误。"""
    dev = [row for row in rows if row["split"] == "development" and not row.get("error")
           and row["variant"] == "ordinary" and row["arm"] in ("k2", "k4", "k8", "k12")]
    outcomes = {}
    for k in (2, 4, 8, 12):
        values = [item for item in dev if item["arm"] == f"k{k}"]
        daily = [item for item in values if item["scenario"] in ("simple", "multiple")]
        violations = sum(any(check["result"] == "violation" for check in item["checks"])
                         or item["no_gold"] and bool(item["injected"]) for item in values)
        outcomes[k] = {"daily_correct": sum(bool(item["correct"]) for item in daily), "daily_n": len(daily),
                       "violations": violations, "cases": len(values)}
    reference = outcomes[MAX_RECALL_ENTRIES]
    comparable = [k for k, value in outcomes.items() if value["daily_n"] == reference["daily_n"]
                  and value["cases"] == reference["cases"] and value["violations"] <= reference["violations"]]
    # 全部档位表现相同是样本不能区分，沿用默认条数。
    distinguishable = len({tuple(outcomes[k].values()) for k in comparable}) > 1
    selected = max(comparable, key=lambda k: (outcomes[k]["daily_correct"], -k),
                   default=MAX_RECALL_ENTRIES) if distinguishable else MAX_RECALL_ENTRIES
    return {"selected_k": selected, "development": outcomes}


def parser():
    opts = argparse.ArgumentParser(description=__doc__)
    opts.add_argument("--track", choices=("full", "recall", "calibrate"), required=True)
    opts.add_argument("--mode", choices=("controlled", "live"), default="controlled")
    opts.add_argument("--data", type=Path, default=DATA)
    opts.add_argument("--output", type=Path, required=True, help="新的独立结果目录")
    opts.add_argument("--case", action="append", help="源用例编号，可重复")
    opts.add_argument("--split", choices=("all", "development", "test"), default="all")
    opts.add_argument("--variants", choices=("ordinary", "all"), default="all")
    opts.add_argument("--arm", action="append", choices=ARMS)
    opts.add_argument("--real-jobs", action="store_true", help="在受控模型下也运行真实 E2B Bash 作业")
    opts.add_argument("--workers", type=int, default=1)
    opts.add_argument("--lock", type=Path, help="通过校准产生的 calibration.json")
    opts.add_argument("--embedding-url")
    opts.add_argument("--embedding-model")
    opts.add_argument("--embedding-revision")
    opts.add_argument("--threshold", type=float)
    opts.add_argument("--sweep-k", action="store_true")
    return opts


def build_endpoint(args):
    lock = json.loads(args.lock.read_text(encoding="utf-8")) if args.lock else {}
    # 显式指定的锁文件必须是完整报告。Python 会把 True 与 1 当作相等，先检查 JSON 类型。
    if args.lock and (not isinstance(lock, dict) or type(lock.get("controlled_embedding")) is not bool
                      or type(lock.get("threshold")) not in (int, float)):
        raise ValueError("校准报告必须包含布尔型 controlled_embedding 和数值型 threshold")
    url = args.embedding_url or os.getenv("MEMORY_EMBEDDING_BASE_URL")
    model = args.embedding_model or os.getenv("MEMORY_EMBEDDING_MODEL")
    revision = args.embedding_revision or os.getenv("MEMORY_EMBEDDING_MODEL_REVISION")
    threshold = args.threshold if args.threshold is not None else lock.get("threshold")
    if lock and lock.get("dataset") != VERSION:
        raise ValueError("测试集版本与阈值校准版本不一致")
    if lock and lock.get("controlled_embedding") and args.mode == "live":
        raise ValueError("真实模式不能用模拟向量的校准文件")
    if args.track != "calibrate" and threshold is None:
        if args.mode == "live" or url:
            raise ValueError("先通过开发集校准锁定 T_vec，再用 --lock 指定报告")
        threshold = .85  # 仅供受控用例核对协议。
    if threshold is not None and not 0 < threshold <= 1:
        raise ValueError("阈值必须在 (0,1] 中")
    if url and not revision:
        raise ValueError("真实嵌入需提供可追溯的 --embedding-revision")
    # 校准记录实际端点的名称；离线模拟器自带模型名，调用方无需重复传入。
    endpoint = endpoints(args.mode, url, model, threshold, revision=revision or "")
    if lock and (endpoint.model != lock.get("model") or revision != lock.get("revision")
                 or threshold != lock["threshold"] or isinstance(endpoint, ControlledEmbedding) != lock["controlled_embedding"]):
        raise ValueError("当前嵌入模型、模式、版本或阈值与校准报告不一致")
    return endpoint, revision, lock


def main(argv=None):
    args = parser().parse_args(argv)
    load_dotenv()
    if args.workers < 1:
        raise SystemExit("--workers 至少为 1")
    endpoint, revision, lock = build_endpoint(args)
    cases, probes = load_dataset(args.data, enforce_design=args.data.resolve() == DATA.resolve())
    if not set(args.case or []) <= cases.keys():
        raise SystemExit("指定了不存在的源用例")
    target = args.output.resolve()
    production = (Path.cwd() / "memory").resolve()
    if target.is_relative_to(production):
        raise SystemExit("结果目录不能写入默认项目记忆")
    target.mkdir(parents=True, exist_ok=False)
    if args.track == "calibrate":
        report = calibrate(target, probes.values(), endpoint, revision=revision, workers=args.workers)
        write_json(target / "calibration.json", report)
        print(f"模型 {endpoint.model}，阈值 {report['threshold']}，报告 {target}")
        return
    if args.track == "recall" and args.split in ("all", "test") and not lock and not isinstance(endpoint, ControlledEmbedding):
        raise SystemExit("评测独立测试集需要通过 --lock 指定已校准的模型和阈值")
    real_jobs = args.real_jobs or args.mode == "live"
    failed_preflight = ""
    if args.track == "full" and real_jobs and any(
        case["category"] == "experience" and (not args.case or case["id"] in args.case) for case in cases.values()
    ):
        try:
            require_e2b_key()
        except RuntimeError as exc:
            failed_preflight = str(exc)

    def selected(item, partition):
        return (not args.case or item.get("source_case_id", item["id"]) in args.case) and (
            partition == "all" or item["split"] == partition)

    results = []
    with ProcessPoolExecutor(max_workers=args.workers) if args.workers > 1 else _serial() as pool:
        def consume(handler, tasks):
            for batch in pool.map(handler, tasks):
                for row in batch:
                    row.update(mode=args.mode, answering_model="deepseek-flash" if args.mode == "live" else "controlled",
                               embedding_revision=revision, vector_threshold=endpoint.threshold)
                    row.setdefault("embedding_model", endpoint.model)
                json_lines(target / "results.jsonl", batch)
                results.extend(batch)
        if args.track == "full":
            consume(full_task, [(target, case, args.mode, endpoint, real_jobs, failed_preflight)
                                for case in cases.values() if selected(case, args.split)])
            k_design = None
        else:
            arms = tuple(args.arm or ARMS[:-1])
            # K 在开发集选档。测试部分只比较选定档位与已运行的默认档位。
            k_design = None
            if args.sweep_k:
                consume(recall_task, [(target, probe, args.mode, endpoint, arms, (2, 4, 8, 12), "ordinary", None)
                                      for probe in probes.values() if selected(probe, "development")])
                k_design = select_k(results)
                write_json(target / "k-selection.json", k_design)
            if not args.sweep_k or args.split != "development":
                split = "test" if args.sweep_k else args.split
                consume(recall_task, [(target, probe, args.mode, endpoint, arms, (), args.variants,
                                       k_design["selected_k"] if k_design else None)
                                      for probe in probes.values() if selected(probe, split)])

    report = summarize(results)
    report.update(rows=len(results), track=args.track, mode=args.mode, dataset=VERSION,
                  answering_model="deepseek-flash" if args.mode == "live" else "controlled",
                  embedding_model=endpoint.model, embedding_revision=revision, vector_threshold=endpoint.threshold,
                  errors=dict(Counter(row["error"] for row in results if row.get("error"))),
                  unique_cases=len({row.get("source_case_id", row["id"]) for row in results}), k=k_design)
    if k_design:
        report["k_test_pair"] = paired([item for item in results if item["split"] == "test"],
                                       "hybrid", f"k{k_design['selected_k']}")
    write_json(target / "summary.json", report)
    print(f"{len(results)} 条结果，{sum(report['errors'].values())} 条运行异常。报告 {target}")


class _serial:
    """默认逐题运行，启用多个进程时各有独立模型观测器和暂存目录。"""
    map = staticmethod(map)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None


if __name__ == "__main__":
    main()
