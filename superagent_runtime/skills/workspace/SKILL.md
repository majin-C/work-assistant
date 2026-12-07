# Session 工作区工具

每个 Session 拥有独立的 `/workspace` 目录。使用相对路径读取文件，或在 bash 中创建和处理文件。

- `bash` 在临时 E2B Linux 沙箱中执行。同一 Session 的 Bash 按入队顺序运行，文件提交后可用 `read` 读取。前台最多等五秒，长命令返回 Job ID。使用 `run_in_background=true` 可立即交还执行权。
- `job_list`、`job_output` 和 `job_kill` 仅作用于当前 Session 的作业。
- 作业进入 `review` 时报告原因与 Job ID，等待人工核对后继续。
- `read` 按行返回文本。`read_image` 返回图片尺寸和模型可见的图片块。
- Worker 完成工具工作后可通过 `orchestrator_report` 汇报进展或结果。后续消息超出任务原始范围时，用 `orchestrator_trigger_handback` 退回。
- Router 使用工作区工具检查路由所需信息，用户请求的业务执行交给 Worker，使用 `orchestrator_route` 提交分派。
