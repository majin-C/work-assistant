# Proposal

## Why

排查 SuperAgent 的运行情况时，目前需要先找到聊天和任务 ID，再查看快照或逐条读事件。一个本机看板可以直接回答哪些任务正在运行、在等什么，以及单个任务在哪一步花了时间。

## What Changes

- 在现有服务中提供本机分栏看板。任务状态页按待开始、进行中、已结束分组。执行环节页并列展示 Router、Worker 和工具作业，支持查看 Session 分布和队首。
- 点击任务进入按轮次组织的时间线，查看 Router 分派、Worker 模型调用和工具调用的名称、状态与耗时。Bash 单独显示排队时间和执行时间。
- 增加面向看板的任务查询和运行摘要。页面在任务继续运行时自动更新，历史步骤保留已有的可识别记录，缺少计时数据时标记为未知。

## Capabilities

### New Capabilities

- `local-run-dashboard` 支持在本机只读查看跨会话任务状态、运行队列和单任务执行时间线。
- `local-memory-management` 支持查看正式记忆、待处理候选和 Dream 状态，运行 Dream 或人工确认后发布候选。

### Modified Capabilities

## Impact

- 涉及 FastAPI、SQLite 任务查询与执行记录、Router、Pi Worker 和工具作业的生命周期。
- 看板使用现有本机服务。执行摘要限于展示所需元数据，写入操作只在 Memory 页提供。
