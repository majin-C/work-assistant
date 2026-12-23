# 持久运行库接入

## 把自己的 Agent 接进来

在可导入的模块中导出同步函数 `run_turn(ctx)` 及后台工具字典 `TOOLS`。已有异步 loop 可以在同步入口内使用 `asyncio.run()`，执行模型步骤时传入能返回 JSON 值的同步回调。下面的 `my_agent` 代表你项目里已有的模型与业务函数。

```python
from my_agent import decide, process_item

def process_batch(job, items):
    # job.id 在接管后保持稳定。进度表示已持久化的条目数。
    # 若对外写入，在外部服务用 (job.id, index) 去重，覆盖完成写入到保存进度之间的间隙。
    for index in range(job.progress or 0, len(items)):
        process_item(items[index], request_id=f"{job.id}-{index}")
        job.checkpoint(index + 1)
    return {"processed": len(items)}

TOOLS = {"batch": process_batch}

def run_turn(ctx):
    # 驱动器会重新进入整个函数；给同一逻辑步骤相同的键和输入。
    # 模型在每个边界收到实际归属于这一次调用的用户插话。
    decision = ctx.model(
        "decision",
        lambda steering: decide(ctx.history(), ctx.prompt, steering),
        inputs=ctx.prompt,
    )
    if decision["action"] == "batch":
        # 示例假设 process_item 支持上面的幂等键，因此可在崩溃后安全重试。
        return ctx.run_job("process-items", "batch", decision["items"], replay="safe")
    # 事件与发布标记在一个事务里写入；相同路径重放时不会发布两次。
    ctx.emit("answer", decision["text"])
    return decision["text"]
```

保存为例如 `my_plugin.py`，从可以导入它的目录启动 Worker。每个命令分别在一个终端运行，并使用同一个数据库绝对路径。调用方用 `Store.create_session()` 和 `Store.submit()` 传入插件约定的任务数据，再用 `Store.events()` 读取该 Session 的事件。

```powershell
$database = Join-Path (Get-Location) "agent.sqlite3"
.\.venv\Scripts\python.exe -m superagent_runtime.cli init --db $database
.\.venv\Scripts\python.exe -m superagent_runtime.cli agent --db $database --app my_plugin
.\.venv\Scripts\python.exe -m superagent_runtime.cli tool --db $database --app my_plugin
```

运行库中，`prompt` 和 `follow_up` 排队生成新一轮。`steer` 会在队首轮次的下一个模型边界加入。如果该轮已越过最后一个模型调用，剩余插话会作为后续轮次执行。

默认 Bash 入队后在原轮次快速等待最多一秒。作业已结算时直接交还结果，超出窗口时挂起轮次并由作业结算唤醒。显式后台作业立即返回 Job ID，结算后可凭该 ID 查询结果。

## 恢复约定

- `ctx.effect(key, call, inputs=..., replay="never")` 执行普通工具。已提交结果会复用。重放策略决定上次执行结果未知时的处理方式。循环中每个逻辑步骤使用可复现且唯一的键，传入会影响结果的 JSON 输入；`@inbox/` 前缀由模型插话边界使用。
- `ctx.run_job()` 默认在同一个 SQLite 事务中注册作业并挂起原轮次。启用快速等待时，先提交作业，随后在挂起前复查结果。独立工具进程在同一个事务中保存结果并唤醒已挂起的轮次。`safe` 工具的函数体可能多次运行，默认的 `never` 工具在执行中失联后进入人工核对。查实实际返回值后，调用 `Store(db).resolve(turn_id, step_key, confirmed_result)` 继续。事件 `job.uncertain` 和 `step.uncertain` 提供定位信息。
- 在步骤回调中完成外部调用。模型结果、工具结果和进度都须可 JSON 序列化。大文件保存在本机持久目录，步骤存路径。保持步骤顺序、键及代码分支可重放；不会恢复任意 Python 栈帧。已知异常作为失败处理。
- `ctx.spawn(key, prompt)` 创建独立子 Session。`ctx.join(key, sid)` 挂起当前轮，等待目标 Thread **首轮**结果。Thread 依赖应为有向无环关系。Git 示例中的子会话依靠独立检出目录和固定提交进行协作。
- 每个进程使用独立连接。短事务采用 `BEGIN IMMEDIATE`，租约默认 10 秒，每隔约三分之一个租期续租。认领代次防止过期 worker 向运行库提交结果；对外部系统的副作用由工具使用幂等键保障。就绪检查间隔默认 0.1 秒。机器重启后重新启动 worker 即可继续；数据库放在本机磁盘。

## 工具执行记录

一个任务可以有多轮。一次派发或排队的后续输入建立一轮，同轮可多次调用模型、执行工具、挂起和恢复。运行库用同一轮次 ID 内的步骤键区分不同工具，用认领代次区分同一步骤的多次执行。

- 即时工具在 `steps.value` 保存已提交结果。参数校验失败或抛异常时可能没有完整检查点，`run.step` 另记本次的安全错误摘要。Pi 在进入执行器前拒绝的调用标注为未执行。
- 工具进程将作业异常写入 `jobs.error`，命令结果写入 `jobs.result`。作业已结算仍可能返回非零退出码、超时或工具错误。看板只将最终结果关联到相应的一次执行。查询后台作业成功不代表被查询的命令成功。
- 看板只返回固定错误分类或已确认的数字字段，不把命令、异常原文、输入参数和日志拼到页面。缺失的历史原因不从轮次错误或另一次执行推断。结果未知仍需核对，不能按已失败重跑。

## 任务暂停与继续

本机任务详情通过 JSON 空对象调用 `POST /api/dashboard/tasks/{task_id}/pause` 或 `POST /api/dashboard/tasks/{task_id}/continue`。只对 Router 下有活跃轮次的业务 Worker 开放暂停。操作与队列认领在 SQLite 写事务中串行。表 `task_pauses` 按 Session 持久保存暂停请求，任务看板显示暂停状态，执行历史保留轮次和作业的原始状态。

- 暂停后，监督器和两个工作池共用的候选查询都排除本任务。已领取的工具允许结算，Agent 在下一步开启前释放执行权，队首保留原轮次。已发出的模型请求、外部命令或 PR 发布都可能完成。
- 有有效的运行租约时显示「暂停中」。用户可以在此期间直接继续。自然结束且没有后续轮次时清除暂停标记。永久停止也清除标记并作废租约。
- 继续时删除标记并通知监督器。即使进程池已缩到零，也能按需启动 Worker。继续沿用原轮次的检查点。结果不确定的步骤仍须人工核对。
- 暂停只影响对应 Session，不会冻结虚拟机，也不会中断其他任务。单独残留的后台作业没有可暂停的轮次。

## 从模型失败处续跑

在任务详情选择失败轮次。最新 Worker 轮次发生模型调用失败时，需保留可安全重放的未提交模型检查点，且当前认领代次有对应失败记录。任意编号的模型步骤均适用同一规则。仅完成输入准备 `pi.prepare.N` 不具备续跑资格。存在排队、运行中或待核对作业，以及飞书旧失败通知尚在发送的情况，需要先等待或核对。归档和停止状态不能被续跑绕过。

本机详情接口返回 `resume_epoch`。显式请求 `POST /api/dashboard/tasks/{task_id}/turns/{turn}/resume?epoch={resume_epoch}`，使用同源 JSON 请求体 `{}`。后端在写事务内复查轮次和代次，成功返回 202，重复请求或状态已变化时返回 409。浏览、轮询及服务重启不会自动重试已失败的任务。

续跑保留原轮次、消息、沙箱和步骤。Worker 重新进入驱动器，逐步复用已提交的结果，再向模型发出未完成的请求。重新认领后产生新的代次，旧失败保留在时间线。已交付的飞书失败消息保留，新的结算会回复原消息。未创建发送记录就被续跑取代的旧失败不再投递。对于结果未知的工具，仍按 `Store.resolve` 人工核对。
