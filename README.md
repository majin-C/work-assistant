# SuperAgent

SuperAgent 是一个在 Windows 上运行的事件驱动 Agent。它通过本地 HTTP 或飞书接收消息，用 Router 分派任务，由 Worker 在各自的任务会话里执行。SQLite 保存聊天、队列、执行步骤和 Workspace 的沙箱绑定。Bash 和业务文件工具共用同一台本地 Docker Sandboxes 微型虚拟机。进程重启后，运行库按已有绑定重连对应沙箱。

- 普通群消息入库保留为上下文。私聊和群里 @ 进入语义研判。明确引用任务优先交给原任务，错投可由 Worker 退回 Router。
- Agent Worker 和 Tool Worker 分别按需扩容，可并行推进不同任务。同一任务按轮次执行，支持执行中插话、等待后台工具、结果恢复和 SSE 回放。
- Router 与 Worker 都能调用工作区文件、图片、技能、Bash 和作业管理工具。各角色还有自己的协调工具。 [工具说明](docs/tool-contracts.md)

## 项目目录

```text
python-SuperAgent/
├── superagent_runtime/    Python 包，接入、路由、Agent 与持久运行库
│   ├── sandbox_tool.py    本地沙箱 Bash 和文件读取
│   ├── docker_sandbox.py  sbx 生命周期和网络策略
│   ├── session_archive.py 本机对话和工具原文归档
│   ├── skills/            内置技能说明
│   └── examples/          运行库演示
├── tests/                 自动化回归和可选集成测试
├── docs/                  架构、工具、扩展及验收文档
├── vendor/                随项目打包的 Pi 循环、模型协议和压缩依赖
├── .env.example          环境变量模板
└── pyproject.toml        依赖、打包和 CLI 入口
```

[系统架构与模块地图](docs/architecture.md) · [持久运行库接入](docs/runtime.md) · [测试与验收记录](docs/verification.md)

## 启动聊天演示

在 Windows PowerShell 中进入项目根目录。需要 Python 3.11+、SQLite 3.35+ 和 DeepSeek API 密钥。Pi 源码随项目打包。在 .env 中填写 DEEPSEEK_API_KEY，启用飞书时填写相应应用凭证。

工作区使用独立版 [Docker Sandboxes](https://docs.docker.com/ai/sandboxes/install/)，本机验证版本为 sbx 0.56.0。Windows 11 需启用 Windows Hypervisor Platform。请在运行 SuperAgent 的账号下完成一次安装和登录，安装后重新打开终端以刷新 PATH。全局策略仅在首次配置时选择 balanced，已有策略不要重置。

```powershell
winget.exe install -h --id Docker.sbx -e
sbx login
sbx policy init balanced
sbx ls
```

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env'
}
```

配置完成后启动本地服务。

```powershell
.\.venv\Scripts\superagent.exe demo --db .\chat.sqlite3
```

关停后用同一数据库路径重启，运行库会根据已登记的任务状态恢复。Router API 默认监听 `127.0.0.1:8000`。

### 本机运行看板

启动后打开 [运行看板](http://127.0.0.1:8000/dashboard)。「任务状态」按待开始、进行中、已结束展示任务。点击任务可查看每轮的 Router 分派、模型调用和工具耗时。「执行环节」展示 Router、Worker 和工具作业的实际队列。顶部的 Session 计数可打开各角色的队首、待处理轮次和关联任务。

[进程状态](http://127.0.0.1:8000/dashboard?view=processes) 每 2 秒刷新一次，显示两个池的容量、忙闲数和可执行排队数，下方列出受管进程的 PID、状态、当前任务和运行时长。点击任务标题可打开对应轮次。API、飞书和监督器显示运行状态，只有认领轮次或作业的进程区分忙闲。

| 工作池 | 常驻 | 上限 | 扩容依据 |
| --- | ---: | ---: | --- |
| Agent Worker | 0 | 6 | 不同会话中可立即执行的任务队首 |
| Tool Worker | 0 | 8 | 可并行执行的工具作业，同一工作区的沙箱操作串行 |

`demo` 启动时两个池均可为空。队列事务提交后立即通知监督器，先唤醒空闲进程，再按缺口创建新进程。启动和重启中的进程占用名额，超出上限的任务继续排队。每个 Worker 连续空闲 60 秒后自行退出，最后一个退出后看板显示「等待唤醒」。从零启动需要加载 Python 和业务模块。手动单独启动的 Worker 不在受管池内。

在任务详情顶部点击「暂停任务」，即可暂停排队中、运行中或等待中的业务任务。已开始的模型请求和工具会先结算，期间显示「暂停中」。显示「已暂停」后，该任务后续步骤和新排队的工作都等待「继续任务」。其他任务仍可运行。若最后一步恰好完成，直接显示最终结果。已发出的外部操作不会撤回。详见[任务暂停与继续](docs/runtime.md#任务暂停与继续)。

任务详情的「执行历史」按从新到旧列出当前任务的全部轮次，默认展开当前执行轮，空闲时展开最近一轮。点击标题可同时展开多轮对照，点击「全部收起」可快速浏览状态。「第 1 轮」从当前任务开始计数，「全局 ID」用于定位数据库记录，编号可能不连续。「本轮链接」可以直接定位到指定历史轮次。一次模型调用或一个工具作业属于轮内步骤，续跑仍沿用原轮次。

展开某一轮，点击「只看工具异常」可筛选执行失败、已取消、租约中断和结果待核对的工具，点击「显示全部步骤」返回完整时间线。任务最终成功也会保留中间的失败。命令报错时看板展示可识别的异常类型、行号、超时或退出码，GitHub 交付错误显示在对应阶段下。原始命令、文件内容和完整报错不会出现在看板。缺少可确认的原因时只显示已有信息。

任务详情按请求展示 Worker 的停止原因、输入和输出 token 数、输出上限及重试情况。使用官方 `deepseek-flash` 或 `deepseek-v4-pro` 时，Worker 每次最多输出 16,384 tokens。若输出被截断，系统会丢弃本次不完整结果，提示模型分段生成并重试一次。

Worker 和 Router 的模型决策步数均不限。模型可持续使用工具，给出最终答复后结束，不会因步数触发强制汇总。工具等待、上下文整理与请求重试仍按各自规则处理。任务没有统一的总时长或费用上限。若发现 Worker 反复执行相同操作，可在原聊天中明确要求停止该任务，由 Router 处理。

如果最新一轮仍因模型调用失败，可在详情点击「从失败的模型步骤续跑」。系统重新排队原轮次，复用已经完成的模型、工具和作业结果。已停止、已归档、存在未结算作业或待核对结果的任务无法续跑。飞书原任务将继续回复原消息。只运行 API 时，任务会等待 Worker 上线。[恢复边界](docs/runtime.md#从模型失败处续跑)

「Memory」展示正式记忆、候选和最近一次 Dream。可提交 Dream，也可预览候选将带来的变更并确认直接发布。使用单独的 API 进程时，Dream 会留在队列，直到 Dream 进程认领。

已有数据库也可单独通过 `.\.venv\Scripts\superagent.exe api --db .\chat.sqlite3` 查看。若使用自定义端口，将看板地址中的 `8000` 改为启动时指定的端口。

在另一个 PowerShell 窗口模拟群聊。第一条只入库，第二条触发任务并统计三个非空行。

```powershell
$api = 'http://127.0.0.1:8000'
$chat = @{ chat_type = 'group'; chat_id = 'demo'; sender_id = 'user' }
Invoke-RestMethod -Method Post "$api/messages" -ContentType application/json -Body (
  ($chat + @{ message_id = '1'; text = 'Please keep reports brief.' }) | ConvertTo-Json)
Invoke-RestMethod -Method Post "$api/messages" -ContentType application/json -Body (
  ($chat + @{ message_id = '2'; text = 'Use the tool to count non-empty lines in the supplied segments.';
              mentions_agent = $true; segments = @("a`n`n b", "`nc") }) | ConvertTo-Json)
curl.exe -N "$api/conversations/group/demo/events"
```

`POST /messages` 返回 `202`。普通群消息返回 `stored`；需要语义研判的消息返回 `routing`、`trigger_id` 和 `routing_turn`；明确引用返回 `replied` 和 `task_id`。异步研判确定目标后，SSE 的 `message.routed` 给出 `trigger_id`、`ticket_id` 和 `turn_id`；此处 `ticket_id` 就是后续请求使用的 `reply_to_task_id`。将 `chat_type` 设成 `direct` 可模拟私聊。不同聊天的任务引用返回 `404`，同一会话内改变已接收消息的内容返回 `409`。

主会话通过原生工具调用提交路由决定。Router 主会话可看同聊天任务摘要；Worker 只看自己任务的历史。后续输入使用当前 Session 的 Pi 历史（含压缩摘要）独立判断，执行中插话还会看到当轮已完成的工具结果。能在新会话独立完成，或本会话也缺少必要信息时，Worker 将具体原因交回 Router。判断分支不写入原会话。不属于当前任务的输入保持原 `trigger_id`，返回 Router，后续分派排除已退回的任务。退回轮次不作为一次成功答复交付。Router 未提交决定时，输入进入 `review`，不会自动猜测目标。

群聊触发时固定最近 10 条同群消息。`segments` 可传 1 至 16 个字符串，每个最多 16,384 字符。`analyze_text` 在本机逐段统计，并保存已完成的分段进度。

会话身份、角色、任务说明、备注和群聊订阅保存在 `sessions`。工具执行状态与结果保存在 `jobs`。Pi 的模型上下文保存在 `agent_contexts`。`workspace_sandboxes` 保存 Session 对应的本地 sbx 名称与初始化状态。完整字段与数据流见 [数据库结构](docs/architecture.md#持久状态)。

### 跨任务长期记忆

从项目根目录启动时，所有任务共享 `memory/MEMORY.md`。候选、整理计划和召回快照也保存为本机 Markdown，分别位于 `memory/candidates/`、`memory/dream/` 和 `memory/recall/`。`--db` 选择运行数据库。项目记忆目录由启动工作目录确定。

Worker 在执行中用 `memory_stage` 暂存有原始证据的项目事实、团队约定和已验证经验。后台 Dream 负责复核、去重与更新。`demo` 每天按服务主机本地时间 03:00 排入一次整理任务，服务当天稍后启动时补排。也可在本地聊天或飞书发送 `/dream`，立即创建一条独立的整理任务，在发起的聊天里查看结果。单独启动各角色时，可以用与 `demo` 同样的 `--db` 参数运行 `superagent dream`，并保持相同的启动目录。

Dream 首次收集候选时，为每个来源 Worker 固定最新已结算轮次。它在只读分支里从头复核该任务的用户消息、已接收的插话、助手回答、工具调用和原始结果，包括曾被上下文压缩移走的记录。引文用于定位证据，后续已结算的补充、撤回和更正也参与判断。长会话按顺序逐页阅读，携带证据笔记直到最后一页再决定是否发布。Dream 重启后沿用同一分支点，之后结算的轮次留给下一次整理。复核结果保存在 Dream 自己的整理记录中。

通过任务归属判断后，Worker 在每个用户轮次首次执行请求前查询正式 Markdown。触发词和 SQLite FTS5 形成词法分，嵌入端点的余弦相似度形成向量分。综合分取两者的平均值。综合分达到 0.65 或向量达到开发集校准阈值的适用条目，按综合分注入最多 8 条、合计 1,600 字符。明确作废的结论、明确仅适用于其他环境的条目会被跳过。

快速召回缺少强命中且当前输入有回忆意图时，最多等待 8 秒执行只读深查。记忆检索子 Agent 最多进行 4 步模型决策，每步最多调用 4 个只读工具，核对版本与适用条件。有可读取来源的短摘要才会注入。Worker 遇到新报错也可主动调用 `memory_search`。

从项目根目录加载 `.env`。设置 `MEMORY_EMBEDDING_BASE_URL`、`MEMORY_EMBEDDING_MODEL`、`MEMORY_EMBEDDING_MODEL_REVISION` 和 `MEMORY_EMBEDDING_CALIBRATION`。校准路径指向评测生成的 JSON，模型和版本须与报告一致。远程端点另外需要 HTTPS 和 `MEMORY_EMBEDDING_API_KEY`。向量索引只读取已发布条目，并按项目、端点、模型版本、条目 ID 与正文重建。项目依赖使用 Python SQLite FTS5、openai SDK 和 regex。

快照以 Markdown 冻结实际注入内容和条目版本。得分、候选、状态和耗时留在首行注释，Pi 只把正文交给模型。配置缺失、服务异常或预算用尽时，Worker 继续处理用户请求，快照保留原因。运行库中的记忆检查点保存文件引用和状态。数据、校准、对照以及复算说明见 [长期记忆评测](evals/memory/README.md)。

候选第一次验证通过后进入短期记忆。Worker 的自动召回和主动检索会另行匹配候选，并将命中写到 `memory/signals/`。Worker 看到的记忆正文仍来自正式条目。Dream 只采纳已完成交互轮次的命中，同一用户消息的多次工具调用合计一次，同一问题的多次请求只算一个不同查询。模型提交给 `memory_stage` 的结构化输入保存在 `memory/requests/`，Pi 模型和工具检查点以文件引用重放。SQLite 仍保存原始聊天、普通回复和作业结果，其中可能出现相同文字。

每次有候选的整理依次执行三个有独立检查点的阶段，报告位于 `memory/dream/<任务ID>/`。

| 阶段 | 处理方式 | 报告 |
| --- | --- | --- |
| Light | 复核用户原话或失败、修复、重测作业。归并同一事项和结论的证据，按用户请求去重检索信号。 | `light.md` |
| REM | 按实体、属性和关键词统计至少两个独立来源支持的重复主题，保留前十个。 | `rem.md` |
| Deep | 复核用户原话支持的候选，以及信号达标后按分数排在前十的执行经验。按证据时间在来源会话的只读分支逐条审核新增、合并、替换或暂缓。 | `plan.md` |

用户原话支持的项目事实和团队约定，在来源轮次结算后即可由下一次 Dream 复核。单条有效原话即可进入复核，历史原话也可作为证据。Dream 仍会核对适用条件、后续更正，以及是否适合跨任务共享。

执行经验须有至少 **3 个信号**和 **3 个不同的用户查询**。每次从信号达标的经验中按分数选前十条进入复核，定时和手动整理使用相同规则。分数用于排序，信号较早或分数较低的候选排进前十时也能接受复核。相关性、频率、查询多样性、新鲜度、重复出现程度和概念丰富度的权重分别为 0.30、0.24、0.15、0.15、0.10、0.06，新鲜度半衰期为 14 天。SuperAgent 用已核验的原始证据、关键词命中质量和重复主题提供本地信号，重复运行 Dream 本身不增加信号。每条候选的来源、分项得分和决定都可在 `plan.md` 中查看。[上游评分实现](https://github.com/openclaw/openclaw/blob/bd270854eac071db992bf58c091bacc2b5024777/extensions/memory-core/src/short-term-promotion.ts)

合并保留原条目和双方证据。更正必须匹配当前条目 ID 和版本，并且来源时间更新。消息入库与作业完成使用宿主时间，即使更换 `--db` 也能比较先后。现有候选仍须在能核实其原始证据的运行库中整理。正式文件的预算为 10,000 字符，超出预算的候选继续暂存。多个运行库共用目录时，由 `filelock` 串行执行发布，改写前版本保存在 `before.md`。

Router 和 Worker 的模型与工具循环由本地 Python Pi 的 `run_agent_loop` 执行。上下文按 learn-claude-code s08 的顺序整理，先转存大工具结果，再归档旧消息、缩短旧工具结果，超过 50000 字符时生成摘要。原文保存在各 Session 的本机归档，可用 `read_archive` 读取。两个角色都提供手动 `compact` 工具，模型明确拒绝上下文长度时额外压缩补救一次。当前请求、摘要及归档路径都进入可重放检查点，摘要失败保留旧会话上下文。[压缩规则与恢复边界](docs/pi-harness.md)

所有聊天消息统一存入 `messages`。入站记录先保存原始事件 `raw`，标准化后在同一行补齐 `sid`、`payload`、UTC 时间 `at`、回执 `response` 和 `routing_state`。`source` 为 local 或 feishu，`payload.meta` 保留 `parentId`、`rootId`、`threadId`。出站消息也在此表排队，使用稳定内部 ID 作为发送 UUID，发送确认后补齐平台 `message_id`。消息到任务的关联直接保存在 `task_sid`。

HTTP 请求可以携带 `meta`，例如 `"meta": {"parentId": "msg_100"}`。Router 和 Worker 收到的 `replies_to` 含原消息摘要和可直接传入 `orchestrator_read` 的 `read` 参数对象。使用 `{"resource":"parent"}` 读取当前引用原文，也支持 `root` 和 `thread`，读取范围限定为当前聊天和消息来源。平台消息尚未收录时返回 unavailable。Worker 用 `{"resource":"assignment"}` 读取本任务首次输入。Router 读取指定任务需传 `ticket_id`，还可通过 `tickets` 和 `chat_history` 分页查看当前聊天的任务和历史。列表按记录数分页，单条结果不按字符截断。飞书接入保存原生引用 ID，并在答复发送成功后保存机器人消息，供后续引用。

### 本地开发模板

首次部署时，在安装项目依赖、登录 sbx 并初始化 balanced 后，从项目根目录运行以下命令。构建机需要访问 Debian、GitHub、PyPI、Node.js 和 npm，使用独立的临时虚拟机，适用于 x86_64。

```powershell
.\.venv\Scripts\python.exe build_sandbox.py
sbx template ls
```

新工作区只使用本地 `superagent-base:v2` 快照，已绑定的会话保持原环境。模板包含 Python 3.12、pip、uv、pytest、requests、FastAPI、Uvicorn、Node.js 24、npm、pnpm、TypeScript、GCC、G++、Make、CMake，以及 Git、gh、curl、wget、ripgrep 和 jq。业务代码用 `python` 或 `python3`，系统解释器 `/usr/bin/python3` 仅供运行库使用。构建命令只需在缺少模板的机器执行。

每个 Session 首次使用 `bash`、`read`、`read_image` 或需要准备 GitHub 仓库时，启动一台本地 shell 沙箱，配置 2 个虚拟 CPU 和 2 GiB 内存。首次获取模板可能需要几分钟。业务文件保存在虚拟机内的 `/workspace`，不挂载 Windows 项目目录。SQLite 保存沙箱名，重启服务或恢复会话后继续使用同一台虚拟机。可以用 `sbx stop <名称>` 释放运行内存，下次执行时自动启动。`sbx rm` 会删除虚拟机和其中的文件，已绑定沙箱缺失时程序会报错并保留绑定。

业务命令使用独立非特权账号。每个沙箱在全局 balanced 规则上单独收紧网络，只保留 GitHub 仓库、API 和文件域名的 HTTPS 访问。可匿名读取公开仓库，不提供 GitHub 登录凭据。PyPI、npm 等其他站点均被阻断。不要在 sbx 中绑定 GitHub 密钥，带凭证的操作由宿主完成。

命令最长 300 秒。默认 Bash 入队后在原轮次等最多 1 秒。已结算便直接返回，届时仍未结算则挂起原轮次，等作业结算再恢复。显式后台调用立即返回可查询的 Job ID。 [工具说明](docs/tool-contracts.md) · [sbx 命令](https://docs.docker.com/reference/cli/sbx/exec/)

同一 Workspace 的沙箱操作按入队顺序执行。取消 Bash 只停止当前作业进程，已写入的文件保留。Bash 结果未知时进入 `review`，后续沙箱操作等待核对。本机 `workspaces/<session_id>` 目录供系统归档对话和工具原文，使用 `read_archive` 查看。固定文本统计 `analyze_text` 在本机运行。

`task.succeeded` 的 `result.reply` 是模型答复，统计任务还返回 `result.analysis`。断线后用 `curl.exe -N -H "Last-Event-ID: 5" "$api/conversations/group/demo/events"` 从事件 `5` 之后重放。也可使用 `?after=5`，请求头优先。客户端可按事件 ID 去重。

首次打开单个任务，或重连时已丢失本地任务状态，可先读取快照，再用返回的 `event_cursor` 连接同一聊天的 SSE。`$taskId` 使用 `message.routed` 中的 `ticket_id`。

```powershell
$snapshot = Invoke-RestMethod "$api/conversations/group/demo/tasks/$taskId/snapshot"
curl.exe -N -H "Last-Event-ID: $($snapshot.event_cursor)" "$api/conversations/group/demo/events"
```

快照包含任务的队首轮次、其后的排队数、等待或核对原因、仍未结算的作业以及最近一次可见结果。作业状态和进度按快照读取时为准。状态和游标在同一 SQLite 读事务中取得。SSE 仍按聊天会话发送任务生命周期和进度事件；单任务视图关注其中对应 `task_id` 的事件，聊天历史视图继续使用自己的已处理游标。模型逐 token 输出和内部步骤由各自的执行边界管理，当前 SSE 公开的是已提交事件。

## 接入真实飞书

在飞书企业自建应用中开启机器人能力，申请 `im:message.group_msg`、`im:message.p2p_msg:readonly` 和 `im:message:send_as_bot`。在本机 `.env` 文件中填写 `FEISHU_APP_ID` 和 `FEISHU_APP_SECRET`。

配置事件订阅时，可以先单独启动飞书连接。该进程接收文本、富文本和文件事件并保存到 SQLite。

```powershell
.\.venv\Scripts\superagent.exe feishu --db .\chat.sqlite3
```

看到日志中的 `connected to` 后，在飞书后台「事件与回调 → 事件配置」选择「使用长连接接收事件」，订阅 `im.message.receive_v1`，创建并发布版本，将机器人加入测试群。保持同一个数据库路径，结束单独连接后统一启动全部进程。

看板使用飞书会话名称。私聊姓名需要「获取用户的基本信息」权限 `contact:user.basic_profile:readonly`，群名需要「查看群信息」权限 `im:chat:read`。在飞书开放平台为应用开通对应权限并发布版本后，网关会刷新已有会话的名称。名称暂不可读时，页面显示「飞书私聊」或「飞书群聊」。

```powershell
.\.venv\Scripts\superagent.exe demo --db .\chat.sqlite3 --feishu
```

飞书接入与 API、Router 主会话、Dream 和两个工作池一起受启动器监督。普通群文本保存为上下文，@ 本机器人和私聊进入路由。引用原请求或机器人的答复，可以给原任务补充要求。Router 收到有效请求时立即登记「消息已接收」，Worker 确认接手后登记「任务已开启」。两条回执均由程序生成，内部退回不重复确认收件。闲聊、澄清、停止和旁观群消息不会产生任务开启回执。主会话答复与任务结果均回复原消息。

### 飞书富文本与需求文档

- 可直接粘贴带标题、多段落、代码块、Markdown 和超链接的内容。派活时在飞书里实际点选 @机器人。普通网页只保留链接，不抓取网页。
- 群里上传 PDF、Word（.doc、.docx）、Markdown（.md、.markdown）或 TXT 后，机器人自动读取并保存在本地 SQLite，上传本身不会启动开发。优先引用原文件并 @机器人，也可点名完整文件名（同名取最近一份），或说「按刚才的文档修改当前仓库」，后者只选本人在本聊天最近上传的文件。无关任务不附带正文。
- 在派活消息中直接粘贴新版飞书云文档 /docx/ 或知识库 /wiki/ 链接。知识库节点须指向新版文档，最多 5 个链接。机器人通过应用身份读取纯文本，需开通文档读取、知识库节点读取权限并共享相应文档。文件下载需开通消息资源读取权限，群文件的自动接收还需群消息订阅与相应权限。权限调整后发布应用版本。
- 请只在受信任的群中启用，应用可访问的文档和群文件被选中后会发送给配置的模型，改码任务会提取需求摘要用于 GitHub Issue。请勿分享敏感信息。单附件上限 10 MiB，单消息引用资料合计最多 64000 字符。PDF 需要可提取的文本层，不做扫描件 OCR。上传失败时在引用派活时提示，不使用缺失的文档继续开发。

普通跟进排到目标任务 Session 的队尾。要给正在执行或等待工具的轮次补充要求，可以引用该任务的消息后发送 `@机器人 /立即 补充内容`，也支持 `/立即 @机器人 补充内容`。插话只进入该任务的当前轮，在下一次模型调用前处理。排队、进度和工具状态可在看板查看。飞书在任务轮次结算后回复最终结果。若错过当前轮的最后一个模型边界，机器人会告知这条插话未执行。

回调在保存消息后立即返回，独立线程提交规则路由，主会话再异步研判。飞书引用关联随最终路由更新；引用尚待研判的请求会等待其目标确定。结果投递使用持久化发送记录和稳定的飞书 `uuid`。服务端已经发送而本地尚未确认时，恢复会使用同一 `uuid` 重试，实际去重时效由飞书接口决定。SQLite 保留发送状态、重试时间以及返回的消息 ID。

### Worker 独立检查

Worker 在有工作区改动的交付前自动执行 [subAgent 审查](docs/tool-contracts.md#subagent-独立测试与检查)。前三次检查本轮全部改动，连续三次未通过后先确认必要测试范围，再只审查相对上次送审版本的新改动。审查和测试均通过才交付。主 Worker 根据报告修复，循环期间可在看板暂停和继续。

### 关联 Issue 的 PR 自动验收与修复

完整启动并接入飞书时，监督器会启动 `pr-watch`。每 60 秒扫描所有绑定仓库已打开的 PR，包含草稿和其他开发者的同仓库分支。只处理 GitHub 正式关联的同仓库开放 Issue，忽略普通编号引用、外部 fork、默认分支和目标分支作为来源的 PR。每个新版本都可能消耗模型额度并创建独立 Docker 工作区。

每个版本按仓库、PR、来源提交、目标提交和需求内容去重。第一轮独立验收不通过后，再用新上下文复核。只有确认相同功能缺陷且有测试证据才允许修改。修复经过提交前强制审查和绑定的验收命令后，宿主重新检查版本和关联关系，向源分支追加提交。受保护分支拒绝写入时不会绕过。新提交由后续轮询复审。没有自动合并或代替人工批准的操作。

任务详情展示关联编号、当前审查版本、结论和修复提交。运行中可在看板暂停。超过 100 条关联、需求正文合计超过 64000 字符、差异达到 3000 个文件或超过 256 KiB 时需要人工核对。GitHub 仓库需要读取 Issue、PR 和源码及写入分支的权限。

### 从飞书改 GitHub 仓库

[五分钟面试演示 · 校园小店结算](examples/checkout-demo/README.md) 提供可复制的飞书需求、三份独立交付、暂停插话、合并验收和本地彩排脚本。

Windows 宿主需要 Git 和 GitHub CLI。在本机运行看板左下角点击「登录 GitHub」，使用页面显示的一次性授权码到 GitHub 官网登录并授权。后台用 GitHub 返回的身份绑定账号，看板显示已登录的用户名。 [GitHub CLI 登录](https://cli.github.com/manual/gh_auth_login)

默认登录配置保存在数据库旁的 `.superagent-github/<数据库文件名>/`。该数据库会绑定首次核实的账号，重新授权时使用同一个账号。也可以用 `SUPERAGENT_GH_CONFIG_DIR` 指定专用配置目录绝对路径，或用 `SUPERAGENT_GH_LOGIN` 预先限定账号。CLI 不在 PATH 时填写 `SUPERAGENT_GH_EXECUTABLE` 的绝对路径。

飞书改码还需配置 `SUPERAGENT_GITHUB_BINDINGS`。每个受信任的飞书私聊或群聊可绑定多个 `owner/repo`，每个仓库可选填额外验收命令，登录账号须有该仓库的写入和 Draft PR 权限。

打开 [仓库管理](http://127.0.0.1:8000/dashboard?view=repositories)，选择已收到过消息的飞书会话和有写权限且开启 Issues 的 GitHub 仓库，点击「保存绑定」。验收命令选填。Agent 根据项目已有配置选择并运行相关测试，交付前仍须通过独立审查。填写命令后，系统还会在仓库根目录额外执行该命令，失败则阻止发布。新会话先私聊机器人或在群里 @机器人发一条消息再刷新。私聊显示为「私聊 · 联系人姓名」。同一个会话可以连续新增多个仓库，编辑和解除绑定只操作所选行。多个会话绑定同一仓库时使用相同验收命令。

编辑或解除绑定会写入项目的 `.env`，后续派活即时生效，无需重启。当前绑定与验收标准变更后，旧任务的后续发布被撤销，保留工作区与历史记录。已发出的远端操作无法撤回。PR 监听每 60 秒读取最新配置，无绑定时不扫描。也可直接编辑下方配置，手动编辑不会登记永久撤销记录。

私聊直接发送需求即可，群聊仍需点选 @机器人。私聊与群聊的仓库授权独立。只绑定一个仓库时自动使用该仓库。绑定多个仓库时可写明 `owner/repo` 或粘贴仓库链接，也可以让 Router 根据上下文选择。无法唯一确定时会询问发起人，回答后继续原请求。每个改码任务只操作一个仓库。明确的代码示例或只读咨询无需发布。消息中的链接不能改写会话绑定。

Router 或 Worker 缺少关键信息时可以使用 `ask_user`。请由任务发起人引用机器人问题回答。同一聊天内本人只有一个待答问题时，也可以直接 @机器人回答。Router 会让出队列供其他请求使用，Worker 等待时释放执行槽位。回答到达后继续原请求，手动暂停的任务仍需在看板点击继续。

<!-- 示例配置的验收命令使用 Python 标准库，可在本地沙箱执行。 -->
```dotenv
SUPERAGENT_GITHUB_BINDINGS='{"oc_test_group":[{"repository":"team/demo","verify_command":"python3 -m unittest discover -s tests"},{"repository":"team/web","verify_command":"npm test"}]}'
```

启动 `superagent demo --db .\chat.sqlite3 --feishu` 后，在绑定群里 @ 机器人明确要求修改仓库。宿主读取默认分支的固定提交，Worker 在本地沙箱中改码。验收通过后，宿主推送任务分支，创建包含需求摘要和验收条件的 Issue，再创建带有 `Closes #编号` 的 Draft PR。摘要由一次独立模型请求根据原始需求和已接纳的插话生成。请勿在需求中发送密钥或不适合仓库可见范围的信息。机器人将两个链接和实际验收结果回复原消息，看板也展示两个链接。仓库需要启用 Issues，专用账号需要创建 Issue 的权限。人工合并到默认分支后 GitHub 自动关闭对应 Issue。若 Issue 创建结果不确定，系统按任务标记和作者核对，无法确认唯一结果时停止发布并提示人工核对。看板中的 `github_prepare`、`github_verify`、`github_publish` 分别显示源码准备、验收和发布状态。GitHub 凭证保留在宿主，目标仓库源码在独立虚拟机里执行，合并由维护者操作。

## 本地运行库示例

以下示例使用确定性回调，无需真实模型或 sbx。Git 示例需要命令行 Git。每次选择一个新的输出目录。

```powershell
.\.venv\Scripts\python.exe -m superagent_runtime.examples.demo recovery .\demo-recovery
.\.venv\Scripts\python.exe -m superagent_runtime.examples.demo git .\demo-git
.\.venv\Scripts\python.exe -m pytest -q
```

恢复示例在作业已有进度时终止 Agent worker，等待独立工具进程结算，再启动新 Agent worker。结果含原作业 ID 和完成段数。Git 示例建立一个故意算错加法的仓库。两个独立 Agent worker 在各自 worktree 中修复和复现问题，审查结果记录确切提交、变更文件和验证结果。原始目录保留在演示输出中，便于检查。

### 运行集成测试

默认的 pytest 测试使用临时 SQLite 数据库、真实本机 HTTP 和子进程。模型与 sbx 使用测试替身。真实沙箱测试会创建独立的临时虚拟机并在结束时回收。

```powershell
# 运行本地 sbx 联调，包括同一沙箱的文件读写、停止恢复、取消、网络策略与超时。
$env:SUPERAGENT_TEST_SBX = '1'
# 交付联调使用本地 Git 仓库，不向 GitHub 发布。
$env:SUPERAGENT_LIVE_GITHUB_WORKSPACE = '1'
.\.venv\Scripts\python.exe -m pytest -q -rs

# 同时开启模型联调，以真实模型和本地 sbx 验收完整启动流程。
$env:SUPERAGENT_TEST_DEEPSEEK = '1'
.\.venv\Scripts\python.exe -m pytest -q
```

## 许可证和参考实现

项目自有代码采用 Apache License 2.0，内置 Pi 源码保留 MIT 许可。Router、Worker 和工具接口参考 DeepSeek SuperAgent 原型，持久步骤和恢复机制参考 Vercel Labs 的 durable-harness。 [LICENSE](LICENSE) · [NOTICE](NOTICE) · [Pi 来源与修改说明](vendor/README.md) · [DSH 原型](https://github.com/deepseek-ai/dsh-superagent-prototype) · [durable-harness](https://github.com/vercel-labs/durable-harness)
