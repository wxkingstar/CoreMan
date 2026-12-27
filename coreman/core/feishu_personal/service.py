"""Server-owned Feishu OAuth credentials and read-only, identity-bound API calls."""

from __future__ import annotations

import hashlib
import json as jsonlib
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.assistants import chat_guard, write_fuse
from coreman.core.assistants.records import is_assistant
from coreman.core.crypto import Cipher, DecryptError
from coreman.core.db.models import Bot, FeishuPersonalGrant
from coreman.core.feishu_personal import endpoints, permissions, ratelimit, revocation

# 定义挪到了 errors（ratelimit 要继承它，放在这里会成环）；各处照旧从这里引用同一个类。
from coreman.core.feishu_personal.errors import PersonalError as PersonalError
from coreman.core.feishu_personal.policy import Scope, app_credentials
from coreman.core.logging import get_logger
from coreman.core.write_outcome import NOT_SENT, OUTCOME_UNKNOWN, answered_for_sure

log = get_logger(__name__)
BASE = "https://open.feishu.cn/open-apis"
TOKEN_URL = BASE + "/authen/v2/oauth/token"
SCOPES = (
    "offline_access auth:user.id:read search:message im:message:readonly "
    "im:message.group_msg:get_as_user im:message.p2p_msg:get_as_user im:chat:read "
    "vc:meeting.search:read vc:meeting:readonly vc:note:read "
    "minutes:minutes.search:read minutes:minutes.basic:read minutes:minutes.artifacts:read "
    "docx:document:readonly"
)


# The app has not enabled the permission, or the owner did not grant it.
_PERMISSION_CODES = {99991672: "app_permission_missing", 99991679: "user_permission_missing"}


def _aad(row: FeishuPersonalGrant, field: str) -> str:
    return f"feishu_personal_grants.{field}:{row.bot_id}:{row.user_id}:{row.app_id}"


def _fingerprint(app_id: str, secret: str) -> str:
    return hashlib.sha256((app_id + ":" + secret).encode()).hexdigest()


def _clear(row: FeishuPersonalGrant, status: str = "revoked") -> None:
    row.context_epoch = uuid.uuid4()
    row.status = status
    row.token_enc = row.pending_enc = None
    row.expires_at = row.pending_expires_at = row.next_poll_at = None
    row.scopes = []
    row.requested_scopes = []
    row.selection_chat_id = None


def save_tokens(
    cipher: Cipher,
    row: FeishuPersonalGrant,
    data: dict[str, Any],
    secret: str,
    *,
    authorized: bool = False,
) -> None:
    if not isinstance(data.get("access_token"), str) or not data["access_token"]:
        raise PersonalError("authorization_failed")
    # The explicit selection/link issuance already started a new generation.
    # Completing verified OAuth (or refreshing) must keep this attempt usable.
    row.token_enc = cipher.encrypt(
        jsonlib.dumps({k: data[k] for k in ("access_token", "refresh_token") if data.get(k)}),
        _aad(row, "token_enc"),
    )
    row.expires_at = datetime.now(UTC) + timedelta(
        seconds=max(1, int(data.get("expires_in", 7200)))
    )
    if data.get("scope"):
        row.scopes = str(data["scope"]).split()
    row.app_fingerprint = _fingerprint(row.app_id, secret)
    row.status = "connected"
    row.remote_revoked = False
    row.pending_enc = None
    row.pending_expires_at = row.next_poll_at = None
    if authorized:
        # 完成了一次授权（不是刷新）：飞书要求授权满 365 天重新授权，从这一刻算起。
        row.authorized_at = datetime.now(UTC)


def _coded(url: str, response: httpx.Response, data: dict[str, Any]) -> bool:
    """业务接口用 4xx 答了错误码（可以不带 error 对象）：交给调用方按错误码处理。

    授权服务不算：换令牌、刷新只认明确带 error 的拒绝。
    """
    return (
        response.status_code < 500
        and url.startswith(BASE)
        and not url.startswith(BASE + "/authen/")
        and isinstance(data.get("code"), int)
        and data["code"] != 0
    )


async def _http(method: str, url: str, *, seconds: float = 20, **kwargs: Any) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(
            timeout=seconds, follow_redirects=False, trust_env=False
        ) as client:
            # Bound upstream payload size as minutes may contain very long transcripts.
            async with client.stream(method, url, **kwargs) as response:
                chunks = bytearray()
                async for chunk in response.aiter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > 8_000_000:
                        raise PersonalError("response_too_large", maybe_done=True)
                try:
                    data = jsonlib.loads(chunks)
                except ValueError:
                    data = None
                # 限频：状态码 429 或错误码 99991400。应答头里的等待秒数交给调用方退避；
                # 正文里的文字不外传。
                limited = ratelimit.detect(response.status_code, data, response.headers)
                if limited is not None:
                    raise limited
                maybe_done = not answered_for_sure(response.status_code)
                if not isinstance(data, dict):
                    raise PersonalError("upstream_unavailable", maybe_done=maybe_done)
                error = data.get("error")
                # 授权服务的 error 是字符串，业务接口的是对象。授权服务 5xx（server_error、
                # temporarily_unavailable）是对方故障，不是拒绝授权。
                if response.status_code >= 400 and not error and not _coded(url, response, data):
                    raise PersonalError("upstream_unavailable", maybe_done=maybe_done)
                # 5xx 带着错误码也断定不了有没有执行。
                if response.status_code >= 500:
                    raise PersonalError("upstream_unavailable", maybe_done=maybe_done)
                return data
    except (httpx.HTTPError, ValueError) as exc:
        raise PersonalError(
            "upstream_unavailable", maybe_done=not isinstance(exc, NOT_SENT)
        ) from exc


async def lock(session: AsyncSession, bot_id: uuid.UUID, user_id: uuid.UUID) -> None:
    digest = hashlib.sha256(f"feishu-personal:{bot_id}:{user_id}".encode()).digest()
    key = int.from_bytes(digest[:8], "big", signed=True)
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def _credentials(cipher: Cipher, scope: Scope) -> tuple[str, str]:
    try:
        app_id, secret = app_credentials(cipher, scope.bot)
    except ValueError as exc:
        raise PersonalError("feishu_app_unavailable") from exc
    if app_id != scope.app_id:
        raise PersonalError("app_identity_mismatch")
    return app_id, secret


async def _locked(
    session: AsyncSession, scope: Scope, app_id: str, secret: str
) -> FeishuPersonalGrant | None:
    """核对过身份的授权行；调用方已拿着 `lock`。

    写这一行的都先拿那把锁，所以这里不再加行锁：加了的话，`_refresh` 的独立事务写不进去。
    """
    row = (
        await session.scalars(
            select(FeishuPersonalGrant)
            .where(
                FeishuPersonalGrant.bot_id == scope.bot.id,
                FeishuPersonalGrant.user_id == scope.user_id,
            )
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        return None
    expected = (
        app_id,
        str(scope.platform_user_id),
        str(scope.open_id),
        scope.tenant_key,
        _fingerprint(app_id, secret),
    )
    actual = (row.app_id, row.platform_user_id, row.open_id, row.tenant_key, row.app_fingerprint)
    if actual != expected:
        _clear(row)
        row.app_id, row.platform_user_id, row.open_id, row.tenant_key, row.app_fingerprint = (
            expected
        )
    return row


async def _row(
    session: AsyncSession, cipher: Cipher, scope: Scope
) -> tuple[FeishuPersonalGrant, str]:
    await lock(session, scope.bot.id, scope.user_id)
    app_id, secret = _credentials(cipher, scope)
    # The advisory lock serializes authorize, refresh, revoke and reads for this owner.
    await session.execute(
        insert(FeishuPersonalGrant)
        .values(
            bot_id=scope.bot.id,
            user_id=scope.user_id,
            app_id=app_id,
            app_fingerprint=_fingerprint(app_id, secret),
            platform_user_id=scope.platform_user_id,
            open_id=scope.open_id,
            tenant_key=scope.tenant_key,
            status="revoked",
            scopes=[],
            poll_interval=5,
        )
        .on_conflict_do_nothing()
    )
    row = await _locked(session, scope, app_id, secret)
    assert row is not None
    return row, secret


async def _require_live(session: AsyncSession, scope: Scope) -> None:
    """发起或完成授权之前：助理记录必须在开通中或已开通，正在停用、已停用的不再拿到授权。

    在 `_row` 拿到授权锁之后读库里的当前状态（停用的撤销一步拿同一把锁）；普通员工不查。
    """
    if not is_assistant(scope.bot):
        return
    state = await session.scalar(select(Bot.assistant_state).where(Bot.id == scope.bot.id))
    if state not in ("provisioning", "active"):
        raise PersonalError("assistant_inactive")


async def existing_row(
    session: AsyncSession, cipher: Cipher, scope: Scope
) -> FeishuPersonalGrant | None:
    """Same lock and identity checks as `_row`, without creating a grant for a new user."""
    await lock(session, scope.bot.id, scope.user_id)
    app_id, secret = _credentials(cipher, scope)
    return await _locked(session, scope, app_id, secret)


RETENTION_NOTICE = "仅私聊可用，对话记录仅你可见；撤销后停止读取，不删已有记录。"
GROUP_RETENTION_NOTICE = (
    "本次由群聊触发，以你的身份完成的操作结果群成员可见；"
    "私聊的对话记录仅你可见；撤销后停止读取，不删已有记录。"
)


def _state(row: FeishuPersonalGrant, cipher: Cipher) -> dict[str, Any]:
    now = datetime.now(UTC)
    refresh_available = False
    status = row.status
    if row.status == "connected" and row.token_enc:
        try:
            tokens = jsonlib.loads(cipher.decrypt(row.token_enc, _aad(row, "token_enc")))
            refresh_available = bool(tokens.get("refresh_token"))
        except DecryptError:
            # 令牌读不出来，这份授权已经用不了：显示为要重新授权，撤销照常可用。
            status = "expired"
    return {
        "retention_notice": RETENTION_NOTICE,
        "access_token_expired": bool(row.expires_at and row.expires_at <= now)
        if status == "connected"
        else None,
        "refresh_available": refresh_available,
        "checked_at_beijing": now.astimezone(ZoneInfo("Asia/Shanghai")).isoformat(),
        "status": status,
        "scopes": row.scopes,
        "authorization_level": row.authorization_level,
        "message_range": row.message_range,
        "requested_scopes": row.requested_scopes,
        "missing_scopes": sorted(set(row.requested_scopes or []) - set(row.scopes or [])),
        "checked_at": now.isoformat(),
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
    }


SELECTION_PROMPT = "请在卡片中选择授权范围。" + RETENTION_NOTICE


async def _revoke_remote(cipher: Cipher, row: FeishuPersonalGrant, secret: str) -> bool:
    if not row.token_enc:
        return True
    try:
        tokens = jsonlib.loads(cipher.decrypt(row.token_enc, _aad(row, "token_enc")))
        return await revocation.revoke_tokens(row.app_id, secret, tokens)
    except (ValueError, TypeError, KeyError):
        return False


async def begin_selection(session: AsyncSession, cipher: Cipher, scope: Scope) -> dict[str, Any]:
    row, secret = await _row(session, cipher, scope)
    await _require_live(session, scope)
    remote_revoked = await _revoke_remote(cipher, row, secret) if row.token_enc else True
    row.remote_revoked = remote_revoked
    _clear(row, "selecting")
    row.authorization_level = "messages_readonly"
    row.pending_enc = cipher.encrypt(str(scope.task.id), _aad(row, "pending_enc"))
    row.selection_chat_id = scope.chat_id
    row.pending_expires_at = datetime.now(UTC) + timedelta(minutes=10)
    return {"status": "selecting", "prompt": SELECTION_PROMPT, "remote_revoked": remote_revoked}


async def _scopes_for_level(row: FeishuPersonalGrant, secret: str, level: str) -> list[str]:
    try:
        available = (
            list(permissions.MESSAGE_SCOPES)
            if level == "messages_readonly"
            else await permissions.app_user_scopes(row.app_id, secret, http=_http)
        )
    except permissions.PermissionsError as exc:
        raise PersonalError(exc.code) from exc
    if level == "all" and not {"im:message", "im:message.send_as_user"}.issubset(available):
        raise PersonalError("app_send_permission_missing")
    if level == "messages_readonly" and not (
        permissions.MESSAGE_SCOPES - {"offline_access"}
    ).issubset(available):
        raise PersonalError("app_message_permission_missing")
    selected = permissions.select_scopes(level, available)
    if level != "messages_readonly":
        # Not everything the app enabled: Feishu refuses requests with too many permissions.
        selected = endpoints.request_scopes(level, set(selected))
    selected = permissions.narrow(selected, row.message_range or "all")
    if not selected:
        raise PersonalError("authorization_unavailable")
    return selected


async def begin_in_flow(
    session: AsyncSession,
    cipher: Cipher,
    scope: Scope,
    level: str,
    *,
    message_range: str | None = None,
) -> dict[str, Any]:
    """用到时发起授权：不选档位。已有未过期的授权流程就复用，拿到新链接后旧令牌才作废。

    `message_range` 只有个人助理开通时给（本人在开通卡片上选的）；不给就沿用这一行现有的。
    """
    if message_range is not None and message_range not in permissions.MESSAGE_RANGES:
        raise PersonalError("invalid_message_range")
    row, secret = await _row(session, cipher, scope)
    await _require_live(session, scope)
    if message_range is not None:
        row.message_range = message_range
    if (
        row.status == "pending"
        and row.pending_enc
        and row.pending_expires_at
        and row.pending_expires_at > datetime.now(UTC)
    ):
        pending = jsonlib.loads(cipher.decrypt(row.pending_enc, _aad(row, "pending_enc")))
        return {"status": "pending", "authorization_url": pending["url"], "reused": True}
    selected = await _scopes_for_level(row, secret, level)
    link = await _request_link(row, secret, selected)
    # 拿到新链接才作废旧令牌：没拿到时旧授权照常可用。
    row.remote_revoked = await _revoke_remote(cipher, row, secret) if row.token_enc else True
    return _pend(row, cipher, level, selected, link)


async def change_message_range(
    session: AsyncSession, cipher: Cipher, scope: Scope, message_range: str
) -> dict[str, Any]:
    """改消息范围并按原档位重新授权：拿到新链接后旧令牌当场作废，新授权只申请这个范围要的读权限。

    进行中的授权链接不复用（它申请的是旧范围）。档位沿用现有的；从没授权过的按 `all`。
    """
    if message_range not in permissions.MESSAGE_RANGES:
        raise PersonalError("invalid_message_range")
    row, secret = await _row(session, cipher, scope)
    await _require_live(session, scope)
    level = row.authorization_level if row.authorization_level in permissions.LEVELS else "all"
    row.message_range = message_range
    selected = await _scopes_for_level(row, secret, level)
    link = await _request_link(row, secret, selected)
    # 拿到新链接才作废旧令牌：没拿到时旧授权照常可用。
    row.remote_revoked = await _revoke_remote(cipher, row, secret) if row.token_enc else True
    return _pend(row, cipher, level, selected, link)


async def ensure_grant_row(session: AsyncSession, cipher: Cipher, scope: Scope) -> None:
    await _row(session, cipher, scope)


async def choose_authorization(
    session: AsyncSession,
    cipher: Cipher,
    scope: Scope,
    choice: str,
    *,
    selection_task_id: int | None = None,
) -> dict[str, Any]:
    row, secret = await _row(session, cipher, scope)
    await _require_live(session, scope)
    if (
        row.status != "selecting"
        or row.selection_chat_id != scope.chat_id
        or not row.pending_expires_at
        or row.pending_expires_at <= datetime.now(UTC)
    ):
        raise PersonalError("selection_required")
    if selection_task_id is not None and (
        not row.pending_enc
        or cipher.decrypt(row.pending_enc, _aad(row, "pending_enc")) != str(selection_task_id)
    ):
        raise PersonalError("selection_required")
    levels = {"1": "all", "2": "all_except_send", "3": "messages_readonly", "4": "no_messages"}
    if choice not in levels:
        raise PersonalError("selection_required")
    level = levels[choice]
    selected = await _scopes_for_level(row, secret, level)
    # Only this worker-owned path can select a level; MCP has no level argument.
    link = await _request_link(row, secret, selected)
    return _pend(row, cipher, level, selected, link)


async def _request_link(row: FeishuPersonalGrant, secret: str, scopes: list[str]) -> dict[str, Any]:
    """向飞书申请一个授权链接；不改 `row`，失败时现有授权不受影响。"""
    data = await _http(
        "POST",
        "https://accounts.feishu.cn/oauth/v1/device_authorization",
        auth=(row.app_id, secret),
        data={"client_id": row.app_id, "scope": " ".join(scopes)},
    )
    url = data.get("verification_uri_complete", "")
    parsed = urlparse(url)
    if (
        not data.get("device_code")
        or parsed.scheme != "https"
        or parsed.hostname not in ("accounts.feishu.cn", "open.feishu.cn")
        or parsed.username
    ):
        code = data.get("code")
        # Feishu's reason (e.g. invalid_scope / 20084, too many permissions) carries no secret.
        log.warning(
            "feishu_personal_authorization_refused",
            error=data.get("error"),
            description=data.get("error_description"),
            upstream_code=code,
            scopes=len(scopes),
        )
        raise PersonalError(
            "authorization_unavailable", upstream_code=code if isinstance(code, int) else None
        )
    return data


def _pend(
    row: FeishuPersonalGrant, cipher: Cipher, level: str, scopes: list[str], data: dict[str, Any]
) -> dict[str, Any]:
    """换成等待本人同意的新授权：本地旧令牌从这里起不再使用。"""
    url = data["verification_uri_complete"]
    row.authorization_level, row.requested_scopes = level, scopes
    row.context_epoch = uuid.uuid4()
    row.status = "pending"
    row.token_enc = None
    row.scopes = []
    row.next_poll_at = None
    row.pending_enc = cipher.encrypt(
        jsonlib.dumps({"device_code": data["device_code"], "url": url}), _aad(row, "pending_enc")
    )
    row.pending_expires_at = datetime.now(UTC) + timedelta(
        seconds=min(1800, int(data.get("expires_in", 600)))
    )
    row.poll_interval = max(1, min(60, int(data.get("interval", 5))))
    # First check may happen immediately; subsequent polls obey the server interval.
    return {
        "status": "pending",
        "authorization_url": url,
        "expires_at": row.pending_expires_at.isoformat(),
    }


async def authorization_status(
    session: AsyncSession, cipher: Cipher, scope: Scope
) -> dict[str, Any]:
    row, secret = await _row(session, cipher, scope)
    await _require_live(session, scope)
    if row.status != "pending" or not row.pending_enc:
        return _state(row, cipher)
    now = datetime.now(UTC)
    if not row.pending_expires_at or row.pending_expires_at <= now:
        _clear(row, "expired")
        return _state(row, cipher)
    if row.next_poll_at and row.next_poll_at > now:
        return {
            **_state(row, cipher),
            "status": "pending",
            "retry_after": max(1, int((row.next_poll_at - now).total_seconds())),
        }
    pending = jsonlib.loads(cipher.decrypt(row.pending_enc, _aad(row, "pending_enc")))
    row.next_poll_at = now + timedelta(seconds=row.poll_interval)
    data = await _http(
        "POST",
        TOKEN_URL,
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": pending["device_code"],
            "client_id": row.app_id,
            "client_secret": secret,
        },
    )
    error = data.get("error")
    if error in ("authorization_pending", "slow_down"):
        if error == "slow_down":
            row.poll_interval = min(60, row.poll_interval + 5)
            row.next_poll_at = now + timedelta(seconds=row.poll_interval)
        return {**_state(row, cipher), "status": "pending", "retry_after": row.poll_interval}
    if error or not data.get("access_token"):
        _clear(row, "expired")
        raise PersonalError("authorization_failed")
    info = await _http(
        "GET",
        BASE + "/authen/v1/user_info",
        headers={"Authorization": "Bearer " + data["access_token"]},
    )
    identity = info.get("data") or {}
    if (
        info.get("code") != 0
        or identity.get("user_id") != row.platform_user_id
        or identity.get("open_id") != row.open_id
        or identity.get("tenant_key") != row.tenant_key
    ):
        _clear(row)
        raise PersonalError("identity_mismatch")
    save_tokens(cipher, row, data, secret, authorized=True)
    return _state(row, cipher)


async def revoke_grant(
    session: AsyncSession, bot_id: uuid.UUID, user_id: uuid.UUID, cipher: Cipher | None = None
) -> dict[str, Any]:
    await lock(session, bot_id, user_id)
    row = (
        await session.scalars(
            select(FeishuPersonalGrant)
            .where(FeishuPersonalGrant.bot_id == bot_id, FeishuPersonalGrant.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    remote_revoked = True
    if row:
        remote_revoked = row.remote_revoked
        if row.token_enc:
            remote_revoked = False
            if cipher is not None:
                bot = await session.get(Bot, bot_id)
                try:
                    if bot is None:
                        raise ValueError("bot_unavailable")
                    app_id, secret = app_credentials(cipher, bot)
                    if app_id == row.app_id:
                        remote_revoked = await _revoke_remote(cipher, row, secret)
                except ValueError:
                    pass
        row.remote_revoked = remote_revoked
        _clear(row)
    return {"status": "revoked", "remote_revoked": remote_revoked}


async def revoke_authorization(
    session: AsyncSession, cipher: Cipher, scope: Scope
) -> dict[str, Any]:
    return await revoke_grant(session, scope.bot.id, scope.user_id, cipher)


def _granted(row: FeishuPersonalGrant) -> set[str]:
    # Selected for the saved tier and actually granted: consent history never widens it.
    return set(row.requested_scopes or []) & set(row.scopes or [])


def _check(row: FeishuPersonalGrant, endpoint: endpoints.Endpoint) -> None:
    if row.message_range == permissions.NO_MESSAGES and endpoint.path.startswith("/im/"):
        # 没授权消息：消息与群的接口一律不调，不管飞书实际发下来了什么权限。
        raise PersonalError("outside_selected_authorization")
    reason = endpoints.denied(endpoint, row.authorization_level, _granted(row))
    if reason is not None:
        raise PersonalError(reason)


async def _authorize(
    session: AsyncSession,
    cipher: Cipher,
    scope: Scope,
    method: str,
    path: str,
) -> tuple[endpoints.Endpoint, FeishuPersonalGrant, str, dict[str, Any]]:
    """The registered endpoint, the owner's grant and a fresh token, or a PersonalError."""
    endpoint = endpoints.match(method, path)
    if endpoint is None:
        raise PersonalError("invalid_tool_or_arguments")
    if write_fuse.blocked(scope.bot, endpoint.kind):
        # 个人助理的写操作只能由平台在审批通过后执行；任何别的路径到这里为止。
        raise PersonalError("approval_required")
    row, secret, tokens = await _tokens(session, cipher, scope, endpoint)
    return endpoint, row, secret, tokens


class _Guard:
    """一次请求里给 `chat_guard` 用的查询：以所有者身份查消息在哪个会话、会话是什么类型。"""

    def __init__(
        self, session: AsyncSession, row: FeishuPersonalGrant, tokens: dict[str, Any]
    ) -> None:
        self.session, self.row, self.tokens = session, row, tokens
        self.kinds: dict[str, str | None] = {}

    async def _get(self, key: str, **path: str) -> dict[str, Any] | None:
        endpoint = endpoints.ENDPOINTS[key]
        try:
            built = endpoints.build(endpoint, **path)
        except ValueError:
            return None
        category = ratelimit.category(endpoint)
        if category is not None:
            await ratelimit.Budget(self.row.app_id).record(self.session, category)
        response = await _http(
            "GET",
            BASE + built,
            headers={"Authorization": "Bearer " + self.tokens["access_token"]},
            params={"user_id_type": "open_id"} if key == "im.chat" else None,
        )
        data = response.get("data") if response.get("code") == 0 else None
        return data if isinstance(data, dict) else None

    async def chat_of(self, message_id: str) -> Any:
        data = await self._get("im.get", message_id=message_id)
        items = data.get("items") if data else None
        first = items[0] if isinstance(items, list) and items else None
        return first.get("chat_id") if isinstance(first, dict) else None

    async def kind_of(self, chat_id: str) -> str | None:
        if chat_id not in self.kinds:
            data = await self._get("im.chat", chat_id=chat_id)
            mode = data.get("chat_mode") if data else None
            self.kinds[chat_id] = chat_guard.kind_of_mode(mode) if mode else None
        return self.kinds[chat_id]


async def _guard(
    session: AsyncSession,
    scope: Scope,
    row: FeishuPersonalGrant,
    endpoint: endpoints.Endpoint,
    path: str,
    tokens: dict[str, Any],
    params: Any,
    json: Any,
) -> tuple[chat_guard.Rules, _Guard] | None:
    """个人助理不托管的会话：请求碰到就拒绝（见 `chat_guard`）。返回筛应答要用的名单与查询。"""
    rules = await chat_guard.rules(session, scope.bot, row.message_range or "all")
    if rules is None:
        return None
    lookup = _Guard(session, row, tokens)
    await chat_guard.check(endpoint, path, rules, params, json, lookup.chat_of, lookup.kind_of)
    return rules, lookup


async def _refresh(
    session: AsyncSession, cipher: Cipher, row: FeishuPersonalGrant, secret: str, token: str
) -> None:
    """用刷新令牌换一份新的，在独立事务里当场提交，再读回 `session` 里的这一行。

    刷新令牌一次性使用：新令牌若跟着 `session` 的事务走，之后的下载、读取出错回滚或进程被
    重启，旧令牌已作废、新令牌没存下，本人就得重新授权。`session` 一直拿着 `lock`，别的
    刷新、撤销和授权插不进来。

    Raises:
        PersonalError: 刷新被拒（授权已标为过期并提交），或上游不可用、限频（授权不变）
    """
    # 请求被取消后 `session` 可能先关掉：后面不再碰 `row`。
    key, app_id = (row.bot_id, row.user_id), row.app_id

    async def work() -> bool:
        data = await _http(
            "POST",
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": token,
                "client_id": app_id,
                "client_secret": secret,
            },
        )
        refused = bool(data.get("error") or data.get("code"))
        if not refused and not data.get("access_token"):
            raise PersonalError("upstream_unavailable")
        factory = async_sessionmaker(session.bind, class_=type(session), expire_on_commit=False)
        async with factory() as own:
            stored = await own.get_one(FeishuPersonalGrant, key)
            if refused:
                _clear(stored, "expired")
            else:
                data.setdefault("refresh_token", token)
                save_tokens(cipher, stored, data, secret)
            await own.commit()
        return refused

    # watch 引用本模块，只能用到时再导入。
    from coreman.core.assistants.watch import finish_round

    # 请求被取消时也等新令牌提交完。
    refused = await finish_round(work())
    await session.refresh(row)
    if refused:
        raise PersonalError("authorization_required")


async def _tokens(
    session: AsyncSession,
    cipher: Cipher,
    scope: Scope,
    endpoint: endpoints.Endpoint | None,
    *,
    refresh: bool = False,
) -> tuple[FeishuPersonalGrant, str, dict[str, Any]]:
    """所有者的授权行与一份没过期的令牌（需要时刷新，见 `_refresh`）。

    Args:
        endpoint: 接下来要调的接口：刷新前后各核对一次这份授权够不够得着它。None 表示不调
            任何业务接口（保活），不做权限核对
        refresh: 为真时不看到期时间，直接刷新一次（保活用）
    """
    row, secret = await _row(session, cipher, scope)
    if row.status != "connected" or not row.token_enc:
        raise PersonalError("authorization_required")
    if endpoint is not None:
        _check(row, endpoint)
    tokens = jsonlib.loads(cipher.decrypt(row.token_enc, _aad(row, "token_enc")))
    if refresh or not row.expires_at or row.expires_at <= datetime.now(UTC) + timedelta(seconds=60):
        if not tokens.get("refresh_token"):
            _clear(row, "expired")
            raise PersonalError("authorization_required")
        await _refresh(session, cipher, row, secret, tokens["refresh_token"])
        tokens = jsonlib.loads(cipher.decrypt(row.token_enc, _aad(row, "token_enc")))
    # A refresh may return fewer permissions than before.
    if endpoint is not None:
        _check(row, endpoint)
    return row, secret, tokens


def _failure(row: FeishuPersonalGrant, endpoint: endpoints.Endpoint, code: Any) -> PersonalError:
    # Do not forward upstream message text or request context to the model; the numeric
    # code alone lets it tell the user which permission or input to fix.
    if code in (99991663, 99991668, 99991671, 99991677):
        _clear(row, "expired")
        return PersonalError("authorization_required")
    if isinstance(code, int) and code in _PERMISSION_CODES:
        return PersonalError(_PERMISSION_CODES[code])
    failed = "feishu_read_failed" if endpoint.kind == "read" else "feishu_request_failed"
    return PersonalError(failed, upstream_code=code if isinstance(code, int) else None)


# 只把文件传给飞书备用，别人看不到、本身不算发出：没等到结果也等于什么都没做。
_STAGING = frozenset(endpoints.ENDPOINTS[key].path for key in ("im.upload_file", "im.upload_image"))


async def api_request(
    session: AsyncSession,
    cipher: Cipher,
    scope: Scope,
    method: str,
    path: str,
    *,
    params: Any = None,
    json: Any = None,
    data: Any = None,
    files: Any = None,
) -> dict[str, Any]:
    """Call a registered endpoint as the owner. `data`/`files` send a multipart upload.

    写操作发出之后没拿到结果时报 `outcome_unknown`；报 `upstream_unavailable` 的写操作肯定没有执行。
    """
    endpoint, row, secret, tokens = await _authorize(session, cipher, scope, method, path)
    guarded = await _guard(session, scope, row, endpoint, path, tokens, params, json)
    # 助理共用一个应用，飞书按应用限频：列会话与读历史各记一笔用量，盯消息的循环据此拉长
    # 间隔。这里只记不拦；普通员工不记。
    category = ratelimit.category(endpoint) if is_assistant(scope.bot) else None
    if category is not None:
        await ratelimit.Budget(row.app_id).record(session, category)
    body: dict[str, Any] = {"data": data, "files": files} if files is not None else {"json": json}
    try:
        response = await _http(
            method,
            BASE + path,
            headers={"Authorization": "Bearer " + tokens["access_token"]},
            params=params,
            seconds=120 if files is not None else 20,
            **body,
        )
    except ratelimit.RateLimited as exc:
        exc.category = category
        raise
    except PersonalError as exc:
        if exc.maybe_done and endpoint.kind != "read" and endpoint.path not in _STAGING:
            raise PersonalError(OUTCOME_UNKNOWN) from exc
        raise
    code = response.get("code")
    if code is None and not response.get("error") and endpoint.kind != "read":
        # 应答里没有错误码：看不出执行了没有。
        if endpoint.path not in _STAGING:
            raise PersonalError(OUTCOME_UNKNOWN)
    if code != 0:
        raise _failure(row, endpoint, code)

    def redact(value: Any) -> Any:
        if isinstance(value, str):
            for sensitive in (tokens.get("access_token"), tokens.get("refresh_token"), secret):
                if sensitive:
                    value = value.replace(sensitive, "[redacted]")
            return value
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, dict):
            return {key: redact(item) for key, item in value.items()}
        return value

    out = cast(dict[str, Any], redact(response.get("data") or {}))
    key = chat_guard.key_of(endpoint)
    if guarded is not None and key is not None and endpoint.kind == "read":
        rules, lookup = guarded
        out = await chat_guard.screen(key, rules, out, lookup.kind_of)
    return out


# Pre-signed download links (mail attachments) must point at Feishu, never elsewhere.
_SIGNED_HOSTS = (
    ".feishu.cn",
    ".feishucdn.com",
    ".larksuite.com",
    ".larksuitecdn.com",
    ".larkoffice.com",
)
_DISPOSITION = re.compile(r"filename\*=UTF-8\'\'([^;]+)|filename=\"?([^\";]+)\"?", re.IGNORECASE)


def _feishu_host(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and not parsed.username and host.endswith(_SIGNED_HOSTS)


def _error_body(raw: bytes) -> dict[str, Any] | None:
    """Feishu's JSON error, or None when the body is something else (such as a JSON file)."""
    try:
        data = jsonlib.loads(raw) if raw else None
    except ValueError:
        return None
    if isinstance(data, dict) and isinstance(data.get("code"), int) and "msg" in data:
        return data if data["code"] != 0 else None
    return None


class Download:
    """An open binary response. Iterate `chunks()` once; it closes the connection."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        response: httpx.Response,
        head: bytes = b"",
        rest: AsyncIterator[bytes] | None = None,
    ) -> None:
        self._client, self._response = client, response
        self._head, self._rest = head, rest if rest is not None else response.aiter_bytes()
        self.content_type = response.headers.get("content-type", "application/octet-stream")
        found = _DISPOSITION.search(response.headers.get("content-disposition", ""))
        name = (unquote(found.group(1)) if found.group(1) else found.group(2)) if found else ""
        self.filename = name.strip() or None

    async def chunks(self, limit: int) -> AsyncIterator[bytes]:
        total = len(self._head)
        try:
            if total > limit:
                raise PersonalError("file_too_large")
            if self._head:
                yield self._head
            async for chunk in self._rest:
                total += len(chunk)
                if total > limit:
                    raise PersonalError("file_too_large")
                yield chunk
        except httpx.HTTPError as exc:
            raise PersonalError("upstream_unavailable") from exc
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        await self._response.aclose()
        await self._client.aclose()


async def _open(method: str, url: str, **kwargs: Any) -> Download | dict[str, Any]:
    """A binary download, or Feishu's JSON error body.

    Redirects are followed only to Feishu hosts, and without the original headers and query:
    the owner's token must never reach another host.
    """
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(120, connect=10), follow_redirects=False, trust_env=False
    )
    try:
        for _ in range(4):
            response = await client.send(client.build_request(method, url, **kwargs), stream=True)
            location = response.headers.get("location")
            if not (response.is_redirect and location):
                break
            await response.aclose()
            url, method, kwargs = str(response.url.join(location)), "GET", {}
            if not _feishu_host(url):
                raise PersonalError("feishu_read_failed")
        else:
            raise PersonalError("feishu_read_failed")
        content_type = response.headers.get("content-type", "")
        if response.is_success and not content_type.startswith("application/json"):
            return Download(client, response)
        # Feishu answers errors in JSON; keep reading only as much as an error can be.
        rest = response.aiter_bytes()
        head = b""
        async for chunk in rest:
            head += chunk
            if len(head) > 1_000_000:
                break
    except httpx.HTTPError as exc:
        await client.aclose()
        raise PersonalError("upstream_unavailable") from exc
    except BaseException:
        await client.aclose()
        raise
    error = _error_body(head)
    if response.is_success and error is None:
        return Download(client, response, head, rest)
    await response.aclose()
    await client.aclose()
    return error or {}


async def api_download(
    session: AsyncSession,
    cipher: Cipher,
    scope: Scope,
    method: str,
    path: str,
    *,
    params: Any = None,
) -> Download:
    """Download a file from a registered endpoint as the owner."""
    endpoint, row, _, tokens = await _authorize(session, cipher, scope, method, path)
    await _guard(session, scope, row, endpoint, path, tokens, params, None)
    opened = await _open(
        method,
        BASE + path,
        headers={"Authorization": "Bearer " + tokens["access_token"]},
        params=params,
    )
    if isinstance(opened, dict):
        raise _failure(row, endpoint, opened.get("code"))
    return opened


async def signed_download(url: str) -> Download:
    """Fetch a pre-signed Feishu link. It carries its own authorization, so none is sent."""
    if not _feishu_host(url):
        raise PersonalError("feishu_read_failed")
    opened = await _open("GET", url)
    if isinstance(opened, dict):
        raise PersonalError("feishu_read_failed")
    return opened


async def keep_alive(session: AsyncSession, cipher: Cipher, scope: Scope) -> None:
    """只把所有者的令牌续上，不调任何业务接口。

    刷新令牌约 7 天不用就失效：盯消息在不轮询的时候（下班、暂停）每 24 小时调一次。与读写
    走同一把锁。不核对任何接口的权限：授权里没有读会话的权限（所有者没勾，或刷新后权限变少）
    时令牌照样要续，否则整份授权七天后作废。

    Raises:
        PersonalError: 没有有效的授权、刷新被拒（授权随之标为过期）、上游不可用或限频
    """
    await _tokens(session, cipher, scope, None, refresh=True)
