# Spec Delta

## Purpose

让本机用户查看已有正式记忆和待处理候选的依据，了解最近一次 Dream 的执行情况，并在审阅具体内容后有选择地发布候选。

## ADDED Requirements

### Requirement: 查看记忆和 Dream 状态
Memory 页面 SHALL 展示正式记忆的结论、适用条件和来源，待处理候选及可用的 Dream 审查理由，以及最近一次 Dream 可查的完成时间和结果。

#### Scenario: 查看暂未发布的候选
- **WHEN** 用户打开有正式条目和待处理候选的 Memory 页面
- **THEN** 页面展示两组条目及各自的证据来源，并展示已有的候选审查理由和最近的 Dream 结果

### Requirement: 手动运行 Dream
Memory 页面 SHALL 允许用户提交一次 Dream 到已有的 Dream 队列，并展示该运行状态。

#### Scenario: 已有 Dream 尚未完成
- **WHEN** 用户点击运行，而队列已有未结束的 Dream
- **THEN** 页面返回已有运行的状态，不创建重复运行

### Requirement: 人工确认发布候选
Memory 页面 SHALL 展示候选发布前后的内容及来源。经用户确认后，系统 SHALL 直接发布通过来源、版本和容量校验的候选，跳过自动 Dream 的信号门槛。

#### Scenario: 发布信号不足但来源有效的候选
- **WHEN** 用户查看变更后确认发布该候选
- **THEN** 正式条目立即生效，已发布候选从待处理列表移除

#### Scenario: 确认期间正式记忆已变化
- **WHEN** 用户确认的变更与当前正式记忆版本不一致
- **THEN** 系统拒绝该次写入，并允许重新预览
