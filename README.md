# SuperAgent

SuperAgent 是一个在 Windows 上运行的事件驱动 Agent。它通过本地 HTTP 或飞书接收消息，用 Router 分派任务，由 Worker 在各自的任务会话里执行。SQLite 保存聊天、队列、执行步骤和 Workspace 的沙箱绑定。Bash 和业务文件工具共用同一个 E2B Linux 沙箱。进程重启后，运行库按已有绑定重连对应沙箱。

- 普通群消息入库保留为上下文。私聊和群里 @ 进入语义研判。明确引用任务优先交给原任务，错投可由 Worker 退回 Router。
- 两个 Worker 可以并行推进不同任务。同一任务按轮次执行，支持执行中插话、等待后台工具、结果恢复和 SSE 回放。
- Router 与 Worker 都能调用工作区文件、图片、技能、Bash 和作业管理工具。各角色还有自己的协调工具。 [工具说明](docs/tool-contracts.md)

## 项目目录

```text
python-SuperAgent/
├── superagent_runtime/    Python 包，接入、路由、Agent 与持久运行库
│   ├── sandbox_tool.py    E2B Workspace、Bash 和远端文件读取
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

在 Windows PowerShell 中进入项目根目录。需要 Python 3.11+、SQLite 3.35+ 和 DeepSeek API 密钥。Pi 源码随项目打包，E2B SDK 随依赖安装。创建本机配置后，在 `.env` 中填写 `DEEPSEEK_API_KEY`。使用 Workspace 工具时填写 `E2B_API_KEY`，启用飞书时填写飞书应用凭证。 [E2B 密钥配置](https://docs.e2b.dev)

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

主会话通过原生工具调用提交路由决定。Router 主会话可看同聊天任务摘要；Worker 只看自己任务的历史。后续输入在业务执行前进行归属判断，执行中插话在模型边界检查。不属于当前任务的输入保持原 `trigger_id`，返回 Router，后续分派排除已退回的任务。退回轮次不作为一次成功答复交付。Router 未提交决定时，输入进入 `review`，不会自动猜测目标。

群聊触发时固定最近 10 条同群消息。`segments` 可传 1 至 16 个字符串，每个最多 16,384 字符。`analyze_text` 在本机逐段统计，并保存已完成的分段进度。

会话身份、角色、任务说明、备注和群聊订阅保存在 `sessions`。工具执行状态与结果保存在 `jobs`。Pi 的模型上下文保存在 `agent_contexts`。`workspace_sandboxes` 保存 Session 对应的 E2B 沙箱 ID 与初始化状态。完整字段与数据流见 [数据库结构](docs/architecture.md#持久状态)。

### 跨任务长期记忆

从项目根目录启动时，所有任务共享 `memory/MEMORY.md`。候选、整理计划和召回快照也保存为本机 Markdown，分别位于 `memory/candidates/`、`memory/dream/` 和 `memory/recall/`。`--db` 选择运行数据库。项目记忆目录由启动工作目录确定。

Worker 在执行中用 `memory_stage` 暂存有原始证据的项目事实、团队约定和已验证经验。后台 Dream 负责复核、去重与更新。`demo` 每天按服务主机本地时间 03:00 排入一次整理任务，服务当天稍后启动时补排。也可在本地聊天或飞书发送 `/dream`，立即创建一条独立的整理任务，在发起的聊天里查看结果。单独启动各角色时，可以用与 `demo` 同样的 `--db` 参数运行 `superagent dream`，并保持相同的启动目录。

Dream 首次收集候选时，为每个来源 Worker 固定最新已结算轮次。它在只读分支里从头复核该任务的用户消息、已接收的插话、助手回答、工具调用和原始结果，包括曾被上下文压缩移走的记录。引文用于定位证据，后续已结算的补充、撤回和更正也参与判断。长会话按顺序逐页阅读，携带证据笔记直到最后一页再决定是否发布。Dream 重启后沿用同一分支点，之后结算的轮次留给下一次整理。复核结果保存在 Dream 自己的整理记录中。

通过任务归属判断后，Worker 在每个用户轮次首次执行请求前查询正式 Markdown。触发词和 SQLite FTS5 形成词法分，嵌入端点的余弦相似度形成向量分。综合分取两者的平均值。综合分达到 0.65 或向量达到开发集校准阈值的适用条目，按综合分注入最多 8 条、合计 1,600 字符。明确作废的结论、明确仅适用于其他环境的条目会被跳过。

快速召回缺少强命中且当前输入有回忆意图时，最多等待 8 秒执行只读深查。子 Agent 通过检索和原文读取核对版本与适用条件。有可读取来源的短摘要才会注入。Worker 遇到新报错也可主动调用 `memory_search`。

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

HTTP 请求可以携带 `meta`，例如 `"meta": {"parentId": "msg_100"}`。Router 和 Worker 收到的 `replies_to` 含原消息摘要和 `trigger/<id>/parent` 读取地址。原文超过最近 10 条历史时仍能按 ID 读取。同样支持 `/root` 和 `/thread`，读取范围限定为当前聊天和消息来源。平台消息尚未收录时返回 unavailable。飞书接入保存原生引用 ID，并在答复发送成功后保存机器人消息，供后续引用。

每个 Session 在首次调用 `bash`、`read` 或 `read_image` 时创建一个 E2B Workspace。业务文件只保存在其 `/workspace` 中。工具进程按 SQLite 中的沙箱 ID 重连，E2B 到期自动暂停并保留文件。命令以非 root 身份运行，关闭互联网出站和公网入站，使用 E2B `base` 模板。命令最长 300 秒。默认 Bash 入队后在原轮次等最多 1 秒。已结算便直接返回，届时仍未结算则挂起原轮次，等作业结算再恢复。显式后台调用立即返回可查询的 Job ID。 [工具说明](docs/tool-contracts.md) · [E2B 基础模板](https://docs.e2b.dev/template/quickstart)

同一 Workspace 的远端操作按入队顺序执行。取消 Bash 只停止当前作业进程，已写入的文件保留。Bash 结果未知时进入 `review`，后续远端操作等待核对。本机 `workspaces/<session_id>` 目录供系统归档对话和工具原文，使用 `read_archive` 查看。固定文本统计 `analyze_text` 在本机运行。

`task.succeeded` 的 `result.reply` 是模型答复，统计任务还返回 `result.analysis`。断线后用 `curl.exe -N -H "Last-Event-ID: 5" "$api/conversations/group/demo/events"` 从事件 `5` 之后重放。也可使用 `?after=5`，请求头优先。客户端可按事件 ID 去重。

首次打开单个任务，或重连时已丢失本地任务状态，可先读取快照，再用返回的 `event_cursor` 连接同一聊天的 SSE。`$taskId` 使用 `message.routed` 中的 `ticket_id`。

```powershell
$snapshot = Invoke-RestMethod "$api/conversations/group/demo/tasks/$taskId/snapshot"
curl.exe -N -H "Last-Event-ID: $($snapshot.event_cursor)" "$api/conversations/group/demo/events"
```

快照包含任务的队首轮次、其后的排队数、等待或核对原因、仍未结算的作业以及最近一次可见结果。作业状态和进度按快照读取时为准。状态和游标在同一 SQLite 读事务中取得。SSE 仍按聊天会话发送任务生命周期和进度事件；单任务视图关注其中对应 `task_id` 的事件，聊天历史视图继续使用自己的已处理游标。模型逐 token 输出和内部步骤由各自的执行边界管理，当前 SSE 公开的是已提交事件。

## 接入真实飞书

在飞书企业自建应用中开启机器人能力，申请 `im:message.group_msg`、`im:message.p2p_msg:readonly` 和 `im:message:send_as_bot`。在本机 `.env` 文件中填写 `FEISHU_APP_ID` 和 `FEISHU_APP_SECRET`。

配置事件订阅时，可以先单独启动飞书连接。该进程接收文本消息并保存到 SQLite。

```powershell
.\.venv\Scripts\superagent.exe feishu --db .\chat.sqlite3
```

看到日志中的 `connected to` 后，在飞书后台「事件与回调 → 事件配置」选择「使用长连接接收事件」，订阅 `im.message.receive_v1`，创建并发布版本，将机器人加入测试群。保持同一个数据库路径，结束单独连接后统一启动全部进程。

看板使用飞书会话名称。私聊姓名需要「获取用户的基本信息」权限 `contact:user.basic_profile:readonly`，群名需要「查看群信息」权限 `im:chat:read`。在飞书开放平台为应用开通对应权限并发布版本后，网关会刷新已有会话的名称。名称暂不可读时，页面显示「飞书私聊」或「飞书群聊」。

```powershell
.\.venv\Scripts\superagent.exe demo --db .\chat.sqlite3 --feishu
```

飞书接入与 API、Router 主会话、两个 Agent Worker、两个工具进程一起受启动器监督，共七个角色槽位。普通群文本保存为上下文，@ 本机器人和私聊进入路由。引用原请求或机器人的答复，可以给原任务补充要求。主会话答复与任务结果均回复原消息。当前飞书接入处理文本消息。

普通跟进排到目标任务 Session 的队尾。要给正在执行或等待工具的轮次补充要求，可以引用该任务的消息后发送 `@机器人 /立即 补充内容`，也支持 `/立即 @机器人 补充内容`。插话只进入该任务的当前轮，在下一次模型调用前处理。排队、进度和工具状态可在看板查看。飞书在任务轮次结算后回复最终结果。若错过当前轮的最后一个模型边界，机器人会告知这条插话未执行。

回调在保存消息后立即返回，独立线程提交规则路由，主会话再异步研判。飞书引用关联随最终路由更新；引用尚待研判的请求会等待其目标确定。结果投递使用持久化发送记录和稳定的飞书 `uuid`。服务端已经发送而本地尚未确认时，恢复会使用同一 `uuid` 重试，实际去重时效由飞书接口决定。SQLite 保留发送状态、重试时间以及返回的消息 ID。

### 从飞书改 GitHub 仓库

Windows 宿主需要 Git 和 GitHub CLI。在本机运行看板左下角点击「登录 GitHub」，使用页面显示的一次性授权码到 GitHub 官网登录并授权。后台用 GitHub 返回的身份绑定账号，看板显示已登录的用户名。 [GitHub CLI 登录](https://cli.github.com/manual/gh_auth_login)

默认登录配置保存在数据库旁的 `.superagent-github/<数据库文件名>/`。该数据库会绑定首次核实的账号，重新授权时使用同一个账号。也可以用 `SUPERAGENT_GH_CONFIG_DIR` 指定专用配置目录绝对路径，或用 `SUPERAGENT_GH_LOGIN` 预先限定账号。CLI 不在 PATH 时填写 `SUPERAGENT_GH_EXECUTABLE` 的绝对路径。

飞书改码还需配置 `SUPERAGENT_GITHUB_BINDINGS`。每个受信任的飞书群对应一个 `owner/repo` 和一条管理员选定的验收命令，登录账号须有该仓库的写入和 Draft PR 权限。

<!-- 示例配置的验收命令使用 Python 标准库，可在禁网沙箱执行。 -->
```dotenv
SUPERAGENT_GITHUB_BINDINGS='{"oc_test_group":{"repository":"team/demo","verify_command":"python3 -m unittest discover -s tests"}}'
```

启动 `superagent demo --db .\chat.sqlite3 --feishu` 后，在绑定群里 @ 机器人明确要求修改仓库。宿主读取默认分支的固定提交，Worker 在 E2B 中改码。验收通过后宿主创建任务分支和 Draft PR，机器人将链接和实际测试结果回复原消息。看板中的 `github_prepare`、`github_verify`、`github_publish` 分别显示源码准备、验收和发布状态。GitHub 凭证保留在宿主，目标仓库源码在禁网 E2B 里执行，合并由维护者操作。

## 本地运行库示例

以下示例使用确定性回调，可用空的模型和 E2B 凭证运行。Git 示例需要命令行 Git。每次选择一个新的输出目录。

```powershell
.\.venv\Scripts\python.exe -m superagent_runtime.examples.demo recovery .\demo-recovery
.\.venv\Scripts\python.exe -m superagent_runtime.examples.demo git .\demo-git
.\.venv\Scripts\python.exe -m pytest -q
```

恢复示例在作业已有进度时终止 Agent worker，等待独立工具进程结算，再启动新 Agent worker。结果含原作业 ID 和完成段数。Git 示例建立一个故意算错加法的仓库。两个独立 Agent worker 在各自 worktree 中修复和复现问题，审查结果记录确切提交、变更文件和验证结果。原始目录保留在演示输出中，便于检查。

### 运行集成测试

默认的 pytest 测试使用临时 SQLite 数据库、真实本机 HTTP 和子进程。模型与 E2B 连接由测试替身驱动。真实 E2B 联调从项目 `.env` 或环境变量读取 `E2B_API_KEY`。

```powershell
# 运行真实 E2B 测试，包括同一沙箱的文件读写、暂停恢复与超时。
$env:SUPERAGENT_TEST_E2B = '1'
.\.venv\Scripts\python.exe -m pytest -q -rs

# 同时打开两项开关，以真实模型和 E2B 验收完整启动流程。
$env:SUPERAGENT_TEST_DEEPSEEK = '1'
.\.venv\Scripts\python.exe -m pytest -q
```

## 许可证和参考实现

项目自有代码采用 Apache License 2.0，内置 Pi 源码保留 MIT 许可。Router、Worker 和工具接口参考 DeepSeek SuperAgent 原型，持久步骤和恢复机制参考 Vercel Labs 的 durable-harness。 [LICENSE](LICENSE) · [NOTICE](NOTICE) · [Pi 来源与修改说明](vendor/README.md) · [DSH 原型](https://github.com/deepseek-ai/dsh-superagent-prototype) · [durable-harness](https://github.com/vercel-labs/durable-harness)
