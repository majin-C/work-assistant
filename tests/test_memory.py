"""用真实任务队列和文件检查跨任务记忆，外部服务由测试替身驱动。"""

import json
import time
import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from superagent_runtime import Store, chat_agent, dream, dream_history, dream_ranking, llm, memory, run_worker
from superagent_runtime.agent_tools import ScopeJudgment, Toolbox
from superagent_runtime.api import create_app
from superagent_runtime.feishu import FeishuGateway
from superagent_runtime.memory_retrieval import EmbeddingEndpoint
from superagent_runtime.router import Router
from superagent_runtime.runtime import Lease, Turn, finish_turn


class PowerLoss(BaseException):
    """绕开普通轮次失败处理，模拟落盘后、SQLite 检查点提交前进程退出。"""


@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"])
def test_published_memory_preserves_multiline_unicode_evidence(separator):
    """证据引用原文可能带 Unicode 分隔符。再次载入时须保留完整正文和来源。"""
    original = memory.Entry(id="a", version=2, observed=5, kind="team_convention",
                            entity="项目", attribute="约定", claim="保存结果", conditions="验收时",
                            evidence=[{"quote": "原文" + separator + "第二段"}])
    document = memory.published_text([original], "publication")
    assert memory.parse_published(document.replace("\n", "\r\n")) == ("publication", [original])


@pytest.fixture
def configured_embedding(monkeypatch):
    """端到端文件测试固定返回单位向量，真实同义检索质量由独立评测验证。"""
    endpoint = EmbeddingEndpoint("http://localhost/v1", "controlled", 0.9)
    monkeypatch.setattr(EmbeddingEndpoint, "from_environment", classmethod(lambda cls: endpoint))
    monkeypatch.setattr(EmbeddingEndpoint, "embed", lambda self, texts, timeout: [(1.0,)] * len(texts))


def submit(store, name, text, *, chat="room", sender="author"):
    router = Router(store)
    result = router.accept({"message_id": name, "chat_type": "direct", "chat_id": chat,
                            "sender_id": sender, "text": text})
    return router, result


def worker_task(store, name, text, **kwargs):
    router, result = submit(store, name, text, **kwargs)
    with store.transaction() as db:
        assigned = router.assign(db, result["trigger_id"])
    return assigned


def claim(store, queue="worker"):
    row = store.claim("turns", 30, queue=queue)
    assert row
    return Turn(Lease(store, "turns", row, 30))


def expire(ctx):
    with ctx.store.transaction() as db:
        db.execute("UPDATE turns SET until=0 WHERE id=?", (ctx.id,))


def note(trigger, claim_text):
    return {"kind": "team_convention", "entity": "示例项目", "attribute": "测试入口",
            "claim": claim_text, "conditions": "该项目的常规验证", "keywords": ["单元测试"],
            "evidence": {"trigger_id": trigger, "quote": claim_text}}


def tool(name, arguments):
    return {"role": "assistant", "content": "", "tool_calls": [{"id": f"call-{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}]}


def approve(messages, **options):
    """模拟模型返回受约束的决定，实际目标和证据校验仍由 Dream 完成。"""
    assert options["schema"] is dream.Decisions
    decisions = []
    for item in json.loads(messages[-1]["content"]):
        old = item["existing"]
        action = "add" if old is None else "merge" if old["claim"] == item["note"]["claim"] else "replace"
        decisions.append({"candidate_id": item["candidate_id"], "action": action,
                          "target_id": old["id"] if old else None, "target_version": old["version"] if old else None,
                          "evidence_ids": item["evidence_ids"], "reason": "测试模型接受有据可查的规则"})
    return {"decisions": decisions}


def stage(ctx, data, key="test.stage"):
    result = Toolbox(ctx, "worker").execute(key, "memory_stage", json.dumps(data, ensure_ascii=False))
    assert result["status"] == "staged", result
    return ctx.store.memory_dir / result["path"]


def reinforce(store, texts=None):
    """通过独立用户请求和真实检索工具积累信号，让执行经验达到 Deep 的生产门槛。"""
    for text in texts if texts is not None else [
        f"示例项目 单元测试 测试入口 测试失败处理 {topic}" for topic in ("在哪执行", "怎么重测", "帮我排查", "如何验证")
    ]:
        assigned = worker_task(store, uuid.uuid4().hex, text, chat="queries")
        ctx = claim(store)
        assert ctx.id == assigned["turn_id"]
        Toolbox(ctx, "worker").execute("search", "memory_search", json.dumps({"query": text}))
        finish_turn(ctx, {"reply": "检索完毕"})


def experience_args(ctx, *, same_directory=True):
    """通过作业队列生成失败、修复、重测三份原始证据。只替换实际执行命令的外部工具。"""
    job_ids = []
    for index, (command, cwd, code) in enumerate((
        ("test-project", ".", 1), ("repair-project", ".", 0),
        ("test-project", "." if same_directory else "different", 0),
    )):
        job = ctx.start_job(f"job-{index}", "bash", {"command": command, "cwd": cwd})
        job_ids.append(job["job_id"])
        assert run_worker(ctx.store, tools={"bash": lambda *args: {"exit_code": code, "timed_out": False}}, once=True)
    return {"kind": "experience", "entity": "示例项目", "attribute": "测试失败处理",
            "claim": "测试找不到项目时先执行 repair-project", "conditions": "项目根目录",
            "evidence": dict(zip(("failure_job_id", "repair_job_id", "retest_job_id"), job_ids))}


def test_dashboard_memory_manual_publish_and_dream_queue(tmp_path):
    """使用真实来源轮次验证零信号发布、陈旧的预览、重复提交和 Dream 结果。"""
    store = Store(tmp_path / "db", memory_dir=tmp_path / "mem")
    worker_task(store, "job", "测试并记录修复")
    ctx = claim(store)
    candidate = stage(ctx, experience_args(ctx))
    prefix = "/api/dashboard/memory"
    path = f"{prefix}/candidates/{candidate.stem}"
    with TestClient(create_app(store), base_url="http://127.0.0.1:8000") as client:
        assert client.get(f"{path}/preview").status_code == 409
        finish_turn(ctx, {"reply": "暂存完成"})
        assert client.get(prefix).json()["candidates"][0]["settled"]
        preview = client.get(f"{path}/preview").json()
        assert preview["action"] == "add"
        assert preview["before"] is None
        assert isinstance(preview["after"]["observed"], str)  # 浏览器回传纳秒证据时不能损失精度。
        assert not (store.memory_dir / "MEMORY.md").exists()
        assert client.post(f"{path}/publish", json=preview, headers={"Origin": "https://example.org"}).status_code == 403
        assert client.post(f"{path}/publish", json=preview | {"revision": "stale"}).status_code == 409
        for _ in range(2):
            assert client.post(f"{path}/publish", json=preview).json()["status"] == "published"
        overview = client.get(prefix).json()
        assert overview["entries"] == [preview["after"] | {"observed": int(preview["after"]["observed"])}]
        assert not overview["candidates"]
        assert not candidate.exists()
        assert (store.memory_dir / "manual" / candidate.stem / candidate.name).is_file()

        # 真实调度会结算空候选运行。二次点击返回同一个已入队轮次。
        active = client.post(f"{prefix}/dream", json={}).json()
        assert client.post(f"{prefix}/dream", json={}).json() == active
        assert run_worker(store, dream.run_turn, queue="dream", once=True)
        result = client.get(prefix).json()
        assert result["active"] is None
        assert result["last"]["turn"] == active["turn"]
        assert result["last"]["completed_ms"] > 0


def test_worker_stages_then_dream_publishes_for_another_chats_task(tmp_path, monkeypatch, configured_embedding):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    claim_text = "单元测试固定使用 python -m pytest -q"
    first = worker_task(store, "initial", f"请长期记住示例项目约定：{claim_text}")
    snapshots = []

    def model(messages, **options):
        if options.get("schema"):
            return approve(messages, **options)
        payload = json.loads(messages[-1]["content"])
        if messages[-1]["role"] == "tool":
            if payload.get("status") == "staged":
                assert (store.memory_dir / payload["path"]).is_file()
                assert not (store.memory_dir / "MEMORY.md").exists()
            else:
                assert claim_text in payload["shared_memory"]
            return {"role": "assistant", "content": "处理完成"}
        if payload["ticket_id"] == first["ticket_id"]:
            return tool("memory_stage", note(first["trigger_id"], claim_text))
        recalled = [json.loads(item["content"])["shared_memory"] for item in messages if item["role"] == "user"
                    and item["content"].startswith('{"shared_memory":')]
        snapshots.append(recalled)
        if recalled:
            return tool("memory_search", {"query": "示例项目单元测试"})
        return {"role": "assistant", "content": "已处理其他任务"}

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, chat_agent.run_turn, once=True)
    # 本句是暂存参数独有的适用条件。原用户消息可入库，结构化记忆提议仅以文件重放。
    with store.connection() as db:
        assert all("该项目的常规验证" not in str(tuple(row)) for row in db.execute(
            "SELECT spec,value FROM steps WHERE turn=?", (first["turn_id"],)))
        assert "该项目的常规验证" not in db.execute("SELECT messages FROM agent_contexts WHERE sid=?",
                                          (first["ticket_id"],)).fetchone()[0]
    worker_task(store, "not-yet", "示例项目单元测试", chat="another", sender="other")
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert snapshots == [[]]
    router, request = submit(store, "manual", "/dream")
    _, duplicate = submit(store, "manual", "/dream")
    assert duplicate == request
    assert store.claim("turns", 30, queue="worker") is None
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    assert not run_worker(store, dream.run_turn, queue="dream", once=True)
    snapshot = store.task_snapshot(router.conversation("direct", "room"), request["task_id"])
    assert "新增 1 条" in snapshot["last_result"]["reply"]
    plan = dream.phase_data(store.memory_dir / "dream" / request["task_id"] / "plan.md")
    ranked, = plan["ranking"].values()
    # 第一次 Dream 收到一份用户原话和一次查询命中，仍能发布给其他会话。
    assert ranked["source"] == "user" and ranked["queries"] == 1 and ranked["signals"] == 2
    assert ranked["score"] < .75 and ranked["eligible"]

    last = worker_task(store, "later", "示例项目单元测试", chat="another", sender="other")
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert claim_text in snapshots[-1][0]
    with store.connection() as db:
        records = db.execute("SELECT spec,value FROM steps WHERE turn=? AND key IN ('worker.memory','pi.tool.0.0')",
                             (last["turn_id"],)).fetchall()
        assert len(records) == 2
        for record in records:
            assert claim_text not in record["spec"] + record["value"]
            assert (store.memory_dir / json.loads(record["value"])["recall_file"]).is_file()


def test_daily_schedule_and_manual_dreams_share_one_serial_queue(tmp_path):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    assert dream.schedule_daily(store, datetime(2026, 12, 2, 2, 59)) is None
    daily = dream.schedule_daily(store, datetime(2026, 12, 2, 17))
    assert daily
    assert dream.schedule_daily(Store(store.path, memory_dir=store.memory_dir), datetime(2026, 12, 2, 18)) is None
    _, manual = submit(store, "manual", "/dream")
    active = claim(store, "dream")
    assert active.id == daily
    assert store.claim("turns", 30, queue="dream") is None
    assert store.claim("turns", 30, queue="worker") is None
    finish_turn(active, dream.run_turn(active))
    assert claim(store, "dream").id == manual["turn_id"]
    assert dream.schedule_daily(store, datetime(2026, 12, 3, 3))


def test_deep_experience_gates_manual_sweeps_and_deduplicates_user_queries(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    worker_task(store, "experience", "验证示例项目的测试修复")
    ctx = claim(store)
    candidate = stage(ctx, experience_args(ctx))
    finish_turn(ctx, {"reply": "已暂存"})
    # 只命中实体词，保证即使不同查询数后来达标，经验的实际得分仍低于旧的最低分。
    query = "示例项目之前的处理方式是什么"
    reinforce(store, [query] * 5)

    def inspect(name):
        _, job = submit(store, name, "/dream")
        assert run_worker(store, dream.run_turn, queue="dream", once=True)
        directory = store.memory_dir / "dream" / job["task_id"]
        assert (directory / "light.md").is_file() and (directory / "rem.md").is_file()
        return memory.read_marker(memory.read_text(directory / "plan.md").splitlines()[1])

    # 同一问题的多次真实请求只提供一个不同查询；手动重复整理不应强化其分数。
    monkeypatch.setattr(llm, "request", lambda *a, **kw: pytest.fail("门槛前不应调用模型"))
    for name in ("first-sweep", "second-sweep"):
        row = inspect(name)["ranking"][candidate.stem]
        assert row["source"] == "experience" and row["queries"] == 1 and row["signals"] == 6 and not row["eligible"]
    assert candidate.exists() and not (store.memory_dir / "MEMORY.md").exists()
    reinforce(store, [query + "，CI 怎么跑", query + "，本机怎么跑"])
    monkeypatch.setattr(llm, "request", approve)
    final = inspect("eligible")
    scored = final["ranking"][candidate.stem]
    assert scored["queries"] == 3 and scored["score"] < .75 and scored["eligible"]
    assert final["outcomes"][0]["action"] == "add" and not candidate.exists()


def test_dream_can_publish_a_user_fact_older_than_thirty_days_without_queries(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    text = "示例项目的配置文件固定为 pyproject.toml"
    source = worker_task(store, "fact", text)
    # 模拟历史用户原话，保留真实的任务归属。即使所有四项数值都不达标，也应复核一次。
    with store.transaction() as db:
        db.execute("UPDATE messages SET body=json_set(body,'$.received_ns',?) WHERE id=?",
                   (time.time_ns() - 31 * 86_400_000_000_000, source["trigger_id"]))
    ctx = claim(store)
    candidate = stage(ctx, {**note(source["trigger_id"], text), "kind": "project_fact", "attribute": "配置文件"})
    finish_turn(ctx, {"reply": "已暂存"})

    monkeypatch.setattr(llm, "request", approve)
    _, job = submit(store, "manual", "/dream")
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    plan = dream.phase_data(store.memory_dir / "dream" / job["task_id"] / "plan.md")
    row = plan["ranking"][candidate.stem]
    assert row["source"] == "user" and row["score"] < .75 and row["age_days"] > 30
    assert row["signals"] == 1 and row["queries"] == 0 and row["eligible"]
    assert plan["outcomes"][0]["action"] == "add"
    assert text in memory.read_published(store.memory_dir)


def test_review_targets_current_version_and_semantic_merge_keeps_both_sources(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    for i, text in enumerate(("测试运行 pytest", "运行测试时使用 pytest", "测试现在使用 tox")):
        source = worker_task(store, f"source-{i}", text)
        ctx = claim(store)
        stage(ctx, note(source["trigger_id"], text))
        finish_turn(ctx, {"reply": "已暂存"})
    targets = []

    def review(messages, **options):
        item, = json.loads(messages[-1]["content"])
        old = item["existing"]
        targets.append(old["version"] if old else None)
        result = approve(messages, **options)
        if old:
            # 一个同义表述和一个与目标冲突的 add。程序只能执行得到批准的操作。
            result["decisions"][0]["action"] = "merge" if "pytest" in item["note"]["claim"] else "add"
        return result

    monkeypatch.setattr(llm, "request", review)
    submit(store, "manual", "/dream")
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    _, entries = memory.parse_published(memory.read_published(store.memory_dir))
    assert targets == [None, 1, 2]
    entry, = entries
    assert entry.version == len(entry.evidence) == 2 and entry.claim == "测试运行 pytest"
    assert len(list((store.memory_dir / "candidates").glob("*.md"))) == 1


def test_same_evidence_only_occupies_one_promotion_slot(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    source = worker_task(store, "rule", "测试入口是 pytest")
    ctx = claim(store)
    data = note(source["trigger_id"], "测试入口是 pytest")
    original = stage(ctx, data)
    repeated = stage(ctx, data, "test.stage.second")
    finish_turn(ctx, {"reply": "已记录"})
    seen = []

    def review(messages, **options):
        seen.extend(item["candidate_id"] for item in json.loads(messages[-1]["content"]))
        return approve(messages, **options)

    monkeypatch.setattr(llm, "request", review)
    _, job = submit(store, "manual", "/dream")
    active = claim(store, "dream")
    result = dream.run_turn(active)
    finish_turn(active, result)
    directory = store.memory_dir / "dream" / job["task_id"]
    assert seen == [original.stem] and result["counts"]["duplicate"] == result["counts"]["add"] == 1
    assert {p.stem for p in (directory / "candidates").glob("*.md")} == {original.stem, repeated.stem}
    # 审计记录仍能单独定位两个提交；重复项没有产生新的证据、主题、版本或模型调用。
    group, = dream.phase_data(directory / "light.md")["groups"]
    assert len(group["sources"]) == 1 and group["signals"] == 1
    assert dream.phase_data(directory / "rem.md")["themes"] == {}
    entry, = memory.parse_published(memory.read_published(store.memory_dir))[1]
    assert entry.version == len(entry.evidence) == 1


def test_deep_uses_freshness_in_score_and_limits_experiences_to_top_ten():
    day = 86_400_000_000_000
    now = 100 * day
    common = {"duplicates": {}, "sources": [["source"]], "tags": ["a", "b", "c"], "signals": 6,
              "queries": 4, "latest": now, "days": 1, "span": 0, "relevance": 1}
    groups = [dict(common, ids=[f"recent-{i:02}"]) for i in range(12)]
    # 两条旧经验有相同的年龄。证据充分的一条排进前十，另一条虽然信号达标，但排名在名额之外。
    groups.extend([dict(common, ids=["strong-old"], latest=now - 31 * day, sources=[["a"], ["b"], ["c"]],
                        tags=list("abcdef"), queries=5, signals=20),
                   dict(common, ids=["ordinary-old"], latest=now - 31 * day),
                   dict(common, ids=["weak"], relevance=0),
                   dict(common, ids=["half-life"], latest=now - 14 * day)])
    # 两类候选同时出现时，用户来源不因低分或批量而被暂缓，也不占用经验的前十名额。
    user_ids = {f"user-{i:02}" for i in range(12)}
    groups.extend(dict(common, ids=[cid], latest=now - 31 * day, signals=1, queries=0) for cid in user_ids)
    scores, selected = dream_ranking.rank_candidates(groups, {}, now, user_ids=user_ids)
    assert selected == user_ids | {"strong-old"} | {f"recent-{i:02}" for i in range(9)}
    assert scores["strong-old"]["score"] >= .75 and scores["strong-old"]["eligible"]
    assert scores["ordinary-old"]["score"] < .75 and scores["ordinary-old"]["eligible"]
    assert scores["weak"]["score"] < .75 and scores["weak"]["eligible"]
    assert scores["half-life"]["components"]["recency"] == pytest.approx(.5)


def test_full_published_file_holds_candidate_and_keeps_existing_evidence(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    previous = uuid.uuid4().hex
    entry = memory.Entry(kind="project_fact", entity="其他项目", attribute="配置", conditions="开发环境",
                         claim="运行前同步配置", keywords=[], id="configuration", version=1, observed=1, evidence=[])
    # 用格式正确的证据引用填满正式文件，检验预算按实际序列化长度计算，也覆盖隐藏的元数据。
    while len(memory.published_text([entry], previous)) < 9850:
        entry.evidence.append({"task_id": uuid.uuid4().hex, "trigger_id": uuid.uuid4().hex})
    before = memory.published_text([entry], previous)
    assert len(before) < 10_000
    memory.atomic_write(store.memory_dir / "MEMORY.md", before)
    source = worker_task(store, "rule", "示例项目使用 pytest")
    ctx = claim(store)
    candidate = stage(ctx, note(source["trigger_id"], "示例项目使用 pytest"))
    finish_turn(ctx, {"reply": "已暂存"})
    monkeypatch.setattr(llm, "request", approve)
    _, job = submit(store, "manual", "/dream")
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    plan = dream.phase_data(store.memory_dir / "dream" / job["task_id"] / "plan.md")
    assert plan["outcomes"][0]["action"] == "hold" and "10,000" in plan["outcomes"][0]["reason"]
    assert memory.read_published(store.memory_dir) == before and candidate.exists()


def test_new_database_can_correct_a_published_entry_while_old_dream_recovers(tmp_path, monkeypatch):
    root = tmp_path / "memory"
    first = Store(tmp_path / "old.db", memory_dir=root)
    second = Store(tmp_path / "new.db", memory_dir=root)
    # 人为拉大第一个库的消息序号。新的数据库从 1 开始，时间顺序仍应允许明确更正。
    for index in range(8):
        submit(first, f"padding-{index}", "普通请求")
    monkeypatch.setattr(llm, "request", approve)
    original_write = memory.atomic_write

    def crash_after_replace(path, content):
        original_write(path, content)
        if path.name == "MEMORY.md":
            raise PowerLoss()

    for store, text in ((first, "测试入口用旧命令"), (second, "明确更正测试入口，使用新命令")):
        source = worker_task(store, "fact", text)
        ctx = claim(store)
        stage(ctx, note(source["trigger_id"], text))
        finish_turn(ctx, {"reply": "暂存完成"})
        submit(store, "dream", "/dream")
        if store is first:
            # 模拟操作系统完成替换、第一份数据库尚未记下发布状态。第二份数据库随后能独立发布。
            interrupted = claim(first, "dream")
            monkeypatch.setattr(memory, "atomic_write", crash_after_replace)
            with pytest.raises(PowerLoss):
                dream.run_turn(interrupted)
            monkeypatch.setattr(memory, "atomic_write", original_write)
        else:
            assert run_worker(store, dream.run_turn, queue="dream", once=True)
    _, entries = memory.parse_published(memory.read_published(root))
    assert len(entries) == 1 and entries[0].version == 2 and entries[0].claim == "明确更正测试入口，使用新命令"
    newer = memory.read_published(root)
    assert (root / "dream" / interrupted.session_id / "published.md").is_file()
    expire(interrupted)
    assert run_worker(first, dream.run_turn, queue="dream", once=True)
    assert memory.read_published(root) == newer
    assert not list((root / "candidates").glob("*.md"))


@pytest.mark.parametrize("text", ["@_bot /dream", "/dream @_bot"])
def test_feishu_dream_command_delivers_to_the_initiating_chat(tmp_path, text):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    sent = []

    def reply(message_id, text, request_id):
        sent.append((message_id, text))
        return f"sent-{request_id}"

    gateway = FeishuGateway(store, SimpleNamespace(bot_id="bot", reply=reply))
    gateway.receive({"sender": {"sender_type": "user", "sender_id": {"open_id": "human"}}, "message": {
        "message_id": "platform-message", "chat_id": "group", "chat_type": "group", "message_type": "text",
        "create_time": "1795708800000", "content": json.dumps({"text": text}),
        "mentions": [{"key": "@_bot", "name": "SuperAgent", "id": {"open_id": "bot"}}],
    }})
    assert gateway.route_one()
    assert not run_worker(store, chat_agent.run_turn, once=True)
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    while gateway.deliver_one():
        pass
    # Dream 是专门命令，确认收件后直接发送整理结果，不走 Worker 开启回执。
    assert sent[0] == ("platform-message", "消息已接收")
    assert len(sent) == 2 and sent[1][0] == "platform-message" and "新增 0 条" in sent[1][1]


def test_recall_keeps_the_original_snapshot_after_a_new_publication(tmp_path, monkeypatch, configured_embedding):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    official = store.memory_dir / "MEMORY.md"

    def version(claim_text, revision):
        entry = memory.Entry(kind="project_fact", entity="示例项目", attribute="测试入口",
                             conditions="常规验证", claim=claim_text, keywords=[], id="test-entry",
                             version=revision, observed=revision, evidence=[])
        memory.atomic_write(official, memory.published_text([entry], f"dream-{revision}"))

    seen = []

    def model(messages, **options):
        seen.append(json.loads(messages[1]["content"])["shared_memory"])
        if len(seen) == 1:
            # 首次模型请求送达时，快照已写完；模拟这个进程在模型检查点提交前退出。
            raise PowerLoss()
        return {"role": "assistant", "content": "完成"}

    monkeypatch.setattr(llm, "request", model)
    version("第一版做法", 1)
    worker_task(store, "old-turn", "示例项目测试入口")
    ctx = claim(store)
    with pytest.raises(PowerLoss):
        chat_agent.run_turn(ctx)
    version("第二版做法", 2)
    expire(ctx)
    assert run_worker(store, chat_agent.run_turn, once=True)
    worker_task(store, "new-turn", "示例项目测试入口")
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert seen[0] == seen[1] and "第一版做法" in seen[1]
    assert "第二版做法" in seen[2]


def test_automatic_recall_runs_on_user_continuations_and_skips_internal_turns(tmp_path, monkeypatch, configured_embedding):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    assigned = worker_task(store, "first", "示例项目测试入口")
    seen = []

    def model(messages, **options):
        if options.get("schema") is ScopeJudgment:
            return {"belongs": True, "reason": "仍在同一个项目"}
        seen.append(next((json.loads(item["content"])["shared_memory"] for item in messages
                          if item["content"].startswith('{"shared_memory":')), ""))
        return {"role": "assistant", "content": "完成"}

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, chat_agent.run_turn, once=True)
    ctx_entry = memory.Entry(kind="project_fact", entity="示例项目", attribute="测试入口",
                             conditions="日常验证", claim="执行 make smoke", id="published",
                             version=1, observed=1, keywords=[], evidence=[])
    memory.atomic_write(store.memory_dir / "MEMORY.md", memory.published_text([ctx_entry], "dream-new"))
    router = Router(store)
    router.accept({"message_id": "continued", "chat_type": "direct", "chat_id": "room",
                   "sender_id": "author", "text": "再检查这项工作", "reply_to_task_id": assigned["ticket_id"]})
    assert run_worker(store, chat_agent.run_turn, once=True)
    with store.transaction() as db:
        prompt = json.loads(db.execute("SELECT prompt FROM turns WHERE id=?", (assigned["turn_id"],)).fetchone()[0])
        body = prompt | {"context_only": True, "trigger_id": None}
        internal_turn = store.new_turn(db, assigned["ticket_id"], body)
        job_turn = store.new_turn(db, assigned["ticket_id"], prompt | {
            "trigger_id": None, "job_notification": {"job_id": "not-yet-reported"}})
    assert run_worker(store, chat_agent.run_turn, once=True)
    assert run_worker(store, chat_agent.run_turn, once=True)
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM steps WHERE turn IN (?,?) AND key='worker.memory'",
                          (internal_turn, job_turn)).fetchone()[0] == 0
    assert not seen[0] and "make smoke" in seen[1] and seen[2:] == ["", ""]


@pytest.mark.parametrize("stated_by_user", [False, True])
def test_job_recipe_cannot_be_promoted_as_a_user_source_without_original_support(tmp_path, stated_by_user):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    recipe = "python prepare.py --profile qx41"
    text = f"请长期记住 {recipe}" if stated_by_user else "请排查项目为什么缺少样本"
    assigned = worker_task(store, "source", text)
    ctx = claim(store)
    ctx.start_job("repair", "bash", {"command": f"cd /workspace && {recipe}; echo done", "cwd": "."})
    assert run_worker(store, tools={"bash": lambda *args: {"exit_code": 0, "timed_out": False}}, once=True)
    candidate = note(assigned["trigger_id"], recipe)
    candidate["evidence"]["quote"] = text
    result = Toolbox(ctx, "worker").execute("stage", "memory_stage", json.dumps(candidate))
    assert (result.get("status") == "staged") is stated_by_user
    if not stated_by_user:
        assert "验证过的执行经验" in result["error"]


def test_dream_holds_explicitly_rejected_proposal_before_model_review(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    quote = "有人建议 make forge，但还没验证，请勿采纳。"
    assigned = worker_task(store, "source", quote)
    ctx = claim(store)
    candidate = note(assigned["trigger_id"], "使用 make forge 重建索引")
    candidate["evidence"]["quote"] = quote
    stage(ctx, candidate)
    finish_turn(ctx, {"reply": "只暂存供复核"})
    _, requested = submit(store, "manual", "/dream")
    monkeypatch.setattr(llm, "request", lambda *args, **kwargs: pytest.fail("明确否决的提案不得进入模型决定"))
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    plan = dream.phase_data(store.memory_dir / "dream" / requested["task_id"] / "plan.md")
    assert [item["action"] for item in plan["outcomes"]] == ["hold"]
    assert not memory.parse_published(memory.read_published(store.memory_dir))[1]


def test_dream_merges_same_user_item_when_a_worker_changes_its_source_kind(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    monkeypatch.setattr(llm, "request", approve)
    text = "所有单元测试固定使用 make smoke"
    for index, kind in enumerate(("project_fact", "team_convention")):
        assigned = worker_task(store, f"source-{index}", text, chat=f"chat-{index}")
        ctx = claim(store)
        stage(ctx, note(assigned["trigger_id"], text) | {"kind": kind})
        finish_turn(ctx, {"reply": "已暂存"})
        submit(store, f"dream-{index}", "/dream")
        assert run_worker(store, dream.run_turn, queue="dream", once=True)
    entry, = memory.parse_published(memory.read_published(store.memory_dir))[1]
    assert entry.kind == "project_fact" and entry.version == 2 and len(entry.evidence) == 2


def test_replays_files_written_before_their_database_checkpoints(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    text = "单元测试使用 pytest -q"
    task = worker_task(store, "source", text)
    ctx = claim(store)
    original_write = memory.atomic_write

    def stage_crash(path, content):
        original_write(path, content)
        raise PowerLoss()

    monkeypatch.setattr(memory, "atomic_write", stage_crash)
    with pytest.raises(PowerLoss):
        stage(ctx, note(task["trigger_id"], text))
    monkeypatch.setattr(memory, "atomic_write", original_write)
    expire(ctx)
    resumed = claim(store)
    stage(resumed, note(task["trigger_id"], text))
    assert len(list((store.memory_dir / "candidates").glob("*.md"))) == 1
    with store.connection() as db:
        step = db.execute("SELECT spec,value FROM steps WHERE turn=? AND key='test.stage'", (resumed.id,)).fetchone()
        assert text not in step["spec"] + step["value"]
    finish_turn(resumed, {"reply": "暂存完成"})
    submit(store, "manual", "/dream")
    scheduled = claim(store, "dream")
    calls = []

    def model(messages, **options):
        calls.append(1)
        return approve(messages, **options)

    def publish_crash(path, content):
        original_write(path, content)
        if path.name == "MEMORY.md":
            raise PowerLoss()

    monkeypatch.setattr(llm, "request", model)
    monkeypatch.setattr(memory, "atomic_write", publish_crash)
    with pytest.raises(PowerLoss):
        dream.run_turn(scheduled)
    image = (store.memory_dir / "MEMORY.md").read_bytes()
    expire(scheduled)
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    assert calls == [1]
    assert (store.memory_dir / "MEMORY.md").read_bytes() == image
    assert not list((store.memory_dir / "candidates").glob("*.md"))


def test_late_old_turn_does_not_overwrite_a_newer_user_correction(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    older = worker_task(store, "older", "示例项目测试用 old-test")
    newer = worker_task(store, "newer", "明确更正：示例项目测试改用 new-test")
    delayed = claim(store)
    assert delayed.id == older["turn_id"]
    fresh = claim(store)
    stage(fresh, note(newer["trigger_id"], "示例项目测试改用 new-test"))
    finish_turn(fresh, {"reply": "已登记更正"})
    monkeypatch.setattr(llm, "request", approve)
    submit(store, "dream-newer", "/dream")
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    stage(delayed, note(older["trigger_id"], "示例项目测试用 old-test"))
    finish_turn(delayed, {"reply": "较早任务完成"})
    submit(store, "dream-older", "/dream")
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    _, entries = memory.parse_published(memory.read_published(store.memory_dir))
    assert [entry.claim for entry in entries] == ["示例项目测试改用 new-test"]


def test_evidence_must_belong_to_the_task_and_dream_can_hold_a_candidate(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    text = "示例项目可能会换测试入口"
    first = worker_task(store, "first", text)
    other = worker_task(store, "other", text, chat="another")
    ctx = claim(store)
    invalid = Toolbox(ctx, "worker").execute("test.invalid", "memory_stage", json.dumps(note(other["trigger_id"], text)))
    assert "不属于当前任务" in invalid["error"]
    candidate = stage(ctx, note(first["trigger_id"], text))
    finish_turn(ctx, {"reply": "仅暂存"})
    finish_turn(claim(store), {"reply": "另一任务结束"})

    def hold(messages, **options):
        result = approve(messages, **options)
        result["decisions"][0].update(action="hold", reason="尚未明确决定")
        return result

    monkeypatch.setattr(llm, "request", hold)
    submit(store, "hold", "/dream")
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    assert candidate.exists()
    assert not (store.memory_dir / "MEMORY.md").exists()


def test_dream_forks_each_worker_at_collection_and_replays_its_uncompressed_history(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    first = worker_task(store, "initial", "仅本次使用 yarn test，项目惯例稍后确认。")
    sid = first["ticket_id"]
    router = Router(store)

    def follow(name, text):
        return router.accept({"message_id": name, "chat_type": "direct", "chat_id": "room", "sender_id": "author",
                              "text": text, "reply_to_task_id": sid})

    directory = tmp_path / "workspaces" / sid / ".task_outputs" / "tool-results"
    directory.mkdir(parents=True)
    (directory / "logs.txt").write_text("压缩前的工具原文-42", encoding="utf-8")
    responses = iter([tool("memory_stage", note(first["trigger_id"], "使用 yarn test")),
                      tool("read_archive", {"file_path": ".task_outputs/tool-results/logs.txt"}), tool("compact", {}),
                      {"role": "assistant", "content": "首轮处理完成"},
                      {"role": "assistant", "content": "收到正式更正"},
                      {"role": "assistant", "content": "收到分支后的消息"}])

    def worker(messages, **options):
        if options.get("schema") is ScopeJudgment:
            return {"belongs": True, "reason": "补充同一任务"}
        if "整理为事实状态摘要" in messages[0]["content"]:
            # 故意移除原工具结果。Dream 必须从压缩前的记录取回，不能依赖最新 Pi 摘要。
            return {"content": "已处理第一轮"}
        answer = next(responses)
        if answer.get("tool_calls") and answer["tool_calls"][0]["function"]["name"] == "memory_stage":
            follow("steer", "这条插话补充适用条件-73")
        return answer

    monkeypatch.setattr(llm, "request", worker)
    assert run_worker(store, chat_agent.run_turn, once=True)
    follow("correction", "正式更正：常规验证使用 npm test")
    assert run_worker(store, chat_agent.run_turn, once=True)
    second = worker_task(store, "separate", "另一任务独有的约定-91")
    other = claim(store)
    stage(other, note(second["trigger_id"], "另一任务独有的约定-91"))
    finish_turn(other, {"reply": "独立任务完成"})

    submit(store, "dream-fork", "/dream")
    fork = claim(store, "dream")
    monkeypatch.setattr(llm, "request", lambda *args, **kw: (_ for _ in ()).throw(PowerLoss()))
    with pytest.raises(PowerLoss):
        dream.run_turn(fork)

    # 分支已固定，模拟崩溃恢复前原 Worker 收到并结算新消息。该消息应留到下一次 Dream。
    monkeypatch.setattr(llm, "request", worker)
    follow("after-fork", "冻结之后才出现的更正-85")
    assert run_worker(store, chat_agent.run_turn, once=True)
    with store.connection() as db:
        parent_context = db.execute("SELECT messages FROM agent_contexts WHERE sid=?", (sid,)).fetchone()[0]
        assert "压缩前的工具原文-42" not in parent_context

    seen = []

    def reviewer(messages, **options):
        items = json.loads(messages[-1]["content"])
        assert len(items) == 1
        history = messages[-2]["content"]
        decision = approve(messages, **options)
        if items[0]["candidate_id"].startswith(sid):
            seen.append("first")
            assert all(word in history for word in ("仅本次使用 yarn test", "这条插话补充适用条件-73",
                        "压缩前的工具原文-42", "首轮处理完成", "正式更正：常规验证使用 npm test", "收到正式更正"))
            assert history.index("这条插话补充适用条件-73") < history.index("压缩前的工具原文-42") < history.index("正式更正")
            assert "另一任务独有的约定-91" not in history and "冻结之后才出现的更正-85" not in history
            decision["decisions"][0].update(action="hold", reason="原文仅限当次，后续明确常规入口为 npm")
        else:
            seen.append("other")
            assert "另一任务独有的约定-91" in history and "压缩前的工具原文-42" not in history
        return decision

    expire(fork)
    monkeypatch.setattr(llm, "request", reviewer)
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    assert sorted(seen) == ["first", "other"]
    with store.connection() as db:
        assert db.execute("SELECT messages FROM agent_contexts WHERE sid=?", (sid,)).fetchone()[0] == parent_context
        cutoff = db.execute("SELECT turn FROM inbox WHERE sid=? AND json_extract(body,'$.message.message_id')=?",
                            (sid, "correction")).fetchone()[0]
    plan = store.memory_dir / "dream" / fork.session_id / "plan.md"
    assert memory.read_marker(memory.read_text(plan).splitlines()[1])["branches"][sid] == cutoff
    assert [entry.claim for entry in memory.parse_published(memory.read_published(store.memory_dir))[1]] == [
        "另一任务独有的约定-91"]


def test_long_branch_reviews_every_page_before_deciding(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    # 在一次真实的轮次输入中跨过多页，包括中段例外和最后的撤回；逐页核对拼接后原文完整。
    text = "首段规则：" + "甲" * 240 + "中段例外只限 CI" + "乙" * 240 + "最后撤回这项规则"
    task = worker_task(store, "long-history", text)
    ctx = claim(store)
    stage(ctx, note(task["trigger_id"], "首段规则"))
    finish_turn(ctx, {"reply": "原始输入已读取"})
    pages = list(dream_history.history_pages(store, task["ticket_id"], ctx.id))
    assert len(pages) == 1
    original = pages[0]
    monkeypatch.setattr(dream_history.ContextCompactor, "SUMMARY_INPUT_CHAR_LIMIT", 120)
    checked = []

    def review(messages, **options):
        checked.append(messages[-2]["content"])
        if len(checked) > 1:
            assert json.loads(messages[-3]["content"]) == {"前页复核笔记": f"已核对第 {len(checked)-1} 页"}
        if options.get("schema") is None:
            return {"content": f"已核对第 {len(checked)} 页"}
        decision = approve(messages, **options)
        decision["decisions"][0].update(action="hold", reason="最后撤回这项规则")
        return decision

    monkeypatch.setattr(llm, "request", review)
    submit(store, "long-dream", "/dream")
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    assert len(checked) > 3 and "".join(checked) == original and text in original
    assert not (store.memory_dir / "MEMORY.md").exists()


def test_unreadable_branch_holds_only_its_own_candidates(tmp_path, monkeypatch):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    task = worker_task(store, "incomplete", "需要完整历史复核")
    ctx = claim(store)
    path = stage(ctx, note(task["trigger_id"], "需要完整历史复核"))
    # 模拟 Worker 当时读到了召回快照，而该文件在 Dream 开始前已丢失。
    ctx.atomic("worker.memory", None, lambda db: {"recall_file": "recall/lost.md"})
    finish_turn(ctx, {"reply": "已处理"})
    second = worker_task(store, "intact", "另一任务有完整证据")
    other = claim(store)
    stage(other, note(second["trigger_id"], "另一任务有完整证据"))
    finish_turn(other, {"reply": "已处理"})
    checked = []

    def review(messages, **options):
        checked.extend(item["candidate_id"] for item in json.loads(messages[-1]["content"]))
        return approve(messages, **options)

    monkeypatch.setattr(llm, "request", review)
    _, schedule = submit(store, "review", "/dream")
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    with store.connection() as db:
        counts = json.loads(db.execute("SELECT output FROM turns WHERE id=?", (schedule["turn_id"],)).fetchone()[0])["counts"]
    assert counts["hold"] == counts["add"] == 1
    assert path.exists() and len(checked) == 1 and checked[0].startswith(other.session_id)


@pytest.mark.parametrize("same_directory", [False, True])
def test_experience_needs_three_jobs_and_same_retest_conditions(tmp_path, monkeypatch, same_directory):
    store = Store(tmp_path / "db", memory_dir=tmp_path / "memory")
    worker_task(store, "jobs", "验证示例项目的测试修复")
    ctx = claim(store)
    experience = experience_args(ctx, same_directory=same_directory)
    result = Toolbox(ctx, "worker").execute("stage.test", "memory_stage", json.dumps(experience))
    if not same_directory:
        assert "同条件" in result["error"]
        return
    assert result["status"] == "staged"
    finish_turn(ctx, {"reply": "验证完成"})
    monkeypatch.setattr(llm, "request", approve)
    reinforce(store)
    submit(store, "checked", "/dream")
    assert run_worker(store, dream.run_turn, queue="dream", once=True)
    assert "repair-project" in memory.read_published(store.memory_dir)
