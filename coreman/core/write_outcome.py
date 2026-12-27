"""以本人身份写外部平台时，没有拿到结果的请求怎么分：肯定没发出，还是发出了、结果未知。"""

from __future__ import annotations

import httpx

# 请求发出之前就失败的：对方肯定没有收到。其余网络错误（等应答超时、连接中途断开）都可能已经处理。
NOT_SENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.UnsupportedProtocol,
)
OUTCOME_UNKNOWN = "outcome_unknown"
UNKNOWN_HINT = (
    "请求已经发出，但没有等到结果，可能已经生效：先用读工具核对实际结果并告诉用户，不要直接重做。"
)


def answered_for_sure(status: int) -> bool:
    """应答认不出内容时，光看状态码能不能断定对方没有执行：3xx、4xx 能，2xx 与 5xx 不能。"""
    return 300 <= status < 500
