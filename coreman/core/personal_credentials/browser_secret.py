"""浏览器取密票据：agent 在本人浏览器里取到的密钥由浏览器桥接服务暂存，平台在服务端以本人
身份查看、兑换（一次性）与作废它。

桥接服务是一个由平台代理挂载的 MCP 系统（`token_delivery = mcp`），管理员在它上面另配两项：
取密接口的服务端地址（`browser_secrets_url`，一般是集群内地址）与服务密钥
（`browser_secrets_key_enc`，请求头 `X-Redeem-Key`）。每次调用都带上按本人身份现签的令牌
（与每轮挂载这个 MCP 系统用的同一套签发），令牌只在平台进程里，不下发给 agent。

接口（响应都是 `{"code", "data", "message"}`）：

- `GET  {base}/internal/browser/v1/secrets/{id}`：元数据，不含值；
- `POST {base}/internal/browser/v1/secrets/{id}/redeem`：元数据加 `value`，兑换即删；
- `DELETE {base}/internal/browser/v1/secrets/{id}`：作废。

状态：401 重签一次令牌再试；503（票据未消耗）稍后重试一次；404 / 500 票据已作废（不存在、过期、
已兑换、不是本人或解不开），让 agent 重新取；403 是平台配置问题（服务密钥不对、令牌没有使用权限），
不重试。值与服务密钥不进日志、异常文本与返回的说明。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.auth.system_access import granted_systems
from coreman.core.crypto import Cipher, DecryptError
from coreman.core.db.models import BusinessSystem, User
from coreman.core.systems_catalog import service as catalog

PATH = "/internal/browser/v1/secrets/"
KEY_HEADER = "X-Redeem-Key"
TIMEOUT_SECONDS = 10
TOKEN_TTL = 300
RETRY_DELAY = 1.0
LABEL_MAX = 64
ORIGIN_MAX = 300

# 错误码：gone 票据已作废，让 agent 重新取；config 平台配置有误；unavailable 暂时不可用。
GONE = "gone"
CONFIG = "config"
UNAVAILABLE = "unavailable"


class BrowserSecretError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code, self.message = code, message


def secrets_key_aad(system_key: str) -> str:
    return f"systems.browser_secrets_key_enc:{system_key}"


def default_transport(url: httpx.URL) -> httpx.AsyncBaseTransport | None:
    """None：用 httpx 默认的网络传输。"""
    return None


# 测试换成假的桥接服务。
transport_factory: Callable[[httpx.URL], httpx.AsyncBaseTransport | None] = default_transport


@dataclass(frozen=True)
class Endpoint:
    system: BusinessSystem
    base_url: str
    key: str = dc_field(repr=False)


def _configured(row: BusinessSystem) -> bool:
    return (
        row.enabled
        and row.token_delivery == "mcp"
        and bool(row.browser_secrets_url)
        and bool(row.browser_secrets_key_enc)
    )


def internal_host(host: str) -> bool:
    """集群内 Service 名（`<名>.<命名空间>.svc`，或其后再接集群域 `cluster.local`）：只有这类
    地址允许用 HTTP，别的取密接口地址都要 HTTPS。"""
    labels = host.lower().rstrip(".").split(".")
    return len(labels) >= 3 and (labels[-1] == "svc" or labels[-3:] == ["svc", "cluster", "local"])


async def endpoint(session: AsyncSession, cipher: Cipher, bot_id: Any, system_key: str) -> Endpoint:
    """请求行上记下的那个系统的取密接口（发起之后再用）。"""
    found = await endpoints(session, cipher, bot_id, system_key)
    return found[0]


async def endpoints(
    session: AsyncSession, cipher: Cipher, bot_id: Any, system_key: str | None = None
) -> list[Endpoint]:
    """这位 AI 员工能用的取密接口：已授权给它、配好地址与密钥的 MCP 系统（指定了就只认那一个）。
    票据属于哪个系统由调用方逐个查看后认定。"""
    usable = [
        row
        for row in await granted_systems(session, bot_id)
        if _configured(row) and (system_key is None or row.key == system_key)
    ]
    if not usable:
        if system_key is not None:
            raise BrowserSecretError(CONFIG, "提供浏览器取密的系统已不可用或配置已变，请联系管理员")
        configured = (
            await session.scalars(
                select(BusinessSystem).where(
                    BusinessSystem.token_delivery == "mcp",
                    BusinessSystem.browser_secrets_url.is_not(None),
                    BusinessSystem.browser_secrets_key_enc.is_not(None),
                )
            )
        ).all()
        if not any(_configured(row) for row in configured):
            raise BrowserSecretError(
                CONFIG,
                "平台还没有配置浏览器取密：管理员要在提供浏览器的 MCP 系统上填写取密接口地址"
                "和密钥（systems set --secrets-url --secrets-key）",
            )
        raise BrowserSecretError(
            CONFIG, "这位 AI 员工没有被授权使用提供浏览器取密的系统，请联系管理员授权"
        )
    out: list[Endpoint] = []
    for row in usable:
        try:
            key = cipher.decrypt(str(row.browser_secrets_key_enc), secrets_key_aad(row.key))
        except DecryptError:
            raise BrowserSecretError(CONFIG, "取密接口的密钥解不开，请管理员重新设置") from None
        out.append(Endpoint(row, str(row.browser_secrets_url).rstrip("/"), key))
    return out


@dataclass(frozen=True)
class Caller:
    """以谁的身份调用：令牌按本人现签，记在本人与这位 AI 员工名下。"""

    issuance: catalog.Issuance
    user: User
    subject: str
    bot_id: Any
    task_id: int | None = None


async def _issue(session: AsyncSession, ep: Endpoint, caller: Caller) -> str:
    """现签本人令牌，签发记录当场提交：之后的请求被拒、调用方回滚也不丢这条记录。"""
    token = await catalog.issue_short_token(
        session,
        caller.issuance,
        ep.system,
        catalog.Operator(
            user=caller.user, subject=caller.subject, task_id=caller.task_id, bot_id=caller.bot_id
        ),
        ttl_seconds=TOKEN_TTL,
        purpose="browser_secret",
    )
    await session.commit()
    return token.value


def _client(url: httpx.URL) -> httpx.AsyncClient:
    transport = transport_factory(url)
    kwargs: dict[str, Any] = {"transport": transport} if transport is not None else {}
    return httpx.AsyncClient(
        follow_redirects=False, trust_env=False, timeout=TIMEOUT_SECONDS, **kwargs
    )


async def _call(
    method: str,
    ep: Endpoint,
    secret_id: str,
    issue: Callable[[], Awaitable[str]],
    suffix: str = "",
) -> Any:
    """调用一个接口，返回 `data`；失败抛 BrowserSecretError（说明里没有值和密钥）。"""
    url = httpx.URL(ep.base_url + PATH + secret_id + suffix)
    token = await issue()
    reissued = retried = False
    while True:
        try:
            async with _client(url) as client:
                response = await client.request(
                    method,
                    url,
                    headers={
                        "Authorization": f"Bearer {token}",
                        KEY_HEADER: ep.key,
                        "Accept": "application/json",
                    },
                )
        except httpx.HTTPError as exc:
            raise BrowserSecretError(
                UNAVAILABLE, f"连不上取密服务（{type(exc).__name__}）"
            ) from None
        status = response.status_code
        if status == 401 and not reissued:
            reissued = True
            token = await issue()
            continue
        if status == 503 and not retried:
            retried = True
            await asyncio.sleep(RETRY_DELAY)
            continue
        break
    if status in (404, 500):
        raise BrowserSecretError(
            GONE, "浏览器取到的密钥已失效（超过有效期、已经用过、不属于你或无法解密）"
        )
    if status in (401, 403):
        raise BrowserSecretError(CONFIG, f"取密服务拒绝了平台的请求（HTTP {status}），请联系管理员")
    if status != 200:
        raise BrowserSecretError(UNAVAILABLE, f"取密服务暂时不可用（HTTP {status}）")
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or body.get("code") not in (0, None):
        raise BrowserSecretError(UNAVAILABLE, "取密服务的响应格式不对")
    return body.get("data")


def _text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


@dataclass(frozen=True)
class Metadata:
    id: str
    owner: str
    agent: str
    device: str
    session_id: str
    origin: str
    label: str
    length: int
    possibly_exposed: bool
    expires_at: datetime

    def stored(self) -> dict[str, Any]:
        return {
            "browser_secret": self.id,
            "owner": self.owner,
            "agent": self.agent,
            "device": self.device,
            "session_id": self.session_id,
            "origin": self.origin,
            "label": self.label,
            "length": self.length,
            "possibly_exposed": self.possibly_exposed,
            "expires_at": self.expires_at.isoformat(),
        }


def _metadata(data: Any, secret_id: str) -> Metadata:
    if not isinstance(data, dict) or data.get("id") != secret_id:
        raise BrowserSecretError(UNAVAILABLE, "取密服务的响应格式不对")
    expires = _time(data.get("expires_at"))
    length = data.get("length")
    if expires is None or not isinstance(length, int) or isinstance(length, bool):
        raise BrowserSecretError(UNAVAILABLE, "取密服务的响应格式不对")
    return Metadata(
        id=secret_id,
        owner=str(data.get("owner") or ""),
        agent=_text(data.get("agent"), LABEL_MAX),
        device=_text(data.get("device"), LABEL_MAX),
        session_id=_text(data.get("session_id"), LABEL_MAX),
        origin=_text(data.get("origin"), ORIGIN_MAX),
        label=_text(data.get("label"), LABEL_MAX),
        length=length,
        possibly_exposed=data.get("possibly_exposed") is True,
        expires_at=expires,
    )


async def metadata(session: AsyncSession, ep: Endpoint, caller: Caller, secret_id: str) -> Metadata:
    data = await _call("GET", ep, secret_id, lambda: _issue(session, ep, caller))
    return _metadata(data, secret_id)


@dataclass(frozen=True)
class Redeemed:
    meta: Metadata
    value: str = dc_field(repr=False)


async def redeem(session: AsyncSession, ep: Endpoint, caller: Caller, secret_id: str) -> Redeemed:
    """兑换一次：成功后桥接服务那边的密文就删了，无论之后投递成败都不能再取。"""
    data = await _call("POST", ep, secret_id, lambda: _issue(session, ep, caller), "/redeem")
    meta = _metadata(data, secret_id)
    value = data.get("value") if isinstance(data, dict) else None
    if not isinstance(value, str) or not value:
        raise BrowserSecretError(UNAVAILABLE, "取密服务没有返回密钥")
    return Redeemed(meta, value)


async def discard(session: AsyncSession, ep: Endpoint, caller: Caller, secret_id: str) -> bool:
    """作废（尽力而为）：已经不在了也算作废成功。"""
    try:
        await _call("DELETE", ep, secret_id, lambda: _issue(session, ep, caller))
    except BrowserSecretError as exc:
        return exc.code == GONE
    return True
