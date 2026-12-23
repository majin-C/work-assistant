# Python Pi harness 接入

本项目所需的 Python Pi 源码已经收录到 `vendor/pi_agent` 和 `vendor/pi_ai`，源快照的两个包版本均为 0.53.0。直接运行 `python -m pip install -e ".[test]"`，或安装构建好的主项目 wheel；Pi 包与主程序一同安装，不依赖项目之外的源码目录，也不修改运行时 `sys.path`。第三方代码的来源、许可和修改范围见 [vendor/README.md](../vendor/README.md)。

收录范围为真实使用的 `pi_agent.run_agent_loop`、Pi 工具协议、`pi_agent.harness.compaction` 及它们的传递依赖。上游尚未完成的 `AgentHarness` v4、命令行、宿主机文件工具和其他厂商模型 SDK 没有收录。Pi 协议层由应用显式注册 `DeepSeekProvider`。

## 职责与数据流

```mermaid
flowchart LR
    Q[SQLite turns 与 inbox] --> W[Router / Worker 领取轮次]
    W --> A[Pi run_agent_loop]
    C[(agent_contexts)] --> A
    A --> M[DeepSeekProvider 协议适配]
    M --> D[llm.request / DeepSeek HTTP]
    A --> T[Pi AgentTool]
    T --> B[Toolbox / 协调工具 / 本地沙箱 Bash Job]
    A --> P[s08 四步上下文整理]
    P --> F[Session 工作区原文归档]
    P --> D
    A --> S[(SQLite steps 检查点)]
    A --> C
    W --> E[任务结果 / SSE / 飞书投递]
```

- Worker 和 Router 共用 Pi 循环，均不限制模型决策步数。每次模型回复可包含多个工具，整批结果返回后继续请求模型。模型给出最终答复、输入被退回、任务被停止或发生未恢复异常时结束。等待作业只会挂起该轮，恢复时沿用已有检查点。
- 步骤编号用于保存和重放检查点，不会触发强制汇总或撤销工具。上下文整理产生的摘要只服务于后续推理。单次请求的输出上限、超时、重试和只读记忆深查限制独立保留。
- `DeepSeekProvider` 是 Pi 的模型协议接口，将 Pi 消息转换为现有 HTTP 传输格式。HTTP 传输仍使用项目已安装的 OpenAI SDK，保留原来的凭证、模型、错误清理和两次尝试总预算。当前不推送 token 或推理内容事件。
- [DeepSeek 官方模型说明](https://api-docs.deepseek.com/quick_start/pricing/)列出的 `deepseek-flash` 与 `deepseek-v4-pro` 在官方端点的 Worker 输出上限设为 16,384 tokens，SDK 超时参数设为 180 秒。Router 与其他端点的 Pi 模型调用维持 4,096 tokens 和 60 秒。
- `finish_reason=length` 表示本次输出被截断。系统不执行该批工具，在当前 HTTP 调用的重试预算内提示分段生成。空回复、工具参数 JSON 不完整、参数不是对象及同批调用 ID 重复也会收到相应纠正提示。原始残片不会拼入下一条命令。字段类型、必填项以及工具权限按 Pi 与业务工具原有规则处理。网络和协议错误共享同一次重试，服务端明确拒绝内容时直接结束。
- 即使 `finish_reason=stop`，正文含有 DSML 调用标记或在未声明工具时返回调用也会被拒绝。系统不会提取其中的命令，也不会发送含标记的正文。纯文本请求重试时只要求给出简短答复。
- Pi 的 `on_response` 钩子将每次传输的统计保存为 `model.attempt` 事件，按轮次、步骤键和租约代次关联。每条记录包含重试序号、停止原因、输入与输出用量、输出上限以及本地生成的错误类别。用量缺失时留空。这些统计和看板不包含模型正文、调用参数、凭据或供应商原始错误。
- 各角色通过自己的 Toolbox 授权工具。命令由 Job 状态机登记并交给本地 Docker Sandboxes，输出按 Session 工作区提交。
- Worker 进程可以处理不同 Session。每个逻辑 Session 在 `agent_contexts` 中保存自己的消息视图，同一 Session 的业务轮次由原队列规则串行处理。Worker 后续输入不再额外拼接最近五轮结果，历史模型消息由 Pi 上下文承接。

## 检查点与中断时间轴

| 时间点 | 保存的数据 | 此处退出后的处理 |
| --- | --- | --- |
| 领取轮次 | `turns.state=running`、epoch、until | 监督器补进程，租约到期后重领；旧 epoch 无权提交。 |
| `pi.context` | 本轮开始时的模型上下文基线，保存到 `steps` | 重领时使用冻结基线，防止把本轮已写入的最终上下文再次拼进去。 |
| `pi.inbox.N` | 冻结该模型边界读取的插话，并完成任务归属判断 | 重放旧边界时复用已有输入，新插话留到下一边界或下一轮次。 |
| `pi.prepare.N` | 四步整理后的消息视图及归档路径，手动请求也在这里处理 | 已提交裁剪和摘要直接复用，摘要失败保留此前 Session 上下文。 |
| `pi.archive.N` | 本次模型请求要补入的归档证据和来源 | 已冻结的证据直接复用。若模型调用尚未提交，重试仍收到同样的证据。 |
| `pi.reactive.N`、`pi.archive.N.retry`、`pi.model.N.retry`，仅 API 拒绝长度时 | 一次补救压缩、重新找回的证据及重试结果 | 首次长度拒绝也保存为模型步骤结果，恢复时直接重放补救路径。 |
| `pi.model.N` | 系统提示、规范化模型消息、完整工具 schema，以及模型结果 | 已完成请求不重复发送；请求已发出而尚未保存时可能重发。 |
| `pi.tool.N.M` | 原工具步骤结果，或等待型 Job 与步骤状态 | 默认 Bash 在 1 秒窗口内已结算时，本轮直接读取结果。已挂起的轮次在作业结算后重新认领，复用原有步骤。Bash 结果未知时按 `never` 策略进入 `review`。 |
| `pi.commit` | 最终模型视图与 `agent_contexts` 在同一租约事务提交 | 若这里之后、turn.done 之前退出，仍从 `pi.context` 基线重放已保存步骤，不重复追加消息。 |
| 轮次结算 | `turns.output/state`、任务事件、后续输入 | 由既有服务发送回复并领取下一可执行轮次。 |

Pi 的普通工具异常机制会把 Exception 转成工具错误。适配器让租约丢失等运行库错误穿透该机制；`Suspend` 同样直接退出驱动，避免旧 Worker 在失去执行权后继续请求模型。错投当前输入并退回 Router 时，不写入该任务的 Pi 记忆。

## 上下文压缩与记忆范围

上下文整理遵循 [learn-claude-code s08](https://github.com/shareAI-lab/learn-claude-code/tree/448c75bb596917ad196cc1fb7558f459c5c50fdd/s08_context_compact)，由 `context_compact.py` 处理 Pi 原生消息。触发单位统一为序列化消息的字符数，模型元信息中的窗口为 128000 token。

| 顺序 | 触发和处理 |
| --- | --- |
| `tool_result_budget` | 每次模型请求前检查最新工具批次。总结果超过 200000 字符时，从最大的结果开始，把超过 30000 字符的结果完整落盘，保留 2000 字符预览和读取路径。 |
| `snip_compact` | 消息达到 50 条时归档全文，保留最初 3 条、归档标记及近期消息，目标为 30 条。保护 Pi 多结果批次后数量可以略高，当前请求被剪掉时补回。 |
| `micro_compact` 与 `fit_tool_results` | 超过 50000 字符时才执行。最近三条已读结果及未读结果优先保留，较早长结果先落盘再替换为路径，目标降到 40000 字符。仍过大时将大结果替换为 1000 字符预览与完整路径。 |
| `compact_history` | 整理后仍超过 50000 字符时，归档全文并请求事实摘要。摘要输入最多 80000 字符，输出最多 2000 token。当前请求以 `Current user request` 单独保存，摘要标注为历史参考。 |

Router 与 Worker 均提供无参数的 `compact` 工具，整个工具批次的结果追加完成后再执行摘要。同批含等待型工具时，等其结果可用再压缩。当前请求由角色入口显式传入，Worker 同时保留原始任务范围，已接受的插话在各模型边界追加。

模型明确返回上下文超长时，`llm.ContextTooLong` 触发一次 `reactive_compact`。归档后总结旧历史，并保留最近五条消息及其完整工具批次。同一步第二次仍超长时向运行库结算失败。HTTP 原始错误正文会被清理。

本机归档位于数据库旁 `workspaces/<sid>/.transcripts/*.jsonl`，工具全文位于同一目录下的 `.task_outputs/tool-results/*.txt`，模型通过 `read_archive` 按归档相对路径读取。文件采用 UUID 名称防止覆盖，写入完成后再提交检查点。完整消息、轮次和步骤继续保存在 SQLite。摘要失败时旧 `agent_contexts` 保留，已经提交的整理与摘要在故障重放中直接复用。

每次主模型调用先压缩，再从当前用户消息、已接收插话及上一批工具结果取检索线索。程序在当前 Session 用 glob 找归档，用 grep 式字面匹配找原文。中文使用二字和三字片段，英文词和标识符按字面匹配。较新归档优先扫描，单文件最多读取 2 MiB，每次最多 4 MiB。只补入相关原文，去掉重复和当前可见内容，最多三段、正文合计最多 900 字符，并附归档相对路径、物理行号和消息类型。

补入的内容只作为本次模型请求的历史参考，保留工具调用与结果的相邻顺序。没有命中或工作区正忙时，模型依旧收到压缩后的上下文。模型需要更完整证据时仍可以用 `read` 定点查原文。

压缩后对会话事实的回答正确性，以及计入摘要和读档后续请求的 token 用量，通过真实模型与完整历史组作配对比较。 [上下文压缩评测](../evals/context_compaction/README.md)
