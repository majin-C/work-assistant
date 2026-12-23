"""本机看板的只读查询。返回值由展示字段显式组成，与运行时原文隔离。"""

import json
import time
from typing import Literal

from .runtime import IDLE_SECONDS
from .supervisor import pool_status
from .tool_diagnostics import job_outcome, tool_error


TaskState = Literal["paused", "pausing", "ready", "running", "waiting", "review", "done", "failed", "idle", "stopped"]
SessionRole = Literal["router", "worker", "dream"]
TASK_COLUMNS = {
    "queued": ("idle", "ready"),
    "active": ("paused", "pausing", "running", "waiting", "review"),
    "closed": ("done", "failed", "stopped"),
}

# 看板的任务范围与单聊天快照一致。收到过真实飞书事件的会话单独标记来源。
TASKS = """SELECT t.id, t.parent, t.role, t.title, t.state, c.chat_type, c.chat_id, c.title AS chat_name,
                  EXISTS(SELECT 1 FROM messages m WHERE m.sid=c.id AND m.source='feishu'
                         AND m.direction='in' AND m.raw IS NOT NULL) AS is_feishu
           FROM sessions t JOIN sessions c ON t.parent=c.id
           WHERE t.role IN ('worker','dream') AND c.role='router'"""
ACTIVE_TASKS = TASKS + " AND NOT EXISTS(SELECT 1 FROM session_archives a WHERE a.sid=t.id)"


def _summary(task, activity):
    """只保留阻塞原因、状态和后台作业标识，供两个页面共用。"""
    jobs = [{field: row[field] for field in ("job_id", "turn_id", "tool", "state", "background")}
            for row in activity["jobs"]]
    current = activity["current_turn"]
    blocked = current["blocked_on"] if current else None
    if blocked and blocked.get("job_id"):
        tool = next((job["tool"] for job in jobs if job["job_id"] == blocked["job_id"]), None)
        blocked = {**blocked, "tool": tool}
    return {"task_id": task["id"], "title": task["title"], "chat_type": task["chat_type"],
            "chat_id": task["chat_id"], "chat_name": task["chat_name"], "is_feishu": bool(task["is_feishu"]),
            "state": activity["state"], "blocked_on": blocked,
            "current_turn": current["turn_id"] if current else None,
            "background_jobs": [job for job in jobs if job["background"]]}


def task_list(store, state, limit, offset):
    """在同一 SQLite 视图中顺序筛选，找到一页以及下一页是否存在。"""
    tasks = []
    with store.connection() as db:
        db.execute("BEGIN")
        rows = db.execute(ACTIVE_TASKS + " ORDER BY (SELECT max(id) FROM turns WHERE sid=t.id) DESC, t.id")
        for row in rows:
            activity = store.task_activity(db, row["id"], row["state"])
            if state is not None and activity["state"] != state:
                continue
            if offset:
                offset -= 1
                continue
            tasks.append(_summary(row, activity))
            if len(tasks) > limit:
                break
    return {"tasks": tasks[:limit], "has_more": len(tasks) > limit}


def task_board(store, state, limit, offset):
    """按列分页，防止已结束的任务占满一页，隐藏仍排队的工作。"""
    columns = {column: {"total": 0, "tasks": []} for column in TASK_COLUMNS}
    group = {state: column for column, states in TASK_COLUMNS.items() for state in states}
    with store.connection() as db:
        db.execute("BEGIN")
        for row in db.execute(ACTIVE_TASKS + " ORDER BY (SELECT max(id) FROM turns WHERE sid=t.id) DESC, t.id"):
            activity = store.task_activity(db, row["id"], row["state"])
            if state is not None and activity["state"] != state:
                continue
            column = columns[group[activity["state"]]]
            if offset <= column["total"] < offset + limit:
                column["tasks"].append(_summary(row, activity))
            column["total"] += 1
    return {"columns": columns, "has_more": any(c["total"] > offset + limit for c in columns.values())}


def _waiting_turns(db, sid):
    # 保留轮次顺序和插话数量。看板不读取请求正文或工具参数。
    return db.execute(
        """SELECT t.id,t.state,t.until,t.wait_sid,(SELECT count(*) FROM inbox i
               WHERE i.turn=t.id AND i.placement IS NULL) AS pending_messages
           FROM turns t WHERE t.sid=? AND t.state NOT IN ('done','failed') ORDER BY t.id""", (sid,),
    )


def _turn_record(row, now):
    value = dict(row)
    # 崩溃后的租约可能仍在库中保存 running。过期的记录不计作正在占用进程。
    if value["state"] == "running" and value["until"] <= now:
        value["state"] = "interrupted"
    del value["until"]
    return value


def _session_counts(db):
    counts = dict.fromkeys(("router", "worker", "dream"), 0)
    counts.update({row["role"]: row["total"] for row in db.execute(
        """SELECT role,count(*) AS total FROM sessions WHERE role IN ('router','worker','dream')
           AND NOT EXISTS(SELECT 1 FROM session_archives WHERE sid=sessions.id) GROUP BY role""")})
    return counts


def session_list(store, role, limit, offset, selected, *, archived=False):
    """同一快照返回全局分布、列表和所选 Session 的当前队首。"""
    source = """SELECT s.id,s.role,s.title,s.chat_type,s.state,s.parent,a.archived_at,
                       c.title AS parent_name,c.chat_type AS parent_type,
                       (SELECT max(id) FROM turns WHERE sid=s.id) AS last_turn,
                       (SELECT count(*) FROM turns WHERE sid=s.id AND state NOT IN ('done','failed')) AS pending
                """
    tables = """FROM sessions s LEFT JOIN sessions c ON c.id=s.parent
                               LEFT JOIN session_archives a ON a.sid=s.id"""
    where = " WHERE s.role IN ('router','worker','dream') AND a.sid IS "
    where += "NOT NULL" if archived else "NULL"
    params = (role,) if role else ()
    if role:
        where += " AND s.role=?"
    with store.connection() as db:
        db.execute("BEGIN")
        counts = _session_counts(db)
        matching = tables + where
        total = db.execute("SELECT count(*) " + matching, params).fetchone()[0]
        rows = [dict(row) for row in db.execute(source + matching + " ORDER BY archived_at DESC,last_turn DESC,s.id LIMIT ? OFFSET ?",
                                               (*params, limit, offset))]
        detail = None
        if selected:
            row = db.execute(source + matching + " AND s.id=?", (*params, selected)).fetchone()
            if row is None:
                return None
            now = time.time()
            detail = dict(row)
            detail["turns"] = [_turn_record(turn, now) for turn in _waiting_turns(db, selected)]
            detail["archive_blocker"] = (store.archive_blocker(db, selected)
                                         if not archived and detail["role"] != "router" else None)
            detail["tasks"] = [dict(task) for task in db.execute(
                """SELECT id,title,role FROM sessions WHERE parent=? AND role IN ('worker','dream')
                   AND NOT EXISTS(SELECT 1 FROM session_archives WHERE sid=sessions.id)
                   ORDER BY (SELECT max(id) FROM turns WHERE sid=sessions.id) DESC,id""", (selected,))]
    return {"counts": counts, "sessions": rows, "selected": detail, "has_more": total > offset + limit}


def process_overview(store):
    """与扩容决策读取相同的槽位和候选队列，不枚举主机上的其他程序或读取命令行。"""
    with store.connection() as db:
        db.execute("BEGIN")
        now = time.time()
        pulse = db.execute("SELECT changed FROM process_slots WHERE name='supervisor'").fetchone()
        result = {"counts": _session_counts(db), "online": False, "processes": [], "pools": {}}
        # 独立启动 API 时可能读到之前异常关停的 PID。超过五次调度周期不再显示为在线。
        if not pulse or now - pulse["changed"] > 5:
            return result
        result.update(online=True, idle_seconds=IDLE_SECONDS, pools=pool_status(db, now))
        # 只返回任务标题和用于跳转的标识，绝不把聊天正文、提示词或工具参数发给前端。
        for row in db.execute("""
            SELECT p.name,p.pid,p.state,p.started,p.changed,p.turn_id,j.name AS tool,s.title,
                   CASE WHEN s.role='worker' AND parent.role='router' THEN s.id END AS task_id
              FROM process_slots p LEFT JOIN turns t ON t.id=p.turn_id
              LEFT JOIN sessions s ON s.id=t.sid LEFT JOIN sessions parent ON parent.id=s.parent
              LEFT JOIN jobs j ON j.id=p.job_id
             ORDER BY CASE WHEN p.name GLOB 'agent-*' THEN 0 WHEN p.name GLOB 'tool-*' THEN 1
                           WHEN p.name='supervisor' THEN 2 ELSE 3 END, p.name
        """):
            item = dict(row)
            # 两个池里的所有编号都允许空闲退出，其他角色继续常驻。
            item["elastic"] = item["name"].startswith(("agent-", "tool-"))
            started, changed = item.pop("started"), item.pop("changed")
            item["uptime"] = max(0, int(now - started)) if started else None
            item["idle_for"] = max(0, int(now - changed)) if item["state"] == "idle" else None
            result["processes"].append(item)
        return result


def execution_overview(store, limit=20, offset=0):
    """从认领所用的业务表投影当前队列，区分待执行、有效执行和本队列的前序阻塞。"""
    with store.connection() as db:
        db.execute("BEGIN")
        now = time.time()
        counts = _session_counts(db)
        queues = {key: {"states": {}, "items": [], "total": 0} for key in ("router", "worker", "tool", "dream")}

        def append(key, row):
            queue = queues[key]
            value = _turn_record(row, now)
            state = value["state"]
            queue["states"][state] = queue["states"].get(state, 0) + 1
            if offset <= queue["total"] < offset + limit:
                queue["items"].append(value)
            queue["total"] += 1

        for turn in db.execute(
            """SELECT t.id,t.sid,s.role,s.title,s.chat_type,s.parent,t.state,t.until,t.wait_sid,
                      CASE WHEN s.role='dream' THEN min(t.id) OVER (PARTITION BY s.role)
                           ELSE min(t.id) OVER (PARTITION BY t.sid) END AS head
               FROM turns t JOIN sessions s ON s.id=t.sid
               WHERE t.state NOT IN ('done','failed') AND s.role IN ('router','worker','dream') ORDER BY t.id"""
        ):
            append(turn["role"], turn)
        for job in db.execute(
            """SELECT j.id,j.name AS tool,j.state,j.until,j.turn,t.sid,s.title,s.parent,j.background,
                      CASE WHEN j.name IN ('bash','read','read_image') THEN
                          first_value(j.id) OVER (PARTITION BY t.sid,j.name IN ('bash','read','read_image') ORDER BY j.rowid)
                          ELSE j.id END AS head
               FROM jobs j JOIN turns t ON t.id=j.turn JOIN sessions s ON s.id=t.sid
               WHERE j.state IN ('ready','running','review') ORDER BY j.rowid"""
        ):
            append("tool", job)
        # 飞书收发和待投递插话是辅助队列，和真正被 Worker 认领的轮次分别计数。
        support = {"feishu_in": 0, "feishu_out": 0}
        support.update({f"feishu_{row['direction']}": row["total"] for row in db.execute(
            """SELECT direction,count(*) AS total FROM messages WHERE source='feishu'
               AND state IN ('ready','running') AND (direction='out' OR raw IS NOT NULL) GROUP BY direction""")})
        support["inbox"] = db.execute(
            """SELECT count(*) FROM inbox i JOIN turns t ON t.id=i.turn
               WHERE i.placement IS NULL AND t.state NOT IN ('done','failed')""").fetchone()[0]
    return {"counts": counts, "queues": queues, "support": support,
            "has_more": any(queues[key]["total"] > offset + limit for key in ("router", "worker", "tool"))}


def _step(kind, name, state):
    return {"kind": kind, "name": name, "state": state, "duration_ms": None, "queue_ms": None, "attempt": None}


def _tool_step(name, state, reason=None):
    """每次实际执行单独说明。状态未知时不能将之后成功或失败的作业结果归给这一次。"""
    item = _step("tool", name, state)
    if state == "failed":
        item["reason"] = reason or "未记录具体错误原因"
    elif state == "review":
        item["reason"] = reason or "执行结果未知，需人工核对"
    elif state == "stopped":
        item["reason"] = reason or "任务或作业已被取消"
    elif state == "interrupted":
        item["reason"] = "执行租约已失效，未收到本次执行的完成记录"
    return item


def _turn_jobs(db, turn_id):
    """同轮作业只查询一次，时间线、历史检查点和 GitHub 阶段共用相同的结算判断。"""
    # job_kill 可在 Bash 运行中登记取消。识别已确认的请求时只使用作业 ID，不能展示自由填写的取消原因。
    # 只读取诊断所需字段和非零退出时的错误尾部，命令、stdout、文件内容和图片都不出库。
    rows = db.execute(
        """SELECT id,key,name,state,epoch,until,
                  coalesce(error,json_extract(result,'$.error')) AS error,
                  json_extract(result,'$.exit_code') AS exit_code,
                  json_extract(result,'$.timed_out') AS timed_out,
                  json_extract(result,'$.review') AS review,
                  CASE WHEN json_extract(result,'$.exit_code')!=0
                       THEN substr(json_extract(result,'$.stderr'),-2048) END AS stderr,
                  CASE WHEN state='failed' AND name='bash' THEN EXISTS (
                      SELECT 1 FROM turns t JOIN steps s ON t.id=s.turn
                      WHERE t.sid=(SELECT sid FROM turns WHERE id=j.turn) AND t.id>=j.turn
                        AND s.key GLOB 'pi.tool.*' AND json_extract(s.spec,'$[1][0]')='job_kill'
                        AND json_extract(s.value,'$.cancel_requested')=1
                        AND json_extract(s.value,'$.job_id')=j.id) END AS cancelled
           FROM jobs j WHERE turn=? ORDER BY rowid""", (turn_id,))
    jobs = {}
    for row in rows:
        state, reason = job_outcome(row)
        # 本地原始字段到此为止。保留调度状态供租约核对，展示状态包含已结算的业务失败。
        job = {key: row[key] for key in ("id", "key", "name", "state", "epoch", "until")}
        job.update(outcome=state, reason=reason)
        jobs[row["key"].removesuffix("/operation")] = job
    return jobs


def _elapsed(start, end):
    """缺少边界或本机时钟倒退时返回空耗时。"""
    return (end - start) / 1_000_000 if start is not None and end is not None and end >= start else None


def _call_steps(observed, checkpoints, turn, now, requests):
    """以认领代次识别实际调用，完成边界与开始边界配对。"""
    calls = {}
    for event_id, entry in observed:
        if entry["kind"] not in ("model", "tool"):
            continue
        key = entry["key"]
        checkpoint = checkpoints.get(key)
        if checkpoint and checkpoint["job"] is not None:
            continue
        attempts = calls.setdefault(key, {})
        attempts.setdefault(entry["attempt"], []).append((event_id, entry))

    result = []
    for key, attempts in calls.items():
        # 每次按步骤键重新取本轮记录，不能使用上面扫描事件时最后遇到的工具检查点。
        checkpoint = checkpoints.get(key)
        for ordinal, (epoch, events) in enumerate(attempts.items(), 1):
            event_id, first = events[0]
            last = events[-1][1]
            state, end = last["state"], last["at_ns"]
            if state == "running":
                if ordinal == len(attempts) and checkpoint and checkpoint["state"] in ("done", "failed", "review"):
                    state, end = checkpoint["state"], None
                elif turn["epoch"] == epoch and turn["state"] == "running" and turn["until"] * 1e9 > now:
                    end = now
                else:
                    state, end = "interrupted", None
            if first["kind"] == "tool":
                # 即时工具优先使用本次失败事件。只有最后一次执行能读取当前检查点中的错误。
                reason = last.get("reason")
                if state == "failed" and not reason and ordinal == len(attempts) and checkpoint:
                    reason = tool_error(checkpoint["error"])
                item = _tool_step(first["name"], state, reason)
            else:
                item = _step(first["kind"], first["name"], state)
            item["attempt"] = ordinal if len(attempts) > 1 else None
            if first["kind"] == "model":
                # 仅展示当前认领的 HTTP 请求。缺少记录时留空，避免为历史失败猜测停止原因。
                item["requests"] = requests.get((key, epoch), [])
            if first["state"] == "running":
                item["duration_ms"] = _elapsed(first["at_ns"], end)
            result.append((event_id, item))
    return result, calls.keys()


def _job_steps(jobs, observed, now):
    """把作业事件按认领代次配对，排队只计到第一次实际认领。"""
    by_job = {}
    for event_id, entry in observed:
        if entry["kind"] == "job":
            by_job.setdefault(entry["key"], []).append((event_id, entry))

    result, step_keys = [], set()
    for key, job in jobs.items():
        events = by_job.get(job["id"])
        if not events:
            continue
        step_keys.add(key)
        queued = next((entry["at_ns"] for _, entry in events if entry["state"] == "ready"), None)
        attempts = {}
        for event_id, entry in events:
            if entry["state"] != "ready":
                attempts.setdefault(entry["attempt"], []).append((event_id, entry))
        if not attempts:
            item = _tool_step(events[0][1]["name"], job["outcome"], job["reason"])
            if job["state"] == "ready":
                item["queue_ms"] = _elapsed(queued, now)
            result.append((events[0][0], item))
            continue

        for ordinal, (epoch, history) in enumerate(attempts.items(), 1):
            event_id, first = history[0]
            last = history[-1][1]
            start = first["at_ns"] if first["state"] == "running" else None
            state, end = last["state"], last["at_ns"]
            latest = ordinal == len(attempts)
            if state == "running":
                if latest and job["state"] == "running" and job["epoch"] == epoch and job["until"] * 1e9 > now:
                    end = now
                else:
                    state = job["state"] if latest and job["state"] in ("done", "failed", "review") else "interrupted"
                    end = None
            elif state in ("review", "stopped"):
                # 行政结算和失联检测时间不能充当沙箱命令的实际结束时间。
                if state == "review" and latest and job["state"] == "done":
                    state = "done"
                end = None
            # 已确认的终态由同代次结果补充。过期认领、主动停止以及尚未确认的作业单独展示。
            reason = None
            if latest and epoch == job["epoch"] and state in ("done", "failed", "review"):
                state, reason = job["outcome"], job["reason"]
            item = _tool_step(first["name"], state, reason)
            item["attempt"] = ordinal if len(attempts) > 1 else None
            item["duration_ms"] = _elapsed(start, end)
            if ordinal == 1:
                item["queue_ms"] = _elapsed(queued, start)
                event_id = events[0][0]
            result.append((event_id, item))
    return result, step_keys


def _timeline(db, task, turn, turn_jobs):
    """按已有分派和检查点生成历史摘要，计时字段由持久化边界补充。"""
    turn_id = turn["id"]
    observed, completed, requests = [], {}, {}
    for row in db.execute("""SELECT id,kind,body FROM events WHERE sid=?
                            AND kind IN ('run.step','step.completed','model.attempt')
                            AND coalesce(json_extract(body,'$.turn_id'),json_extract(body,'$.turn'))=?
                            ORDER BY id""", (task["id"], turn_id)):
        entry = json.loads(row["body"])
        if row["kind"] == "run.step":
            observed.append((row["id"], entry))
        elif row["kind"] == "model.attempt":
            # 看板只投影明确允许的元数据。原始请求、错误正文、代码和工具参数均不在此处读取。
            fields = ("retry", "max_tokens", "finish_reason", "prompt_tokens", "completion_tokens", "error")
            requests.setdefault((entry["key"], entry["attempt"]), []).append({k: entry[k] for k in fields})
        else:
            completed[entry["key"]] = row["id"]
    routing = {entry["key"]: entry for _, entry in observed if entry["kind"] == "routing"}
    routes = db.execute(
        """SELECT id FROM events WHERE sid=? AND kind='message.routed'
           AND json_extract(body,'$.ticket_id')=? AND json_extract(body,'$.turn_id')=? ORDER BY id""",
        (task["parent"], task["id"], turn_id),
    ).fetchall()
    result = []
    for route in routes:
        timing = routing.get(str(route["id"]))
        item = _step("routing", timing["name"] if timing else "Router 分派", "done")
        if timing:
            item["duration_ms"] = _elapsed(timing["started_ns"], timing["at_ns"])
        result.append((route["id"], item))
    checkpoints = {row["key"]: dict(row, job=turn_jobs.get(row["key"])) for row in db.execute(
        """SELECT s.key,s.state,json_extract(s.spec,'$[1][0]') AS tool,
                  json_extract(s.value,'$.context_too_long') AS rejected,
                  CASE WHEN json_extract(s.value,'$.job_id') IS NULL THEN json_extract(s.value,'$.error') END AS error
           FROM steps s
           WHERE s.turn=? AND (s.key GLOB 'pi.model.*' OR
             (s.key GLOB 'pi.tool.*' AND instr(s.key,'/')=0)) ORDER BY s.rowid""",
        (turn_id,),
    )}
    now = time.time_ns()
    calls, observed_keys = _call_steps(observed, checkpoints, turn, now, requests)
    jobs, job_keys = _job_steps(turn_jobs, observed, now)
    result.extend(calls)
    result.extend(jobs)
    # 历史步骤优先用完成事件定位。没有事件的步骤按检查点顺序放在初次分派之后。
    position = routes[0]["id"] if routes else 0
    for key, row in checkpoints.items():
        position = completed.get(key, position)
        if key in observed_keys or key in job_keys:
            continue
        state = row["state"]
        if not row["job"] and state == "running" and turn["state"] in ("done", "failed"):
            state = "interrupted"
        if key.startswith("pi.model."):
            result.append((position, _step("model", "模型调用", "failed" if row["rejected"] else state)))
        elif row["job"]:
            job = row["job"]
            result.append((position, _tool_step(job["name"], job["outcome"], job["reason"])))
        # 旧的内部检查点可能没有工具名，只展示能从记录辨认的工具步骤。
        elif isinstance(row["tool"], str) and len(row["tool"]) <= 80 and row["tool"].isidentifier():
            result.append((position, _tool_step(row["tool"], "failed" if row["error"] else state,
                                               tool_error(row["error"]))))
    return [item for _, item in sorted(result, key=lambda pair: pair[0])]


def task_detail(store, task_id, turn_id):
    """先校验所选轮次属于任务，再在同一个读事务汇总状态和步骤。"""
    with store.connection() as db:
        db.execute("BEGIN")
        task = db.execute(TASKS + " AND t.id=?", (task_id,)).fetchone()
        if task is None:
            return None
        summary = _summary(task, store.task_activity(db, task_id, task["state"]))
        # 控件只属于整个业务任务。查看历史轮次时也以当前队首判断，避免操作 Dream 或归档任务。
        summary["can_pause"] = (task["role"] == "worker" and summary["state"] in ("ready", "running", "waiting")
                                and not db.execute("SELECT 1 FROM session_archives WHERE sid=?", (task_id,)).fetchone())
        turns = [dict(row) for row in db.execute(
            "SELECT id AS turn_id,state FROM turns WHERE sid=? ORDER BY id DESC", (task_id,))]
        if turn_id is not None and all(row["turn_id"] != turn_id for row in turns):
            return None
        turn = turn_id or summary["current_turn"] or (turns[0]["turn_id"] if turns else None)
        selected = db.execute("SELECT id,state,epoch,until FROM turns WHERE id=? AND sid=?",
                              (turn, task_id)).fetchone()
        jobs = _turn_jobs(db, turn) if selected else {}
        # 交付作业由宿主排队。仅从持久化结果提取看板需要的仓库、验收状态和 PR 链接。
        delivery = db.execute("""SELECT repository,base_branch,base_commit,
                    json_extract(verification,'$.exit_code') AS verify_exit_code,
                    json_extract(pull_request,'$.url') AS pull_request_url,
                    (SELECT url FROM github_issues WHERE sid=github_deliveries.sid) AS issue_url
                FROM github_deliveries WHERE sid=? AND turn=?""", (task_id, turn)).fetchone()
        github = None
        if delivery is not None:
            stages = [{"name": job["name"], "state": job["outcome"], "reason": job["reason"]}
                      for job in jobs.values() if job["name"] in ("github_prepare", "github_verify", "github_publish")]
            github = {**dict(delivery), "stages": stages}
        # 只向看板公开关联编号、版本与固定结论，避免回显来自第三方的源码和测试输出。
        review = db.execute("""SELECT r.repository,r.pr,r.base_commit,r.pushed,r.head_commit,
                            (SELECT json_group_array(json_extract(value,'$.number')) FROM json_each(r.issues)) AS nums,
                            json_extract(t.output,'$.reply') AS outcome
                            FROM pr_reviews r JOIN turns t ON t.id=r.turn WHERE r.sid=? AND r.turn=?""",
                            (task_id, turn)).fetchone()
        if review:
            github = {"repository": review["repository"], "base_commit": review["base_commit"],
                      "pr": review["pr"], "issue_numbers": json.loads(review["nums"]),
                      "outcome": review["outcome"], "fix": review["head_commit"] if review["pushed"] else None}
        resume_epoch = store.model_resume_epoch(db, task_id, turn) if selected and selected["state"] == "failed" else None
        return {"task": summary, "turns": turns, "selected_turn": turn, "resume_epoch": resume_epoch,
                "steps": _timeline(db, task, selected, jobs) if selected else [], "github_delivery": github}
