"""上游出错时归成哪一类：模型服务的报错原话、登记地址的域名解析不了。"""

import asyncio
import socket
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from coreman.core.relay.observations import provider_failure
from coreman.core.relay.safe_transport import PublicTransport, RegisteredTransport


@pytest.mark.parametrize(
    ("message", "status", "code"),
    [
        ("Your account is on hold and can't use this service.", "auth_fail", "account_restricted"),
        ("account_on_hold: Claude account is on hold", "auth_fail", "account_restricted"),
        ("See https://claude.ai/restricted for details", "auth_fail", "account_restricted"),
        ("Your Claude session has expired. Sign in again", "auth_fail", "session_expired"),
        ("session_expired: login required", "auth_fail", "session_expired"),
        ("OAuth session expired and could not be refreshed", "auth_fail", "session_expired"),
        ("You've hit your usage limit. Try again at 3:00 PM.", "down", "quota_limited"),
        ("Quota exceeded for this project", "down", "quota_limited"),
        ("HTTP 429: Too Many Requests", "down", "rate_limited"),
        ("Rate limit reached for requests", "down", "rate_limited"),
        ("Not logged in · Please run /login", "auth_fail", "authentication_error"),
        ("authentication_error: Claude authentication failed", "auth_fail", "authentication_error"),
        ("Invalid API key provided", "auth_fail", "authentication_error"),
        ("unexpected status 401 Unauthorized", "auth_fail", "authentication_error"),
        ("unexpected status 403 Forbidden", "auth_fail", "authentication_error"),
        ("incomplete_result: SSE 未返回确认终态", "down", "model_request_failed"),
        ("", "down", "model_request_failed"),
    ],
)
def test_provider_errors_are_sorted_by_what_has_to_be_done(
    message: str, status: str, code: str
) -> None:
    """要重新登录的、要找服务商的、等一等就好的分开记：告警和管理台按它说原因。"""
    got_status, got_code, detail = provider_failure(message)
    assert (got_status, got_code) == (status, code)
    # 说明是固定的几句，不把报错原文（可能带提示词或凭据）存下来。
    assert detail and (not message or message not in detail)


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ("401 authentication_error: OAuth session expired", "session_expired"),
        ("unexpected status 403 Forbidden: account is on hold", "account_restricted"),
        ("403 Forbidden: quota exceeded", "quota_limited"),
        ("429 rate limit error: you have reached your usage limit", "quota_limited"),
    ],
)
def test_the_specific_reason_wins_over_the_generic_one(message: str, code: str) -> None:
    """一句报错常同时带着状态码和具体原因：按具体原因记，才知道该重新登录、找服务商还是等。"""
    assert provider_failure(message)[1] == code


# ---- 域名解析 ----------------------------------------------------------------------


def registered(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncBaseTransport:
    return RegisteredTransport(
        "system.example", 443, scheme="https", transport=httpx.MockTransport(handler)
    )


def public(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncBaseTransport:
    return PublicTransport(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("make", [registered, public])
@pytest.mark.parametrize("how", ["unknown_name", "never_answers"])
async def test_a_name_that_cannot_be_resolved_is_a_connection_failure(
    monkeypatch: pytest.MonkeyPatch,
    make: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.AsyncBaseTransport],
    how: str,
) -> None:
    """调用方只认 httpx 的连接错误：解析失败、迟迟解析不出来都要报成它，且一个字节都不发。"""
    loop = asyncio.get_running_loop()
    clock, skipped = loop.time, 0.0
    monkeypatch.setattr(loop, "time", lambda: clock() + skipped)
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    async def resolve(*args: Any, **kwargs: Any) -> Any:
        nonlocal skipped
        if how == "unknown_name":
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        skipped = 9.0  # 时钟快进 9 秒，不用真等
        await asyncio.Event().wait()

    monkeypatch.setattr(loop, "getaddrinfo", resolve)
    async with httpx.AsyncClient(transport=make(handler)) as client:
        with pytest.raises(httpx.ConnectError, match="解析失败"):
            async with asyncio.timeout(10):
                await client.get("https://system.example/")
    assert sent == []
