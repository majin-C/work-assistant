# Spec Delta

## Purpose

为沙箱工具定义可验证的作业等待和结果交付行为，使常见的短命令可以在原轮次内直接返回，并在较长命令运行期间让其他会话继续推进。

## ADDED Requirements

### Requirement: 默认 Bash 支持一秒快速等待

系统 SHALL 在默认 Bash 入队后快速等待最多一秒，并使用持久化的原作业返回结果或挂起原轮次。系统 SHALL 在挂起前复查结算状态并在结果未知时要求人工核对。

#### Scenario: 短命令直接返回
- **WHEN** 默认 Bash 在快速等待窗口内结算
- **THEN** 原轮次直接获得实际作业结果，无需重新认领

#### Scenario: 长命令让出轮次
- **WHEN** 默认 Bash 入队满一秒仍未结算
- **THEN** 原轮次进入等待，作业正常结算后只唤醒一次原轮次
- **AND** 同一作业及其 Job ID 贯穿整个过程

#### Scenario: 结算与挂起同时发生
- **WHEN** Tool Worker 的作业结算与 Agent Worker 的到点复查同时发生
- **THEN** 原轮次直接获得结果或被重新排队，结果只结算一次

#### Scenario: 显式后台启动
- **WHEN** 模型为 Bash 指定 `run_in_background: true`
- **THEN** 调用直接返回 Job ID，作业状态和结果可通过原 ID 查询
