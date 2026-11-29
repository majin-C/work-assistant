# 项目内置的 Pi 源码

来源：[openxjarvis/pi-mono-python](https://github.com/openxjarvis/pi-mono-python)，使用本地源码快照中版本为 **0.53.0** 的 `packages/agent/src/pi_agent` 和 `packages/ai/src/pi_ai`。收录日期：2026-11-29。Python 移植项目的 `README_CN.md` 声明 MIT 许可，其 TypeScript 参考实现为 [badlogic/pi-mono](https://github.com/badlogic/pi-mono)。原快照未包含单独的 LICENSE 文件；此处保留 TypeScript 上游发布的 [MIT 许可证及版权声明](LICENSE.pi-mono)，以及上述移植项目的来源和许可声明。

`pi_agent/` 与 `pi_ai/` 是实际安装的 Python 包，不是占位模块。它们随 SuperAgent 的源码发行包和 wheel 一起交付；不再安装独立的 `pi-agent`、`pi-ai` 发行包，不需要其他项目目录、符号链接或运行时路径注入。

## 收录范围

- Pi Agent 的真实模型/工具循环、消息与工具协议、默认流函数绑定。
- Pi 的上下文估算、压缩切分、摘要提示、摘要合并和保留消息构建。
- 模型协议、Provider 注册、流响应收集、工具参数校验、重试和必要的通用工具。
- 上述源码直接或间接导入的模型目录、认证类型和会话条目构建器。

共 39 个 Python 源文件。未收录上游命令行、TUI、示例、完整 Harness、宿主机文件工具、JSONL 存储及其他厂商的传输实现。

## 本地修改

1. 精简七个包入口：`pi_agent/__init__.py`、`pi_agent/harness/__init__.py`、`pi_agent/harness/compaction/__init__.py`、`pi_agent/harness/session/__init__.py`、`pi_ai/__init__.py`、`pi_ai/providers/__init__.py`、`pi_ai/utils/__init__.py`。只保留服务实际需要的导出和初始化，不导入未收录的功能。
2. `pi_ai/stream.py` 删除内置厂商的自动导入与注册。服务通过 `superagent_runtime.pi_harness` 显式注册自己的 `DeepSeekProvider`，普通请求与摘要请求都走既有 HTTP 传输。
3. 其余源码保留原实现，Agent 循环、工具校验和压缩算法没有重写。更新内置源码时，应核对本说明中的修改范围，并重新运行会话恢复、压缩和发行包独立安装验证。

自有项目代码继续采用 Apache-2.0；本目录的第三方代码保留 MIT 许可。许可证和本说明也进入发行包。
