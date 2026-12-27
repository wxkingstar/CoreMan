"""企业微信登录：扫码 wwlogin 与企微内 oauth2；state 单次使用，code 防重放。"""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from coreman.api.deps import client_ip, get_session
from coreman.api.errors import ApiError
from coreman.api.routers.platform_apps import decrypt_secret
from coreman.api.security import _db_ip, create_admin_session, set_login_cookies
from coreman.core.audit import record_audit
from coreman.core.db.models import AuthNonce, PlatformApp, UserIdentity
from coreman.core.logging import get_logger
from coreman.core.onboarding import is_completed
from coreman.core.platforms.wecom import WeComClient, WeComError, oauth_url, qr_login_url
from coreman.core.public_address import assistant_unreachable, public_http

log = get_logger(__name__)
router = APIRouter(prefix="/api/auth", tags=["auth"])
STATE_TTL = timedelta(minutes=10)
# state 与浏览器的绑定：start 下发明文、nonce 里只存 sha256（登录 CSRF 防护）
BIND_COOKIE = "coreman_oauth"
BIND_PATH = "/api/auth/wecom"
Mode = Literal["qr", "oauth"]
_SAFE_PATH = re.compile(r"^/(?![/\\])[^\x00]*\Z")


def _fail(key: str) -> RedirectResponse:
    return RedirectResponse(f"/login?error={key}", status_code=302)


def _safe_redirect(value: str | None) -> str:
    """只接受站内路径：单个 / 开头，且第二个字符不是 / 或 \\（浏览器会把 \\ 归一化成 /），
    也不含数据库存不了的空字符。"""
    return value if value and _SAFE_PATH.match(value) else "/"


async def _login_app(session: AsyncSession) -> PlatformApp | None:
    """取唯一一个启用且具备 login 能力的企微应用；不存在则返回 None（由调用方决定失败方式）。"""
    stmt = select(PlatformApp).where(
        PlatformApp.platform == "wecom",
        PlatformApp.enabled.is_(True),
        PlatformApp.capabilities.any("login"),  # type: ignore[arg-type]
    )
    return (await session.execute(stmt.order_by(PlatformApp.created_at))).scalars().first()


async def _enabled_login_app(request: Request, session: AsyncSession) -> PlatformApp | None:
    """登录流程用的登录应用：管理台关了企业微信登录时按未配置处理。"""
    if not await request.app.state.settings_store.get("wecom_login_enabled", default=True):
        return None
    return await _login_app(session)


@router.get("/providers")
async def providers(
    request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    from coreman.api.routers.auth_feishu import _enabled_login_app as _feishu_login_app

    settings = request.app.state.settings
    store = request.app.state.settings_store
    wecom_on = await _enabled_login_app(request, session) is not None
    feishu_on = await _feishu_login_app(request, session) is not None
    # 配了通用 OIDC 登录时给出按钮上显示的名字，没配为 None。
    oidc = settings.oidc_display_name if settings.oidc_enabled else None
    # 引导管理员的账号密码登录：开关打开且部署时配了账号密码才显示表单。
    password_on = bool(await store.get("bootstrap_admin_enabled", default=True)) and bool(
        settings.bootstrap_admin_username and settings.bootstrap_admin_password
    )
    # 全新部署、只能用引导管理员登录时，登录页提示首次使用路径。
    first_run_hint = (
        not await is_completed(store)
        and password_on
        and not wecom_on
        and not feishu_on
        and oidc is None
    )

    return {
        "code": 0,
        "data": {
            "wecom": wecom_on,
            "feishu": feishu_on,
            "oidc": oidc,
            "password": password_on,
            "deployment": settings.deployment,
            # 访问地址是公网 http：任务工具和账号池技能停用，管理台提示管理员改用 HTTPS。
            "public_http": public_http(settings.public_base_url),
            # 访问地址不是 https 域名：个人助理用不了平台工具，管理台提示管理员。
            "assistant_unreachable": assistant_unreachable(settings.public_base_url),
            "first_run_hint": first_run_hint,
        },
    }


async def _begin(
    request: Request, session: AsyncSession, mode: Mode, redirect: str | None
) -> tuple[PlatformApp, str, str] | None:
    """建一次性 state，返回 (登录应用, state, 绑定值)；未配置登录应用时返回 None。

    同一浏览器沿用已有的绑定值：登录页一打开就领二维码，多个标签页各领一次时不能互相顶掉。
    """
    app = await _enabled_login_app(request, session)
    if app is None:
        return None
    state = secrets.token_urlsafe(24)
    bind = request.cookies.get(BIND_COOKIE) or secrets.token_urlsafe(24)
    session.add(
        AuthNonce(
            kind="wecom_state",
            value=state,
            payload={
                "redirect": _safe_redirect(redirect),
                "mode": mode,
                "bind": hashlib.sha256(bind.encode()).hexdigest(),
            },
        )
    )
    # 顺带清掉过期一天以上的 nonce（state 与 code 共用同一张表），callback 里不做这个清理。
    await session.execute(
        delete(AuthNonce).where(AuthNonce.created_at < datetime.now(UTC) - timedelta(days=1))
    )
    await session.commit()
    return app, state, bind


def _callback_url(request: Request) -> str:
    return f"{request.app.state.settings.public_base_url}/api/auth/wecom/callback"


def _set_bind_cookie(request: Request, response: Response, bind: str) -> None:
    response.set_cookie(
        BIND_COOKIE,
        bind,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=request.app.state.settings.public_base_url.startswith("https://"),
        path=BIND_PATH,
    )


@router.get("/wecom/start")
async def wecom_start(
    request: Request,
    mode: Mode = "qr",
    redirect: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> RedirectResponse:
    begun = await _begin(request, session, mode, redirect)
    if begun is None:
        return _fail("wecom_not_configured")
    app, state, bind = begun
    build = qr_login_url if mode == "qr" else oauth_url
    url = build(app.corp_id or "", app.app_id or "", _callback_url(request), state)
    response = RedirectResponse(url, status_code=302)
    _set_bind_cookie(request, response, bind)
    return response


@router.post("/wecom/qr")
async def wecom_qr(
    request: Request,
    response: Response,
    redirect: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """登录页内嵌扫码：返回企业微信登录组件（ww.createWWLoginPanel）的参数。

    组件以 callback 方式交回 code，前端再带 code/state 访问同一个 callback。
    """
    begun = await _begin(request, session, "qr", redirect)
    if begun is None:
        raise ApiError(404, 404, "未配置企业微信登录应用")
    app, state, bind = begun
    _set_bind_cookie(request, response, bind)
    return {
        "code": 0,
        "data": {
            "appid": app.corp_id or "",
            "agentid": app.app_id or "",
            "redirect_uri": _callback_url(request),
            "state": state,
        },
    }


@router.get("/wecom/callback")
async def wecom_callback(
    request: Request,
    code: str = "",
    state: str = "",
    session: AsyncSession = Depends(get_session),
) -> RedirectResponse:
    """回调的统一出口：无论成功还是失败，都把一次性的绑定 cookie 清掉。"""
    response = await _handle_callback(request, code, state, session)
    response.delete_cookie(BIND_COOKIE, path=BIND_PATH)
    return response


async def _handle_callback(
    request: Request, code: str, state: str, session: AsyncSession
) -> RedirectResponse:
    ip = client_ip(request)
    # 1) state：单次使用 + 10 分钟 TTL。取到就立即删并 commit，任何后续失败都不会让它复活。
    nonce = (
        (
            await session.execute(
                delete(AuthNonce)
                .where(AuthNonce.kind == "wecom_state", AuthNonce.value == state)
                .returning(AuthNonce)
            )
        ).scalar_one_or_none()
        if state and "\x00" not in state
        else None
    )
    await session.commit()
    if nonce is None or datetime.now(UTC) - nonce.created_at > STATE_TTL:
        return _fail("invalid_state")
    payload = dict(nonce.payload)
    # 2) state 必须绑定发起登录的那个浏览器：否则攻击者把自己流程的 code+state 交给受害者，
    # 受害者会静默登录成攻击者账号（登录 CSRF）。绑定校验放在删除 nonce 之后，state 仍单次使用。
    bind = request.cookies.get(BIND_COOKIE)
    expected = str(payload.get("bind") or "")
    if not bind or not secrets.compare_digest(hashlib.sha256(bind.encode()).hexdigest(), expected):
        log.warning("wecom_login_state_unbound", ip=ip)
        return _fail("invalid_state")
    app = await _enabled_login_app(request, session)
    if app is None:
        return _fail("wecom_not_configured")
    client = WeComClient(app.corp_id or "", decrypt_secret(request.app.state.cipher, app))
    try:
        info = await client.user_info_by_code(code)
    except WeComError as exc:
        log.warning("wecom_login_failed", errcode=exc.errcode, ip=ip)
        return _fail("wecom_error")
    except httpx.HTTPError as exc:
        # 只记类别：异常里带着请求地址，地址里有 secret。
        log.warning("wecom_login_failed", error=type(exc).__name__, ip=ip)
        return _fail("wecom_error")
    finally:
        await client.aclose()
    userid = info.get("userid")
    if not userid:
        # 非成员（只有 openid）：企微应用不可见此人身份，不是「未绑定」，单独给一个 key。
        return _fail("not_member")
    ident = (
        await session.execute(
            select(UserIdentity)
            .options(selectinload(UserIdentity.user))
            .where(UserIdentity.platform == "wecom", UserIdentity.platform_user_id == str(userid))
        )
    ).scalar_one_or_none()
    if ident is None:
        log.warning("wecom_login_unknown_user", user_id=str(userid), ip=ip)
        return _fail("user_not_found")
    user = ident.user
    if user.status != "active":
        return _fail("user_disabled")
    # 3) code 防重放：只在确认这次登录会成功之后才「消费」code——之前几步的失败（未绑定、
    # 已停用、非成员）都不应该烧掉它，否则用户改完绑定/启用状态后没法马上用同一个 code 重登。
    # auth_nonces 复合主键天然去重，flush 时撞主键即视为重放。
    # 已用 code 永久拒绝（企微侧 code 本身 5 分钟内单次有效）；nonce 表每日清理。
    try:
        session.add(AuthNonce(kind="wecom_code", value=code))
        await session.flush()
    except IntegrityError:
        await session.rollback()
        return _fail("code_replayed")
    method: str = "wecom_qr" if payload.get("mode") == "qr" else "wecom_oauth"
    actor_login = user.login_name or f"user:{user.id}"
    admin_session = await create_admin_session(
        session,
        user=user,
        auth_method=method,
        ip=_db_ip(ip),
        user_agent=request.headers.get("user-agent", ""),
    )
    await record_audit(
        session,
        action="auth.wecom_login",
        actor_id=user.id,
        actor_login=actor_login,
        target_type="user",
        target_id=str(user.id),
        ip=_db_ip(ip),
    )
    await session.commit()
    response = RedirectResponse(_safe_redirect(payload.get("redirect")), status_code=302)
    settings = request.app.state.settings
    set_login_cookies(
        response,
        secret=settings.session_secret,
        session_id=admin_session.id,
        secure=settings.public_base_url.startswith("https://"),
    )
    log.info("wecom_login_ok", user=actor_login, method=method, ip=ip)
    return response
