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
    T --> B[Toolbox / 协调工具 / Docker Jobs]
    A --> P[Pi compaction]
    P --> M
    A --> S[(SQLite steps 检查点)]
    A --> C
    W --> E[任务结果 / SSE / 飞书投递]
```

- Pi 决定模型响应后是否调用工具、如何验证参数、怎样组织工具结果和继续请求模型。已删除原来的手写循环。一个轮次最多进行 12 次普通模型请求，压缩请求另计。
- `DeepSeekProvider` 是 Pi 的模型协议接口，将 Pi 消息转换为现有 HTTP 传输格式。HTTP 传输仍使用项目已安装的 OpenAI SDK，保留原来的凭证、模型、错误清理和两次尝试总预算。当前不推送 token 或推理内容事件。
- 各角色继续只注册自己的 Toolbox 工具。Pi 自带的宿主机文件写入、编辑和 Bash 工具没有注册；命令执行仍通过已有的 Docker 沙箱与 Job 状态机。
- Worker 进程可以处理不同 Session。每个逻辑 Session 在 `agent_contexts` 中保存自己的消息视图，同一 Session 的业务轮次由原队列规则串行处理。Worker 后续输入不再额外拼接最近五轮结果，历史模型消息由 Pi 上下文承接。

## 检查点与中断时间轴

| 时间点 | 保存的数据 | 此处退出后的处理 |
| --- | --- | --- |
| 领取轮次 | `turns.state=running`、epoch、until | 监督器补进程，租约到期后重领；旧 epoch 无权提交。 |
| `pi.context` | 本轮开始时的模型上下文基线，保存到 `steps` | 重领时使用冻结基线，防止把本轮已写入的最终上下文再次拼进去。 |
| `pi.inbox.N` | 冻结该模型边界读取的插话，并完成任务归属判断 | 重放旧边界时复用已有输入，新插话留到下一边界或下一轮次。 |
| `pi.compact.N`，仅超预算时 | Pi 摘要与保留消息，保存到 `steps` | 已提交摘要直接复用；请求结果未提交可重发。摘要失败不覆盖会话记忆。 |
| `pi.model.N` | 系统提示、规范化模型消息、完整工具 schema，以及模型结果 | 已完成请求不重复发送；请求已发出而尚未保存时可能重发。 |
| `pi.tool.N.M` | 原工具步骤结果，或等待型 Job 与 `waiting` 状态 | 已完成工具复用；等待型 Job 完成后重领本轮。Bash 结果未知继续遵守 `never` 策略，进入 review。 |
| `pi.commit` | 最终模型视图与 `agent_contexts` 在同一租约事务提交 | 若这里之后、turn.done 之前退出，仍从 `pi.context` 基线重放已保存步骤，不重复追加消息。 |
| 轮次结算 | `turns.output/state`、任务事件、后续输入 | 由既有服务发送回复并领取下一可执行轮次。 |

Pi 的普通工具异常机制会把 Exception 转成工具错误。适配器让租约丢失等运行库错误穿透该机制；`Suspend` 同样直接退出驱动，避免旧 Worker 在失去执行权后继续请求模型。错投当前输入并退回 Router 时，不写入该任务的 Pi 记忆。

## 上下文压缩与记忆范围

服务采用 128000 token 的上下文预算，沿用 Pi 默认的 16384 token 余量和 20000 token 近期内容预算，同时计入系统提示和工具 schema 的开销。当前传输不记录模型的精确 usage，触发条件使用 Pi 估算。压缩使用 Pi 的切分、摘要提示和摘要合并逻辑；旧摘要可以再次合并。工具调用与结果的配对由 Pi 切分逻辑处理。

压缩只改变 `agent_contexts` 的模型视图，不删除聊天记录、业务轮次和工具步骤。摘要请求失败或压缩后仍超预算会让当前轮次失败并保留原上下文；超大的单条输入需要缩小后重新提交。备注在 `sessions.notes` 中单独保存。这里实现的是会话上下文持久化与摘要，不包含向量数据库、跨任务检索或自动事实记忆系统。
