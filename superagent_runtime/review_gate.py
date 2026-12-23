"""按每次交付边界驱动审查，Pi 重放时从同一批检查点重建轮次和增量基准。"""

from pydantic import Field

from . import llm, subagent
from .coordinator import Arguments
from .store import pack


class Scope(Arguments):
    required: list[str] = Field(min_length=1)
    unnecessary: list[str]
    tests: list[str] = Field(min_length=1)


def snapshot(ctx, key, base=None, repository_base=None):
    # 和 Bash 共用工作区串行队列。即使模型提前收尾，也要等待后台写入真正完成。
    return ctx.run_job(key, "review_snapshot", {"base": base, "repository_base": repository_base}, replay="safe")


class ReviewGate:
    def __init__(self, ctx, context):
        self.ctx = ctx
        self.repository_base = (context.get("repository_workspace") or {}).get("base_commit")
        self.original = self.previous = None
        self.failures = 0
        self.feedback = ""
        self.approved = None

    def before_bash(self):
        # 独立工作区可能没有 Git 仓库，因此在第一条可能写文件的命令前记录原始树。
        if self.original is None:
            self.original = snapshot(self.ctx, "review.start", repository_base=self.repository_base)["tree"]

    def check(self, request):
        if self.original is None:
            return
        ctx = self.ctx
        key = f"pi.tool.review.{self.failures}"
        incremental = self.failures >= 3
        base = self.previous if incremental else self.original
        changes = snapshot(ctx, f"review.end.{self.failures}", base, self.repository_base)
        tree = changes["tree"]
        if tree == self.original and not self.failures:
            return

        # 第四次起只把本次修复的 diff 送给新上下文。之前未解决的问题仍需用测试证据核实。
        task = {"requirements": request, "previous_findings": self.feedback,
                "mode": "incremental" if incremental else "full", "diff": changes["diff"]}
        if incremental:
            def plan():
                return llm.request([
                    {"role": "system", "content": "你是独立审查员。先根据真实需求、上次阻塞项及新改动界定范围。"
                     "仅输出 JSON，required 为必要行为，unnecessary 为非必要调整，tests 为有判别力的测试，均为字符串数组。"
                     "不输出推理过程。不把风格或无关旧问题当作阻塞项。"},
                    {"role": "user", "content": pack(task)},
                ], schema=Scope)

            task["scope"] = ctx.effect(key + ".scope", plan, inputs=task.copy(), replay="safe",
                                       observation=("model", "subAgent.scope"))

        result = ctx.observe_tool(key, "subAgent", lambda: subagent.review(ctx, key, task))
        if result.get("approved"):
            self.approved = tree
            return
        self.previous = tree
        self.failures += 1
        self.feedback = result["report"]
        # 模型有时会把失败误判为通过。下一轮同时保留独立的退出码，避免增量模式遗忘失败。
        if result["test_status"] != "passed":
            self.feedback += pack({"status": result["test_status"], "tests": result["tests"]})
        return {"instruction": "强制审查未通过。按原需求修复必要问题并重测，勿做无关改动。"
                "如有误报请提供可复核的测试证据。完成后系统会再次审查。", "review": result}
