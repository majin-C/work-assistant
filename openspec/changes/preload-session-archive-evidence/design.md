# Design

## Context

现有压缩把完整消息存为 `.transcripts/*.jsonl`，把大工具结果存为 `.task_outputs/tool-results/*.txt`。Pi 在每次主模型调用前执行压缩，超限后可补救一次。归档证据的生命周期与该次主模型调用一致。

## Goals

实现「用户输入或上一批工具结果 → 压缩上下文 → 检索并补入证据 → LLM 决定下一步」，同一检索流程用于正常请求和补救重试。

## Decisions

- 在宿主机用 Python 的 glob 匹配现有归档，逐行做 grep 式字面检索。采用少量英文词、标识符以及中文二字或三字片段，分别衡量本轮请求和最近工具批次的匹配程度。只传相关片段，保留物理行号和来源。设计参考 Anthropic 的轻量引用与按需取片段做法，具体筛选和注入时机由本项目定义。 [Anthropic 原文](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents#context-retrieval-and-agentic-search)
- 扫描当前工作区内的既有归档目录，沿用工作区路径检查和短锁。优先扫描较新的归档，限制扫描量。对正文去重，过滤模型仍能看到的句子，最多注入三段且限制总文本长度。
- 在完成压缩后的请求边界，通过 SQLite 步骤保存选中的证据。在传输层用独立的参考消息补入证据，保持工具调用与结果的顺序。证据的文字属于会话历史资料。

## Risks / Trade-offs

- 字面搜索依赖重合的词或短语。任意改写仍可使用既有手动 `read`。
- 大量归档可能超过单次扫描预算。有限的扫描预算保护每个模型步骤的延迟。
