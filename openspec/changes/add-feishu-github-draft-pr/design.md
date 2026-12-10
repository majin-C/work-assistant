# Design

## Context

飞书适配器已经持久化真实入站事件，并通过现有出站队列回复原消息。Router 在 SQLite 事务里建立 Worker Session。工具进程用 `workspace_sandboxes` 将 Session 绑定到禁网 E2B，运行 Bash 和文件操作。当前源码准备由人工完成，本变更在 Worker 开始改码前补上这一环，在轮次结算前补上验收与发布。 [飞书接入](../../../superagent_runtime/feishu.py) · [Router 分派](../../../superagent_runtime/router.py) · [E2B 实现](../../../superagent_runtime/sandbox_tool.py)

DSH 的部署先配置仓库和专用 `gh` 账号，工单首次执行前用 `git fetch` 和 `git worktree` 准备源码，并用同一账号从任务分支发布。本项目沿用专用账号、按工单准备源码和按工单发布的方式。工单的可写目录由 E2B 提供，Windows 宿主承担 DSH 工作环境中需要联网的 GitHub 操作。现行工作区行为以运行代码和 README 为准，早期 `tool-sandbox` 变更中的本机业务目录描述与现在的实现有出入。 [DSH 执行说明](../../../../dsh-superagent-prototype-main/docs/003-execution.md#preparing-a-ticket-directory) · [当前项目 README](../../../README.md)

## Goals / Non-Goals

**Goals**

- 为现有 Router、Worker 和工具队列增加可恢复的仓库准备及 PR 交付步骤。
- 由 Windows 控制 GitHub 身份、仓库授权和发布范围，由 E2B 执行仓库代码及验收命令。
- 一条真实飞书消息可追踪到固定源码、验收结果、任务分支和 GitHub Draft PR。

**Non-Goals**

- GitHub Issue 和 PR 主动收件、审查事件、持续更新已创建的 PR、自动合并。
- 同一次要求涉及多个仓库，或者用飞书消息指定任意目标分支。

## Decisions

### 1. Windows 复用 DSH 的专用用户和 `gh` 接入

为专用 GitHub 用户开通测试仓库的写权限。在 Windows 配置独立的 `GH_CONFIG_DIR`，以专用账号进行 `gh auth login`。沿用现有 `.env` 入口设置该目录、预期登录名及群绑定。每条绑定只有飞书群 ID、仓库 `owner/repo` 和验收命令。GitHub 仓库的默认分支从接口获取。部署可配置多条群绑定，首轮验收仅配置一个测试群及仓库。

宿主 GitHub 模块调用确定的 `gh` 可执行文件，使用 `gh api user` 校验登录名，并检查仓库的规范名称、仓库 ID、默认分支和 `permissions.push`。HTTPS Git 使用专用 `gh` 凭证助手和独立 Git 配置。GitHub 子进程使用显式的配置目录并清除继承的令牌覆盖变量，凭证保留在宿主凭证环境。消息和模型输出只能提供业务内容，GitHub 请求的账号、仓库及引用由宿主决定。该选型使用现有 Git 和 GitHub CLI，无需新增 GitHub API SDK。 [DSH 凭证设置](../../../../dsh-superagent-prototype-main/docs/006-deployment.md#setup-checks) · [GitHub CLI 环境变量](https://cli.github.com/manual/gh_help_environment) · [GitHub CLI Git 认证](https://cli.github.com/manual/gh_auth_setup-git)

### 2. 在 Router 新建任务时绑定仓库

复用真实飞书消息记录的来源、群 ID、机器人提及和原消息 ID。Router 研判是否需要仓库改码，宿主根据管理员的群绑定校验目标。在建立 Worker Session 的同一事务内写入任务仓库和原消息关联。当前派活消息包含的 GitHub 仓库链接用于核对，群历史只为 Worker 提供任务上下文。网络查询放在事务提交后的工具 Job。

保存一条以任务 Session 为键的仓库交付记录。已确定的仓库 ID、规范名称、默认分支、基准提交、验收命令和工作区身份用于恢复，后续附上验收结果、待发布提交、任务分支及 PR 编号和链接。报告和重试读取同一条记录。发布前依据当前群绑定和专用账号权限复核写入授权。

### 3. 把仓库准备接入现有工具队列

在 Worker 首个改码轮次运行前，安排仓库准备 Job。宿主用系统 Git 在受控临时目录获取默认分支的 Git 对象，保存实际取到的基准提交，再由现有 E2B SDK 传送该提交检出所需的 Git 数据。由 E2B 在 `/workspace` 检出固定提交，使用 Git 保留受版本控制的文件内容及模式。传输包只包含检出所需的 Git 对象和必要引用信息，宿主配置、凭证助手及 Git 钩子留在宿主。

准备 Job 复用现有 Session 沙箱绑定。Git 数据先暂存并校验可检出，再登记工作区已就绪。已就绪的工作区继续供 `bash`、`read` 和 `read_image` 使用，并在重试时保留已有修改。准备失败以明确原因结算，Worker 等待同一任务的准备结果。源码只在 E2B 执行，宿主 Git 进程负责获取、核对和发布。

### 4. 先固定改动和测试，再发布同一内容

Worker 按现有方式改码并提交完成报告。交付 Job 在同一个工作区的作业队列中认领，等修改作业结算后，以固定基准收集实际变更，包括新增、删除及文件模式变化。宿主保存待发布补丁。使用这份补丁在 E2B 生成干净的验收目录，执行群绑定配置的命令并记录退出码、是否超时和测试输出。验收目录的临时文件与输出独立保存，发布使用已冻结的补丁。

仅在补丁可应用且非空、验收成功、发布仍获授权时，宿主使用 Git 在独立索引中将补丁应用到固定基准，写入已验收内容对应的提交，并通过专用账号推送 `superagent/<任务ID>`。GitHub 发布模块用 `gh api` 创建 `draft=true` 的 PR，将任务分支作为来源，记录的默认分支作为目标。PR 记录基准提交及真实验收结果。飞书适配器继续使用原消息 ID，在交付完成后发送带 PR 链接的回复。 [GitHub 创建 PR](https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request)

### 5. 复用已生效的外部写入

在 push 前保存待发布的提交与稳定分支名。若 push 响应未知，恢复时查询远端分支，匹配提交则复用。同名分支指向其他提交时进入待核对。确认分支后，创建 PR 前按仓库、来源分支和目标分支查询已有 PR，创建响应丢失时先核对，再决定是否需要发起请求。同一任务的发布由现有队列与租约串行推进，并在写入前校验执行权。基准分支后续推进时，PR 仍明确标注实际验收的基准及提交。

针对配置、准备、验收、push 和 PR 各阶段保存可读的已结算结果。飞书发出的失败回复描述当前确认的状态，创建 PR 失败但已推送时包含分支。看板从任务及 Job 记录展示这些阶段的状态。后续恢复复用同一任务、冻结补丁和已确认的外部产物。

## Risks / Trade-offs

- **默认分支受保护。** 任务从确定的默认分支提交开始，所有自动写入集中在任务分支，仓库的审查及合并规则约束最终进入默认分支的改动。
- **禁网导致依赖缺失。** 首轮选择能在现有 E2B 环境离线执行验收命令的测试仓库。日志记录缺失依赖、命令失败和超时，作为飞书回复的依据。
- **私有仓库源码的流向。** 只有已绑定并授权的仓库才会被传入远端 E2B。Worker 为任务读取的片段会进入已配置的模型调用。部署时由团队选择允许这一处理方式的测试仓库。
- **专用账号尚待部署。** 当前 Windows 的 PATH 能找到 Git，暂未找到 `gh`。实际联调前需提供 GitHub CLI 可执行文件、专用登录，以及支持 Draft PR 的已授权测试仓库。
