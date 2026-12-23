"""通过真实 Pi 循环和 SQLite 验证恢复、会话隔离、工具边界及上下文压缩。

只替换 HTTP 模型响应；Pi 的消息、工具调度、压缩和运行库的租约/检查点均真实执行。
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel
from pi_ai.types import AssistantMessage, UserMessage

from superagent_runtime import Store, llm, run_worker
from superagent_runtime import pi_harness as harness
from superagent_runtime.agent_tools import Toolbox
from superagent_runtime.runtime import Lease, Turn
from superagent_runtime.store import LostLease, pack


def test_pi_modules_are_loaded_from_the_runtime_installation():
    """阻止同级源码的 editable 安装掩盖缺失的内置 Pi 文件。

    开发安装中 Pi 位于项目根目录的 vendor/，wheel 安装中位于与主包相同的
    site-packages；两种安装的所有已加载 Pi 文件都必须属于主包所在安装根目录。
    """
    installation = Path(harness.__file__).resolve().parent.parent
    modules = {name: Path(module.__file__).resolve() for name, module in sys.modules.items()
               if name.split(".")[0] in ("pi_agent", "pi_ai") and getattr(module, "__file__", None)}
    assert modules, "Pi 运行时尚未加载"
    for name, path in modules.items():
        assert path.is_relative_to(installation), f"{name} 错误地加载了外部源码：{path}"


class Arguments(BaseModel):
    value: str = "hello"


class Box:
    """仅提供工具协议，执行效果仍通过生产运行库的检查点和 Job 保存。"""

    def __init__(self, ctx, *, waiting=False, lose_lease=False):
        self.ctx = ctx
        self.waiting = waiting
        self.lose_lease = lose_lease
        self.handed_back = False
        # 与生产工具箱一致，未发起用户澄清。
        self.waiting_user = False
        self.compact_requested = False
        self.builtins = SimpleNamespace(directory=Path(ctx.store.path).parent / "workspaces" / ctx.session_id)
        self.registry = {"work": (Arguments, "执行测试工作")}

    def schemas(self):
        return [{"type": "function", "function": {"name": "work", "description": "执行测试工作",
                "parameters": Arguments.model_json_schema()}}]

    def filter_steers(self, index, bodies, history):
        return bodies

    def execute(self, key, name, arguments):
        if self.lose_lease:
            raise LostLease("测试旧 Worker 已丢失租约")
        if self.waiting:
            return self.ctx.run_job(key, name, json.loads(arguments), replay="safe")
        return self.ctx.effect(key, lambda: json.loads(arguments), inputs=json.loads(arguments), replay="safe")


def tool():
    return {"role": "assistant", "content": "", "tool_calls": [{"id": "call-work", "type": "function",
            "function": {"name": "work", "arguments": '{"value":"实际工具输入"}'}}]}


def contexts(store, sid):
    with store.connection() as db:
        row = db.execute("SELECT messages FROM agent_contexts WHERE sid=?", (sid,)).fetchone()
        return json.loads(row[0]) if row else []


def archive_evidence(messages):
    """证据只出现在本次出站请求的参考消息里。"""
    for message in messages:
        if (message["role"] == "user" and isinstance(message["content"], str)
                and message["content"].startswith('{"session_archive_evidence":')):
            return json.loads(message["content"])["session_archive_evidence"]
    return []


@pytest.mark.parametrize("role", ["worker", "router"])
def test_long_tool_loop_stops_on_model_answer(tmp_path, monkeypatch, role):
    """真实 Pi 和 SQLite 连续走过第 50 与 150 步，两种角色都能继续调用工具、正常结束。"""
    store = Store(tmp_path / "db")
    turn = store.submit(store.create_session(), {"message": "验证长任务"})
    decisions = 0

    def model(messages, **options):
        nonlocal decisions
        # 上下文压缩可能另行请求摘要。只统计带工具的主循环请求，验证最后一步的结果可见。
        if not options.get("tools"):
            return {"role": "assistant", "content": "已整理先前记录"}
        decisions += 1
        assert decisions <= 152
        if decisions == 152:
            assert messages[-1]["tool_call_id"] == "call-151"
            return {"role": "assistant", "content": "工作已完成"}
        reply = tool()
        reply["tool_calls"][0]["id"] = f"call-{decisions}"
        return reply

    def agent(ctx):
        box = Box(ctx)
        box.role = role
        return harness.run_loop(ctx, "检查进度", ctx.prompt, box, active_request=ctx.prompt["message"])

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, agent, once=True)
    with store.connection() as db:
        state, output, error = db.execute("SELECT state,output,error FROM turns WHERE id=?", (turn,)).fetchone()
        tools = {r[0] for r in db.execute("SELECT key FROM steps WHERE turn=? AND key GLOB 'pi.tool.*'", (turn,))}
    assert state == "done", error
    assert decisions == 152 and tools == {f"pi.tool.{i}.0" for i in range(151)}
    assert json.loads(output) == {"reply": "工作已完成"}


def test_first_request_sees_fact_from_newly_compacted_history(tmp_path, monkeypatch):
    """复用真实评测问题，验证第 19 条被裁剪后仍能作为原文送进首次模型请求。"""
    from evals.context_compaction.dataset import QUESTIONS, make_case

    store = Store(tmp_path / "db")
    sid = store.create_session()
    case = make_case("message_count", 0)
    turn = store.submit(sid, {"message": case.prompt(QUESTIONS[0])})
    with store.transaction() as db:
        db.execute("INSERT INTO agent_contexts VALUES(?,?,?)", (sid, turn, pack(case.history)))
    requests = []

    def model(messages, **options):
        requests.append(messages)
        evidence = archive_evidence(messages)
        # 只命中项目名的阶段标题不应挤进补入的证据。
        [hit] = evidence
        assert "PASS-7424" in hit["text"] and hit["line"] == 19 and hit["role"] == "user"
        assert any("messages archived at" in message["content"] for message in messages if message["role"] == "user")
        return {"role": "assistant", "content": "工单为 PASS-7424"}

    def agent(ctx):
        return harness.run_loop(ctx, "核对验收", ctx.prompt, Box(ctx), active_request=ctx.prompt["message"])

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, agent, once=True)
    assert len(requests) == 1 and contexts(store, sid)[-1]["role"] == "assistant"
    assert "session_archive_evidence" not in pack(contexts(store, sid))
    with store.transaction() as db:
        saved = db.execute("SELECT value FROM steps WHERE turn=? AND key='pi.archive.0'", (turn,)).fetchone()[0]
        assert json.loads(saved) == archive_evidence(requests[0])
        # 模拟证据已冻结且模型已接收请求、但还没记录完成时崩溃。
        db.execute("DELETE FROM steps WHERE turn=? AND key IN ('pi.model.0', 'pi.commit')", (turn,))
        db.execute("UPDATE turns SET state='ready' WHERE id=?", (turn,))
    archive = tmp_path / "workspaces" / sid / archive_evidence(requests[0])[0]["archive"]
    archive.unlink()
    assert run_worker(store, agent, once=True)
    assert requests[1] == requests[0]


def test_tool_result_adds_search_clue_before_next_model_call(tmp_path, monkeypatch):
    """第一步请求与归档无交集；工具返回新线索后补回原文，原有工具结果仍在队尾。"""
    store = Store(tmp_path / "db")
    sid = store.create_session()
    compactor = harness.ContextCompactor(tmp_path / "workspaces" / sid)
    compactor.write_transcript([compactor.user_message("预发验收规定使用 PRE-9661。")])
    requests = []

    def model(messages, **options):
        requests.append(messages)
        if len(requests) == 1:
            assert archive_evidence(messages) == []
            result = tool()
            result["tool_calls"][0]["function"]["arguments"] = '{"value":"预发验收"}'
            return result
        assert messages[-2]["tool_calls"][0]["id"] == messages[-1]["tool_call_id"]
        assert archive_evidence(messages)[0]["text"] == "预发验收规定使用 PRE-9661。"
        return {"role": "assistant", "content": "已找到规则"}

    def agent(ctx):
        return harness.run_loop(ctx, "核对", ctx.prompt, Box(ctx), active_request=ctx.prompt["message"])

    monkeypatch.setattr(llm, "request", model)
    store.submit(sid, {"message": "处理本项工作"})
    assert run_worker(store, agent, once=True)
    assert len(requests) == 2 and contexts(store, sid)[-1]["role"] == "assistant"


def test_context_limit_retry_searches_the_new_reactive_archive(tmp_path, monkeypatch):
    """第一次模型调用被拒绝后，补救压缩新生成的归档也可查回早期事实。"""
    store = Store(tmp_path / "db")
    sid = store.create_session()
    turn = store.submit(sid, {"message": "先前的交接工单号"})
    history = [harness.ContextCompactor.user_message("交接工单编号是 PASS-5020。")]
    history.extend(harness.ContextCompactor.user_message(f"后续日志 {index}") for index in range(7))
    with store.transaction() as db:
        db.execute("INSERT INTO agent_contexts VALUES(?,?,?)", (sid, turn, pack(history)))
    requests = []

    def model(messages, **options):
        if not options.get("tools"):
            return {"role": "assistant", "content": "继续核对"}
        requests.append(messages)
        if len(requests) == 1:
            assert not archive_evidence(messages)
            raise llm.ContextTooLong("模拟服务端拒绝上下文长度")
        evidence = archive_evidence(messages)
        assert any(hit["line"] == 1 and "PASS-5020" in hit["text"] for hit in evidence)
        return {"role": "assistant", "content": "PASS-5020"}

    def agent(ctx):
        return harness.run_loop(ctx, "核对", ctx.prompt, Box(ctx), active_request=ctx.prompt["message"])

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, agent, once=True)
    assert len(requests) == 2 and contexts(store, sid)[-1]["role"] == "assistant"


def test_pi_loop_replays_after_commit_before_turn_finishes(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    turn = store.submit(sid, {"message": "处理工作"})
    calls = []

    def model(messages, **options):
        calls.append(messages)
        return {"role": "assistant", "content": "已完成"} if messages[-1]["role"] == "tool" else tool()

    def agent(ctx):
        return harness.run_loop(ctx, "执行工作", ctx.prompt, Box(ctx), active_request=pack(ctx.prompt))

    monkeypatch.setattr(llm, "request", model)
    # 模拟已经提交 Pi 上下文、尚未提交 turn.done 就退出进程，随后由另一个 Worker 重领。
    row = store.claim("turns", 30)
    assert agent(Turn(Lease(store, "turns", row, 30))) == {"reply": "已完成"}
    first = contexts(store, sid)
    with store.transaction() as db:
        db.execute("UPDATE turns SET until=0 WHERE id=?", (turn,))
    assert run_worker(store, agent, once=True)
    assert len(calls) == 2
    assert contexts(store, sid) == first
    assert [item["role"] for item in first] == ["user", "assistant", "toolResult", "assistant"]
    assert calls[1][-1]["tool_call_id"] == "call-work"


def test_pi_tool_suspend_resumes_without_repeating_model_or_job(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    turn = store.submit(sid, {"message": "长任务"})
    calls, jobs = [], []

    def model(messages, **options):
        calls.append(messages)
        if messages[-1]["role"] == "tool":
            assert json.loads(messages[-1]["content"]) == {"result": "后台完成"}
            return {"role": "assistant", "content": "收到后台结果"}
        return tool()

    def agent(ctx):
        return harness.run_loop(ctx, "执行工作", ctx.prompt, Box(ctx, waiting=True), active_request=pack(ctx.prompt))

    def work(job, args):
        jobs.append(job.id)
        return {"result": "后台完成"}

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, agent, once=True)
    with store.connection() as db:
        assert db.execute("SELECT state FROM turns WHERE id=?", (turn,)).fetchone()[0] == "waiting"
    assert not contexts(store, sid)
    assert run_worker(store, tools={"work": work}, once=True)
    assert run_worker(store, agent, once=True)
    assert len(calls) == 2 and len(jobs) == 1
    assert contexts(store, sid)[-1]["content"][0]["text"] == "收到后台结果"


def test_pi_memory_survives_new_driver_and_is_isolated_by_session(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    first, second = store.create_session(), store.create_session()
    requests = []

    def model(messages, **options):
        requests.append(messages)
        return {"role": "assistant", "content": "已记住"}

    def agent(ctx):
        return harness.run_loop(ctx, "保持各自任务记忆", ctx.prompt, Box(ctx), active_request=pack(ctx.prompt))

    monkeypatch.setattr(llm, "request", model)
    store.submit(first, {"private": "会话一的代号"})
    assert run_worker(store, agent, once=True)
    # 重新打开 Store 等价于新的无内存 Worker 接手，同一个 Session 仍恢复完整上下文。
    store = Store(store.path)
    store.submit(first, {"message": "代号是什么"})
    assert run_worker(store, agent, once=True)
    assert "会话一的代号" in json.dumps(requests[-1], ensure_ascii=False)
    assert [message["role"] for message in requests[-1]] == ["system", "user", "assistant", "user"]
    store.submit(second, {"private": "会话二"})
    assert run_worker(store, agent, once=True)
    assert "会话一的代号" not in json.dumps(requests[-1], ensure_ascii=False)


def test_pi_does_not_swallow_runtime_lease_errors(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    store.submit(sid, {})
    monkeypatch.setattr(llm, "request", lambda *args, **kwargs: tool())
    row = store.claim("turns", 30)
    ctx = Turn(Lease(store, "turns", row, 30))
    # Pi 会将普通 Exception 转成工具错误；租约故障必须穿透该处理，立即终止旧驱动。
    with pytest.raises(LostLease, match="丢失租约"):
        harness.run_loop(ctx, "工作", {}, Box(ctx, lose_lease=True), active_request=pack(ctx.prompt))
    assert not contexts(store, sid)


def test_pi_final_reply_leaves_late_steer_behind_already_queued_turn(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    first = store.submit(sid, {"message": "第一轮"})
    store.submit(sid, {"message": "已排队第二轮"}, kind="follow_up")
    observed = []

    def model(messages, **options):
        body = json.loads(messages[-1]["content"])
        observed.append(body["message"])
        if body["message"] == "第一轮":
            # 这条输入在最终请求执行中到达，不能被 Pi 的收尾轮询插到第二轮前。
            store.submit(sid, {"message": "最后边界之后的插话"}, kind="steer")
        return {"role": "assistant", "content": "完成"}

    def agent(ctx):
        return harness.run_loop(ctx, "执行工作", ctx.prompt, Box(ctx), active_request=pack(ctx.prompt))

    monkeypatch.setattr(llm, "request", model)
    for _ in range(3):
        assert run_worker(store, agent, once=True)
    assert observed == ["第一轮", "已排队第二轮", "最后边界之后的插话"]
    with store.connection() as db:
        assert db.execute("SELECT state FROM turns WHERE id=?", (first,)).fetchone()[0] == "done"


@pytest.mark.parametrize("fail_summary", [False, True])
def test_pi_compaction_is_persisted_and_failure_keeps_previous_memory(tmp_path, monkeypatch, fail_summary):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    prior_turn = store.submit(sid, {})
    with store.transaction() as db:
        db.execute("UPDATE turns SET state='done',output='{}' WHERE id=?", (prior_turn,))
        history = []
        for index in range(16):
            history.extend([UserMessage(content=f"历史请求{index}:" + "x" * 600, timestamp=0),
                            AssistantMessage(content=[{"type": "text", "text": "处理结果" * 80}],
                                             api=harness.MODEL.api, provider="deepseek", model="deepseek-flash", timestamp=0)])
        db.execute("INSERT INTO agent_contexts VALUES(?,?,?)", (sid, prior_turn, pack(harness._dump(history))))
    original = contexts(store, sid)
    monkeypatch.setattr(harness.ContextCompactor, "CONTEXT_CHAR_LIMIT", 3000)
    summaries = []

    def model(messages, **options):
        if not options.get("tools"):
            summaries.append(messages)
            if fail_summary:
                raise RuntimeError("模拟摘要模型故障")
            return {"role": "assistant", "content": "历史任务摘要：用户要求处理历史请求，已逐项完成。"}
        assert "当前请求" in json.dumps(messages, ensure_ascii=False)
        assert "历史任务摘要" in json.dumps(messages, ensure_ascii=False)
        return {"role": "assistant", "content": "继续执行成功"}

    def agent(ctx):
        return harness.run_loop(ctx, "工作", ctx.prompt, Box(ctx), active_request=pack(ctx.prompt))

    monkeypatch.setattr(llm, "request", model)
    current = store.submit(sid, {"message": "当前请求"})
    assert run_worker(store, agent, once=True)
    assert summaries
    with store.connection() as db:
        row = db.execute("SELECT state,error FROM turns WHERE id=?", (current,)).fetchone()
        if fail_summary:
            assert row["state"] == "failed" and "摘要模型故障" in row["error"]
            assert contexts(store, sid) == original
        else:
            assert row["state"] == "done", row["error"]
            assert contexts(store, sid)[0]["role"] == "user"
            assert contexts(store, sid)[0]["content"].startswith("[Compacted]")
            assert db.execute("SELECT count(*) FROM steps WHERE turn=? AND key LIKE 'pi.prepare.%' AND state='done'",
                              (current,)).fetchone()[0] == 1
    if not fail_summary:
        # 人为重领同一轮，核对压缩请求和最终上下文都按原检查点复用。
        snapshot = contexts(store, sid)
        count = len(summaries)
        files = sorted((tmp_path / "workspaces" / sid / ".transcripts").glob("*.jsonl"))
        with store.transaction() as db:
            db.execute("UPDATE turns SET state='ready' WHERE id=?", (current,))
        assert run_worker(store, agent, once=True)
        assert contexts(store, sid) == snapshot and len(summaries) == count
        assert sorted((tmp_path / "workspaces" / sid / ".transcripts").glob("*.jsonl")) == files


@pytest.mark.parametrize("fail_retry", [False, True])
def test_pi_reactive_compaction_retries_once_and_replays_its_decision(tmp_path, monkeypatch, fail_retry):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    turn = store.submit(sid, {"message": "继续分析"})
    requests, summaries = [], []

    def model(messages, **options):
        if not options.get("tools"):
            summaries.append(messages)
            return {"role": "assistant", "content": "事实摘要"}
        requests.append(messages)
        if len(requests) == 1 or fail_retry:
            raise llm.ContextTooLong("模拟服务端上下文长度拒绝")
        assert "[Reactive compact]" in json.dumps(messages, ensure_ascii=False)
        return {"role": "assistant", "content": "已恢复"}

    def agent(ctx):
        return harness.run_loop(ctx, "分析", ctx.prompt, Box(ctx), active_request="继续分析")

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, agent, once=True)
    assert len(requests) == 2 and len(summaries) == 1
    with store.connection() as db:
        row = db.execute("SELECT state,error FROM turns WHERE id=?", (turn,)).fetchone()
    if fail_retry:
        assert row["state"] == "failed" and "仍拒绝上下文" in row["error"]
        assert contexts(store, sid) == []
    else:
        assert row["state"] == "done" and contexts(store, sid)[0]["content"].startswith("[Reactive compact]")
        with store.transaction() as db:
            db.execute("UPDATE turns SET state='ready' WHERE id=?", (turn,))
        assert run_worker(store, agent, once=True)
        assert len(requests) == 2 and len(summaries) == 1


def test_manual_compact_waits_for_full_batch_and_keeps_steering(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    turn = store.submit(sid, {"message": {"text": "读取文件后整理上下文"}})
    workspace = tmp_path / "workspaces" / sid / ".task_outputs" / "tool-results"
    workspace.mkdir(parents=True)
    target = workspace / "source.txt"
    target.write_text("文件原始内容", encoding="utf-8")
    models, summaries = [], []

    def model(messages, **options):
        if not options.get("tools"):
            snapshot = json.loads(messages[1]["content"])
            # compact 在批次第一项，随后 read 的结果也必须进入归档和摘要。
            results = [item for item in snapshot if item["role"] == "toolResult"]
            assert [item["tool_call_id"] for item in results] == ["compact-call", "read-call"]
            assert "文件原始内容" in json.dumps(results, ensure_ascii=False)
            summaries.append(snapshot)
            return {"role": "assistant", "content": "文件已读"}
        models.append(messages)
        if len(models) == 1:
            store.submit(sid, {"message": {"text": "最终使用中文"}}, kind="steer")
            return {"role": "assistant", "content": "", "tool_calls": [
                {"id": "compact-call", "type": "function", "function": {"name": "compact", "arguments": "{}"}},
                {"id": "read-call", "type": "function", "function": {"name": "read_archive",
                 "arguments": '{"file_path":".task_outputs/tool-results/source.txt"}'}},
            ]}
        text = json.dumps(messages, ensure_ascii=False)
        assert "[Compacted]" in text and "最终使用中文" in text and "读取文件后整理上下文" in text
        return {"role": "assistant", "content": "任务完成"}

    def agent(ctx):
        return harness.run_loop(ctx, "执行工作", ctx.prompt, Toolbox(ctx, "worker"), active_request="读取文件后整理上下文")

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, agent, once=True)
    assert len(models) == 2 and len(summaries) == 1
    assert contexts(store, sid)[0]["content"].startswith("[Compacted]")
    target.unlink()
    with store.transaction() as db:
        db.execute("UPDATE turns SET state='ready' WHERE id=?", (turn,))
    assert run_worker(store, agent, once=True)
    assert len(models) == 2 and len(summaries) == 1


def test_manual_compact_survives_a_waiting_tool_in_the_same_batch(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    turn = store.submit(sid, {"message": {"text": "统计"}, "segments": ["a"]})
    model_calls, summary_calls = [], []

    def model(messages, **options):
        if not options.get("tools"):
            snapshot = json.loads(messages[1]["content"])
            assert len([m for m in snapshot if m["role"] == "toolResult"]) == 2
            summary_calls.append(snapshot)
            return {"role": "assistant", "content": "统计已完成"}
        model_calls.append(messages)
        if len(model_calls) == 1:
            return {"role": "assistant", "content": "", "tool_calls": [
                {"id": "compact", "type": "function", "function": {"name": "compact", "arguments": "{}"}},
                {"id": "analyze", "type": "function", "function": {"name": "analyze_text", "arguments": "{}"}},
            ]}
        return {"role": "assistant", "content": "完成"}

    def agent(ctx):
        return harness.run_loop(ctx, "统计", ctx.prompt, Toolbox(ctx, "worker"), active_request="统计")

    monkeypatch.setattr(llm, "request", model)
    assert run_worker(store, agent, once=True)
    assert len(model_calls) == 1 and not summary_calls
    assert not (tmp_path / "workspaces" / sid / ".transcripts").exists()
    assert run_worker(store, tools={"analyze_text": lambda job, args: {"non_empty_lines": 1}}, once=True)
    assert run_worker(store, agent, once=True)
    assert len(model_calls) == 2 and len(summary_calls) == 1
    with store.connection() as db:
        assert db.execute("SELECT state FROM turns WHERE id=?", (turn,)).fetchone()[0] == "done"
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
