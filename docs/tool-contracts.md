# Router 与 Worker 工具说明

本文对应 `agent_tools.py`、`coordinator.py` 和 `builtin_tools.py` 的实际实现。工具通过 OpenAI 格式 `tools[].function` 注册，参数以 JSON 传入；返回的 JSON 作为 `role=tool` 的内容进入后续模型请求。参数中未声明的字段会被拒绝。`read_image` 另附一条用户图片消息。

Router 和 Worker 共用基础工具，并分别注册协调工具。Worker 还有 `analyze_text`、`memory_stage` 和 `memory_search`。两个角色都支持主动 `compact`。

## 初始模型输入与隔离

Router 初始输入包含 `trigger_id`、输入状态 `input_state`、原始消息 `input`、已退回目标 `excluded_tickets`、当前聊天 `thread`、同聊天最近 30 项任务摘要 `related_tickets`、最近 5 条消息和 5 条主会话答复，以及适用的 `job_notification`。群消息的 `input.group_history` 是接收时固化的最近 10 条同群消息。

Worker 初始输入包含 `ticket_id`、`trigger_id`、所属聊天 `thread`、首轮请求 `original_request`、当前 `message`、首轮群聊背景 `group_history`、`segments`、任务备注 `notes` 及适用的 `job_notification`。跨轮模型轨迹由 Pi 保存到 `agent_contexts`。订阅工具使用此处的 `thread`。退回的轮次不进入任务历史。后续输入和执行中插话在进入业务模型前，另做一次“是否属于原任务”的结构化模型判断。

消息投影包含 `message_id`、`sender_id`、`text`、`source`、UTC 时间 `at` 和 `meta`。`meta.parentId` 指直接回复的消息，`rootId` 指话题根消息，`threadId` 为原生线程 ID。Router 的 `input.replies_to` 和 Worker 的 `replies_to` 带直接引用 ID、有界原文摘要及全文读取资源。只有本聊天、同来源中已收录的原文会进入摘要。

协调读取在执行时验证聊天和任务归属。Worker 只能读取自己任务的记录；文件及 Job 工具只允许访问当前 Session。Router 的文件工作区也独立于 Worker。

## 基础工具

| 工具 | 传入参数 | 返回给模型的内容 |
| --- | --- | --- |
| `skill` | `name: string`，当前可用 `workspace` | `name`、技能文件全文 `text`。未知名称返回 `error`。技能说明加载进上下文后，模型按说明继续工作。 |
| `read` | `file_path`，首行 `offset=1`，首行字符位置 `column=0`，行数 `limit=2000`（1–2000） | 返回带行号的 `text`、`file_path` 和 `total_lines`。续读时同时传回 `next_offset` 和 `next_column`，两个游标为 null 表示读完。UTF-8 文件上限 2 MiB，每页含行号最多 64,000 字符。 |
| `read_image` | `file_path: string` | 工具文字消息带路径和原图 `width`、`height`；单独的用户消息包含 `image_url` 图片块。文件上限 16 MiB，转换成最长边 1568 像素的 JPEG，供支持图片的模型读取。 |
| `read_archive` | 同 `read` 的路径及分页参数 | 在本机按相同分页协议读取系统生成的对话和工具原文。路径必须是当前 Session 的 `.transcripts/*.jsonl` 或 `.task_outputs/tool-results/*.txt`。 |
| `bash` | 必填 `description: string`、`command: string`；`timeoutMs: int=300000`，1–300000；`workdir: string=null`；`run_in_background: bool=false` | `job_id`、`type`、`state`；完成后带 `result`，其中含 `stdout`、`stderr`、`exit_code`、`timed_out`；宿主运行失败时带 `error`。后台模式立即返回；前台最多等待 5 秒，未结束则返回 Job ID，之后单独通知。命令最长 16,384 字符。 |
| `job_list` | `{}` | `items`：当前 Session 的作业 ID、类型、状态，以及已有的结果、错误、进度。 |
| `job_output` | `job_id: string`；`wait: bool=false`；`timeout_ms: int=5000`，0–5000 | 指定 Job 的状态、已有完整输出、错误、进度。可等待最多 5 秒。本实现读取已保存的输出，不提供 DSH 的增量输出游标。 |
| `job_kill` | `job_id: string`，可选 `reason: string` | 已排队的后台作业可立即取消。运行中的 Bash 返回 `cancel_requested: true`，远端进程确认退出后结算。沙箱和已写入文件保留。已结束或待核对的作业保持原状态。 |

业务文件位于该 Session 的 E2B 沙箱 `/workspace`，模型使用相对路径或 `/workspace/...`。首个远端作业创建沙箱，SQLite 持久化绑定。后续工具进程按原 ID 连接，包括恢复已暂停的沙箱。连接失败时保留绑定并返回错误。Bash 使用非特权账户，沙箱关闭公网入站和互联网出站，凭证留在工具进程。标准输出和错误各保留最后 64,000 字符。

同一 Session 的 `bash`、`read` 和 `read_image` 依次执行。文件工具跟随 Workspace 内的符号链接，拒绝越界目标和特殊文件。Bash 每次启动独立进程，命令结束后回收该作业用户的子进程。文件和用户目录里的安装内容留在同一沙箱，单次命令的 `cd` 和 `export` 仅在该命令中生效。

Bash 结果未知时进入 `review`，暂停该 Workspace 后续远端作业。进度保留已取得的沙箱 ID 和远端进程 ID。核实原命令已经停止并检查远端文件后，用 `Store.resolve(turn, key, value)` 保存确认结果。读文件作业可在失联后重试。后台通知持久化为原 Session 的新轮次，已在前一轮读取并汇报的结果会过滤重复通知。

## 主动整理上下文

`compact({})` 对两个角色都开放，返回 `{"requested":true}`。这一结果先保存为工具检查点，本批其他工具全部完成后归档对话并调用模型生成事实摘要。大工具结果与完整历史保存到各 Session 的本机归档，通过 `read_archive` 读取。压缩后的当前请求独立于历史摘要，已经接受的用户插话一并保留。参数中额外字段会被拒绝。

## 共享协调读取

`orchestrator_read(resource, offset=0, limit=20)` 返回实际数据库记录，集合结果包含 `items` 和 `next_offset`。集合每页最多 50 项；文本片段最多 8000 字符。

| `resource` | 返回内容与权限 |
| --- | --- |
| `tickets` | 同聊天最近 30 项任务的 ID、标题、范围、状态；仅 Router。 |
| `trigger/<id>` | 输入状态、任务 ID、排除任务列表和原始输入；Router 限同聊天，Worker 限当前归属任务。 |
| `trigger/<id>/message`、`parent`、`root` | 以有权限的输入为锚点，读取消息自身、直接回复或话题根的同聊天同来源原文。返回 `status` 和 `message`。无引用时返回 `no_parent` / `no_root`，已知引用尚未收录时返回 `unavailable`。 |
| `trigger/<id>/thread` | 按原生话题 ID 或根消息 ID 读取本地已收录话题消息，按时间排序，返回 `messages` 和 `next_offset`，可用 offset/limit 分页。缺少话题元数据时返回 `no_thread`。 |
| `thread/<chat_sid>`、`triggers`、`decisions` | 当前聊天的输入、状态和已提交决策列表；仅 Router。 |
| `ticket/<id>` | 首轮完整输入、任务详情、备注及进一步读取的资源引用。 |
| `ticket/<id>/inputs`、`transcript`、`assignments` | 任务轮次列表，每项含 `turn_id`、状态、输入、结果。当前实现三者使用相同的轮次记录。 |
| `ticket/<id>/result`、`assignment` | 最新轮次的输出或输入 JSON 文本，返回 `text`、`offset`、`total_chars`、`next_offset`。 |

以上 `ticket/<id>` 资源，Router 可读取同聊天任务，Worker 只能读取自己。这里的 transcript 是轮次输入及结果，不是模型内部思维过程。

## Router 主会话协调工具

| 工具 | 传入参数 | 返回给模型及实际动作 |
| --- | --- | --- |
| `orchestrator_route` | `decisions: array`，1–20 项；每项含 `trigger_id`、`kind`，可选 `ticket_id`、`title`（最多 200 字）、`scope`（最多 1500 字）、`reason`（最多 500 字） | 返回逐项 `results`。`accept` 需标题，创建任务及首轮；`attach` 需任务 ID，提交原任务的插话/后续输入；`ignore` 需原因，结束研判；`stop` 需任务 ID，停止该任务未完成轮次与作业。成功分配返回 `ticket_id`、`turn_id`；拒绝项返回 `refused`。 |
| `orchestrator_trigger_requeue` | `trigger_id` | 为尚未分配的已触发消息重新排入研判，返回 `queued`、`turn_id`；不能提升普通群消息，不能取走 Worker 正在处理的输入。 |
| `orchestrator_eval` | `trigger_id` | 原始 `input`、触发强度、排除任务、同聊天任务摘要；只读取，不提交决定。 |
| `orchestrator_eval_read` | `trigger_id`、`resource: message/thread/parent/root`；`offset=0` | message 返回触发消息完整记录，thread 返回所属聊天的分页输入列表，parent/root 返回直接回复或话题根的原文。 |
| `orchestrator_eval_decide` | `trigger_id`、`decision: accept/ignore/unavailable`、`title`、`scope`、`reason` | accept/ignore 调用相应路由提交；unavailable 将等待研判的输入设为 `review`。 |
| `orchestrator_reply` | `purpose: answer/result/attention`、`text`；可选 `trigger_id`、`ticket_id` | 保存 `message.reply` 事件，返回 `status: pending`，飞书接入负责实际发送。未提供 trigger 时使用当前输入；purpose=result 且指定任务时引用该任务首轮来源。 |
| `orchestrator_ticket_retry` | `ticket_id` | 为该任务最新一轮的已知失败重新登记执行，返回任务和新轮次 ID。`review` 不允许用此工具跳过人工核对。 |
| `orchestrator_ticket_request_status` | `ticket_id` | 返回最新执行状态，把当前待分配的状态询问交给目标任务，并保存状态备注。 |
| `orchestrator_ticket_note` | `ticket_id`、`text`，1–1000 字 | 保存备注并送入目标任务收件箱；返回任务 ID、当前状态、登记结果。备注后续轮次以静默上下文处理。 |
| `orchestrator_thread_unsubscribe` | `thread`，当前聊天的内部 Session ID | 解除该聊天的上下文订阅，返回 `removed`、`thread`。 |

`stop` 撤销数据库执行权，Shell 工具进程检测失权后请求销毁 E2B 沙箱。已分配输入需要由 Worker 退回，之后可由 Router 重新分派。

## Worker 协调工具

| 工具 | 传入参数 | 返回给模型及实际动作 |
| --- | --- | --- |
| `orchestrator_ack` | `trigger_id`、`text`，1–1000 字 | 保存面向该输入的确认回复，返回 `status: pending`。 |
| `orchestrator_trigger_handback` | `trigger_id`、`reason`，1–300 字 | 原输入保留 trigger ID，清除当前任务归属，将当前任务加入排除集合，重新排入 Router；返回 `queued`、`routing_turn`。当前输入退回后结束该轮；错投插话退回后原工作继续。任务首轮不能退回；当前输入已经启动工具作业时拒绝退回。 |
| `orchestrator_report` | `state: progress/ready/blocked/failed/dropped`、`summary`，1–4000 字；可选 `human_action` | 保存 Worker 报告和任务级进度，更新任务业务状态，向 Router 主会话排入持久化通知，返回 `reported`、`notification: orchestrator`。普通报告由主会话静默消费；需要人工动作时由主会话发送问题。此业务状态不代替 Turn/Job 的执行状态。 |
| `orchestrator_thread_follow` | `thread`、`reason`，1–300 字 | 为本任务订阅当前聊天，返回 `followed`、`thread`。此后普通群消息保存到任务备注，不因此自动唤醒 Worker。 |
| `orchestrator_thread_unrelated` | `thread`、`reason`，1–300 字 | 解除本任务的该聊天上下文订阅，返回 `removed`、`thread`。 |

当前 thread 指本聊天，不是跨聊天订阅或 GitHub 讨论串。Router 可以看同聊天任务摘要以完成协调；Worker 不获得其他任务的业务上下文。

Worker 的 `analyze_text({})` 在本机工具进程中逐段统计非空行。程序直接读取当前轮次已入库的 `segments`，未提供分段时读取当前消息文本，保留原始空白和换行。结果为 `completed_segments`、`non_empty_lines`，接管时从下一未提交段续跑。

## 持久化与错误处理

协调工具的状态修改和工具返回值在同一 SQLite 事务提交。进程重启时按同一个步骤键复用结果，不重复新建任务或发布报告。模型和文件读取保存为可重放步骤；Shell 启动以稳定 Job ID 登记。过期执行者的写入由租约代次拒绝。

已知的非法参数、越权读取、路径越界等作为 `error` 或逐项 `refused` 返回模型，便于修正调用。模型未提交路由结果时，输入进入 `review`；模型 HTTP 请求的临时故障最多重试一次。主会话与 Worker 的自然语言研判仍依赖模型，本次闭环验收不代表已完成大规模路由准确率评测。
