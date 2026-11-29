"""通过真实 Pi 循环和 SQLite 验证恢复、会话隔离、工具边界及上下文压缩。

只替换 HTTP 模型响应；Pi 的消息、工具调度、压缩和运行库的租约/检查点均真实执行。
"""

import json
import sys
from pathlib import Path

import pytest
from pydantic import BaseModel
from pi_ai.types import AssistantMessage, UserMessage

from superagent_runtime import Store, llm, run_worker
from superagent_runtime import pi_harness as harness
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
        self.registry = {"work": (Arguments, "执行测试工作")}

    def schemas(self):
        return [{"type": "function", "function": {"name": "work", "description": "执行测试工作",
                "parameters": Arguments.model_json_schema()}}]

    def filter_steers(self, index, bodies):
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


def test_pi_loop_replays_after_commit_before_turn_finishes(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    turn = store.submit(sid, {"message": "处理工作"})
    calls = []

    def model(messages, **options):
        calls.append(messages)
        return {"role": "assistant", "content": "已完成"} if messages[-1]["role"] == "tool" else tool()

    def agent(ctx):
        return harness.run_loop(ctx, "执行工作", ctx.prompt, Box(ctx))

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
        return harness.run_loop(ctx, "执行工作", ctx.prompt, Box(ctx, waiting=True))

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
        return harness.run_loop(ctx, "保持各自任务记忆", ctx.prompt, Box(ctx))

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
        harness.run_loop(ctx, "工作", {}, Box(ctx, lose_lease=True))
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
        return harness.run_loop(ctx, "执行工作", ctx.prompt, Box(ctx))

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
    monkeypatch.setattr(harness, "MODEL", harness.MODEL.model_copy(update={"context_window": 3000}))
    monkeypatch.setattr(harness, "DEFAULT_COMPACTION_SETTINGS", {
        "enabled": True, "reserve_tokens": 600, "keep_recent_tokens": 400,
    })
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
        return harness.run_loop(ctx, "工作", ctx.prompt, Box(ctx))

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
            assert contexts(store, sid)[0]["role"] == "compactionSummary"
            assert db.execute("SELECT count(*) FROM steps WHERE turn=? AND key LIKE 'pi.compact.%' AND state='done'",
                              (current,)).fetchone()[0] == 1
    if not fail_summary:
        # 人为重领同一轮，核对压缩请求和最终上下文都按原检查点复用。
        snapshot = contexts(store, sid)
        count = len(summaries)
        with store.transaction() as db:
            db.execute("UPDATE turns SET state='ready' WHERE id=?", (current,))
        assert run_worker(store, agent, once=True)
        assert contexts(store, sid) == snapshot and len(summaries) == count
