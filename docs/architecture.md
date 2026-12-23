# 系统架构

SuperAgent 将聊天接收、任务研判、任务执行和工具执行拆成独立进程。各角色通过同一个本机 SQLite 数据库传递状态。一次用户请求可以经过多个进程，任务身份和已保存的执行结果都在数据库里。

`superagent demo` 的父进程管理 HTTP API、Router 主会话、Dream、Agent Worker 池和 Tool Worker 池。启用 `--feishu` 后再启动一个飞书适配器。父进程按槽位补充异常退出的子进程。 [进程入口](../superagent_runtime/cli.py) · [进程监督](../superagent_runtime/supervisor.py)

监督器独立保存启动命令，Agent 和 Tool 两个池均允许缩至 0。任务入队、工具结算和轮次恢复等变化在 SQLite 事务中置位 `queue_wakeup.pending`。提交成功后通过本机回环 UDP 发送一个字节，通知不携带任务数据。监督器复用认领规则计算需求，通过子进程的标准输入管道唤醒空闲 Worker，扣除已分配的容量后按需启动进程。Agent 最多 6 个，Tool 最多 8 个。

启动时核对已有工作。看板心跳每秒检查一次未确认的通知标记，覆盖提交后发送方意外退出的情况。正常空闲时无需定时扫描两条任务队列。租约到期和进程退出也触发调度。每个 Worker 连续空闲 60 秒后再次尝试认领，仍无工作才正常退出。启动失败或异常退出会单独退避重试。

`process_slots` 保存当前受管进程的 PID、状态、起始时间、状态变更时间和所领轮次或作业的标识。认领与忙碌标记同时提交，释放与挂起后清除关联。看板通过本机只读接口 `GET /api/dashboard/processes` 查看进程状态。若监督器心跳超过 5 秒未更新，页面隐藏失效的 PID。手动单独启动的进程不参与统计。

```mermaid
flowchart LR
    Local["本地客户端"] <-->|HTTP / SSE| API["HTTP API"]
    Feishu["飞书"] <-->|消息与引用回复| Gateway["飞书适配器"]
    API --> Intake["规则路由 · Router.accept"]
    Gateway --> Intake
    Intake --> DB[("SQLite")]
    DB -->|待研判消息| Main["Router 主会话 × 1"]
    Main -->|分派或直接回复| DB
    DB -->|任务轮次| Worker["Agent Worker × 0–6"]
    Worker -->|工具请求、结果或退回| DB
    DB -->|待执行作业| Tools["Tool Worker × 0–8"]
    Tools <-->|工作区文件与 Bash 结果| SBX["本地 Docker Sandboxes 虚拟机"]
    Tools <-->|文件读写与提交锁| Workspace["本机 Session 工作区"]
    Tools -->|进度与结算| DB
    Main <-->|研判与工具调用| Model["DeepSeek API"]
    Worker <-->|执行与工具调用| Model
    DB -->|事件流| API
    DB -->|待投递回复| Gateway
```

## 代码与职责

| 模块 | 职责 |
| --- | --- |
| [api.py](../superagent_runtime/api.py)、[feishu.py](../superagent_runtime/feishu.py) | HTTP 接收与 SSE 回放。飞书文本接收、引用映射与回复投递。 |
| [messages.py](../superagent_runtime/messages.py)、[router.py](../superagent_runtime/router.py) | 统一消息字段、UTC 时间和引用元数据。入库去重、规则分派、排队、退回和直接回复。 |
| [router_agent.py](../superagent_runtime/router_agent.py)、[chat_agent.py](../superagent_runtime/chat_agent.py)、[pi_harness.py](../superagent_runtime/pi_harness.py)、[llm.py](../superagent_runtime/llm.py) | 主会话决定消息归属，Worker 推进任务轮次。两者共享 Pi 的 Agent 循环与压缩，llm 只负责 DeepSeek 传输和结构化判断。 |
| [agent_tools.py](../superagent_runtime/agent_tools.py)、[coordinator.py](../superagent_runtime/coordinator.py) | 按角色注册和校验工具，在当前聊天与任务范围内读取、分派和报告。 |
| [builtin_tools.py](../superagent_runtime/builtin_tools.py)、[sandbox_tool.py](../superagent_runtime/sandbox_tool.py)、[docker_sandbox.py](../superagent_runtime/docker_sandbox.py)、[session_archive.py](../superagent_runtime/session_archive.py) | 文件和作业工具授权、本地虚拟机生命周期、工作区文件和 Bash 执行、本机消息归档。 |
| [store.py](../superagent_runtime/store.py)、[runtime.py](../superagent_runtime/runtime.py) | SQLite 事务、轮次与作业认领、持久步骤、插话、租约接管和事件写入。 |
| [cli.py](../superagent_runtime/cli.py)、[supervisor.py](../superagent_runtime/supervisor.py) | 启动各角色和管理子进程生命周期。 |

## 从消息到结果

1. 飞书回调先在 `messages` 写入原始事件，状态为 `ready`。后台处理线程在另一事务完成规范化、原地补齐路由信息及需要的队列记录，接收状态改为 `done`。HTTP 请求直接完成规范化写入。消息身份由来源、聊天类型、聊天 ID 和平台消息 ID 确定，同内容重投返回首次结果。
2. 普通群消息只保存为聊天历史，也会补充到订阅该群的任务备注。有效飞书请求进入 Router 时立即登记「消息已接收」。引用同聊天任务时通常直接分派，疑似停止指令交给主会话确认。其他被 @ 的群消息和私聊消息进入主会话队列。
3. Router 主会话按聊天读取候选任务和消息上下文，提交 `accept`（新任务）、`attach`（继续任务）、`ignore`（闲聊、澄清或无需工作）或 `stop`。没有明确决定的回复进入 `review`，可以重新排入研判。群任务的历史窗口取触发时最近十条同群消息。
4. Worker 领取任务 Session 的队首轮次。继续请求在当前 Pi 历史的只读副本上判断是否依赖该任务，插话还可见本轮工具结果。确认接手后由 Router 登记「任务已开启」，模型不生成回执。独立请求和缺少本会话无法提供的信息的请求带理由退回 Router，沿用 `trigger_id`，排除已退回它的任务。向正在运行的任务发送插话时，下一个模型边界读取新增输入。越过最后一个模型边界的插话会进入后续轮次。
5. Worker 在循环中调用模型和工具，结算时保存结果与事件。本地客户端通过 SSE 获取结果并可以用事件 ID 续读。飞书适配器消费已提交的回复事件，使用稳定的请求 UUID 重试，并保存已发送的机器人回复以供后续引用。

原生引用的 `parentId`、`rootId`、`threadId` 与统一 UTC 时间保存在消息里。模型会收到直接引用摘要，并可用 `orchestrator_read` 读取历史窗口之外已入库的引用原文。读取按当前聊天和消息来源限定。 [工具参数与模型输入](tool-contracts.md)

## 持久状态

| 记录 | 用途 |
| --- | --- |
| `sessions` | `id`、`parent`、`role`；主会话的 `chat_type/chat_id`；任务的 `title/scope/state`、备注数组 `notes` 及订阅原因 `follow_reason`。 |
| `messages` | 同一记录保存接收原文、标准化消息、引用及路由状态。`direction` 区分 in/out，出站记录兼作可靠投递队列。 |
| `turns` | Session 下有序执行的轮次，保存输入、状态、认领代次、租约和最终输出。 |
| `inbox` | 同 Session 内的消息投递和插话，保存请求去重键、目标轮次及模型读取边界。 |
| `steps` | 模型调用、工具调用和模型边界的输入及已提交结果。恢复时按轮次与步骤键复用。 |
| `agent_contexts` | `sid` 对应独立 Pi 会话；`turn` 标识最新提交轮次；`messages` 保存模型消息、工具调用结果及压缩摘要。通过租约事务与 `pi.commit` 检查点同时提交。 |
| `workspace_sandboxes` | `sid` 是 Workspace 身份，`sandbox_id` 用于跨进程重连同一台本地 sbx 虚拟机，`initialized` 记录业务目录和受限用户是否初始化完成。 |
| `jobs` | 工具名、参数、回放策略、状态、租约、检查点、`result/error` 及后台标记 `background`。 |
| `events` | 状态变更与可重放结果。API 按聊天 Session 推送相关事件。 |
| `process_slots` | 当前受管进程的状态和正在处理的轮次、作业。启动器重启后重新登记，业务恢复仍以轮次和作业租约为准。 |
| `queue_wakeup` | 当前监督器的本机通知端口和待调度标记。重启时重新绑定端口并按现有任务恢复。 |

`messages` 的字段按执行阶段使用。

| 字段 | 含义 |
| --- | --- |
| `seq`、`id` | 入库顺序及稳定内部 ID。入站 ID 也是 trigger_id，出站 ID 也是发送幂等 UUID。 |
| `sid`、`source`、`chat_type`、`chat_id`、`message_id`、`direction` | 所属主会话、来源、平台聊天身份、平台消息 ID 和收发方向。出站平台 ID 在发送确认后写入。 |
| `raw`、`payload`、`at`、`state`、`response` | 平台原始事件、标准化 JSON、时间、接收/发送状态及接收回执。入站 state 为 ready/done/failed，出站为 ready/running/done。 |
| `body`、`routing_state`、`task_sid`、`router_turn`、`excluded`、`decision` | 固定的任务输入和群聊快照、路由状态、目标任务、路由轮次、排除任务及决定。接收完成和业务分配各有状态。 |
| `event_id`、`epoch`、`until`、`error` | 出站消息对应事件、投递认领代次、重试或租约时间及最近一次发送错误。 |

普通群消息也具有稳定输入 ID，后续按引用读取和重新研判沿用同一条消息。工具通知和 Worker 报告通过轮次传递，一项任务可以有多个轮次、步骤、消息投递和工具作业。

## 工具等待和故障恢复

| 场景 | 处理方式 |
| --- | --- |
| Agent Worker 中断 | 租约到期后可再次认领原 Turn。从入口重新执行，已经提交的模型和工具步骤直接复用。过期执行者的迟到提交会被拒绝。 |
| 等待型工具 `analyze_text`、`read`、`read_image` | 登记工具作业时把原 Turn 设为 `waiting`，释放当前 Worker。工具保存结果后让原 Turn 回到 `ready`。等待期间同 Session 后续轮次仍排在原轮次之后。 |
| Bash | 默认入队后先等最多 1 秒。作业结算后直接返回结果，超过窗口则挂起原轮次并释放 Agent Worker，结算时再唤醒。显式后台模式立即返回稳定 Job ID，结果保存到原作业。 |
| 工具进程在运行中失联 | 可回放的文本统计按最后保存的分段进度重跑。Bash 结果未知时进入 `review`，核对后用 `Store.resolve()` 保存确认结果。 |
| HTTP 订阅断开或飞书发送失败 | SSE 通过 `Last-Event-ID` 续读。飞书投递记录保留稳定请求 ID 和重试时间。 |

工具进程按 `workspace_sandboxes` 中的 Session 与沙箱 ID 绑定连接本机 Docker Sandboxes。`bash`、`read`、`read_image` 按同一队列操作沙箱内的 `/workspace`，其他 Session 可以并行。Bash 使用非 root 用户。结果未知时保留沙箱名和作业 ID，核对后才继续调度。 [沙箱工具实现](../superagent_runtime/sandbox_tool.py)

SQLite、Session 对话归档和进程监督运行在 Windows 本机。业务 Workspace 位于本机隔离虚拟机中。API 默认绑定本机的 `127.0.0.1`，聊天适配器支持飞书文本消息。 [启动说明](../README.md) · [测试与验收](verification.md)
