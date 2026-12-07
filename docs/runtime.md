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

后台作业请求通知时，结算会在原 Session 中生成一个带 `job_notification` 的轮次，该字段包含 `job_id` 和 `state`。原输入为 JSON 对象时保留其业务字段。对于数组、字符串、数字、布尔值和空值，通知用 `prompt` 字段保存完整原输入。

## 恢复约定

- `ctx.effect(key, call, inputs=..., replay="never")` 执行普通工具。已提交结果会复用。重放策略决定上次执行结果未知时的处理方式。循环中每个逻辑步骤使用可复现且唯一的键，传入会影响结果的 JSON 输入；`@inbox/` 前缀由模型插话边界使用。
- `ctx.run_job()` 在同一个 SQLite 事务中注册作业、挂起会话。独立工具进程结算时在同一事务中保存结果并唤醒 Session。`safe` 工具的函数体可能多次运行；默认的 `never` 工具在执行中失联后进入人工核对。查实实际返回值后，调用 `Store(db).resolve(turn_id, step_key, confirmed_result)` 继续。事件 `job.uncertain` 和 `step.uncertain` 提供定位信息。
- 在步骤回调中完成外部调用。模型结果、工具结果和进度都须可 JSON 序列化。大文件保存在本机持久目录，步骤存路径。保持步骤顺序、键及代码分支可重放；不会恢复任意 Python 栈帧。已知异常作为失败处理。
- `ctx.spawn(key, prompt)` 创建独立子 Session。`ctx.join(key, sid)` 挂起当前轮，等待目标 Thread **首轮**结果。Thread 依赖应为有向无环关系。Git 示例中的子会话依靠独立检出目录和固定提交进行协作。
- 每个进程使用独立连接。短事务采用 `BEGIN IMMEDIATE`，租约默认 10 秒，每隔约三分之一个租期续租。认领代次防止过期 worker 向运行库提交结果；对外部系统的副作用由工具使用幂等键保障。就绪检查间隔默认 0.1 秒。机器重启后重新启动 worker 即可继续；数据库放在本机磁盘。
