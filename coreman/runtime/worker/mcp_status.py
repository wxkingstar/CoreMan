"""把运行时报告的 MCP 连接结果记进平台日志。

没连上的 MCP 这一轮没有工具，模型只会说「工具已断开」；助理的沙箱用完即清，节点上查不到。
"""

from typing import Any

from coreman.core.relay.sse import McpStatusEvent


def log_mcp_status(log: Any, event: McpStatusEvent) -> None:
    if event.failed:
        log.warning("mcp_not_connected", failed=event.failed, servers=len(event.servers))
    else:
        log.info("mcp_connected", servers=[name for name, _ in event.servers])
