"""请求标识：每个 HTTP 请求一个 `X-Request-ID`，绑进日志上下文，并在应答头里回传。

排障时拿应答头里的值（或调用方自己带来的值）去搜日志，就能捞出这次请求打的每一行。
"""

from __future__ import annotations

import re
import uuid

import structlog
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

HEADER = "X-Request-ID"
# 日志字段不叫 request_id：那个名字已经有业务含义（权限申请单号等日志字段、API 任务的幂等键），
# 同名的话那些日志行自己的值会把这里绑的盖掉。
LOG_KEY = "http_request_id"
# 调用方带来的值会原样进日志和应答头：只收短的、由字母数字和 . _ - 组成的，其余一律换成新生成的。
_ACCEPTED = re.compile(r"[A-Za-z0-9._-]{1,64}")


def current() -> str | None:
    """当前请求的标识；不在请求里时为 None。"""
    value = structlog.contextvars.get_contextvars().get(LOG_KEY)
    return value if isinstance(value, str) else None


class RequestIdMiddleware:
    """纯 ASGI 中间件：只在应答头上加一项，应答体原样透传，流式应答不会被攒住。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        given = Headers(scope=scope).get(HEADER, "")
        request_id = given if _ACCEPTED.fullmatch(given) else uuid.uuid4().hex
        # 不解绑：每个请求跑在自己的任务里，上下文随它结束；没接住的异常要到更外层的错误中间件
        # 才记 `unhandled_error`、回 500，那时还要用它。
        structlog.contextvars.bind_contextvars(**{LOG_KEY: request_id})
        header = (HEADER.lower().encode("latin-1"), request_id.encode("latin-1"))

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), header]
            await send(message)

        await self.app(scope, receive, send_with_id)
