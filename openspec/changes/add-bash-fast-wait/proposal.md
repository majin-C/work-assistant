# Proposal

## Why

普通 Bash 在入队时就挂起原轮次，短命令也要等 Agent Worker 重新认领并恢复检查点。给短命令一秒的快速等待窗口，可以减少短命令的调度开销，同时给长命令留下让出 Worker 的路径。

## What Changes

- 默认 Bash 入队后，Agent Worker 最多等待一秒。作业结算时直接交回结果，超出窗口时由作业结算唤醒原轮次。
- 同步作业的结算根据原轮次状态决定是否发出就绪事件。显式后台 Bash 仍以 Job ID 为查询入口。

## Capabilities

### New Capabilities

- `tool-sandbox` 定义默认 Bash 的快速等待、挂起和结算边界。

### Modified Capabilities

## Impact

涉及 Bash 工具入口、SQLite 作业结算和轮次事件。复用原有表、租约、沙箱和工具队列。
