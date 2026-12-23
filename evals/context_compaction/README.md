# 上下文压缩评测

评测比较同一 Session 在保留完整历史和启用默认压缩时，后续回答的事实正确性与实际 token 用量。使用真实 DeepSeek、Pi 模型与工具循环、SQLite 检查点和生产 `read_archive` 工具。评测输入由固定种子生成，独立于飞书聊天、Docker Sandboxes 工作区和跨会话长期记忆。

[真实 DeepSeek 实测结果](VALIDATION.md)

| 工作负载 | 场景数 | 触发条件 |
| --- | ---: | --- |
| 短会话 | 4 | 消息数和字符数低于压缩阈值，用于校验对照 |
| 多轮历史 | 4 | 消息数超过阈值，归档中段 |
| 大工具输出 | 4 | 字符数超过阈值，将早期工具结果转存 |
| 长文本 | 4 | 字符数超过阈值且工具结果压缩不够，调用模型摘要 |

每个场景从同一份已提交的历史分出两组，继续回答三轮，每轮判断两个字段。两组共用模型、提示、读档工具和每轮模型调用上限。六个字段分别检查最早的复核人、交接工单、被更正的发布标记、预发限定规则、最新有效工具产物以及仍未知的截止时间。两组均从空的独立临时工作区启动，压缩产生的归档供当前组真实读取。

- **事实正确率**按预先标注的字段值精确评分。缺证据时应明确输出 JSON `null`。报告同时给出全部尝试场景的正确率，以及两组均答完三轮的配对结果。
- **正确记忆保留率**以完整历史组答对的字段为分母，统计压缩组仍答对的比例。另记录原来答错但压缩后答对的字段数。
- **净 token 节省率**取所有可计量配对的 `(完整历史 total_tokens − 压缩 total_tokens) / 完整历史 total_tokens`。`total_tokens` 由模型 API 返回，合计三轮输入、输出、摘要及读档后的后续模型请求。准备好的历史视为共同起点。报告不测试此前生成这段历史的成本，也不估算供应商费用。
- **运行异常**保留在逐题记录中。未完成场景的 token 不进入配对节省率，已观察到的用量另行保留。主结果单列预期触发压缩的 12 个长场景。

## 运行方式

在项目根目录配置 `DEEPSEEK_API_KEY`，将 `--output` 指向新目录。结果目录包含带真实回答、逐字段得分、读档轨迹和逐次 token 用量的 `results.jsonl`，以及配对汇总 `summary.json`。

~~~powershell
.\.venv\Scripts\python.exe -m evals.context_compaction.run --output eval-results/context-compaction/my-run --workers 3
.\.venv\Scripts\python.exe -m pytest tests/test_context_compaction_eval.py -q
~~~

单独衡量归档预加载时，用三组同步运行。对照组「仅压缩」保留模型自主读档，只关闭程序的自动补入，因此可以和「压缩加预加载」直接比较。完整历史组提供正确记忆保留率的参考分母。

~~~powershell
.\.venv\Scripts\python.exe -m evals.context_compaction.compare_preload --output eval-results/context-compaction/my-preload-run --workers 4
~~~
