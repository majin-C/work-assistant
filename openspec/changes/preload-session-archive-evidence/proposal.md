# Proposal

## Why

上下文裁剪已保存原文，但模型收到的通常只有路径。真实评测中有模型未读档而遗漏工单的情况，也有多次读取大段归档耗尽模型步数的情况。

## What Changes

- 每次 Pi 即将调用主模型时，先按现有规则压缩上下文，再用当前请求或上一批工具结果中的词查询当前 Session 的归档。
- 用 glob 找归档文件，用 grep 式字面匹配找原文。筛选少量证据，附上路径、行号和来源，作为本次请求的参考。
- 继续支持手动读档、四步压缩、超限补救、共享长期记忆和检查点恢复。

## Capabilities

### New Capabilities

- `session-archive-recall` 规定现有 Session 归档如何在模型调用前按需补回证据。

### Modified Capabilities

无。

## Impact

影响 Python Pi 的模型调用准备、上下文归档读取及相关回归测试。检索使用 Python 和项目现有依赖。
