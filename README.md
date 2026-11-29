# SuperAgent

SuperAgent 是一个可在 Windows 单机运行的事件驱动 Agent。它通过本地 HTTP 或飞书接收消息，用 Router 分派任务，由 Worker 在各自的任务会话里执行。SQLite 保存聊天、队列和执行步骤，独立的 Docker 容器负责运行工具。进程重启后，运行库根据已保存的状态继续推进任务。

- 普通群消息入库保留为上下文。私聊和群里 @ 进入语义研判。明确引用任务优先交给原任务，错投可由 Worker 退回 Router。
- 两个 Worker 可以并行推进不同任务。同一任务按轮次执行，支持执行中插话、等待后台工具、结果恢复和 SSE 回放。
- Router 与 Worker 都能调用工作区文件、图片、技能、Bash 和作业管理工具。各角色还有自己的协调工具。 [工具说明](docs/tool-contracts.md)

## 项目目录

```text
python-SuperAgent/
├── superagent_runtime/    Python 包，接入、路由、Agent 与持久运行库
│   ├── sandbox/           Docker 镜像和容器工具入口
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

在 Windows PowerShell 中进入项目根目录。需要 Python 3.11+、SQLite 3.35+、Docker Linux 引擎和 DeepSeek API 密钥。Pi 所需源码已收录到项目的 `vendor/`，与主程序一起安装，复制或克隆本项目即可。先安装项目并创建本机配置。编辑 `.env`，填写 `DEEPSEEK_API_KEY`，启用飞书时再填写其两项应用凭证。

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

首次启动构建 `superagent-tools:2` 工具镜像。关停后用同一数据库路径重启，已登记的任务会继续执行。Router API 默认监听 `127.0.0.1:8000`。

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

群聊触发时固定最近 10 条同群消息。`segments` 可传 1 至 16 个字符串，每个最多 16,384 字符。`analyze_text` 每段容器限制为 0.5 CPU、128 MiB 内存和 16 个进程，容器内执行上限 8 秒。

数据库使用 `sessions`、`messages`、`turns`、`inbox`、`steps`、`jobs`、`events`、`agent_contexts` 八张表。会话身份、角色、任务说明、备注及群聊订阅保存在 `sessions`。工具执行结果和后台通知状态保存在 `jobs`。Pi 的模型上下文保存在 `agent_contexts`，每个 Session 独立恢复。完整字段与数据流见 [数据库结构](docs/architecture.md#持久状态)。

Router 和 Worker 的模型与工具循环由本地 Python Pi 的 `run_agent_loop` 执行。上下文超过服务采用的 128k 预算减去 16384 token 余量时，使用 Pi compaction 生成历史摘要并保留约 20000 token 的近期内容。token 数由 Pi 估算。压缩结果本身也保存为可重放步骤；摘要失败会结束当前轮次并保留旧会话上下文。会话备注仍由业务工具维护，当前没有向量检索或跨会话长期记忆。[Pi 接入和恢复边界](docs/pi-harness.md)

所有聊天消息统一存入 `messages`。入站记录先保存原始事件 `raw`，标准化后在同一行补齐 `sid`、`payload`、UTC 时间 `at`、回执 `response` 和 `routing_state`。`source` 为 local 或 feishu，`payload.meta` 保留 `parentId`、`rootId`、`threadId`。出站消息也在此表排队，使用稳定内部 ID 作为发送 UUID，发送确认后补齐平台 `message_id`。消息到任务的关联直接保存在 `task_sid`。

HTTP 请求可以携带 `meta`，例如 `"meta": {"parentId": "msg_100"}`。Router 和 Worker 收到的 `replies_to` 含原消息摘要和 `trigger/<id>/parent` 读取地址。原文超过最近 10 条历史时仍能按 ID 读取。同样支持 `/root` 和 `/thread`，读取范围限定为当前聊天和消息来源。平台消息尚未收录时返回 unavailable。飞书接入保存原生引用 ID，并在答复发送成功后保存机器人消息，供后续引用。

文件工具使用数据库旁的 `workspaces/<session_id>`。`bash` 在独立 Linux Docker 容器中执行，只挂载该 Session 的目录到 `/workspace`，以非 root 身份运行，禁网、根文件系统只读，限制 0.5 CPU、128 MiB 内存及 32 个进程。命令最长 300 秒；前台最多等待 5 秒，未完成则返回后台 Job ID。后台完成通知持久化进入原 Session。Shell 执行结果未知时进入 `review`，需要核实后显式确认。

`task.succeeded` 的 `result.reply` 是模型答复，统计任务还返回 `result.analysis`。断线后用 `curl.exe -N -H "Last-Event-ID: 5" "$api/conversations/group/demo/events"` 从事件 `5` 之后重放。也可使用 `?after=5`，请求头优先。客户端可按事件 ID 去重。

## 接入真实飞书

在飞书企业自建应用中开启机器人能力，申请 `im:message.group_msg`、`im:message.p2p_msg:readonly` 和 `im:message:send_as_bot`。在本机 `.env` 文件中填写 `FEISHU_APP_ID` 和 `FEISHU_APP_SECRET`。

配置事件订阅时，可以先单独启动飞书连接。该进程接收文本消息并保存到 SQLite。

```powershell
.\.venv\Scripts\superagent.exe feishu --db .\chat.sqlite3
```

看到日志中的 `connected to` 后，在飞书后台「事件与回调 → 事件配置」选择「使用长连接接收事件」，订阅 `im.message.receive_v1`，创建并发布版本，将机器人加入测试群。保持同一个数据库路径，结束单独连接后统一启动全部进程。

```powershell
.\.venv\Scripts\superagent.exe demo --db .\chat.sqlite3 --feishu
```

飞书接入与 API、Router 主会话、两个 Agent Worker、两个工具进程一起受启动器监督，共七个角色槽位。普通群文本保存为上下文，@ 本机器人和私聊进入路由。引用原请求或机器人的答复，可以给原任务补充要求。主会话答复与任务结果均回复原消息。当前飞书接入处理文本消息。

普通跟进排到目标任务 Session 的队尾。要给正在执行或等待工具的轮次补充要求，可以引用该任务的消息后发送 `@机器人 /立即 补充内容`，也支持 `/立即 @机器人 补充内容`。插话只进入该任务的当前轮，在下一次模型调用前处理。机器人会回复原消息，说明已新建任务、已排队、已送入当前轮或未插入。若错过当前轮的最后一个模型边界，机器人会告知这条插话未执行。

回调在保存消息后立即返回，独立线程提交规则路由，主会话再异步研判。飞书引用关联随最终路由更新；引用尚待研判的请求会等待其目标确定。结果投递使用持久化发送记录和稳定的飞书 `uuid`。服务端已经发送而本地尚未确认时，恢复会使用同一 `uuid` 重试，实际去重时效由飞书接口决定。SQLite 保留发送状态、重试时间以及返回的消息 ID。

## 本地运行库示例

以下示例使用确定性回调，可在没有模型密钥和 Docker 的环境中运行。Git 示例需要命令行 Git。每次选择一个新的输出目录。

```powershell
.\.venv\Scripts\python.exe -m superagent_runtime.examples.demo recovery .\demo-recovery
.\.venv\Scripts\python.exe -m superagent_runtime.examples.demo git .\demo-git
.\.venv\Scripts\python.exe -m pytest -q
```

恢复示例在作业已有进度时终止 Agent worker，等待独立工具进程结算，再启动新 Agent worker。结果含原作业 ID 和完成段数。Git 示例建立一个故意算错加法的仓库。两个独立 Agent worker 在各自 worktree 中修复和复现问题，审查结果记录确切提交、变更文件和验证结果。原始目录保留在演示输出中，便于检查。

### 运行集成测试

默认的 pytest 测试使用临时 SQLite 数据库、真实本机 HTTP 和子进程。模型请求的重试与错误处理使用进程内 HTTP 响应验证。

```powershell
# 包含真实 Docker 工具的测试会用三个输入段校验检查点和最终行数。
$env:SUPERAGENT_TEST_DOCKER = '1'
.\.venv\Scripts\python.exe -m pytest -q -rs

# 同时打开两项开关，运行真实模型、Shell 及六角色启动器的完整验收。
$env:SUPERAGENT_TEST_DEEPSEEK = '1'
.\.venv\Scripts\python.exe -m pytest -q
```

## 许可证和参考实现

项目自有代码采用 Apache License 2.0，内置 Pi 源码保留 MIT 许可。Router、Worker 和工具接口参考 DeepSeek SuperAgent 原型，持久步骤和恢复机制参考 Vercel Labs 的 durable-harness。 [LICENSE](LICENSE) · [NOTICE](NOTICE) · [Pi 来源与修改说明](vendor/README.md) · [DSH 原型](https://github.com/deepseek-ai/dsh-superagent-prototype) · [durable-harness](https://github.com/vercel-labs/durable-harness)
