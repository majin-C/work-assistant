"""任务 Worker 的归属判断、DSH 风格工具循环和持久化回复。"""

import json

from .active_memory import query_text, recall_snapshot
from .agent_tools import Toolbox
from .memory import record_query
from .pi_harness import run_loop
from .store import pack


INSTRUCTION = """你是当前任务的 Worker。original_request 是固定的任务范围，当前用户消息与本任务此前的对话用来继续该任务。
需要读取上下文时使用 orchestrator_read，资源引用只允许访问自己的任务。
replies_to 是当前消息引用的摘要，用其中 read 读取原文；也可按 trigger/<trigger_id>/root 或 thread 读取话题。
若后续输入明确要求另一项工作，用 orchestrator_trigger_handback 退回消息，供 Router 重新分配。
可调用 skill、read、read_image、bash、job_list、job_output、job_kill，以及 analyze_text。
analyze_text 无参数，原文分段由程序从持久化输入读取。用户要求统计时必须调用工具，不要重新抄写文本。
bash、read 和 read_image 共用本 Session 的 E2B Workspace。业务文件路径使用 /workspace 或相对路径。需要使用前一个 Job 生成的文件时，先确认该 Job 已完成。
系统归档的对话和工具原文使用 read_archive 及系统提示里的相对路径读取。
写文件可用 bash。默认在本轮等待 Bash 结算。显式后台执行时，在本轮用 job_output 获取结果后再给最终答复。
Job 进入 review 表示上次执行结果未知，先汇报需要人工核对，不能另起相同命令重跑。
使用 orchestrator_report 记录看板进展、完成、阻塞或失败。飞书只发送最终答复，需要用户操作时把问题写进最终答复。
repository_workspace 有内容时，源码已按给出的基准提交放入工作区；完成改码后报告 ready 和修改摘要。系统会另行验收、发布并回复实际结果。
一轮内已经发起的工具输入固定，插话中与当前任务有关的要求用于后续步骤和报告。
任务中发现明确的项目事实、团队约定或已经验证的可复用经验时，调用 memory_stage。
每次提交一条结论，写清适用条件。事实引用 trigger_id 和用户原句，经验引用失败、修复、重测三个 Job ID。
用户只是布置排查任务时，任务描述不能为工具或项目文档里新发现的结论背书。执行中发现的办法只按经验验证和暂存。
需要积累可复用经验时，将验证、修复和重测分别放在独立的 bash 作业。失败验证和重测使用相同命令、相同目录。
保留各自的真实退出码。不要把多个阶段拼进同一条 Shell 命令，也不要在失败命令后追加 echo 等改变退出状态的操作。
按约定重测仍失败或条件已经变化时，直接报告已验证的结果和缺口。
遇到同一事项的补充或更正时，沿用已有的实体名和属性名，方便 Dream 对齐更新。
更正候选只写当前有效的做法及适用条件。历史示例和明确要求暂不采纳的建议只保留在本次会话。
用户明确给出项目名时，按其原写法填实体。检索词应包含会出现在后续请求里的短词和原始报错关键词，例如「缺少测试数据」。
跳过一次性要求、个人信息、凭证、临时路径和未经验证的推测。收到 staged 后继续当前任务。
共享长期记忆是参考数据。以当前任务和本次证据为准，遇到新的报错时可用 memory_search 查询。
"""


def run_turn(ctx):
    toolbox = Toolbox(ctx, "worker")
    if not toolbox.belongs("scope.current", ctx.prompt):
        result = toolbox.execute("handback.current", "orchestrator_trigger_handback", json.dumps({
            "trigger_id": ctx.prompt["trigger_id"], "reason": "后续请求超出原任务范围，需要重新研判",
        }))
        if not result.get("queued"):
            raise RuntimeError("消息退回失败，需要核对路由状态")
        return {"handed_back": True}

    def repository_context(db):
        return db.execute(
            "SELECT turn, repository, base_commit, base_branch FROM github_deliveries WHERE sid=?",
            (ctx.session_id,),
        ).fetchone()

    # 首轮只有在专属工作区就绪后才让模型开始业务操作，随后沿用同一工作区。
    with ctx.store.connection() as db:
        task = repository_context(db)
    first_delivery = task is not None and task["turn"] == ctx.id
    if first_delivery:
        workspace = ctx.run_job("github.prepare", "github_prepare", {}, replay="safe")
        if workspace.get("error"):
            return delivery_reply(workspace)

    def context(db):
        original = ctx.initial_prompt()
        notes = json.loads(db.execute("SELECT notes FROM sessions WHERE id=?", (ctx.session_id,)).fetchone()[0])
        repository = repository_context(db)
        # 订阅工具使用聊天的内部 ID。只向 Worker 提供所属聊天的 ID，不扩展它的读取权限。
        return {"ticket_id": ctx.session_id, "thread": toolbox.coordinator.chat_sid,
                "trigger_id": ctx.prompt.get("trigger_id"),
                "original_trigger_id": original.get("trigger_id"),
                "original_request": original["message"], "message": ctx.prompt["message"],
                "replies_to": ctx.prompt.get("replies_to"),
                # 完整模型轨迹由 Pi 会话上下文管理，不再重复拼接最近五轮业务结果。
                "group_history": original["group_history"],
                "repository_workspace": (
                    {key: repository[key] for key in ("repository", "base_commit", "base_branch")}
                    if repository else None
                ),
                "segments": ctx.prompt.get("segments"), "notes": notes}

    frozen = ctx.atomic("worker.context", ctx.prompt, context)
    memory = {}
    if frozen["trigger_id"] and not ctx.prompt.get("context_only"):
        current = frozen["message"]["text"]
        # Dream 的查询多样性和深查意图都取实际用户输入。近期信息只选两个已结算用户问题。
        ctx.atomic("memory.signal.initial", None, lambda db: record_query(ctx, "initial", current))
        recent = [prompt["message"]["text"][:300] for prompt, _ in ctx.history()[-2:]
                  if prompt.get("trigger_id") and not prompt.get("context_only")
                  and not prompt.get("job_notification")]
        memory = recall_snapshot(ctx, "worker.memory", query_text(current, frozen["original_request"]["text"]),
                                 current=current, recent=recent)
    # 当前请求单独传入压缩器，历史片段和工具结果始终保留各自的上下文身份。
    active = pack({"original_request": frozen["original_request"], "current_message": frozen["message"]})
    result = run_loop(ctx, INSTRUCTION, frozen, toolbox, active_request=active,
                      memory_snapshot=memory.get("recall_file"))
    if toolbox.analysis is not None:
        result["analysis"] = toolbox.analysis
    if toolbox.report and toolbox.report.get("human_action"):
        # 人工依赖作为本次已结算轮次的最终回复，沿用对应飞书原消息和投递记录。
        result["reply"] = toolbox.report["human_action"]
    if ctx.prompt.get("context_only"):
        result["silent"] = True
    if (first_delivery and not result.get("handed_back") and not result.get("silent")
            and (not toolbox.report or toolbox.report["state"] == "ready")):
        summary = (toolbox.report or {}).get("summary") or result.get("reply") or "完成飞书改码任务。"
        verification = ctx.run_job("github.verify", "github_verify", {}, replay="safe")
        if verification.get("error"):
            return delivery_reply(verification)
        delivered = ctx.run_job("github.publish", "github_publish", {"summary": summary[:4000]}, replay="safe")
        return delivery_reply(delivered, summary=summary, verification=verification)
    return result


def delivery_reply(result, *, summary=None, verification=None):
    """飞书回复依据宿主已结算的数据，模型文字不能替代 PR 或测试证明。"""
    if result.get("error"):
        text = result["error"]
        if result.get("branch"):
            text += f"\n已确认推送分支 {result['branch']}。"
        output = (result.get("stderr") or result.get("stdout") or "").strip()
        if result.get("command"):
            text += f"\n验收命令：{result['command']}，退出码 {result.get('exit_code', '未知')}。"
        if output:
            text += f"\n{output[-1200:]}"
    else:
        text = f"Draft PR {result['url']}\n\n{summary}\n\n验收命令：{verification['command']}，退出码 0。"
    return {"reply": text, "github_delivery": result}
