"""平台统一授权的 MCP 技能（账号池）：令牌由平台保存、续期，员工经平台代理调用远程 MCP。

逐员工授权的 OAuth MCP 技能把令牌留在员工所在节点的 CLI 里，换运行时就要重新授权，也不能设为
全局技能。打开账号池后：

- 授权：借一台节点上的 Claude Code 在临时配置目录里登录（Figma 等服务只接受登记过的 MCP
  客户端，平台自己注册不了），令牌和那次的客户端登记交回平台加密保存，节点上不留。
  续期会让旧 access token 立即失效，所以一个账号的令牌只能有平台这一个持有者。
- 调用：每一轮由平台把代理地址挂给员工（借业务系统 MCP 的通用挂载 `COREMAN_SYSTEM_MCPS`），
  每次工具调用挑当天用得最少的账号；被限流就让这个账号歇一会儿，换下一个账号重试。
  池里的账号要能看到同一批文件（同一个组织），调用才能随意换账号。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, BotSkill, Skill, SkillMcpAccount, SkillMcpPool
from coreman.core.knowledge import installation as installs
from coreman.core.logging import get_logger
from coreman.core.public_address import public_http
from coreman.core.relay.safe_transport import PublicTransport
from coreman.core.relay.sse import split_lines
from coreman.core.timeutils import utcnow
from coreman.core.write_outcome import NOT_SENT, answered_for_sure

log = get_logger(__name__)

CREDENTIALS_AAD = "skill_mcp_account.credentials.v1"
CAPABILITY_AAD = "skill_mcp_pool.capability.v1"
LOGIN_AAD = "skill_mcp_pool.login.v1"
API_PATH = "/api/runtime/skill-mcp/"
MOUNT_PREFIX = "skill_"
# 本轮挂载的有效期：要盖住后台阶段（Claude 后台子任务最长可跑数小时）。
CAPABILITY_TTL = 12 * 3600
LOGIN_TTL = 600
PROTOCOL_VERSION = "2025-06-18"
TIMEOUT = 120.0
# 截图等结果是内嵌的图片，放宽到 32 MB。
MAX_RESPONSE = 32 * 1024 * 1024
# 离过期不到这么久就先续期；Figma 的 access token 有效 90 天。
REFRESH_MARGIN = timedelta(days=7)
# 被限流：服务端给了 Retry-After 就按它；没给时先歇一分钟（多半是每分钟上限），
# 刚歇过又被限流按当天额度用完处理，歇一小时再试。
SHORT_COOLDOWN = timedelta(minutes=1)
LONG_COOLDOWN = timedelta(hours=1)
REPEAT_WINDOW = timedelta(minutes=15)
TOOLS_CACHE_SECONDS = 600
# 冷却会影响整个账号。只匹配明确的限流或用量耗尽提示，不能凭 exceeded 单词判断。
USAGE_LIMIT = r"(?:quota|rate ?limit|(?:tool call|request|usage) limit)"
RATE_LIMIT_TEXT = re.compile(
    r"\b(?:too many requests|rate ?limited|ratelimitexceeded)\b"
    r"|^(?:api )?rate ?limit[.!]?$"
    rf"|\b{USAGE_LIMIT} (?:has been |is )?(?:exceeded|reached|exhausted|used up)\b"
    rf"|\b(?:exceeded|reached|exhausted|hit) (?:your |the )?"
    rf"(?:daily |monthly |per minute )?(?:figma )?(?:mcp |api )?{USAGE_LIMIT}\b"
)
# 只提取固定诊断词，避免把上游回显的参数和凭据带入日志。
LIMIT_HINTS = re.compile(
    r"\b(?:daily|monthly|per minute|per day|per month|quota|too many requests|"
    r"rate limit|execution time|timeout|size limit|token limit|plan|seat|exceeded)\b",
    re.I,
)
ERROR_MAX = 500

# 测试替换成 httpx.MockTransport。
transport_factory: Any = PublicTransport


class PoolError(Exception):
    """写给人看的原因。"""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=transport_factory(), follow_redirects=False, trust_env=False, timeout=TIMEOUT
    )


# ---- 账号池开关 ----


async def pooled(session: AsyncSession, skill_id: uuid.UUID) -> bool:
    return await session.get(SkillMcpPool, skill_id) is not None


async def pooled_ids(session: AsyncSession) -> set[uuid.UUID]:
    return set(await session.scalars(select(SkillMcpPool.skill_id)))


def poolable(skill: Skill) -> str | None:
    """能否打开账号池：只有需要 OAuth 的远程 MCP 技能。"""
    if skill.deleted_at is not None:
        return "技能不存在"
    if skill.install_type != "mcp" or not skill.mcp_oauth:
        return "只有需要 OAuth 授权的远程 MCP 技能能用账号池"
    return None


def upstream_url(cipher: Cipher, skill: Skill) -> str:
    if not skill.mcp_config_enc:
        raise PoolError("技能没有 MCP 配置")
    config = json.loads(cipher.decrypt(skill.mcp_config_enc, installs.MCP_AAD))
    url = str(config.get("url") or "")
    parsed = urlsplit(url)
    if config.get("type") not in ("http", "sse") or parsed.scheme != "https" or not parsed.hostname:
        raise PoolError("只有 HTTPS 远程 MCP 服务能用账号池")
    return url


def _origin(config: dict[str, Any]) -> tuple[str, str]:
    parsed = urlsplit(str(config.get("url") or ""))
    return parsed.scheme, parsed.netloc.lower()


async def retire_if_moved(
    session: AsyncSession, cipher: Cipher, skill: Skill, config: dict[str, Any] | None
) -> None:
    """技能的 MCP 配置要换成 `config`：服务换了主机时，池里的账号全部标为失效、要重新授权。

    令牌是原来那个服务签发的，不能发给新地址。关掉账号池并不删账号，所以没开着也要处理。
    调用方随后写入新配置，同一事务提交。
    """
    if not skill.mcp_config_enc:
        return
    old = json.loads(cipher.decrypt(skill.mcp_config_enc, installs.MCP_AAD))
    if config is not None and _origin(old) == _origin(config):
        return
    await session.execute(
        update(SkillMcpAccount)
        .where(SkillMcpAccount.skill_id == skill.id, SkillMcpAccount.status == "active")
        .values(status="invalid", last_error="MCP 服务地址变了，请移除后重新授权")
    )


# ---- 每轮挂载 ----


def mount_key(skill: Skill) -> str:
    """挂载名：驱动挂成 `system_<key>`，令牌放 `BOT_TOKEN_<KEY>`，只能是字母数字下划线。"""
    name = re.sub(r"[^a-z0-9]+", "_", skill.name.lower()).strip("_")[:40]
    return MOUNT_PREFIX + (name or skill.id.hex[:12])


def mount_keys(skills: list[Skill]) -> list[tuple[str, Skill]]:
    """各技能的挂载名。换下划线、截断后重名的（a-b 与 a_b），后面的带上技能标识区分。"""
    out: dict[str, Skill] = {}
    for skill in skills:
        key = mount_key(skill)
        if key in out:
            key = f"{key[: len(MOUNT_PREFIX) + 27]}_{skill.id.hex[:12]}"
        out[key] = skill
    return list(out.items())


def issue_capability(cipher: Cipher, *, bot_id: uuid.UUID, skill_id: uuid.UUID) -> str:
    claims = {"bot": str(bot_id), "skill": str(skill_id), "exp": time.time() + CAPABILITY_TTL}
    return cipher.encrypt(json.dumps(claims), CAPABILITY_AAD)


def read_capability(cipher: Cipher, token: str) -> tuple[uuid.UUID, uuid.UUID]:
    data = json.loads(cipher.decrypt(token, CAPABILITY_AAD))
    if not isinstance(data, dict) or data["exp"] <= time.time():
        raise ValueError("expired_capability")
    return uuid.UUID(str(data["bot"])), uuid.UUID(str(data["skill"]))


async def mounted_skills(session: AsyncSession, bot_id: uuid.UUID) -> list[Skill]:
    """这位员工装好的、开了账号池的技能。"""
    return list(
        await session.scalars(
            select(Skill)
            .join(BotSkill, BotSkill.skill_id == Skill.id)
            .join(SkillMcpPool, SkillMcpPool.skill_id == Skill.id)
            .where(
                BotSkill.bot_id == bot_id,
                BotSkill.status == "installed",
                Skill.enabled.is_(True),
                Skill.deleted_at.is_(None),
                Skill.install_type == "mcp",
            )
            .order_by(Skill.name)
        )
    )


async def mount(
    session: AsyncSession,
    env: dict[str, str],
    *,
    cipher: Cipher,
    bot: Bot,
    public_base_url: str,
    mcp_supported: bool,
) -> None:
    """把员工装的账号池技能挂进这一轮；平台地址是公网 http 时不挂（见 work_tools）。"""
    if not mcp_supported or public_http(public_base_url):
        return
    skills = await mounted_skills(session, bot.id)
    if not skills:
        return
    from coreman.core.auth.system_access import MCP_MOUNTS_ENV, token_env_var

    keyed = mount_keys(skills)
    keys = {key for key, _ in keyed}
    mounts = [
        m
        for m in json.loads(env.get(MCP_MOUNTS_ENV) or "[]")
        if isinstance(m, dict) and m.get("key") not in keys
    ]
    base = public_base_url.rstrip("/") + API_PATH
    for key, skill in keyed:
        mounts.append({"key": key, "url": f"{base}{skill.id}", "platform": True})
        env[token_env_var(key)] = issue_capability(cipher, bot_id=bot.id, skill_id=skill.id)
    env[MCP_MOUNTS_ENV] = json.dumps(mounts)


async def caller_scope(
    session: AsyncSession, cipher: Cipher, token: str, skill_id: uuid.UUID
) -> tuple[Bot, Skill]:
    """代理调用的身份：挂载令牌对得上这个技能，员工启用、技能仍装着、账号池仍开着。"""
    bot_id, granted = read_capability(cipher, token)
    if granted != skill_id:
        raise ValueError("skill_mismatch")
    bot = await session.get(Bot, bot_id)
    skill = await session.get(Skill, skill_id)
    row = await session.get(BotSkill, (bot_id, skill_id))
    if bot is None or not bot.enabled or skill is None or not skill.enabled:
        raise ValueError("unavailable")
    if bot.kind == "assistant":
        raise ValueError("unavailable")
    if skill.deleted_at is not None or row is None or row.status != "installed":
        raise ValueError("not_installed")
    if not await pooled(session, skill_id):
        raise ValueError("not_pooled")
    return bot, skill


# ---- 授权 ----


def seal_login(
    cipher: Cipher,
    *,
    relay_id: uuid.UUID,
    node_session: str,
    skill_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> str:
    claims = {
        "relay": str(relay_id),
        "session": node_session,
        "skill": str(skill_id),
        "actor": str(actor_id),
        "exp": time.time() + LOGIN_TTL,
    }
    return cipher.encrypt(json.dumps(claims), LOGIN_AAD)


def open_login(cipher: Cipher, token: str) -> dict[str, Any]:
    try:
        data = json.loads(cipher.decrypt(token, LOGIN_AAD))
    except (ValueError, TypeError):
        raise PoolError("授权已过期，请重新开始") from None
    if not isinstance(data, dict) or data.get("exp", 0) <= time.time():
        raise PoolError("授权已过期，请重新开始")
    return data


async def discover_token_endpoint(issuer: str, mcp_url: str) -> str:
    """按 RFC 8414 与 OpenID Connect Discovery 找令牌端点。

    CLI 没记下发行者时按 MCP 地址的受保护资源元数据找。
    """
    async with client() as http:
        if not issuer:
            parsed = urlsplit(mcp_url)
            resource = await _json(
                http, f"{parsed.scheme}://{parsed.netloc}/.well-known/oauth-protected-resource"
            )
            servers = resource.get("authorization_servers") or []
            issuer = str(servers[0]) if servers else ""
        parsed = urlsplit(issuer)
        if parsed.scheme != "https" or not parsed.hostname:
            raise PoolError("找不到这个服务的授权服务器")
        root, path = f"https://{parsed.netloc}", parsed.path.rstrip("/")
        urls = [
            f"{root}/.well-known/oauth-authorization-server{path}",
            f"{root}/.well-known/openid-configuration{path}",
        ]
        if path:
            # OpenID Connect Discovery 的写法：发行者的路径在前。
            urls.append(f"{root}{path}/.well-known/openid-configuration")
        for url in urls:
            try:
                endpoint = str((await _json(http, url)).get("token_endpoint") or "")
            except PoolError:
                continue
            if urlsplit(endpoint).scheme == "https":
                return endpoint
    raise PoolError("找不到授权服务器的令牌端点，平台无法续期")


async def _json(http: httpx.AsyncClient, url: str) -> dict[str, Any]:
    try:
        response = await http.get(url, headers={"Accept": "application/json"})
    except httpx.HTTPError:
        raise PoolError("连不上授权服务器") from None
    if response.status_code != 200:
        raise PoolError("授权服务器元数据不可用")
    try:
        data = response.json()
    except ValueError:
        raise PoolError("授权服务器元数据不可用") from None
    if not isinstance(data, dict):
        raise PoolError("授权服务器元数据不可用")
    return data


def credentials_from_node(raw: Any, token_endpoint: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise PoolError("节点没有交回授权结果")
    keys = ("client_id", "client_secret", "access_token", "refresh_token")
    if not all(isinstance(raw.get(key), str) and raw[key] for key in keys):
        raise PoolError("授权结果不完整，平台无法自行续期")
    expires = raw.get("expires_at")
    return {
        **{key: raw[key] for key in keys},
        "expires_at": float(expires) if isinstance(expires, (int, float)) else None,
        "token_endpoint": token_endpoint,
    }


def seal(cipher: Cipher, credentials: dict[str, Any]) -> str:
    return cipher.encrypt(json.dumps(credentials), CREDENTIALS_AAD)


def unseal(cipher: Cipher, account: SkillMcpAccount) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(cipher.decrypt(account.credentials_enc, CREDENTIALS_AAD))
    return data


# ---- 续期 ----


def expiring(credentials: dict[str, Any], now: datetime) -> bool:
    expires = credentials.get("expires_at")
    return isinstance(expires, (int, float)) and expires - now.timestamp() < (
        REFRESH_MARGIN.total_seconds()
    )


async def request_refresh(credentials: dict[str, Any]) -> dict[str, Any]:
    """拿 refresh token 换新令牌；被拒（授权已撤销）抛 PoolError，连不上抛 httpx 错误。"""
    form = {
        "grant_type": "refresh_token",
        "refresh_token": credentials["refresh_token"],
        "client_id": credentials["client_id"],
        "client_secret": credentials["client_secret"],
    }
    async with client() as http:
        response = await http.post(
            credentials["token_endpoint"], data=form, headers={"Accept": "application/json"}
        )
    if response.status_code in (400, 401, 403):
        raise PoolError("续期被拒绝，授权可能已撤销或过期，请重新授权")
    if response.status_code != 200:
        raise httpx.HTTPError(f"token endpoint HTTP {response.status_code}")
    data = response.json()
    if not isinstance(data, dict) or not isinstance(data.get("access_token"), str):
        raise httpx.HTTPError("token endpoint returned no access token")
    expires_in = data.get("expires_in")
    return {
        **credentials,
        "access_token": data["access_token"],
        # 不轮换 refresh token 的服务（如 Figma）回应里不带它，沿用原来的。
        "refresh_token": data.get("refresh_token") or credentials["refresh_token"],
        "expires_at": time.time() + float(expires_in)
        if isinstance(expires_in, (int, float))
        else None,
    }


async def refreshed_token(
    session: AsyncSession, cipher: Cipher, account_id: uuid.UUID, *, stale: str | None
) -> str | None:
    """账号当前可用的 access token；快过期或 `stale`（刚被拒的那个）仍是当前令牌时先续期。

    锁住账号行再续期：续期会让旧令牌立即失效，几个请求同时续期会互相作废。
    续期被拒就把账号标为失效，返回 None。
    """
    account = await session.get(SkillMcpAccount, account_id, with_for_update=True)
    if account is None or account.status != "active":
        await session.commit()
        return None
    credentials = unseal(cipher, account)
    now = utcnow()
    if credentials["access_token"] != stale and not expiring(credentials, now):
        await session.commit()
        return str(credentials["access_token"])
    try:
        credentials = await request_refresh(credentials)
    except PoolError as exc:
        account.status, account.last_error = "invalid", exc.reason
        await session.commit()
        log.warning("skill_mcp_account_invalid", account_id=str(account_id))
        return None
    except (httpx.HTTPError, ValueError) as exc:
        # 暂时连不上：令牌还没过期就先用旧的，下次再续。
        account.last_error = f"续期失败：{type(exc).__name__}"[:ERROR_MAX]
        await session.commit()
        expires = credentials.get("expires_at")
        if credentials["access_token"] != stale and (
            not isinstance(expires, (int, float)) or expires > now.timestamp()
        ):
            return str(credentials["access_token"])
        return None
    account.credentials_enc = seal(cipher, credentials)
    account.last_error = None
    await session.commit()
    return str(credentials["access_token"])


# ---- 代理调用 ----


@dataclass
class _Upstream:
    token: str
    session_id: str | None
    version: str


# 每个账号在上游的会话：握手一次反复用，令牌换了或上游说会话没了再握手。
# 只在进程内，丢了也只是多握一次手。
_sessions: dict[uuid.UUID, _Upstream] = {}
_tools: dict[uuid.UUID, tuple[float, dict[str, Any]]] = {}


class _Limited(Exception):
    def __init__(self, method: str, response: httpx.Response, signal: str, text: str) -> None:
        self.method = method
        self.status = response.status_code
        self.signal = signal
        self.hints = list(dict.fromkeys(LIMIT_HINTS.findall(text[:4096].lower())))
        self.retry_after = _retry_after(response)


class _Unauthorized(Exception):
    pass


class _Unconfirmed(Exception):
    """写请求已经发出，不知道有没有生效。"""


def _reply(response: httpx.Response, want: Any) -> dict[str, Any]:
    kind = response.headers.get("content-type", "")
    candidates: list[Any] = []
    if kind.startswith("text/event-stream"):
        for line in split_lines(response.text):
            if line.startswith("data:"):
                try:
                    candidates.append(json.loads(line[5:].strip()))
                except ValueError:
                    continue
    else:
        try:
            body = response.json()
        except ValueError:
            raise PoolError("MCP 服务返回的不是 JSON") from None
        candidates = body if isinstance(body, list) else [body]
    for item in candidates:
        if (
            isinstance(item, dict)
            and item.get("id") == want
            and ("result" in item or "error" in item)
        ):
            return item
    raise PoolError("MCP 服务没有返回结果")


def _retry_after(response: httpx.Response) -> float | None:
    try:
        return max(0.0, float(response.headers.get("retry-after", "")))
    except ValueError:
        return None


async def _post(
    http: httpx.AsyncClient, url: str, upstream: _Upstream, body: dict[str, Any]
) -> httpx.Response:
    headers = {
        "Authorization": f"Bearer {upstream.token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": upstream.version,
    }
    if upstream.session_id:
        headers["Mcp-Session-Id"] = upstream.session_id
    response = await http.post(url, headers=headers, json=body)
    if len(response.content) > MAX_RESPONSE:
        raise PoolError("MCP 服务返回的内容过大")
    if response.status_code == 401:
        raise _Unauthorized()
    if response.status_code == 429:
        raise _Limited(
            body["method"], response, "http_429", response.content[:4096].decode(errors="replace")
        )
    return response


async def _handshake(http: httpx.AsyncClient, url: str, token: str) -> _Upstream:
    upstream = _Upstream(token, None, PROTOCOL_VERSION)
    hello = await _post(
        http,
        url,
        upstream,
        {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "coreman", "version": "1"},
            },
        },
    )
    if hello.status_code >= 400:
        raise PoolError(f"MCP 服务握手失败（HTTP {hello.status_code}）")
    greeting = _reply(hello, 0)
    if "error" in greeting:
        raise PoolError("MCP 服务握手失败")
    upstream.version = str(
        (greeting.get("result") or {}).get("protocolVersion") or PROTOCOL_VERSION
    )
    upstream.session_id = hello.headers.get("mcp-session-id")
    await _post(http, url, upstream, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    return upstream


async def _request(
    http: httpx.AsyncClient,
    url: str,
    account_id: uuid.UUID,
    token: str,
    body: dict[str, Any],
    *,
    approved: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """用这个账号发一个请求；上游会话过期就重新握手一次。"""
    for attempt in range(2):
        upstream = _sessions.get(account_id)
        if upstream is None or upstream.token != token or attempt:
            upstream = await _handshake(http, url, token)
            _sessions[account_id] = upstream
        if approved is not None:
            from coreman.core.systems_catalog import mcp_client

            # 续期或限流换账号后也按这次真正使用的连接重新核验，不使用目录缓存。
            check = await _post(
                http,
                url,
                upstream,
                {"jsonrpc": "2.0", "method": "tools/list", "id": -1, "params": {}},
            )
            if check.status_code in (400, 404) and upstream.session_id and not attempt:
                _sessions.pop(account_id, None)
                continue
            if check.status_code >= 400 or approved["name"] != body["params"]["name"]:
                raise PoolError("工具清单不可用")
            mcp_client.verify_tool(_reply(check, -1).get("result") or {}, approved)
            if approved["access"] == "write":
                return await _write_once(http, url, upstream, body)
        response = await _post(http, url, upstream, body)
        if response.status_code in (400, 404) and upstream.session_id and not attempt:
            _sessions.pop(account_id, None)
            continue
        if response.status_code >= 400:
            raise PoolError(f"MCP 服务出错（HTTP {response.status_code}）")
        reply = _reply(response, body["id"])
        result = reply.get("result")
        if body["method"] == "tools/call" and isinstance(result, dict):
            _check_limit(response, result)
        return reply
    raise PoolError("MCP 服务会话失效")


async def _write_once(
    http: httpx.AsyncClient, url: str, upstream: _Upstream, body: dict[str, Any]
) -> dict[str, Any]:
    """发一次批准过的写请求，不重发；发出去之后没拿到能看懂的结果时抛 `_Unconfirmed`。"""
    try:
        response = await _post(http, url, upstream, body)
    except NOT_SENT:
        raise
    except (httpx.HTTPError, PoolError) as exc:
        raise _Unconfirmed() from exc
    if response.status_code >= 400:
        if not answered_for_sure(response.status_code):
            raise _Unconfirmed()
        raise PoolError(f"MCP 服务出错（HTTP {response.status_code}）")
    try:
        reply = _reply(response, body["id"])
    except PoolError as exc:
        raise _Unconfirmed() from exc
    result = reply.get("result")
    if isinstance(result, dict):
        _check_limit(response, result)
    elif "error" not in reply:
        raise _Unconfirmed()
    return reply


async def candidates(session: AsyncSession, skill_id: uuid.UUID) -> list[uuid.UUID]:
    """可用的账号，当天用得少的在前。"""
    now = utcnow()
    today = now.date()
    rows = list(
        await session.scalars(
            select(SkillMcpAccount).where(
                SkillMcpAccount.skill_id == skill_id,
                SkillMcpAccount.enabled.is_(True),
                SkillMcpAccount.status == "active",
            )
        )
    )
    ready = [r for r in rows if r.cooldown_until is None or r.cooldown_until <= now]
    ready.sort(
        key=lambda r: (
            r.usage_count if r.usage_day == today else 0,
            r.last_used_at or datetime.min.replace(tzinfo=now.tzinfo),
        )
    )
    return [r.id for r in ready]


async def _note_used(session: AsyncSession, account_id: uuid.UUID) -> None:
    account = await session.get(SkillMcpAccount, account_id, with_for_update=True)
    if account is not None:
        now = utcnow()
        if account.usage_day != now.date():
            account.usage_day, account.usage_count = now.date(), 0
        account.usage_count += 1
        account.last_used_at = now
    await session.commit()


async def _note_limited(
    session: AsyncSession, account_id: uuid.UUID, limit: _Limited, skill: str, tool: str | None
) -> None:
    account = await session.get(
        SkillMcpAccount, account_id, with_for_update=True, populate_existing=True
    )
    if account is not None:
        now = utcnow()
        if limit.status == 429 and limit.retry_after is not None:
            policy = "retry_after"
            pause = timedelta(seconds=min(limit.retry_after, 86400))
        elif account.cooldown_until is not None and now - account.cooldown_until < REPEAT_WINDOW:
            policy = "repeat"
            pause = LONG_COOLDOWN
        else:
            policy = "default"
            pause = SHORT_COOLDOWN
        account.cooldown_until = now + pause
        if not account.last_limited_at or account.last_limited_at.date() != now.date():
            account.limited_count = 0
        account.limited_count += 1
        account.last_limited_at = now
        seconds = pause.total_seconds()
        source = "HTTP 429" if limit.status == 429 else f"MCP 错误匹配 {limit.signal}"
        target = tool if tool and limit.method == "tools/call" else limit.method
        account.last_error = f"{target} · {source} · 冷却 {seconds:g} 秒"[:ERROR_MAX]
        await session.commit()
        log.warning(
            "skill_mcp_pool_limited",
            skill=skill,
            account_id=str(account_id),
            tool=tool,
            method=limit.method,
            http_status=limit.status,
            signal=limit.signal,
            error_hints=limit.hints,
            retry_after_seconds=limit.retry_after,
            cooldown_policy=policy,
            cooldown_seconds=seconds,
            cooldown_until=(now + pause).isoformat(),
        )
    else:
        await session.commit()


async def _note_error(session: AsyncSession, account_id: uuid.UUID, reason: str) -> None:
    account = await session.get(SkillMcpAccount, account_id, with_for_update=True)
    if account is not None:
        account.last_error = reason[:ERROR_MAX]
    await session.commit()


def _check_limit(response: httpx.Response, result: dict[str, Any]) -> None:
    if not result.get("isError"):
        return
    text = " ".join(
        str(item.get("text") or "")
        for item in result.get("content") or []
        if isinstance(item, dict)
    )
    normalized = re.sub(r"[\s_-]+", " ", text.strip().lower())
    match = RATE_LIMIT_TEXT.search(normalized)
    if match:
        phrase = match.group()
        if phrase == "too many requests":
            signal = phrase
        elif "rate" in phrase:
            signal = "rate limit"
        else:
            signal = "quota"
        raise _Limited("tools/call", response, signal, text)


def _exhausted(name: str) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": f"{name} 账号池里暂时没有可用的账号（都被限流、额度用完或授权失效）。"
                "请稍后再试，或请管理员在技能目录的账号池里查看账号状态、补充账号。",
            }
        ],
        "isError": True,
    }


async def call(
    session: AsyncSession,
    cipher: Cipher,
    skill: Skill,
    rid: Any,
    method: str,
    params: dict[str, Any],
    *,
    approved: dict[str, Any] | None = None,
    fresh: bool = False,
) -> dict[str, Any]:
    """经账号池转发一个请求（tools/list 或 tools/call），返回上游的 JSON-RPC 回应。"""
    url = upstream_url(cipher, skill)
    if method == "tools/list" and not fresh:
        cached = _tools.get(skill.id)
        if cached and time.monotonic() - cached[0] < TOOLS_CACHE_SECONDS:
            return {"jsonrpc": "2.0", "id": rid, "result": cached[1]}
    single_attempt = approved is not None and approved["access"] == "write"
    order = await candidates(session, skill.id)
    await session.commit()
    body = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
    async with client() as http:
        for account_id in order:
            token = await refreshed_token(session, cipher, account_id, stale=None)
            if token is None:
                continue
            try:
                try:
                    reply = await _request(http, url, account_id, token, body, approved=approved)
                except _Unauthorized:
                    if single_attempt:
                        raise
                    token = await refreshed_token(session, cipher, account_id, stale=token)
                    if token is None:
                        continue
                    reply = await _request(http, url, account_id, token, body, approved=approved)
            except _Limited as exc:
                await _note_limited(session, account_id, exc, skill.name, params.get("name"))
                if single_attempt:
                    return _unconfirmed(rid)
                continue
            except _Unauthorized:
                await _note_error(session, account_id, "令牌被拒绝")
                if single_attempt:
                    return _unconfirmed(rid)
                continue
            except _Unconfirmed as exc:
                cause = type(exc.__cause__).__name__ if exc.__cause__ else "结果不完整"
                await _note_error(session, account_id, f"写入结果未确认（{cause}）")
                return _unconfirmed(rid)
            except PoolError as exc:
                await _note_error(session, account_id, exc.reason)
                return _error(rid, exc.reason)
            except httpx.HTTPError as exc:
                reason = f"连不上 MCP 服务（{type(exc).__name__}）"
                await _note_error(session, account_id, reason)
                return _error(rid, reason)
            result = reply.get("result")
            if method == "tools/call":
                await _note_used(session, account_id)
                log.info(
                    "skill_mcp_pool_call",
                    skill=skill.name,
                    account_id=str(account_id),
                    tool=params.get("name"),
                    is_error=bool(isinstance(result, dict) and result.get("isError")),
                )
            elif isinstance(result, dict):
                _tools[skill.id] = (time.monotonic(), result)
            return reply
    if method == "tools/call":
        return {"jsonrpc": "2.0", "id": rid, "result": _exhausted(skill.name)}
    return _error(rid, "账号池里没有可用的账号")


def _error(rid: Any, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": message}}


def _unconfirmed(rid: Any) -> dict[str, Any]:
    reply = _error(rid, "写入结果未确认，不自动重试")
    reply["error"]["data"] = {"maybe_sent": True}
    return reply


def maybe_sent(reply: dict[str, Any]) -> bool:
    """这次写入的结果是不是未知（见 `_unconfirmed`）。"""
    data = (reply.get("error") or {}).get("data")
    return isinstance(data, dict) and data.get("maybe_sent") is True


async def verify(url: str, credentials: dict[str, Any]) -> None:
    """新授权的账号先试一次握手和工具列表，确认平台拿着这份令牌能用。"""
    async with client() as http:
        try:
            upstream = await _handshake(http, url, credentials["access_token"])
            response = await _post(
                http, url, upstream, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
        except (_Unauthorized, _Limited):
            raise PoolError("新令牌调用 MCP 服务被拒绝") from None
        except httpx.HTTPError:
            raise PoolError("连不上 MCP 服务") from None
        if response.status_code >= 400 or "error" in _reply(response, 1):
            raise PoolError("新令牌调用 MCP 服务失败")


def reset_cache() -> None:
    """测试用：清掉进程内的上游会话与工具列表缓存。"""
    _sessions.clear()
    _tools.clear()
