"""本机看板的只读查询。返回值由展示字段显式组成，与运行时原文隔离。"""

import json
import time
from typing import Literal


TaskState = Literal["ready", "running", "waiting", "review", "done", "failed", "idle", "stopped"]
SessionRole = Literal["router", "worker", "dream"]
TASK_COLUMNS = {
    "queued": ("idle", "ready"),
    "active": ("running", "waiting", "review"),
    "closed": ("done", "failed", "stopped"),
}

# 看板的任务范围与单聊天快照一致。收到过真实飞书事件的会话单独标记来源。
TASKS = """SELECT t.id, t.parent, t.title, t.state, c.chat_type, c.chat_id, c.title AS chat_name,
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


def _elapsed(start, end):
    """缺少边界或本机时钟倒退时返回空耗时。"""
    return (end - start) / 1_000_000 if start is not None and end is not None and end >= start else None


def _call_steps(observed, checkpoints, turn, now):
    """以认领代次识别实际调用，完成边界与开始边界配对。"""
    calls = {}
    for event_id, entry in observed:
        if entry["kind"] not in ("model", "tool"):
            continue
        key = entry["key"]
        checkpoint = checkpoints.get(key)
        if checkpoint and checkpoint["job_state"] is not None:
            continue
        attempts = calls.setdefault(key, {})
        attempts.setdefault(entry["attempt"], []).append((event_id, entry))

    result = []
    for key, attempts in calls.items():
        for ordinal, (epoch, events) in enumerate(attempts.items(), 1):
            event_id, first = events[0]
            last = events[-1][1]
            state, end = last["state"], last["at_ns"]
            if state == "running":
                known = checkpoints.get(key)
                if ordinal == len(attempts) and known and known["state"] in ("done", "failed", "review"):
                    state, end = known["state"], None
                elif turn["epoch"] == epoch and turn["state"] == "running" and turn["until"] * 1e9 > now:
                    end = now
                else:
                    state, end = "interrupted", None
            item = _step(first["kind"], first["name"], state)
            item["attempt"] = ordinal if len(attempts) > 1 else None
            if first["state"] == "running":
                item["duration_ms"] = _elapsed(first["at_ns"], end)
            result.append((event_id, item))
    return result, calls.keys()


def _job_steps(db, turn_id, observed, now):
    """把作业事件按认领代次配对，排队只计到第一次实际认领。"""
    by_job = {}
    for event_id, entry in observed:
        if entry["kind"] == "job":
            by_job.setdefault(entry["key"], []).append((event_id, entry))

    result, step_keys = [], set()
    for job in db.execute("SELECT id,key,state,epoch,until FROM jobs WHERE turn=?", (turn_id,)):
        events = by_job.get(job["id"])
        if not events:
            continue
        step_keys.add(job["key"].removesuffix("/operation"))
        queued = next((entry["at_ns"] for _, entry in events if entry["state"] == "ready"), None)
        attempts = {}
        for event_id, entry in events:
            if entry["state"] != "ready":
                attempts.setdefault(entry["attempt"], []).append((event_id, entry))
        if not attempts:
            item = _step("tool", events[0][1]["name"], job["state"])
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
                # 行政结算和失联检测时间不能充当远端命令的实际结束时间。
                if state == "review" and latest and job["state"] == "done":
                    state = "done"
                end = None
            item = _step("tool", first["name"], state)
            item["attempt"] = ordinal if len(attempts) > 1 else None
            item["duration_ms"] = _elapsed(start, end)
            if ordinal == 1:
                item["queue_ms"] = _elapsed(queued, start)
                event_id = events[0][0]
            result.append((event_id, item))
    return result, step_keys


def _timeline(db, task, turn):
    """按已有分派和检查点生成历史摘要，计时字段由持久化边界补充。"""
    turn_id = turn["id"]
    observed, completed = [], {}
    for row in db.execute("""SELECT id,kind,body FROM events WHERE sid=? AND kind IN ('run.step','step.completed')
                            AND coalesce(json_extract(body,'$.turn_id'),json_extract(body,'$.turn'))=?
                            ORDER BY id""", (task["id"], turn_id)):
        entry = json.loads(row["body"])
        if row["kind"] == "run.step":
            observed.append((row["id"], entry))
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
    checkpoints = {row["key"]: row for row in db.execute(
        """SELECT s.key,s.state,coalesce(j.name,json_extract(s.spec,'$[1][0]')) AS tool,
                  j.state AS job_state,json_extract(s.value,'$.context_too_long') AS rejected
           FROM steps s LEFT JOIN jobs j ON j.turn=s.turn
             AND (j.key=s.key OR j.key=s.key||'/operation')
           WHERE s.turn=? AND (s.key GLOB 'pi.model.*' OR
             (s.key GLOB 'pi.tool.*' AND instr(s.key,'/')=0)) ORDER BY s.rowid""",
        (turn_id,),
    )}
    now = time.time_ns()
    calls, observed_keys = _call_steps(observed, checkpoints, turn, now)
    jobs, job_keys = _job_steps(db, turn_id, observed, now)
    result.extend(calls)
    result.extend(jobs)
    # 历史步骤优先用完成事件定位。没有事件的步骤按检查点顺序放在初次分派之后。
    position = routes[0]["id"] if routes else 0
    for key, row in checkpoints.items():
        position = completed.get(key, position)
        if key in observed_keys or key in job_keys:
            continue
        state = row["job_state"] or row["state"]
        if row["job_state"] is None and state == "running" and turn["state"] in ("done", "failed"):
            state = "interrupted"
        if key.startswith("pi.model."):
            result.append((position, _step("model", "模型调用", "failed" if row["rejected"] else state)))
        # 旧的内部检查点可能没有工具名，只展示能从记录辨认的工具步骤。
        elif isinstance(row["tool"], str) and len(row["tool"]) <= 80 and row["tool"].isidentifier():
            result.append((position, _step("tool", row["tool"], state)))
    return [item for _, item in sorted(result, key=lambda pair: pair[0])]


def task_detail(store, task_id, turn_id):
    """先校验所选轮次属于任务，再在同一个读事务汇总状态和步骤。"""
    with store.connection() as db:
        db.execute("BEGIN")
        task = db.execute(TASKS + " AND t.id=?", (task_id,)).fetchone()
        if task is None:
            return None
        summary = _summary(task, store.task_activity(db, task_id, task["state"]))
        turns = [dict(row) for row in db.execute(
            "SELECT id AS turn_id,state FROM turns WHERE sid=? ORDER BY id DESC", (task_id,))]
        if turn_id is not None and all(row["turn_id"] != turn_id for row in turns):
            return None
        turn = turn_id or summary["current_turn"] or (turns[0]["turn_id"] if turns else None)
        selected = db.execute("SELECT id,state,epoch,until FROM turns WHERE id=? AND sid=?",
                              (turn, task_id)).fetchone()
        # 交付作业由宿主排队。仅从持久化结果提取看板需要的仓库、验收状态和 PR 链接。
        delivery = db.execute("""SELECT repository,base_branch,base_commit,
                    json_extract(verification,'$.exit_code') AS verify_exit_code,
                    json_extract(pull_request,'$.url') AS pull_request_url
                FROM github_deliveries WHERE sid=? AND turn=?""", (task_id, turn)).fetchone()
        github = None
        if delivery is not None:
            stages = db.execute("""SELECT name,CASE
                        WHEN json_extract(result,'$.review') THEN 'review'
                        WHEN json_extract(result,'$.error') THEN 'failed'
                        ELSE state END AS state
                    FROM jobs WHERE turn=? AND name IN ('github_prepare','github_verify','github_publish')
                    ORDER BY rowid""", (turn,))
            github = {**dict(delivery), "stages": [dict(stage) for stage in stages]}
        return {"task": summary, "turns": turns, "selected_turn": turn,
                "steps": _timeline(db, task, selected) if selected else [], "github_delivery": github}
