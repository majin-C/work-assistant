# SuperAgent 长期记忆评测

本次运行的结果和逐题证据见 [验收记录](VALIDATION.md)。

在 python-SuperAgent 项目根目录运行。每题使用独立 SQLite、Markdown 目录和 Session 工作区。逐题结果写入 --output 指定的新目录。评测只使用合成项目，工作目录随单题结算清理。

## 数据与对照

- cases.jsonl 包含 60 道源用例。用户事实、合并、更正、经验、同义改写和无适用记忆各 10 道，每类简单、困难各半。开发集 12 道，留出集 48 道。
- 24 道源用例带反例断言，其中简单 10 道、困难 14 道。断言引用原始消息或作业，并指定暂存、发布、注入或最终采用阶段。
- recall.jsonl 从源用例一对一派生，固定正式 Markdown 及版本。大多数有证据的题还带原词题和回顾式改写。gold_sets 可以列出多个最小充分证据组。普通同义改写题保留无原词匹配的子集。
- full 走消息入口、Worker、E2B Bash 作业和 /dream，再从新会话探测。真实经验题保留来源作业命令、退出码、工作目录、候选、打分和发布。关闭组与开启组使用同一问题、工具集和模型，各有空的探测工作区。
- recall 固定正式条目、问题、回答提示和预算。包括关闭、旧关键词、OpenClaw 词法、混合、混合加条件深查五组。用 --arm index 可额外启用模型索引参考组。对照时 Worker 的主动记忆搜索保持同样的工具定义，执行时不给记忆内容。
- controlled 模式下，协议测试使用固定响应，写入及证据仍由真实代码校验。可用 --real-jobs 运行真实 E2B Bash。传入真实嵌入地址时，保留真实向量检索，Worker 和 Dream 仍使用受控响应。

## 运行

默认使用 Python 3.11 以上和项目依赖。在 .env 中配置 DEEPSEEK_API_KEY 后可启用真实模型，真实 Bash 经验题另需 E2B_API_KEY。经验夹具使用临时 E2B 基础沙箱，关闭公网入站和互联网出站。向量端点须兼容 OpenAI embeddings API。以下范例用本机 Ollama 和 qwen3-embedding:0.6b，revision 使用本机 ollama list 显示的模型版本 ID。

~~~powershell
python -m evals.memory.run --track full --mode controlled --output eval-results/memory/controlled
python -m evals.memory.run --track full --mode controlled --real-jobs --case experience_001 --case experience_002 --case experience_006 --output eval-results/memory/e2b
$embedding = @("--embedding-url", "http://localhost:11434/v1", "--embedding-model", "qwen3-embedding:0.6b", "--embedding-revision", "ollama:ac6da0dfba84")
python -m evals.memory.run --track calibrate --mode live @embedding --output eval-results/memory/calibration
$locked = @embedding + @("--lock", "eval-results/memory/calibration/calibration.json")
python -m evals.memory.run --track recall --mode live @locked --sweep-k --output eval-results/memory/recall --workers 4
python -m evals.memory.run --track full --mode live @locked --case experience_001 --case experience_002 --case experience_006 --output eval-results/memory/live --workers 3
~~~

--split、--case 和 --variants 可缩小运行范围。--sweep-k 只在开发集比较 2、4、8、12。之后在留出集用同样的向量模型、阈值、字符预算和题面比较选中档与 8。校准报告记录每条开发查询的分数、候选阈值和误注入约束。

离线验证校准流程时，清空嵌入服务配置，在 `controlled` 模式依次执行 `--track calibrate` 和 `--track recall --lock <生成的 calibration.json>`。模拟向量模型的名称由程序填入。复用报告时，实际向量来源、模型名、版本和阈值都须与报告一致。

## 判分与文件

| 输出 | 如何检查 |
| --- | --- |
| calibration.json | 只包含开发集查询和得分。在误注入率不高于词法组的档位中选困难同义题充分证据命中最多的阈值，并列取高档。模型和版本一并锁定。 |
| results.jsonl | 每个源例或检索组占一行，列出实际模型输入正文、条目及版本、候选分数、预算决定、深查状态、回答和命中阶段。真实模型提供使用量时记录输入 token。 |
| summary.json | 按组别、难度、类别和划分给出比较。字段 hits 是分子，n 是有效分母，rate 为空表示未验证。结果保留运行异常数和未执行的反例阶段。 |
| k-selection.json | 开发集各档正确数、错误数和选中档。分歧题同时保存手工充分证据直注组，用于区分检索遗漏与回答错误。 |

Recall@K 按送进首次执行请求且版本正确的记忆计分。每题取各最小充分证据组中覆盖比例最高的一组，再按题等权平均。整组全部送达才记一次充分证据命中。带来源的摘要还需保留正确事实才能计入对应条目。反例中，候选被检索不等于实际注入。明确否定旧结论不算错误采用。回答使用各题预先保存的命令或事实标注，其他语义表达仍需查看逐题记录。

真实验收以有效分母核对错误发布、错误注入和错误采用均为 0，并检查正例仍然可答。受控模型通过只代表流程和判分运行成功。重跑已用于定位问题的留出集，报告应标明是回归复验。

遇到把旧结论引用误计为采用等判分问题，可离线复算。原始结果保留，每项变化另列。

~~~powershell
python -m evals.memory.audit eval-results/memory/recall/results.jsonl --output eval-results/memory/recall/audit.json
~~~
