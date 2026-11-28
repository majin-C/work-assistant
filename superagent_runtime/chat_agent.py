"""任务 Worker 的归属判断、DSH 风格工具循环和持久化回复。"""

import json

from .agent_tools import Toolbox
from .llm import run_loop


INSTRUCTION = """你是当前任务的 Worker。original_request 是固定的任务范围，当前用户消息与 task_history 用来继续该任务。
需要读取上下文时使用 orchestrator_read，资源引用只允许访问自己的任务。
replies_to 是当前消息引用的摘要，用其中 read 读取原文；也可按 trigger/<trigger_id>/root 或 thread 读取话题。
若后续输入明确要求另一项工作，用 orchestrator_trigger_handback 退回消息，供 Router 重新分配。
可调用 skill、read、read_image、bash、job_list、job_output、job_kill，以及 analyze_text。
analyze_text 无参数，原文分段由程序从持久化输入读取。用户要求统计时必须调用工具，不要重新抄写文本。
bash 在隔离的 Linux Docker 工作区运行，文件路径使用 /workspace 或相对路径，不能读取宿主项目或凭证。
写文件可用 bash。命令较长时 run_in_background=true，之后用 job_output 查看。
后台 Job 完成会单独通知，不要反复轮询等待。若结果已在前一轮汇报，系统会去重该通知。
Job 进入 review 表示上次执行结果未知，先汇报需要人工核对，不能另起相同命令重跑。
使用 orchestrator_report 报告进展、完成、阻塞或失败，最终使用自然语言给用户答复。
一轮内已经发起的工具输入固定，插话中与当前任务有关的要求用于后续步骤和报告。
"""


def run_turn(ctx):
    toolbox = Toolbox(ctx, "worker")
    notification = ctx.prompt.get("job_notification")
    if notification:
        # 原轮已经读取并汇报的后台结果不再产生第二份用户回复。
        history = ctx.history()
        if any(notification["job_id"] in result.get("observed_jobs", []) for _, result in history):
            return {"silent": True}
    if not toolbox.belongs("scope.current", ctx.prompt):
        result = toolbox.execute("handback.current", "orchestrator_trigger_handback", json.dumps({
            "trigger_id": ctx.prompt["trigger_id"], "reason": "后续请求超出原任务范围，需要重新研判",
        }))
        if not result.get("queued"):
            raise RuntimeError("消息退回失败，需要核对路由状态")
        return {"handed_back": True}

    def context(db):
        original = ctx.initial_prompt()
        history = [{"message": prompt["message"], "result": result} for prompt, result in ctx.history()[-5:]]
        notes = [row[0] for row in db.execute("SELECT text FROM task_notes WHERE sid=? ORDER BY id", (ctx.session_id,))]
        # 订阅工具使用聊天的内部 ID。只向 Worker 提供所属聊天的 ID，不扩展它的读取权限。
        return {"ticket_id": ctx.session_id, "thread": toolbox.coordinator.chat_sid,
                "trigger_id": ctx.prompt.get("trigger_id"),
                "original_request": original["message"], "message": ctx.prompt["message"],
                "replies_to": ctx.prompt.get("replies_to"),
                "group_history": original["group_history"], "task_history": history,
                "segments": ctx.prompt.get("segments"), "notes": notes, "job_notification": notification}

    frozen = ctx.atomic("worker.context", ctx.prompt, context)
    result = run_loop(ctx, INSTRUCTION, frozen, toolbox)
    if toolbox.analysis is not None:
        result["analysis"] = toolbox.analysis
    result["observed_jobs"] = sorted(toolbox.builtins.completed_jobs)
    if ctx.prompt.get("context_only") or (toolbox.report and toolbox.report.get("human_action")):
        result["silent"] = True
    return result
