"""角色工具目录和执行入口，统一保存模型实际收到的工具结果。"""

import json

from pydantic import BaseModel

from . import builtin_tools, coordinator
from .active_memory import recall_snapshot
from .memory import SearchMemory, StageMemory, record_query, stage_memory


class Analyze(coordinator.Arguments):
    """统计当前输入原文，无须模型重新抄写分段，避免空白及特殊换行符被改写。"""


class ScopeJudgment(BaseModel):
    belongs: bool
    reason: str


class Toolbox:
    def __init__(self, ctx, role):
        self.ctx, self.role = ctx, role
        self.coordinator = coordinator.Coordinator(ctx, role)
        self.builtins = builtin_tools.Builtins(ctx)
        self.handed_back = False
        self.compact_requested = False
        self.analysis = None
        self.report = None
        self.registry = {**coordinator.COMMON, **(coordinator.MAIN if role == "router" else coordinator.WORKER), **builtin_tools.TOOLS}
        self.registry["compact"] = (coordinator.Arguments, "在本批工具全部执行并记录结果后，将对话归档并生成摘要，释放上下文空间。无参数。")
        if role == "worker":
            self.registry["analyze_text"] = (Analyze, "直接统计当前输入 segments 的非空行，无分段时统计当前消息。无须传参，原文由程序读取，在 Docker 中逐段执行。")
            self.registry["memory_stage"] = (StageMemory, "暂存一条可共享的长期记忆候选及其真实证据，交给 Dream 复核。")
            self.registry["memory_search"] = (SearchMemory, "用关键词、自然语言或错误特征查询已发布的共享记忆，注意核对原文适用条件。")

    def names(self):
        return sorted(self.registry)

    def schemas(self):
        return [{"type": "function", "function": {"name": name, "description": description,
                "parameters": schema.model_json_schema()}}
                for name, (schema, description) in self.registry.items()]

    def belongs(self, key, body):
        """先判断后续输入是否属于任务，业务工具和答复生成前完成这一步。"""
        original = self.ctx.initial_prompt()
        if self.role != "worker" or not body.get("trigger_id") or body["trigger_id"] == original.get("trigger_id"):
            return True
        if body["message"]["sender_id"] == "router":
            return True
        from .llm import request

        context = {"original_request": original["message"], "current_message": body["message"],
                   "replies_to": body.get("replies_to")}
        decision = self.ctx.effect(key, lambda: request([
            {"role": "system", "content": "判断新消息是否属于当前任务。原任务的补充、修改、询问状态、代号或细节都属于原任务。"
             "明确提出另一项独立工作或切换到其他任务时不属于。只输出 JSON，例如 {\"belongs\":true,\"reason\":\"补充要求\"}。"},
            {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
        ], schema=ScopeJudgment), inputs=context, replay="safe")
        return decision["belongs"]

    def filter_steers(self, index, steers):
        accepted = []
        for number, body in enumerate(steers):
            if self.role == "router" or self.belongs(f"scope.steer.{index}.{number}", body):
                accepted.append(body)
            else:
                result = self.execute(f"handback.steer.{index}.{number}", "orchestrator_trigger_handback",
                                      json.dumps({"trigger_id": body["trigger_id"], "reason": "后续消息超出当前任务原始范围"}))
                # 普通消息可退回 Router。已绑定任务的 /立即 消息超出范围时已在原聊天里登记拒绝回执。
                if not result.get("queued") and not result.get("rejected"):
                    raise RuntimeError("后续消息退回失败，需要核对路由状态")
        return accepted

    def execute(self, key, name, arguments):
        if name not in self.registry:
            return {"error": "当前角色没有该工具"}
        try:
            args = self.registry[name][0].model_validate_json(arguments)
        except ValueError as exc:
            return {"error": str(exc)}
        if name == "memory_stage":
            return stage_memory(self.ctx, key, args)
        if name == "memory_search":
            # 独立检查点让评分可以核对交互来源，工具返回值仍只面向正式记忆。
            self.ctx.atomic("memory.signal." + key, None, lambda db: record_query(self.ctx, key, args.query))
            # 搜索也在事务外完成，模型通过同一个 Markdown 引用传输读取结果。
            # 保留原始用户指定的环境，改写后的检索词不能扩大到别的适用范围。
            current = self.ctx.prompt["message"]["text"] if self.ctx.prompt.get("trigger_id") else None
            return recall_snapshot(self.ctx, key, args.query, current=current, manual=True)
        if name.startswith("orchestrator_"):
            def apply(db):
                # 一个工具调用的已知拒绝不留下半次副作用，错误文本同样保存为工具结果。
                db.execute("SAVEPOINT coordinator_tool")
                try:
                    value = self.coordinator.execute(db, name, args)
                except (ValueError, KeyError) as exc:
                    db.execute("ROLLBACK TO coordinator_tool")
                    value = {"error": str(exc)}
                db.execute("RELEASE coordinator_tool")
                return value

            value = self.ctx.atomic(key, [name, args.model_dump()], apply)
            self.handed_back = (name == "orchestrator_trigger_handback" and value.get("queued", False)
                                and args.trigger_id == self.ctx.prompt.get("trigger_id"))
            if name == "orchestrator_report" and value.get("reported"):
                self.report = args.model_dump()
        elif name == "compact":
            # 先持久化已接受的请求，Pi 会在整个工具批次闭合后统一压缩。
            value = self.ctx.atomic(key, [name, args.model_dump()], lambda db: {"requested": True})
            self.compact_requested = True
        elif name == "analyze_text":
            # 入库原文是工具输入的唯一来源；模型只选择调用，不能无意改写待统计文本。
            segments = self.ctx.prompt.get("segments") or [self.ctx.prompt["message"]["text"]]
            value = self.ctx.run_job(key, "analyze_text", {"segments": segments}, replay="safe")
            self.analysis = value
        else:
            def call():
                try:
                    return self.builtins.execute(key + "/operation", name, args)
                except (ValueError, OSError) as exc:
                    return {"error": str(exc)}

            value = self.ctx.effect(key, call, inputs=[name, args.model_dump()], replay="safe")
        if isinstance(value, dict) and value.get("state") in ("done", "failed") and "job_id" in value:
            self.builtins.completed_jobs.add(value["job_id"])
        return value
