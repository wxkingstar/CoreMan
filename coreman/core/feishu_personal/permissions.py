"""Application-enabled user OAuth scopes and local authorization tier selection."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

from coreman.core.logging import get_logger

log = get_logger(__name__)

LEVELS = ("messages_readonly", "all_except_send", "all", "no_messages")
MESSAGE_SCOPES = frozenset(
    {
        "offline_access",
        "auth:user.id:read",
        "search:message",
        "im:message:readonly",
        "im:message.group_msg:get_as_user",
        "im:message.p2p_msg:get_as_user",
        "im:chat:read",
    }
)
# 以本人身份读消息时，飞书除了基础的读消息权限，还要按会话类型各开一项补充权限（单聊、群聊）。
# 少申请一项，那一类会话的消息飞书自己就不给读：这是飞书侧唯一能按会话细分的地方。
P2P_READ = "im:message.p2p_msg:get_as_user"
GROUP_READ = "im:message.group_msg:get_as_user"
# 消息范围：all 单聊与群聊都读，group 只读群聊，p2p 只读单聊，none 不授权消息（消息与群的权限
# 一项都不申请，读、发都不行；其余权限照档位申请）。
MESSAGE_RANGES = ("all", "group", "p2p", "none")
NO_MESSAGES = "none"
_RANGE_DROPS = {"all": frozenset(), "group": frozenset({P2P_READ}), "p2p": frozenset({GROUP_READ})}
BASE = "https://open.feishu.cn/open-apis"
_SCOPE = re.compile(r"[a-z0-9_.]+(?::[a-z0-9_.]+)+\Z")
_SEND = re.compile(r"(?:^|[.:_])(send|reply|forward)(?:$|[.:_])")
# Named like sending but only answers the owner's own invitation (accept, decline, maybe).
NOT_SENDING = frozenset({"calendar:calendar.event:reply"})


# 应用没开通查询自身信息的权限：重试没有用。
_NO_PERMISSION = 99991672
# 飞书偶发报错（如 2200 内部错误），稍等再调一次通常就好。
_RETRY_DELAYS = (0.5, 1.0)


def is_message_scope(scope: str) -> bool:
    """Chat and message permissions, which the no-messages tier never asks for."""
    return scope.startswith("im:") or scope == "search:message"


class PermissionsError(ValueError):
    """Sanitized discovery failure; never include upstream secrets or payloads."""

    code = "app_scopes_unavailable"

    def __init__(self, code: str = "app_scopes_unavailable") -> None:
        self.code = code
        super().__init__(self.code)


def select_scopes(level: str, available: list[str]) -> list[str]:
    """Select only discovered scopes; execution must also enforce the saved tier.

    Broad IM message grants combine read and send, so they cannot be requested
    for the middle tier. Other write/delete/group permissions remain available.
    The no-messages tier is the middle tier without any chat or message permission.
    OAuth grants alone cannot prevent sending via a future composite permission:
    the service must independently prohibit send/reply/forward operations.
    """
    if level not in LEVELS:
        raise ValueError("invalid_permission_level")
    scopes = set(available)
    if any(
        not isinstance(s, str) or not (s == "offline_access" or _SCOPE.fullmatch(s)) for s in scopes
    ):
        raise PermissionsError()
    if level == "messages_readonly":
        scopes &= MESSAGE_SCOPES
    elif level in ("all_except_send", "no_messages"):
        scopes = {
            s for s in scopes if s != "im:message" and (s in NOT_SENDING or not _SEND.search(s))
        }
        if level == "no_messages":
            scopes = {s for s in scopes if not is_message_scope(s)}
    return sorted(scopes)


def narrow(scopes: list[str], message_range: str) -> list[str]:
    """按消息范围去掉另一类会话的补充读权限；不授权消息时去掉全部消息与群的权限。"""
    if message_range not in MESSAGE_RANGES:
        raise ValueError("invalid_message_range")
    if message_range == NO_MESSAGES:
        return [scope for scope in scopes if not is_message_scope(scope)]
    return [scope for scope in scopes if scope not in _RANGE_DROPS[message_range]]


def range_enforced(message_range: str, granted: list[str]) -> bool:
    """飞书实际发下来的权限里没有被去掉的那一项：另一类会话飞书自己就不给读。

    飞书会把本人以前同意过的权限一并发下来；以前授过「全部会话」的人改成只群聊，令牌里可能
    仍有单聊那一项，这时只靠平台拦，要本人先在飞书里撤掉对应用的授权再重新授权。不授权消息时
    同理：发下来的权限里不能有任何消息与群的权限。
    """
    if message_range == NO_MESSAGES:
        return not any(is_message_scope(scope) for scope in granted)
    return not (_RANGE_DROPS.get(message_range, frozenset()) & set(granted))


async def _call(
    http: Callable[..., Awaitable[dict[str, Any]]], method: str, path: str, **kwargs: Any
) -> dict[str, Any]:
    """调一次飞书；飞书报错（缺权限除外）时稍等重试，仍失败就把最后的应答交回。两个接口都可以重复调。"""
    for delay in _RETRY_DELAYS:
        data = await http(method, BASE + path, **kwargs)
        if data.get("code") in (0, _NO_PERMISSION):
            return data
        await asyncio.sleep(delay)
    return await http(method, BASE + path, **kwargs)


async def app_user_scopes(
    app_id: str,
    secret: str,
    *,
    http: Callable[..., Awaitable[dict[str, Any]]],
) -> list[str]:
    """Fetch this app's enabled user grants, never the platform-wide catalog.

    Matches official larksuite/cli cmd/auth/auth.go getAppInfo: application v6
    detail authenticated as bot, filtering data.app.scopes by token_types=user.
    The HTTP dependency uses service._http's signature and redirect protections.
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]+", app_id) or not secret:
        raise PermissionsError()
    token = await _call(
        http,
        "POST",
        "/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": secret},
    )
    if (
        token.get("code") != 0
        or not isinstance(token.get("tenant_access_token"), str)
        or not token["tenant_access_token"]
    ):
        log.warning("feishu_app_scopes_failed", step="token", upstream_code=token.get("code"))
        raise PermissionsError()
    result = await _call(
        http,
        "GET",
        "/application/v6/applications/" + app_id,
        params={"lang": "zh_cn"},
        headers={"Authorization": "Bearer " + token["tenant_access_token"]},
    )
    if result.get("code") == _NO_PERMISSION:
        raise PermissionsError("app_scope_discovery_permission_missing")
    if result.get("code") != 0:
        log.warning("feishu_app_scopes_failed", step="app", upstream_code=result.get("code"))
        raise PermissionsError()
    data = result.get("data")
    app = data.get("app") if isinstance(data, dict) else None
    scopes = app.get("scopes") if isinstance(app, dict) else None
    if not isinstance(scopes, list):
        raise PermissionsError()
    user_scopes = []
    for item in scopes:
        if not isinstance(item, dict) or not isinstance(item.get("token_types"), list):
            raise PermissionsError()
        if "user" not in item["token_types"]:
            continue
        scope = item.get("scope")
        if not isinstance(scope, str) or not (scope == "offline_access" or _SCOPE.fullmatch(scope)):
            raise PermissionsError()
        user_scopes.append(scope)
    # offline_access is a protocol grant, not an application permission. Official
    # device_flow.go adds it to every request to permit renewable authorization.
    return sorted(set(user_scopes) | {"offline_access"})
