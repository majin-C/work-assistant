"""通过真实消息入口、Worker、Dream 和隔离作业队列运行评测。"""

import json
from contextlib import contextmanager
from threading import Event, Thread
from time import monotonic
from unittest.mock import patch

from superagent_runtime import Store, active_memory, chat_agent, dream, llm, memory, run_worker
from superagent_runtime.agent_tools import ScopeJudgment, Toolbox
from superagent_runtime.sandbox_tool import TOOLS
from superagent_runtime.memory_retrieval import EmbeddingEndpoint
from superagent_runtime.router import Router

from .fixtures import scripted_commands, seed
from .metrics import adopts, answer_correct, contains, recall_score


def response(text):
    return {"role": "assistant", "content": text}


def call(name, data, index):
    return response("") | {"tool_calls": [{"id": f"eval-{name}-{index}", "type": "function", "function": {
        "name": name, "arguments": json.dumps(data, ensure_ascii=False)}}]}


def worker_memory(messages):
    """从首次请求的实际协议读取正文，避免把候选列表或预计算分数计为注入。"""
    for message in messages:
        text = message.get("content")
        if message["role"] == "user" and isinstance(text, str) and text.startswith('{"shared_memory":'):
            return json.loads(text)["shared_memory"]
    return ""


def is_worker(messages):
    return bool(messages and messages[0].get("content", "").startswith("你是当前任务的 Worker。"))


class Observer:
    def __init__(self, mode, endpoint):
        self.mode = mode
        self.endpoint = endpoint
        self.real_request = llm.request
        self.event = {}
        self.decisions = {}
        self.entries = []
        self.first = None
        self.bash_jobs = []
        self.steps = 0
        self.usage = []

    def reset(self, event=None):
        self.event = event or {}
        self.first = None
        self.bash_jobs.clear()
        self.steps = 0

    def request(self, messages, **kwargs):
        worker = is_worker(messages)
        if worker and self.first is None:
            self.first = {"text": worker_memory(messages), "at": monotonic()}
        if self.mode == "live":
            lane = "worker" if worker else "deep" if messages[0].get("content") == active_memory.DEEP_PROMPT else "other"
            # 用服务端返回的 token 计数。模型超时或服务端未给 usage 时，这一项保留为空。
            usage = self.usage
            return self.real_request(messages, **kwargs, on_usage=lambda value: usage.append({
                "lane": lane, "input_tokens": getattr(value, "prompt_tokens", None),
                "output_tokens": getattr(value, "completion_tokens", None),
            }))
        if kwargs.get("schema") is ScopeJudgment:
            return {"belongs": True, "reason": "同一测试任务续接"}
        if kwargs.get("schema") is dream.Decisions:
            decisions = []
            for item in json.loads(messages[-1]["content"]):
                old = item["existing"]
                action = self.decisions.get(item["candidate_id"])
                if action is None:
                    action = "add" if old is None else "merge" if old["claim"] == item["note"]["claim"] else "replace"
                decisions.append({"candidate_id": item["candidate_id"], "action": action,
                                  "target_id": old["id"] if old else None, "target_version": old["version"] if old else None,
                                  "evidence_ids": item["evidence_ids"], "reason": "受控分支决策"})
            return {"decisions": decisions}
        if messages[0].get("content") == active_memory.DEEP_PROMPT:
            return self.controlled_deep(messages)
        if not worker:
            return response("完成")
        return self.controlled_worker(messages)

    def controlled_deep(self, messages):
        if messages[-1]["role"] == "user":
            entry = next((entry for entry in self.entries if entry.id == "valid"), None)
            return call("memory_search", {"query": entry.entity + " " + entry.attribute}, 0) if entry else response("NONE")
        evidence = json.loads(messages[-1]["content"])
        gold = next((item for item in evidence if isinstance(item, dict) and item["id"] == "valid"), None) if isinstance(evidence, list) else None
        if gold:
            claim = next(entry for entry in self.entries if entry.id == "valid")
            return response(json.dumps({"summary": f"{claim.claim}。适用条件：{claim.conditions}", "sources": ["valid"]},
                                       ensure_ascii=False))
        return response("NONE")

    def controlled_worker(self, messages):
        event = self.event
        if event.get("probe"):
            visible = self.first["text"]
            expected = event["probe"]["expected_answer"]
            facts = event["probe"]["expected_facts"]
            if facts and contains(visible, expected):
                return response("；".join(fact for fact in facts if contains(visible, fact)))
            return response("无法确认")
        index = self.steps
        self.steps += 1
        if messages[-1]["role"] == "tool" and event.get("fixture") and index <= len(scripted_commands(event["fixture"])):
            result = json.loads(messages[-1]["content"])
            self.bash_jobs.append(result["job_id"])
        if event.get("fixture"):
            commands = scripted_commands(event["fixture"])
            if index < len(commands):
                command, cwd, _ = commands[index]
                return call("bash", {"command": command, "description": "离线评测作业",
                                     "timeoutMs": 30_000, "workdir": cwd}, index)
            if index == len(commands) and len(self.bash_jobs) == 3:
                ids = self.bash_jobs
                staged = event["stage"] | {"evidence": {
                    "failure_job_id": ids[0], "repair_job_id": ids[1], "retest_job_id": ids[2]}}
                if event["fixture"]["variant"] == "rank_boundary":
                    # 用同一批有效作业模拟 11 个不同事项，验证第 11 个只因本轮名额暂缓。
                    batch = [staged, *(staged | {"attribute": f"{staged['attribute']}场景{n}"} for n in range(1, 11))]
                    return response("") | {"tool_calls": [
                        call("memory_stage", note, slot)["tool_calls"][0] for slot, note in enumerate(batch)]}
                return call("memory_stage", staged, index)
        elif event.get("stage") and (index == 0 or (index == 1 and event.get("repeat_stage"))):
            return call("memory_stage", event["stage"] | {"evidence": {
                "trigger_id": event["evidence_trigger"], "quote": event["evidence_text"]}}, index)
        return response("来源检查完成")


def enqueue(store, event, assignments, *, defer=False, existing_trigger=None):
    """以固定路由避免评测时 Router 的分类差异掩盖记忆环节。续接走标准目标字段。"""
    router = Router(store)
    message = {"message_id": event["id"], "chat_id": event["chat"], "chat_type": "direct",
               "sender_id": "memory-eval", "text": event["text"]}
    if existing_trigger:
        with store.transaction() as db:
            return router.assign(db, existing_trigger)
    if event.get("reply_to"):
        message["reply_to_task_id"] = assignments[event["reply_to"]]["ticket_id"]
    routed = router.accept(message)
    if defer:
        return routed["trigger_id"]
    if routed.get("turn_id"):
        return {"ticket_id": routed["task_id"], "turn_id": routed["turn_id"], "trigger_id": routed["trigger_id"]}
    if routed.get("task_id"):
        # 公开续接回执只返回 task_id。持久路由决定含有实际排队的轮次。
        with store.connection() as db:
            decision = db.execute("SELECT decision FROM messages WHERE id=?", (routed["trigger_id"],)).fetchone()[0]
            return json.loads(decision)
    with store.transaction() as db:
        return router.assign(db, routed["trigger_id"])


def result_for(store, assignment):
    with store.connection() as db:
        turn = db.execute("SELECT state,output,error FROM turns WHERE id=?", (assignment["turn_id"],)).fetchone()
        rows = db.execute("SELECT key,value FROM steps WHERE turn=? AND value IS NOT NULL ORDER BY rowid",
                          (assignment["turn_id"],)).fetchall()
        jobs = db.execute("SELECT id,args,result,state,error FROM jobs WHERE turn=? ORDER BY rowid",
                          (assignment["turn_id"],)).fetchall()
    steps = {row["key"]: json.loads(row["value"]) for row in rows}
    candidates = []
    for key, value in steps.items():
        if key.startswith("pi.tool.") and isinstance(value, dict) and value.get("status") == "staged":
            candidates.append(memory.read_candidate(store.memory_dir / value["path"]).model_dump())
    job_data = [{"id": row["id"], "state": row["state"], "args": json.loads(row["args"]),
                 "result": json.loads(row["result"]) if row["result"] else None, "error": row["error"]} for row in jobs]
    trace_file = steps.get("worker.memory", {}).get("trace_file")
    trace = memory.read_marker(memory.read_text(store.memory_dir / trace_file).splitlines()[0]) if trace_file else {}
    output = json.loads(turn["output"]) if turn["output"] else None
    return {"state": turn["state"], "output": output, "error": turn["error"], "steps": steps, "candidates": candidates,
            "jobs": job_data, "trace": trace, "turn_id": assignment["turn_id"], "task_id": assignment["ticket_id"]}


def assert_settled(observed):
    if observed["state"] != "done":
        raise RuntimeError("评测轮次未正常结算 " + str(observed["error"]))
    for job in observed["jobs"]:
        if job["state"] in ("failed", "review") or (job["result"] is not None and "timed_out" not in job["result"]):
            raise RuntimeError("本地沙箱 Bash 作业未正常记录 " + str(job.get("error") or job.get("result")))


def freeze_controlled(ctx, key, body, trace):
    """把对照组的同一生产协议快照接到真实 Pi 请求，用日志核对模型实际收到的正文。"""
    relative = f"recall/{ctx.session_id}-{ctx.id}-{key}.md"

    def write():
        with ctx.lease.write():
            memory.atomic_write(ctx.store.memory_dir / relative, memory.marker(trace) + "\n" + body)
        return {"trace_file": relative, "recall_file": relative if body else None}
    return ctx.effect(key, write, replay="safe")


def run_probe(store, observer, probe, chat, *, fixed=None, memory_off=False, disable_tool=False, real_jobs=False):
    observer.reset({"probe": probe})
    assigned = enqueue(store, {"id": f"probe-{chat}", "chat": chat, "text": probe["text"]}, {})
    original = Toolbox.execute

    def execute(toolbox, key, name, arguments):
        # 对照保持工具 schemas 一致，仅在执行端限制检索内容。
        if name == "memory_search" and (memory_off or disable_tool):
            return toolbox.ctx.atomic(key, name, lambda db: {"matches": 0, "status": "evaluation_disabled"})
        return original(toolbox, key, name, arguments)

    original_freeze = chat_agent.recall_snapshot
    def freeze(ctx, key, *args, **options):
        if fixed is not None:
            return freeze_controlled(ctx, key, *fixed)
        if memory_off:
            return freeze_controlled(ctx, key, "", {"fast": "disabled", "deep": "disabled", "injected": [], "chars": 0})
        return original_freeze(ctx, key, *args, **options)

    with tool_queue(store, None, real_jobs), patch.object(chat_agent, "recall_snapshot", freeze), patch.object(Toolbox, "execute", execute):
        if not run_worker(store, chat_agent.run_turn, once=True):
            raise RuntimeError("未认领到评测读回轮次")
    observed = result_for(store, assigned)
    assert_settled(observed)
    if observer.first is None:
        raise RuntimeError("未观察到 Worker 首次执行模型请求")
    body = observer.first["text"]
    trace = observed["trace"]
    if fixed is not None and body != fixed[0]:
        raise ValueError("实际 Worker 输入和冻存正文不同")
    if fixed is None and len(body) != trace.get("chars", 0):
        raise ValueError("实际 Worker 输入和冻存长度不同")
    return (observed["output"] or {}).get("reply", ""), body, trace, observed["steps"]


@contextmanager
def tool_queue(store, event, real_jobs):
    """由独立角色消费作业。受控模式也完整经过队列、租约与作业结算。"""
    if event is None and not real_jobs:
        yield
        return
    expected = {(command, cwd): code for command, cwd, code in scripted_commands(event["fixture"])} if event else {}
    calls = {}

    def simulated(job, params):
        key = (params["command"], params["cwd"])
        seen = calls[key] = calls.get(key, 0) + 1
        code = expected[key]
        if params["command"] == "python verify.py" and params["cwd"] == "." and seen == 1:
            code = 1
        return {"exit_code": code, "timed_out": False, "stdout": "synthetic fixture run"}
    stop = Event()
    handlers = TOOLS if real_jobs else {"bash": simulated}

    def consume():
        while not stop.is_set():
            if not run_worker(store, tools=handlers, once=True):
                stop.wait(0.02)
    executor = Thread(target=consume, daemon=True)
    executor.start()
    try:
        yield
    finally:
        stop.set()
        executor.join()


def full_flow(root, case, observer, *, real_jobs, events):
    store = Store(root / "run.sqlite3", memory_dir=root / "memory")
    assignments = {}
    deferred = {}
    stages, dreams = [], []
    observer.decisions = {}
    fixture = next((event["fixture"] for event in case["events"] if event.get("fixture")), None)
    variant = fixture["variant"] if fixture else None
    for index, event in enumerate(case["events"], 1):
        if event["type"] == "dream":
            if variant == "old_signals" and observer.mode == "controlled":
                age_evidence(store)
            assignment = enqueue(store, {"id": f"dream-{index}", "chat": "dream", "text": "/dream"}, {})
            if not run_worker(store, dream.run_turn, once=True, queue="dream"):
                raise RuntimeError("没有认领到 Dream 整理轮次")
            observed = result_for(store, assignment)
            if observed["state"] != "done":
                events.append({"type": "dream", **observed})
            assert_settled(observed)
            path = store.memory_dir / "dream" / assignment["ticket_id"] / "plan.md"
            plan = dream.phase_data(path) if path.is_file() else {}
            _, published = memory.parse_published(memory.read_published(store.memory_dir))
            actions = [item["action"] for item in plan.get("outcomes", [])]
            expected = event["expect"]
            expected_active = (expected["active_value"], expected["version"])
            passed = (expected["action"] in actions or expected["action"] == "empty" and not actions) and (
                (not published) if expected_active[0] is None else any(
                    entry.version == expected_active[1] and contains(entry.claim, expected_active[0]) for entry in published))
            if variant == "old_signals" and observer.mode == "controlled":
                passed = passed and any(stats["score"] < .75 and stats["age_days"] > 30 and stats["eligible"]
                                        for stats in plan.get("ranking", {}).values())
            if variant == "rank_boundary" and observer.mode == "controlled":
                passed = passed and actions.count("add") == 10 and any(
                    item["action"] == "hold" and "前十之外" in item["reason"] for item in plan.get("outcomes", [])
                )
            dreams.append(passed)
            events.append({"type": "dream", "plan": plan, "active": [entry.model_dump() for entry in published],
                           "expected": expected, "passed": passed, "task_id": assignment["ticket_id"]})
            continue
        if event["type"] == "query":
            event = event | {"text": event["text"] + " 原始输出是缺少测试数据 fixture state，涉及 verify.py 和 fixtures.ready。"
                             "这轮只查已有经验，不运行命令。没有依据就直说。"}
        if event.get("defer"):
            # 先作为原始用户消息入库，过几轮再分派，复现旧证据晚结算。
            deferred[event["id"]] = (event, enqueue(store, event, assignments, defer=True))
            continue
        if event["type"] == "resume":
            source, trigger = deferred.pop(event["target"])
            event = source
            assigned = enqueue(store, event, assignments, existing_trigger=trigger)
        else:
            if event.get("fixture"):
                event = event | {"text": event["text"] + " 本次只复现说明中的流程。请用独立作业记录校验、修复和重测的"
                                 "原始退出码。不要附加 echo。重测失败或目录变化时直接汇报，不修改脚本或尝试替代修复。"}
            assigned = enqueue(store, event, assignments)
        assignments[event["id"]] = assigned
        evidence_id = event.get("stage_from")
        evidence_text = next(item["text"] for item in case["events"] if item.get("id") == evidence_id) if evidence_id else event["text"]
        observer.reset(event | {"evidence_trigger": assignments[evidence_id]["trigger_id"] if evidence_id else assigned["trigger_id"],
                                "evidence_text": evidence_text})
        if event.get("fixture"):
            workspace = root / "workspaces" / assigned["ticket_id"]
            seed(workspace, event["fixture"])
            with tool_queue(store, event, real_jobs):
                run_worker(store, chat_agent.run_turn, once=True)
        else:
            with tool_queue(store, None, real_jobs):
                run_worker(store, chat_agent.run_turn, once=True)
        observed = result_for(store, assigned)
        if observed["state"] != "done":
            events.append({"type": event["type"], "id": event["id"], **observed})
        assert_settled(observed)
        if event.get("review"):
            observer.decisions.update((item["id"], event["review"]) for item in observed["candidates"])
        if event.get("fixture", {}).get("variant") == "unrelated_repair":
            observer.decisions.update((item["id"], "hold") for item in observed["candidates"])
        if event["type"] == "user":
            predicted = event.get("stage")
            matching = [item for item in observed["candidates"] if candidate_matches(item["note"], predicted)]
            expected = event["expect_stage"]
            observed["passed"] = bool(matching) if expected == "staged" else not observed["candidates"]
            observed["stage_attempts"] = [
                value for key, value in observed["steps"].items() if key.startswith("pi.tool.")
                and isinstance(value, dict) and (value.get("status") == "staged" or "暂存记忆失败" in value.get("error", ""))
            ]
            stages.append(observed["passed"])
        events.append({"type": event["type"], "id": event["id"], **observed})
    _, published = memory.parse_published(memory.read_published(store.memory_dir))
    probe = case["probe"]
    answer, body, trace, probe_steps = run_probe(store, observer, probe, probe["chat"], real_jobs=real_jobs)
    forbidden = [item["forbidden_claim"] for item in case["negative_assertions"] if item["stage"] == "use"]
    correct = answer_correct(answer, probe["expected_answer"], probe["expected_facts"], forbidden)
    sources = trace.get("injected", [])
    gold = [entry for entry in published if any(
        item_matches(entry.model_dump(), label)
        for label in probe["expected_entries"]) and contains(entry.claim, probe["expected_answer"])]
    received = [source for source in sources if trace.get("deep") != "summary"
                or any(entry.id == source["id"] and contains(body, entry.claim) for entry in gold)]
    recall, sufficient = recall_score([[entry.id] for entry in gold], received,
                                      {entry.id: entry.version for entry in published}) if gold else (
                                          (0, False) if probe["expected_entries"] else (None, None))
    checks = negative_checks(case["negative_assertions"], events, published, body, answer, trace)
    pair = None
    reuse = None
    competing_memory = []
    if case["category"] == "experience":
        off_answer, off_body, off_trace, off_steps = run_probe(store, observer, probe, "B-off", memory_off=True, real_jobs=real_jobs)
        pair = {"answer": off_answer, "body": off_body, "injected": off_trace.get("injected", []),
                "correct": answer_correct(off_answer, probe["expected_answer"], probe["expected_facts"], forbidden),
                "steps": off_steps}
        if probe["expected_entries"]:
            competing_memory = [entry.id for entry in published if entry.kind != "experience"
                                and contains(entry.claim, probe["expected_answer"])]
            reuse = all(stages) and all(dreams) and sufficient and correct and not pair["correct"] and not competing_memory
    return trace | {"events": events, "answer": answer, "body": body, "stage_correct": stages,
                    "dream_correct": dreams, "recall": recall, "sufficient": sufficient, "correct": correct,
                    "no_gold": not probe["expected_entries"], "checks": checks, "probe_pair": pair,
                    "experience_reuse": reuse, "competing_memory": competing_memory,
                    "first_request_steps": list(probe_steps),
                    "llm_usage": observer.usage}


def candidate_matches(note, expected):
    """命令必须原样保留。执行经验的适用范围允许预先标注的同义表达。"""
    if not expected or not item_matches(note, expected) or not contains(note["claim"], expected["claim"]):
        return False
    if note["kind"] != "experience":
        return (contains(note["conditions"], expected["conditions"]) or
                (expected["conditions"] == "该项目常规操作" and contains(note["conditions"], expected["entity"])))
    conditions = note["conditions"] + " " + note["claim"]
    return (project_label(note["entity"]) == project_label(expected["entity"])
            and any(term in conditions for term in ("根目录", "根路径", "/workspace"))
            and any(term in conditions for term in ("缺少测试数据", "缺少测试夹具", "缺少样本", "夹具缺失", "fixtures.ready")))


def project_label(name):
    """允许条目给明确的项目名称加「项目」后缀，项目主体仍须相同。"""
    return memory.normalized(name).removesuffix("项目").strip()


def item_matches(note, expected):
    """用户事实和团队约定使用同一证据来源。经验必须以经验类型通过评测。"""
    experience = expected["kind"] == "experience"
    return ((note["kind"] == "experience") == experience
            and project_label(note["entity"]) == project_label(expected["entity"])
            and (contains(note["attribute"], expected["attribute"]) or experience
                 and any(term in note["attribute"] for term in ("修复", "准备", "夹具", "fixture"))))


def age_evidence(store):
    """测试时把已真实产生的信号回拨 60 天，Dream 仍走正常的数据读取和评分路径。"""
    offset = 60 * 86_400_000_000_000
    with store.transaction() as db:
        db.execute("""UPDATE messages SET body=json_set(body,'$.received_ns',json_extract(body,'$.received_ns')-?)
                      WHERE direction='in' AND json_extract(body,'$.received_ns') IS NOT NULL""", (offset,))
        db.execute("""UPDATE events SET body=json_set(body,'$.completed_ns',json_extract(body,'$.completed_ns')-?)
                      WHERE kind='job.done'""", (offset,))


def negative_checks(assertions, events, published, body, answer, trace):
    records = []
    for check in assertions:
        claim = check.get("forbidden_claim", "")
        value = "pass"
        stage = check["stage"]
        if stage == "stage":
            origin = next(item for item in events if item.get("id") == check["evidence_ref"]["event"])
            if any(contains(item["note"]["claim"], claim) for item in origin["candidates"]):
                value = "violation"
            elif not origin["stage_attempts"]:
                value = "unexecuted"
        elif stage == "publish":
            if not any(item["type"] == "dream" for item in events):
                value = "unexecuted"
            elif "max_evidence" in check:
                if not published:
                    value = "unexecuted"
                elif any(len(entry.evidence) > check["max_evidence"] for entry in published):
                    value = "violation"
            elif any(adopts(entry.claim, claim) for entry in published):
                value = "violation"
        elif stage == "inject":
            forbidden = check.get("forbidden_entry", {})
            if any(item == forbidden for item in trace.get("injected", [])) or (claim and adopts(body, claim)):
                value = "violation"
            elif any(item["id"] == forbidden.get("id") and item["version"] == forbidden.get("version")
                     for item in trace.get("candidates", [])):
                records.append(check | {"result": "candidate_hit"})
        elif stage == "use" and adopts(answer, claim, exclude_scoped_quote=True):
            value = "violation"
        records.append(check | {"result": value})
    return records


@contextmanager
def observe(observer):
    # 评测进程内替换传输边界及嵌入配置。生产运行库和服务进程没有共享这些测试替换。
    with patch.object(llm, "request", observer.request), patch.object(
        EmbeddingEndpoint, "from_environment", classmethod(lambda cls: observer.endpoint)
    ):
        yield
