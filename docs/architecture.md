# 系统架构

SuperAgent 将聊天接收、任务研判、任务执行和工具执行拆成独立进程。各角色通过同一个本机 SQLite 数据库传递状态。一次用户请求可以经过多个进程，任务身份和已保存的执行结果都在数据库里。

`superagent demo` 的父进程管理 HTTP API、Router 主会话、两个 Agent Worker 和两个工具进程。启用 `--feishu` 后再启动一个飞书适配器。父进程按槽位补充异常退出的子进程。 [进程入口](../superagent_runtime/cli.py) · [进程监督](../superagent_runtime/supervisor.py)

```mermaid
flowchart LR
    Local["本地客户端"] <-->|HTTP / SSE| API["HTTP API"]
    Feishu["飞书"] <-->|消息与引用回复| Gateway["飞书适配器"]
    API --> Intake["规则路由 · Router.accept"]
    Gateway --> Intake
    Intake --> DB[("SQLite")]
    DB -->|待研判消息| Main["Router 主会话 × 1"]
    Main -->|分派或直接回复| DB
    DB -->|任务轮次| Worker["Agent Worker × 2"]
    Worker -->|工具请求、结果或退回| DB
    DB -->|待执行作业| Tools["工具进程 × 2"]
    Tools <-->|工具输入与输出| Docker["Docker 沙箱"]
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
| [router_agent.py](../superagent_runtime/router_agent.py)、[chat_agent.py](../superagent_runtime/chat_agent.py)、[llm.py](../superagent_runtime/llm.py) | 主会话决定消息归属。Worker 推进任务轮次。两者共享 DeepSeek 原生工具调用循环。 |
| [agent_tools.py](../superagent_runtime/agent_tools.py)、[coordinator.py](../superagent_runtime/coordinator.py) | 按角色注册和校验工具，在当前聊天与任务范围内读取、分派和报告。 |
| [builtin_tools.py](../superagent_runtime/builtin_tools.py)、[docker_tool.py](../superagent_runtime/docker_tool.py)、[sandbox/](../superagent_runtime/sandbox/) | 文本、图片、技能和作业管理。将 Bash 和文本统计交给具备资源限制的容器。 |
| [store.py](../superagent_runtime/store.py)、[runtime.py](../superagent_runtime/runtime.py) | SQLite 事务、轮次与作业认领、持久步骤、插话、租约接管和事件写入。 |
| [cli.py](../superagent_runtime/cli.py)、[supervisor.py](../superagent_runtime/supervisor.py) | 启动各角色和管理子进程生命周期。 |

## 从消息到结果

1. 接入层规范化消息，规则路由在同一事务写入 `chat_messages`、路由输入和需要的队列记录。用当前聊天与消息 ID 去重，同 ID 同内容重投返回首次结果。
2. 普通群消息只保存为聊天历史，也会补充到订阅该群的任务备注。明确引用一个已关联的同聊天任务时，规则直接分派。其他被 @ 的群消息和私聊消息进入主会话队列。
3. Router 主会话按聊天读取候选任务和消息上下文，提交 `accept`（新任务）、`attach`（继续任务）、`ignore`（闲聊、澄清或无需工作）或 `stop`。没有明确决定的回复进入 `review`，可以重新排入研判。群任务的历史窗口取触发时最近十条同群消息。
4. Worker 领取任务 Session 的队首轮次。继续请求和执行中插话经过归属判断。错投可以退回 Router，沿用 `trigger_id`，排除已退回它的任务。向正在运行的任务发送插话时，下一个模型边界读取新增输入。越过最后一个模型边界的插话会进入后续轮次。
5. Worker 在循环中调用模型和工具，结算时保存结果与事件。本地客户端通过 SSE 获取结果并可以用事件 ID 续读。飞书适配器消费已提交的回复事件，使用稳定的请求 UUID 重试，并保存已发送的机器人回复以供后续引用。

原生引用的 `parentId`、`rootId`、`threadId` 与统一 UTC 时间保存在消息里。模型会收到直接引用摘要，并可用 `orchestrator_read` 读取历史窗口之外已入库的引用原文。读取按当前聊天和消息来源限定。 [工具参数与模型输入](tool-contracts.md)

## 持久状态

| 记录 | 用途 |
| --- | --- |
| `conversations`、`chat_messages` | 聊天对应的主 Session、消息原文、来源、时间、引用和接收响应。 |
| `router_sessions`、`routing_inputs` | 主会话队列归属。每条触发输入记录状态、任务目标、路由决定和退回排除项。 |
| `sessions`、`turns`、`inbox` | 任务 Session、队列中的执行轮次与插话。两个 Worker 可同时推进不同 Session。 |
| `steps` | 模型调用、工具调用和模型边界的输入及已提交结果。恢复时按轮次与步骤键复用。 |
| `jobs`、`background_jobs`、`job_outputs` | 容器作业的执行状态、检查点、结果和后台通知。 |
| `events` | 状态变更与可重放结果。API 按聊天 Session 推送相关事件。 |
| `feishu_incoming`、`feishu_links`、`feishu_deliveries` | 飞书收件、引用归属和待发送回复。 |

## 工具等待和故障恢复

| 场景 | 处理方式 |
| --- | --- |
| Agent Worker 中断 | 租约到期后可再次认领原 Turn。从入口重新执行，已经提交的模型和工具步骤直接复用。过期执行者的迟到提交会被拒绝。 |
| 等待型工具 `analyze_text` | 登记工具作业时把原 Turn 设为 `waiting`，释放当前 Worker。工具保存结果后让原 Turn 回到 `ready`。等待期间同 Session 后续轮次仍排在原轮次之后。 |
| 后台 Bash | 登记稳定 Job ID。前台模式最多等五秒，随后可转为后台。作业结算后按需在原 Session 排入通知轮次。 |
| 工具进程在运行中失联 | 可回放的文本统计按最后保存的分段进度重跑。Bash 结果未知时进入 `review`，核对后用 `Store.resolve()` 保存确认结果。 |
| HTTP 订阅断开或飞书发送失败 | SSE 通过 `Last-Event-ID` 续读。飞书投递记录保留稳定请求 ID 和重试时间。 |

Bash 容器只挂载当前 Session 的工作区，以非 root 用户执行，根文件系统只读，网络关闭。容器设置 CPU、内存、进程数和截止时间。纯文本统计容器通过标准输入接收内容。 [Docker 工具实现](../superagent_runtime/docker_tool.py)

当前运行边界是单机 SQLite、Windows 上的进程监督与 Docker Linux 工具容器。API 默认绑定本机的 `127.0.0.1`，已实现的聊天适配器为飞书文本消息。 [启动说明](../README.md) · [测试与验收](verification.md)
