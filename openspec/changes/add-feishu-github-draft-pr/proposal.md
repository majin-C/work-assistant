# Proposal

## Why

当前 SuperAgent 能从飞书接收任务，并在任务专属的 E2B 工作区里改代码和跑测试，但 GitHub 仓库还需要人工放进工作区，产出的修改也需要人工提交。SymPy 群聊评测已验证预置源码后的执行链路，本变更将源码准备和 Draft PR 交付接到飞书改码任务里。

## What Changes

- 管理员为启用的飞书群绑定一个允许修改的 GitHub 仓库和一条仓库验收命令。群成员 @ 机器人提出明确的改码任务后，系统用这份绑定确定仓库。消息里的仓库链接必须符合绑定。
- Router 建立任务后，宿主按 GitHub 默认分支解析具体基准提交，为该任务准备代码。Worker 在自己的 E2B 工作区读代码、修改，并由系统执行已配置的验收命令。
- 验收通过且有实际改动时，宿主向任务专用分支提交变更，创建 Draft PR，并通过飞书回复原派活消息。回复包括 GitHub 链接、修改摘要和实际验收结果。维护者在 GitHub 审查并决定合并。
- 源码准备、测试或发布无法完成时，回复当前停在哪一步并保留已有产物。重复事件和中断恢复使用同一任务及交付记录，避免重复创建 PR。
- 本阶段的自动化入口是飞书群中的明确改码请求。验收覆盖一次请求到第一个 Draft PR 的完整链路。

## Capabilities

### New Capabilities

- `feishu-github-code-delivery` 覆盖飞书群绑定、任务源码准备、E2B 改码验收、GitHub Draft PR 交付及恢复。

### Modified Capabilities

## Impact

- 复用现有飞书消息入库与回复、Router 分派、SQLite Job 和 E2B 工作区，补齐仓库选择、工作区准备及 GitHub 发布。
- 按确认的选型，使用专用 GitHub 用户和独立的 `gh` 登录，由 Windows 宿主访问仓库。参考 DSH 在工单启动时取源码、按任务建分支及在原会话交付的做法。 [DSH 部署说明](../../../../dsh-superagent-prototype-main/docs/006-deployment.md#settings) · [GitHub CLI 登录说明](https://cli.github.com/manual/gh_auth_login)
