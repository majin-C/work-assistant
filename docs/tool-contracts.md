# Router 与 Worker 工具说明

本文对应 `agent_tools.py`、`coordinator.py` 和 `builtin_tools.py` 的实际实现。工具通过 OpenAI 格式 `tools[].function` 注册，参数以 JSON 传入；返回的 JSON 作为 `role=tool` 的内容进入后续模型请求。参数中未声明的字段会被拒绝。`read_image` 另附一条用户图片消息。

Router 和 Worker 共用基础工具，并分别注册协调工具。Worker 还有 `analyze_text`、`memory_stage` 和 `memory_search`。两个角色都支持主动 `compact`。

## subAgent 独立测试与检查

运行时在 Worker 交付前强制执行审查。开发模型无法选择跳过。首个 Bash 前和候选答复后，`review_snapshot` 通过串行工作区队列取得 Git 树，等待后台写入结算。纯对话无需创建工作区。前后版本相同且没有待修复问题时不调用审查模型。独立索引不改用户暂存区。单次差异超过 256 KiB 时拒绝本次快照，避免不完整审查。

每个开发轮次从零开始累计未通过次数。前三次对比开发前版本，第四次起对比上次送审版本。增量阶段先独立生成必要验收行为、非必要调整和针对性测试清单，再把清单、需求、之前的阻塞项及新增差异交给审查上下文。审查没有独立的轮数上限。未通过时 Pi 把报告追加给原 Worker 继续修复。暂停与恢复沿用父轮次的持久步骤。

完整审查开放 `read` 和 `run_tests`。增量阶段关闭文件读取工具和标记为 `inspection=true` 的检查，只开放相关测试。测试命令共享工作区，使用 Bubblewrap 只读挂载，网络隔离，临时目录可写，最长 300 秒。命令本身能读取运行测试所需的项目文件。增量范围约束审查输入，不是文件级权限隔离。

审查报告包括 `approved`、`report`、`tests` 和 `test_status`。仅当审查明确同意，且执行了至少一项测试、所有测试退出码均为 0 且未超时才放行。命令成功不等于覆盖全部需求。GitHub 交付仍须验证已审查的树与冻结补丁一致，再运行管理员指定的验收命令。

## 初始模型输入与隔离

Router 初始输入包含 `trigger_id`、输入状态 `input_state`、原始消息 `input`、已退回目标 `excluded_tickets`、当前聊天 `thread`、同聊天最近 30 项任务摘要 `related_tickets`、最近 5 条消息和 5 条主会话答复。群消息的 `input.group_history` 是接收时固化的最近 10 条同群消息。

Worker 初始输入包含 `ticket_id`、`trigger_id`、所属聊天 `thread`、首轮请求 `original_request`、当前 `message`、首轮群聊背景 `group_history`、`segments` 和任务备注 `notes`。跨轮模型轨迹由 Pi 保存到 `agent_contexts`。订阅工具使用此处的 `thread`。退回的轮次不进入任务历史。后续输入和执行中插话在进入业务模型前，另做一次“是否属于原任务”的结构化模型判断。

消息投影包含 `message_id`、`sender_id`、`text`、`source`、UTC 时间 `at` 和 `meta`。`meta.parentId` 指直接回复的消息，`rootId` 指话题根消息，`threadId` 为原生线程 ID。Router 的 `input.replies_to` 和 Worker 的 `replies_to` 带直接引用 ID、有界原文摘要及全文读取资源。只有本聊天、同来源中已收录的原文会进入摘要。

协调读取在执行时验证聊天和任务归属。Worker 只能读取自己任务的记录；文件及 Job 工具只允许访问当前 Session。Router 的文件工作区也独立于 Worker。

## 基础工具

| 工具 | 传入参数 | 返回给模型的内容 |
| --- | --- | --- |
| `skill` | `name: string`，当前可用 `workspace` | `name`、技能文件全文 `text`。未知名称返回 `error`。技能说明加载进上下文后，模型按说明继续工作。 |
| `read` | `file_path`，首行 `offset=1`，首行字符位置 `column=0`，行数 `limit=2000`（1–2000） | 返回带行号的 `text`、`file_path` 和 `total_lines`。续读时同时传回 `next_offset` 和 `next_column`，两个游标为 null 表示读完。UTF-8 文件上限 2 MiB，每页含行号最多 64,000 字符。 |
| `read_image` | `file_path: string` | 工具文字消息带路径和原图 `width`、`height`；单独的用户消息包含 `image_url` 图片块。文件上限 16 MiB，转换成最长边 1568 像素的 JPEG，供支持图片的模型读取。 |
| `read_archive` | 同 `read` 的路径及分页参数 | 在本机按相同分页协议读取系统生成的对话和工具原文。路径必须是当前 Session 的 `.transcripts/*.jsonl` 或 `.task_outputs/tool-results/*.txt`。 |
| `bash` | 必填 `description: string`、`command: string`，可选 `timeoutMs: int=300000`，1–300000、`workdir: string=null`、`run_in_background: bool=false` | `job_id`、`type`、`state`。完成后带 `result`，其中包含 `stdout`、`stderr`、`exit_code`、`timed_out`。默认入队后快速等待一秒，届时仍未结算则挂起原轮次至作业结算。显式后台模式立即返回 Job ID。命令最长 16,384 字符。 |
| `job_list` | `{}` | `items`：当前 Session 的作业 ID、类型、状态，以及已有的结果、错误、进度。 |
| `job_output` | `job_id: string`；`wait: bool=false`；`timeout_ms: int=5000`，0–5000 | 指定 Job 的状态、已有完整输出、错误、进度。可等待最多 5 秒。本实现读取已保存的输出，不提供 DSH 的增量输出游标。 |
| `job_kill` | `job_id: string`，可选 `reason: string` | 已排队的后台作业可立即取消。运行中的 Bash 返回 `cancel_requested: true`，沙箱进程确认退出后结算。沙箱和已写入文件保留。已结束或待核对的作业保持原状态。 |

业务文件位于该 Session 的本地 Docker Sandboxes 虚拟机内的 `/workspace`，模型使用相对路径或 `/workspace/...`。首个工作区作业创建沙箱，SQLite 持久化绑定。后续工具进程按原 ID 连接，已停止的沙箱由 sbx exec 自动启动。连接失败时保留绑定并返回错误。Bash 使用非特权账户，不发布宿主端口，按沙箱屏蔽 balanced 默认放行列表中除 GitHub HTTPS 以外的域名，GitHub 凭证留在宿主。标准输出和错误各保留最后 64,000 字符。

同一 Session 的 `bash`、`read` 和 `read_image` 依次执行。文件工具跟随 Workspace 内的符号链接，拒绝越界目标和特殊文件。Bash 每次启动独立进程，命令结束后回收该作业用户的子进程。文件和用户目录里的安装内容留在同一沙箱，单次命令的 `cd` 和 `export` 仅在该命令中生效。

Bash 结果未知时进入 `review`，暂停该 Workspace 后续作业。进度保留已取得的本地沙箱名和作业 ID。核实原命令已经停止并检查沙箱文件后，用 `Store.resolve(turn, key, value)` 保存确认结果。读文件作业可在失联后重试。后台作业状态与结果保存在 Job，可用 `job_output` 查询。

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
| `orchestrator_ticket_retry` | `ticket_id` | 最新轮次的模型调用失败且满足续跑条件时，续跑原轮次并返回原任务和原轮次 ID。其他已知业务失败重新登记一轮。不能跳过待核对作业，也不能为暂不可续跑的模型失败另建轮次。 |
| `orchestrator_ticket_request_status` | `ticket_id` | 返回最新执行状态，把当前待分配的状态询问交给目标任务，并保存状态备注。 |
| `orchestrator_ticket_note` | `ticket_id`、`text`，1–1000 字 | 保存备注并送入目标任务收件箱；返回任务 ID、当前状态、登记结果。备注后续轮次以静默上下文处理。 |
| `orchestrator_thread_unsubscribe` | `thread`，当前聊天的内部 Session ID | 解除该聊天的上下文订阅，返回 `removed`、`thread`。 |

`stop` 撤销数据库执行权，Shell 工具进程检测失权后请求停止当前命令，保留沙箱和已写入的文件。已分配输入需要由 Worker 退回，之后可由 Router 重新分派。

## Worker 协调工具

归属判断在业务模型启动前或插话边界执行。判断分支只读取当前 Session 的 Pi 轨迹和候选输入，返回 `belongs` 与 `reason`。拒绝普通跟进时，宿主保留原 `trigger_id`，登记退回原因并将当前任务加入排除集合。Router 在 `handbacks` 中读取原因。显式 `/立即` 插话仍绑定目标任务，拒绝后直接通知用户。业务模型接手后不再提供退回工具。

| 工具 | 传入参数 | 返回给模型及实际动作 |
| --- | --- | --- |
| `orchestrator_report` | `state: progress/ready/blocked/failed/dropped`、`summary`，1–4000 字；可选 `human_action` | 保存 Worker 报告和任务级进度，更新任务业务状态，向 Router 主会话排入持久化通知，返回 `reported`、`notification: orchestrator`。普通报告由主会话静默消费；需要人工动作时由主会话发送问题。此业务状态不代替 Turn/Job 的执行状态。 |
| `orchestrator_thread_follow` | `thread`、`reason`，1–300 字 | 为本任务订阅当前聊天，返回 `followed`、`thread`。此后普通群消息保存到任务备注，不因此自动唤醒 Worker。 |
| `orchestrator_thread_unrelated` | `thread`、`reason`，1–300 字 | 解除本任务的该聊天上下文订阅，返回 `removed`、`thread`。 |

当前 thread 指本聊天，不是跨聊天订阅或 GitHub 讨论串。Router 可以看同聊天任务摘要以完成协调；Worker 不获得其他任务的业务上下文。

Worker 的 `analyze_text({})` 在本机工具进程中逐段统计非空行。程序直接读取当前轮次已入库的 `segments`，未提供分段时读取当前消息文本，保留原始空白和换行。结果为 `completed_segments`、`non_empty_lines`，接管时从下一未提交段续跑。

## 持久化与错误处理

协调工具的状态修改和工具返回值在同一 SQLite 事务提交。进程重启时按同一个步骤键复用结果，不重复新建任务或发布报告。模型和文件读取保存为可重放步骤；Shell 启动以稳定 Job ID 登记。过期执行者的写入由租约代次拒绝。

已知的非法参数、越权读取、路径越界等作为 `error` 或逐项 `refused` 返回模型，便于修正调用。模型未提交路由结果时，输入进入 `review`；模型 HTTP 请求的临时故障最多重试一次。主会话与 Worker 的自然语言研判仍依赖模型，本次闭环验收不代表已完成大规模路由准确率评测。
