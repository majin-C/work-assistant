"""主会话的语义路由，引用规则已确定目标的消息由 Worker 自行判断归属。"""

import json

from .agent_tools import Toolbox
from .pi_harness import run_loop
from .messages import message_view
from .store import pack


INSTRUCTION = """你是 Router 主会话，负责当前聊天的消息研判、任务分配、协调和回复。
每次输入有 trigger_id。先用 orchestrator_eval 或 orchestrator_read 核对消息及同聊天任务。
input.replies_to 是被引用消息的摘要；用 trigger/<trigger_id>/parent、root、thread 读取原文及话题。
判断顺序：明确属于已有任务的补充用 orchestrator_route attach；独立工作用 accept；
input.steer_now 为 true 时，只能向明确属于的现有任务提交 attach；无法确定任务时，请用户引用目标任务消息，不要创建新任务。
代码编写、工具执行、文件处理、统计分析等业务工作，无论多简单，都必须 accept 或 attach 给 Worker。
主会话基础工具仅用于路由研判所需的检查，不能代替 Worker 完成用户请求的业务任务。
闲聊、问候、无需建立任务的问题可用 orchestrator_reply 直接答复，然后 route ignore。
不确定具体指哪个任务时向用户澄清，然后 ignore，等待下一条明确回复。
单独出现的新内容应按新任务处理，不能仅因为同一个聊天而附加到旧任务。
排除 excluded_tickets 中已经退回该消息的任务。用户明确停止某任务时用 stop。
accept 的 title/scope 要忠实于用户要求，不扩展需求。原文分段由输入 segments 提供。
规则已经交付 Worker 的消息由该 Worker 处理，只有退回后才重新研判。
工具结果才代表提交成功。完成分配后结束本轮，不重复给用户发送 Worker 将提供的结果。
job_notification 是先前检查作业的完成通知。读取对应 Job 结果并处理后续协调，不重新分配原触发消息。
业务文件工具使用本 Session 的 E2B Workspace。系统归档通过 read_archive 按相对路径读取。
"""


def run_turn(ctx):
    toolbox = Toolbox(ctx, "router")
    notification = ctx.prompt.get("job_notification")
    if notification and any(notification["job_id"] in result.get("observed_jobs", []) for _, result in ctx.history()):
        # 与 Worker 使用同样的已读结果规则，主会话检查工具也不会因完成通知重复回复。
        return {"silent": True}
    trigger = ctx.prompt["trigger_id"]
    report = ctx.prompt.get("worker_report")
    if report:
        # 普通报告已经是任务状态事实。需要用户动作时，通过主会话交付一个明确问题。
        if report.get("human_action"):
            # 问题由协调器关联回原始输入，Worker 本轮的静默结果不会重复交付。
            ctx.atomic("router.attention", report,
                       lambda db: toolbox.coordinator.router.reply(db, trigger, report["human_action"]))
        return {"silent": True, "report_received": True}

    def context(db):
        row = toolbox.coordinator.trigger(db, trigger)
        return {"trigger_id": trigger, "input_state": row["routing_state"], "input": json.loads(row["body"]),
                "excluded_tickets": json.loads(row["excluded"]), "thread": row["sid"],
                "related_tickets": toolbox.coordinator.tickets(db),
                "recent_messages": [message_view(json.loads(item["payload"]), item["at"]) for item in reversed(db.execute(
                    "SELECT payload,at FROM messages WHERE sid=? AND state='done' ORDER BY seq DESC LIMIT 5", (ctx.session_id,)
                ).fetchall())],
                "recent_replies": [json.loads(item[0])["text"] for item in reversed(db.execute(
                    "SELECT body FROM events WHERE sid=? AND kind='message.reply' ORDER BY id DESC LIMIT 5", (ctx.session_id,)
                ).fetchall())],
                "job_notification": ctx.prompt.get("job_notification")}

    frozen = ctx.atomic("router.context", ctx.prompt, context)
    result = run_loop(ctx, INSTRUCTION, frozen, toolbox, active_request=pack(frozen["input"]["message"]))
    with ctx.lease.write() as db:
        row = db.execute("SELECT routing_state,source,raw FROM messages WHERE id=?", (trigger,)).fetchone()
        if row["routing_state"] == "pending":
            # 只有一句自然语言而没有提交路由决定时，明确留在核对状态，避免静默丢弃输入。
            db.execute("UPDATE messages SET routing_state='review' WHERE id=?", (trigger,))
            ctx.store.event(db, ctx.session_id, "message.review", {"trigger_id": trigger, "reason": "模型未提交路由决定"})
            if row["source"] == "feishu" and row["raw"] is not None:
                # 原消息能收到明确的处理结果，用户可通过引用目标任务重新指定。
                toolbox.coordinator.router.reply(db, trigger, "这条消息还未安排执行。若要继续已有任务，请引用该任务的消息并说明要求。")
    return {**result, "silent": True, "observed_jobs": sorted(toolbox.builtins.completed_jobs)}
