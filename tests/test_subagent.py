"""通过真实的任务与工具队列检查子 Agent 的权限、报告证据和挂起重放。"""

import json
import os

import pytest

from superagent_runtime import pi_harness, sandbox_tool, subagent

from superagent_runtime import Store, llm, run_worker
from superagent_runtime.agent_tools import Toolbox
from superagent_runtime.router import Router


def test_worker_delegates_review_and_keeps_test_evidence(tmp_path, monkeypatch):
    store = Store(tmp_path / "db")
    router = Router(store)
    receipt = router.accept(dict(message_id="1", chat_type="direct", chat_id="chat",
                                 sender_id="u", text="会员积分翻倍"))
    with store.transaction() as db:
        task = router.assign(db, receipt["trigger_id"], title="积分")

    # 模拟审查模型试图递归派工，然后读取文件、运行失败测试并错误声称通过。
    # 主 Worker 必须获得真实退出码，不能让模型的结论掩盖失败。
    calls = []

    def request(messages, *, tools):
        assert {item["function"]["name"] for item in tools} == {"read", "run_tests"}
        assert "会员积分翻倍" in messages[1]["content"]
        calls.append(len(messages))
        if len(calls) == 1:
            return {"role": "assistant", "content": "", "tool_calls": [
                {"id": name, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
                for name, args in [("subAgent", {}), ("read", {"file_path": "points.py"}),
                                   ("run_tests", {"command": "python -m unittest"})]]}
        assert "error" in messages[-3]["content"]
        assert "def rewards" in messages[-2]["content"]
        assert "AssertionError" in messages[-1]["content"]
        return {"role": "assistant", "content": '{"approved": true, "report": "全部通过"}' }

    monkeypatch.setattr(llm, "request", request)

    def worker(ctx):
        assert "subAgent" not in Toolbox(ctx, "router").names()
        box = Toolbox(ctx, "worker")
        # 开发模型不能选择跳过审查或自行调用，独立审查只由运行时调度。
        assert "subAgent" not in box.names()
        return subagent.review(ctx, "pi.tool.0.0", {"mode": "full", "requirements": "会员积分翻倍"})

    tools = {"read": lambda job, args: {"text": "def rewards"},
             "run_tests": lambda job, args: {"exit_code": 1, "timed_out": False,
                                              "stdout": "", "stderr": "AssertionError"}}
    for _ in range(2):
        assert run_worker(store, worker, once=True)
        assert run_worker(store, tools=tools, once=True)
    assert run_worker(store, worker, once=True)
    with store.connection() as db:
        row = db.execute("SELECT state,output FROM turns WHERE id=?", (task["turn_id"],)).fetchone()
        assert row["state"] == "done"
        result = json.loads(row["output"])
        assert result["tests"][0]["exit_code"] == 1
        assert result["tests"][0]["command"] == "python -m unittest"
        assert result["test_status"] == "failed" and not result["approved"]
        assert calls == [2, 6]


@pytest.mark.skipif(os.getenv("SUPERAGENT_TEST_SBX") != "1", reason="真实本地 sbx 联调需显式开启")
def test_live_pi_subagent(tmp_path, monkeypatch, track_live_workspace):
    """只替换模型返回值，真实执行 Pi、工作区准备、子 Agent 委托和工具恢复。"""
    store = Store(tmp_path / "db")
    track_live_workspace(store.path)
    turn = store.submit(store.create_session(), {"message": {"text": "验证新代码"}})
    responses = []

    def call(name, args):
        return {"role": "assistant", "content": "", "tool_calls": [{"id": name, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}]}

    def model(messages, **options):
        if len(options["tools"]) == 2:
            if len(messages) == 2:
                # 读取未提交文件，验证绝对和相对路径均不能修改主工作区。
                return call("run_tests", {"command": """python3 -c 'from points import score; assert score == 94' &&
                    ! touch /workspace/injected.py && ! echo broken > points.py && grep 94 points.py"""})
            assert json.loads(messages[-1]["content"])["exit_code"] == 0
            responses.append("review")
            return {"role": "assistant", "content": '{"approved":true,"report":"已验证积分"}'}
        if not responses:
            responses.append("write")
            return call("bash", {"command": "echo 'score = 94' > points.py", "description": "创建待测文件"})
        # 主模型直接交付，框架仍须在返回之前获取独立审查结论。
        assert not any(tool["function"]["name"] == "subAgent" for tool in options["tools"])
        return {"role": "assistant", "content": "完成"}

    def worker(ctx):
        return pi_harness.run_loop(ctx, "开发", ctx.prompt, Toolbox(ctx, "worker"), active_request="验证新代码")

    monkeypatch.setattr(llm, "request", model)
    for _ in range(4):
        assert run_worker(store, worker, once=True)
        assert run_worker(store, tools=sandbox_tool.TOOLS, once=True)
    assert run_worker(store, worker, once=True)
    with store.connection() as db:
        state, error = db.execute("SELECT state,error FROM turns WHERE id=?", (turn,)).fetchone()
        assert state == "done", error
        report = json.loads(db.execute("SELECT value FROM steps WHERE turn=? AND key='pi.tool.review.0'",
                                       (turn,)).fetchone()[0])
    assert responses == ["write", "review"]
    assert report["test_status"] == "passed" and report["approved"]
    assert report["report"] == "已验证积分"


def test_review_repair_loop_changes_scope_only_after_three_failures(tmp_path, monkeypatch):
    """五次交付复用同一轮次。前三次查全量，第四、五次先定范围再查增量。"""
    store = Store(tmp_path / "db")
    turn = store.submit(store.create_session(), {"message": {"text": "检查积分"}})
    bases, plans, checks, writes = [], [], [], []

    def snapshot(job, args):
        bases.append(args["base"])
        return {"tree": str(len(writes)), "diff": f"{args['base']} -> {len(writes)}"}

    def call(name, **args):
        return {"role": "assistant", "content": "", "tool_calls": [{"id": f"{name}-{len(writes)}",
                "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}

    def model(messages, **options):
        if options.get("schema"):
            plans.append(json.loads(messages[1]["content"])["diff"])
            return {"required": ["折后积分"], "unnecessary": ["重命名"], "tests": ["积分断言"]}
        tools = {item["function"]["name"] for item in options["tools"]}
        if "bash" in tools:
            if messages[-1]["role"] == "user":
                if writes:
                    assert "强制审查未通过" in messages[-1]["content"]
                return call("bash", command="write", description="修改积分", run_in_background=True)
            return {"role": "assistant", "content": "准备交付"}
        if len(messages) == 2:
            task = json.loads(messages[1]["content"])
            checks.append(task["diff"])
            if len(checks) > 3:
                assert plans[-1] == task["diff"] and tools == {"run_tests"}
                assert task["scope"]["unnecessary"] == ["重命名"]
                assert task["previous_findings"] == "核对积分"
            else:
                assert "read" in tools and not plans
            return call("run_tests", command="check")
        return {"role": "assistant", "content": json.dumps({"approved": len(checks) == 5,
                                                           "report": "核对积分"})}

    def worker(ctx):
        return pi_harness.run_loop(ctx, "开发", ctx.prompt, Toolbox(ctx, "worker"), active_request="检查积分")

    # 每个 Job 都通过真实 SQLite 让出、重新认领，检查回放没有重复计数或反复调用模型。
    monkeypatch.setattr(llm, "request", model)
    tools = {"review_snapshot": snapshot, "bash": lambda job, args: writes.append(job.id) or {"exit_code": 0},
             "run_tests": lambda job, args: {"exit_code": 0, "timed_out": False}}
    for _ in range(25):
        assert run_worker(store, worker, once=True)
        # 后台写入与快照可能同时排队，必须先按 Workspace 顺序清空两者。
        if not run_worker(store, tools=tools, once=True):
            break
        while run_worker(store, tools=tools, once=True):
            pass
    with store.connection() as db:
        row = db.execute("SELECT state,error,output FROM turns WHERE id=?", (turn,)).fetchone()
        assert row["state"] == "done", row["error"]
        assert json.loads(row["output"])["reviewed_tree"] == "5"
    assert len(writes) == 5 and bases == [None, "0", "0", "0", "3", "4"]
    assert checks == ["0 -> 1", "0 -> 2", "0 -> 3", "3 -> 4", "4 -> 5"]
    assert plans == ["3 -> 4", "4 -> 5"]


def test_no_changes_skip_review_but_missing_test_cannot_approve(tmp_path, monkeypatch):
    """查询不产生模型费用。新增文件后，即使审查模型声称通过，也不能放行未经测试的版本。"""
    store = Store(tmp_path / "db")
    sid = store.create_session()
    turn = store.submit(sid, {"message": {"text": "查阅代码"}})
    calls = []

    def model(messages, **options):
        calls.append(messages)
        return {"role": "assistant", "content": '{"approved":true,"report":"完成"}'}

    def worker(ctx):
        gate = pi_harness.ReviewGate(ctx, {})
        assert gate.check("查询") is None
        gate.before_bash()
        assert gate.check("查询") is None
        return subagent.review(ctx, "test", {"mode": "full", "diff": "+code"})

    monkeypatch.setattr(llm, "request", model)
    for _ in range(2):
        assert run_worker(store, worker, once=True)
        assert run_worker(store, tools={"review_snapshot": lambda job, args: {"tree": "same", "diff": ""}}, once=True)
    assert run_worker(store, worker, once=True)
    with store.connection() as db:
        result = json.loads(db.execute("SELECT output FROM turns WHERE id=?", (turn,)).fetchone()[0])
        assert result["test_status"] == "not_run" and not result["approved"]
    assert len(calls) == 1
