# Spec Delta

## Purpose

为 SuperAgent 的命令作业提供按任务隔离的云端执行环境，同时让 Windows 上的 Session 工作区承担文件持久化、写回冲突核对和后续轮次读取。

## ADDED Requirements

### Requirement: Bash 使用 E2B 隔离执行

系统 SHALL 通过 E2B Linux 沙箱运行 Agent 提交的 `bash` 命令。沙箱命令 SHALL 以非特权用户执行并关闭互联网出站和公网入站。云端工作目录 SHALL 使用 `/workspace`，仅接收当前 Session 工作区允许传输的文件。

#### Scenario: 使用 E2B 运行 Bash
- **GIVEN** 服务配置了 `E2B_API_KEY` 且本机未安装 Docker
- **WHEN** Agent 调用 `bash` 运行一条命令
- **THEN** 命令经现有工具队列提交到 E2B，返回退出码、标准输出、标准错误和超时标记

#### Scenario: 云端执行的隔离范围
- **WHEN** Agent 命令启动
- **THEN** 该命令无法直接访问 Windows 文件系统、服务凭证或其他 Session 的工作区
- **AND** 命令的 `workdir` 解析到当前 `/workspace` 以外时，该命令被拒绝

#### Scenario: E2B 凭证缺失
- **WHEN** 用户在未配置 `E2B_API_KEY` 时提交 Bash 命令
- **THEN** 系统返回可识别的配置错误，禁止改用 Docker 或宿主 Shell 执行

### Requirement: Session 文件在本机持久化

系统 SHALL 使用数据库旁的 `workspaces/<session_id>` 作为 Session 文件的持久来源。Bash Job SHALL 从该目录取得输入，将实际创建、修改、删除的普通文件和目录变更限定在同一目录。`read` 和 `read_image` SHALL 读取已提交的本机文件。

#### Scenario: 跨轮访问云端生成的文件
- **GIVEN** 本机当前 Session 工作区已有 `data/input.txt`
- **WHEN** 一个 Bash Job 读取该文件并生成 `scripts/result.py`，随后该 Job 成功结算
- **THEN** Windows 工作区和后续轮次中的 `read` 都能读取该文件
- **AND** 后续 Bash Job 从本机取得这次已提交的变更，即使由另一个工具进程执行

#### Scenario: 保持文件及目录变更语义
- **WHEN** Bash 在工作区内创建、重命名或删除普通文件、创建目录、删除空目录，或者在返回非零退出码前已写入文件
- **THEN** 已确认的工作区变更按同一提交规则写回，命令结果反映实际退出码

#### Scenario: 拒绝越界路径和特殊文件
- **WHEN** 上传路径、下载路径或回写目标包含符号链接、Windows 重解析点或特殊文件，路径解析超出工作区，或者多个沙箱路径映射到同一 Windows 路径
- **THEN** 系统拒绝该次文件提交，并给出可定位的错误

### Requirement: 同一工作区的 Bash 作业按序认领

使用同一数据库的工具进程 SHALL 对同一个实际 Session 工作区的 Bash Job 按入队顺序认领。占用从读取输入前开始，持续到作业结算。若前一个 Job 进入 `review`，其工作区的后续 Bash Job SHALL 等待核对完成。

#### Scenario: 同一 Session 连续提交两个作业
- **WHEN** 同一 Session 提交两个可能写文件的 Bash Job，且第一个 Job 仍在执行或写回
- **THEN** 第二个 Job 保持队列等待状态，第一个 Job 结算后才读取其已提交的本机文件

#### Scenario: 不同 Session 并行处理工具作业
- **WHEN** 一个 Session 的 Bash Job 尚未结束，且另一个专属工作区已有待处理作业
- **THEN** 有空闲执行容量的工具进程可以认领另一个工作区的作业

#### Scenario: 核对状态保持工作区顺序
- **WHEN** 某个 Bash Job 进入 `review`，随后同一 Session 又排入一个 Bash Job
- **THEN** 后一个 Job 等待原作业核对完成，其他 Session 的作业仍可认领

### Requirement: 本机回写使用统一跨进程提交锁

针对同一实际 Windows 工作区的 SuperAgent 提交者 SHALL 使用同一把跨进程锁。提交者 SHALL 持锁校验执行权与目标文件的原始内容，再发布已校验的变更。单文件替换 SHALL 原子可见，冲突产物 SHALL 保留供核对。

#### Scenario: 本机文件在执行期间被修改
- **GIVEN** Bash Job 上传了一份本机文件作为输入
- **WHEN** 回写前，另一进程已修改该文件，而沙箱产物也修改了同一路径
- **THEN** 提交者检测到冲突，保留本机较新的内容和待提交产物，并报告冲突路径

#### Scenario: 多进程竞争同一回写目标
- **WHEN** 两个 SuperAgent 进程基于同一份原文提交同一目录下的文件变更
- **THEN** 比较与提交被串行执行，后获得锁的进程以当前本机文件进行校验

#### Scenario: 没有修改的路径在执行期间被更新
- **WHEN** Windows 上修改了某个文件，但该 Bash Job 没有改变该路径
- **THEN** 此次 Bash Job 的提交保留 Windows 上的修改

#### Scenario: 写回中途异常
- **WHEN** 进程在提交一批变更期间异常退出，导致无法确认整批变更的完成状态
- **THEN** 系统保留可核对的变更记录，作业进入 `review`，禁止重跑原 Shell 命令

### Requirement: Bash 作业支持等待、取消和不确定结果核对

系统 SHALL 保留当前工具接口的 Job ID、结果查询、取消和作业结算事件。Bash 的应用超时 SHALL 在远端执行中生效。系统 SHALL 记录远端实例标识并设定沙箱寿命，使工具进程停止后仍能核对和清理原实例。

#### Scenario: 显式启动后台命令
- **WHEN** 模型显式启动后台 Bash
- **THEN** 调用立即返回 Job ID，原 Session 可使用该 ID 查询状态和结果，结果中保留退出码、超时状态和截断后的输出

#### Scenario: 取消或失去执行权
- **WHEN** 用户取消 Bash Job，或工具进程失去其 Job 租约
- **THEN** 系统阻止该执行者开始新的本机回写，尝试终止对应沙箱的命令及其子进程，并保留明确的结算状态

#### Scenario: 执行结果未知
- **WHEN** 工具进程失联或调用的远端结果无法确认
- **THEN** Job 进入 `review`，使用已经记录的执行身份核对原作业，禁止自动重跑具有副作用的 Shell 命令

### Requirement: 分段文本统计保留可恢复的进度

Worker 的 `analyze_text` SHALL 按顺序对已保存的输入分段统计非空行，每成功处理一段就提交累计检查点。

#### Scenario: 分段计算期间重启
- **WHEN** 文本统计任务在部分分段已经提交后中断
- **THEN** 接管者从第一条未提交的分段继续，最终只累计每段一次
