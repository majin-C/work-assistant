# Proposal

## Why

Windows 上的 SuperAgent 目前依赖本机 Docker Linux 引擎执行 Agent 生成的命令。将命令执行迁移到 E2B 后，本机负责调度和保存 Session 文件，云端负责隔离执行。Docker 挂载原本直接共享文件，迁移后必须定义上传、回写和冲突处理的边界。

## What Changes

- **BREAKING** 使用官方 E2B Python SDK 执行 `bash`。部署使用 `E2B_API_KEY`，移除 Docker 启动检查、镜像、运行入口和联调开关。
- 每个 Session 继续使用数据库旁的 `workspaces/<session_id>`。工具进程从该目录同步输入，并将 E2B 中的工作区变更提交回同一目录。纯本机文件读取独立于云端执行。
- 同一个工作区的写入型 Job 按队列顺序执行。Windows 回写采用与 Dream 一致的提交方式，用共享的跨进程 `FileLock` 保护原文比对和单文件原子替换，发现冲突时保留待核对产物。
- 维持现有 Bash Job 的前后台、超时、取消、作业结算事件以及结果未知时的人工核对流程。纯文本统计继续使用现有作业与逐段检查点，统计代码由工具进程直接执行。

## Capabilities

### New Capabilities

- `tool-sandbox`。描述隔离命令作业、Session 文件交换、本机原子回写和失联后的处理。

### Modified Capabilities

## Impact

涉及内置工具、作业认领与结算、工具进程入口、Python 依赖和打包、运行说明及沙箱验证用例。现有 Windows 工作区文件继续作为输入来源。云端执行通过 E2B 传输当前 Session 工作区文件，应用配置及凭证保存在宿主端。
