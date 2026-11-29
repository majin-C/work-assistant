"""项目内置的 Pi Agent 循环，来源及裁剪范围见 vendor/README.md。

保留 Pi 原生循环、类型和默认流函数绑定；业务工具由 SuperAgent 的 Toolbox 注册。
这里不导入上游完整 Harness、搜索器或宿主文件工具，避免引入未使用的运行时依赖。
"""

from pi_ai.stream import stream_simple

from .agent_loop import run_agent_loop
from .stream_fn import set_default_stream_fn
from .types import AgentContext, AgentLoopConfig, AgentTool, AgentToolResult

set_default_stream_fn(stream_simple)

__all__ = ["AgentContext", "AgentLoopConfig", "AgentTool", "AgentToolResult", "run_agent_loop"]
