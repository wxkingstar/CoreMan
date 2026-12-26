from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

from fastapi import Depends, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from coreman.api.errors import ApiError
from coreman.api.security import (
    CLI_SESSION_MAX_AGE,
    CSRF_COOKIE,
    SESSION_COOKIE,
    SESSION_MAX_AGE,
    new_csrf_token,
    refresh_session_cookie,
    set_csrf_cookie,
    unsign_session_id,
)
from coreman.core.db.models import AdminSession, User
from coreman.core.settings_store import SettingsStore

_RENEW_INTERVAL = timedelta(minutes=5)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.session_factory() as session:
        yield session


def get_store(request: Request) -> SettingsStore:
    return request.app.state.settings_store  # type: ignore[no-any-return]


def client_ip(request: Request) -> str:
    # uvicorn 以 --forwarded-allow-ips 按 Caddy 的 X-Forwarded-For 改写 client.host，
    # 这里不再自行解析
    return request.client.host if request.client else "0.0.0.0"


def user_to_dict(user: User) -> dict[str, object]:
    return {
        "id": str(user.id),
        "login_name": user.login_name,
        "display_name": user.display_name,
        "email": user.email,
        "avatar_url": user.avatar_url,
        "role": user.role,
        "locale": user.locale,
        "source": user.source,
        "team_id": str(user.team_id) if user.team_id else None,
    }


def via_bot_token(request: Request) -> bool:
    """本次请求是否真的以 bot_token 认证。

    以认证结果为准，而不是 cookie 在不在：过期的残留 bot_token 会回落到管理台会话认证，
    那时若仍按 cookie 判定，这些接口会用更严的 bot_token 口径给数据——用户明明是正常
    登录，却看不到本该属于自己的私密记录。
    """
    return bool(getattr(request.state, "bot_token_authenticated", False))


def via_oauth(request: Request) -> bool:
    """本次请求是不是以 OAuth 访问令牌认证的（成员本机的 Agent 或命令行）。"""
    return getattr(request.state, "oauth_grant", None) is not None


def via_cli(request: Request) -> bool:
    """本次请求是不是本人不在管理台里：管理命令建的会话（`coreman … --as 登录名`），或 OAuth 令牌。

    管理命令以指定成员的身份建一个真的会话（见 `coreman/admin_cli/client.py`），权限与那位成员
    一致；但操作的人在服务器上，不是成员本人。OAuth 令牌在本机 Agent 和脚本手里，同样不算本人
    在场。只对本人开放的个人内容据此区分：个人助理加密保存的内容对这两种认证一律不还原。
    """
    if via_oauth(request):
        return True
    login = getattr(request.state, "admin_session", None)
    return login is not None and login.auth_method == "cli"


def on_page(request: Request) -> bool:
    """本次请求是不是本人在管理台页面上发的：命令行、OAuth 令牌、机器人令牌都可能在 Agent 手里。"""
    return not via_bot_token(request) and not via_cli(request)


async def oauth_user(request: Request, session: AsyncSession, token: str) -> User:
    """`Authorization: Bearer cmo_…` 认人：必须带 `api` scope，不从浏览器页面发起。"""
    from coreman.core.oauth import server

    if "origin" in request.headers:
        raise ApiError(403, 403, "不支持从浏览器页面使用访问令牌")
    try:
        grant, user = await server.authenticate(session, token, "api")
    except server.Unauthenticated as exc:
        raise ApiError(
            403 if exc.error == "insufficient_scope" else 401,
            403 if exc.error == "insufficient_scope" else 401,
            "访问令牌不能用于管理接口"
            if exc.error == "insufficient_scope"
            else "访问令牌无效或已过期",
        ) from None
    request.state.oauth_grant = grant
    request.state.admin_session = None
    request.state.bot_token_authenticated = False
    return user


async def current_user(
    request: Request, response: Response, session: AsyncSession = Depends(get_session)
) -> User:
    unauthorized = ApiError(401, 401, "未登录或会话已过期")
    authorization = request.headers.get("Authorization") or ""
    if authorization[:7].lower() == "bearer ":
        # 带了 Bearer 就只按它认人，绝不回落到 cookie：免 CSRF 的前提是这一点。
        # 别的方案（例如部署在前面加的 Basic 认证）浏览器会自动带上，照旧按 cookie 认人。
        from coreman.core.oauth.server import bearer

        token = bearer(authorization)
        if token is None:
            raise ApiError(401, 401, "访问令牌无效或已过期")
        return await oauth_user(request, session, token)
    if request.cookies.get("bot_token"):
        from coreman.api.bot_auth import token_user

        try:
            return await token_user(request, session)
        except ApiError:
            # bot_token 默认只活一小时，浏览器里很容易留下一枚过期的。认不下来时不能就此
            # 401：还有管理台会话就继续按会话认人，并顺手把这枚死 cookie 清掉，否则用户
            # 明明登录着却被一枚残留 cookie 关在门外，且自己没有办法删掉它。
            response.delete_cookie("bot_token", path="/")
            if not request.cookies.get(SESSION_COOKIE):
                raise
    # 走到这里就是管理台会话认证：即便请求里还躺着一枚认不下来的 bot_token，
    # 也不能让下游按 bot_token 的口径判定（见 via_bot_token）。
    request.state.bot_token_authenticated = False
    token = request.cookies.get(SESSION_COOKIE)
    session_id: uuid.UUID | None = (
        unsign_session_id(request.app.state.settings.session_secret, token) if token else None
    )
    if session_id is None:
        raise unauthorized
    row = (
        await session.execute(
            select(AdminSession)
            .where(AdminSession.id == session_id)
            .options(selectinload(AdminSession.user))
        )
    ).scalar_one_or_none()
    now = datetime.now(UTC)
    if (
        row is None
        or row.revoked_at is not None
        or row.expires_at <= now
        or row.user.status != "active"
    ):
        raise unauthorized
    secure = request.app.state.settings.public_base_url.startswith("https://")
    csrf = request.cookies.get(CSRF_COOKIE)
    if row.last_seen_at is None or now - row.last_seen_at > _RENEW_INTERVAL:
        row.last_seen_at = now
        max_age = CLI_SESSION_MAX_AGE if row.auth_method == "cli" else SESSION_MAX_AGE
        row.expires_at = now + timedelta(seconds=max_age)
        await session.commit()
        refresh_session_cookie(
            response,
            secret=request.app.state.settings.session_secret,
            session_id=row.id,
            secure=secure,
        )
        # CSRF cookie 跟着一起续期（值不变），否则登录满 7 天后它先过期，会话却还活着。
        set_csrf_cookie(response, csrf or new_csrf_token(), secure=secure)
    elif not csrf:
        # 已经丢了 CSRF cookie 的会话（旧版本留下的，或被浏览器清掉）：补发一枚，
        # 下一次写请求就能通过，不必让用户重新登录。
        set_csrf_cookie(response, new_csrf_token(), secure=secure)
    request.state.admin_session = row
    return row.user
