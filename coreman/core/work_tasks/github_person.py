"""用研发本人的 GitHub 令牌调 GitHub：平台以点同意的人的身份合并 PR、触发发布时用（见 `ship`）。

令牌是本人存在个人凭证里的 `GITHUB_PERSONAL_TOKEN`：只在要用时解密，只放在请求头里，不进日志、
不写进任务经过。同一个人可能存了几条（绑给不同的 AI 员工），一条没有权限就换下一条。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.crypto import Cipher, DecryptError
from coreman.core.db.models import CredentialBinding, PersonalCredential
from coreman.core.logging import get_logger
from coreman.core.personal_credentials.policy import value_aad
from coreman.core.work_tasks import github_token
from coreman.core.work_tasks.github_token import Token as ReadToken

log = get_logger(__name__)

KEY = "GITHUB_PERSONAL_TOKEN"
API = "https://api.github.com"
TIMEOUT = 20.0


class Refused(Exception):
    """GitHub 不让这个令牌做这件事（失效、没有权限、看不到仓库）：换一条令牌或请本人处理。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class Unavailable(Exception):
    """GitHub 暂时用不了（连不上、限流、服务端出错）：过一会儿再试。

    `unsent`：请求肯定没生效（连接没建起来、被限流挡下）；为假的不知道 GitHub 收没收到。
    """

    def __init__(self, message: str = "", *, unsent: bool = False) -> None:
        super().__init__(message)
        self.unsent = unsent


@dataclass(frozen=True)
class Token:
    value: str = field(repr=False)
    # 这条令牌最近一次填写或绑定的时间：等他补令牌时，比提醒他的时间新才算补了。
    at: datetime


def _mine(user_id: uuid.UUID) -> Any:
    return (
        select(PersonalCredential, CredentialBinding)
        .outerjoin(
            CredentialBinding,
            (CredentialBinding.credential_id == PersonalCredential.id)
            & (CredentialBinding.env_key == KEY),
        )
        .where(
            PersonalCredential.user_id == user_id,
            or_(PersonalCredential.env_key == KEY, CredentialBinding.id.is_not(None)),
        )
        .execution_options(populate_existing=True)
    )


async def has_token(session: AsyncSession, user_id: uuid.UUID) -> bool:
    return (await session.execute(_mine(user_id).limit(1))).first() is not None


async def newest(session: AsyncSession, user_id: uuid.UUID) -> datetime | None:
    """他最近一次填写或绑定令牌的时间，没存过是空；算法和 `Token.at` 一样，不解密。"""
    return max(
        (
            max(credential.updated_at, binding.updated_at) if binding else credential.updated_at
            for credential, binding in (await session.execute(_mine(user_id))).all()
        ),
        default=None,
    )


async def tokens(
    session: AsyncSession, cipher: Cipher, user_id: uuid.UUID, bot_id: uuid.UUID | None
) -> list[Token]:
    """他存的令牌：绑给 `bot_id`（发卡的调度员）的排最前，其余新的在前。"""
    found: dict[uuid.UUID, tuple[PersonalCredential, bool, datetime]] = {}
    for credential, binding in (await session.execute(_mine(user_id))).all():
        _, here, at = found.get(credential.id, (credential, False, credential.updated_at))
        if binding is not None:
            here = here or binding.bot_id == bot_id
            at = max(at, binding.updated_at)
        found[credential.id] = (credential, here, at)
    out: dict[str, Token] = {}
    for credential, _, at in sorted(found.values(), key=lambda f: (f[1], f[2]), reverse=True):
        try:
            value = cipher.decrypt(credential.value_enc, value_aad(credential.id, user_id))
        except DecryptError:
            log.warning("github_person_token_unreadable")
            continue
        out.setdefault(value, Token(value, at))
    return list(out.values())


def _limited(response: httpx.Response) -> bool:
    """403 是限流还是真没权限。"""
    return (
        response.headers.get("x-ratelimit-remaining") == "0"
        or "retry-after" in response.headers
        or "rate limit" in response.text.lower()
    )


async def request(
    http: httpx.AsyncClient, token: str, method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[int, Any]:
    """调一次 GitHub 接口，返回（状态码, 内容）。失效、没权限、看不到（401、403、404）抛 `Refused`，
    连不上、限流、服务端出错抛 `Unavailable`；其余状态交给调用方看。"""
    try:
        response = await http.request(
            method,
            f"{API}{path}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json=body,
        )
    except httpx.HTTPError as exc:
        unsent = isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout)
        raise Unavailable(type(exc).__name__, unsent=unsent) from None
    status = response.status_code
    if status >= 500 or status == 429 or (status == 403 and _limited(response)):
        raise Unavailable(f"HTTP {status}", unsent=status < 500)
    try:
        data = response.json() if response.content else None
    except ValueError:
        data = None
    if status in (401, 403, 404):
        message = data.get("message") if isinstance(data, dict) else ""
        log.info(
            "github_person_refused",
            status=status,
            method=method,
            path=path.partition("?")[0],
            # 细粒度令牌缺权限时，GitHub 在这个响应头里写明要哪一项（如 contents=write）。
            needs=response.headers.get("x-accepted-github-permissions"),
        )
        raise Refused(status, str(message or f"HTTP {status}"))
    return status, data


class Person:
    """一个人的几条令牌：每次先用上次成功的那条，被拒就换下一条，都不行才抛 `Refused`。

    `reader` 是平台自己的只读令牌：他的令牌读不到时用它读，不用来写。
    """

    def __init__(self, http: httpx.AsyncClient, values: list[str], reader: ReadToken | None = None):
        self._http = http
        self._values = list(values)
        self._reader = reader
        # 用他的令牌写成过：这条令牌有权限。
        self.wrote = False
        # 他的令牌各是因为什么被拒的（最近一次的状态码）。
        self._refused: dict[str, int] = {}

    @property
    def armed(self) -> bool:
        return bool(self._values)

    @property
    def expired(self) -> bool:
        """他存的令牌都失效了（401）：对哪个仓库都用不了，不是缺某个仓库的权限。"""
        return self.armed and all(self._refused.get(value) == 401 for value in self._values)

    async def _try(
        self, values: list[str], method: str, path: str, body: dict[str, Any] | None
    ) -> tuple[int, Any]:
        refused: Refused | None = None
        for value in values:
            try:
                out = await request(self._http, value, method, path, body)
            except Refused as exc:
                refused = refused or exc
                self._refused[value] = exc.status
                continue
            self._refused.pop(value, None)
            if value in self._values and value != self._values[0]:
                self._values.remove(value)
                self._values.insert(0, value)
            return out
        raise refused or Refused(0, "没有可用的令牌")

    async def get(self, path: str) -> Any:
        """读：返回内容；都读不到抛 `Refused`。"""
        try:
            return (await self._try(list(self._values), "GET", path, None))[1]
        except Refused as refused:
            try:
                reader = await github_token.value(self._reader, path)
            except github_token.Unavailable as exc:
                raise Unavailable(str(exc), unsent=True) from None
            if not reader:
                raise
            try:
                return (await request(self._http, reader, "GET", path))[1]
            except Refused as exc:
                if exc.status == 401:
                    github_token.forget(self._reader, path)
                # 他自己有令牌的，说他的为什么不行。
                raise (refused if self._values else exc) from None

    async def call(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int, Any]:
        out = await self._try(list(self._values), method, path, body)
        self.wrote = self.wrote or method != "GET"
        return out

    async def logins(self) -> list[str]:
        """几条令牌各是哪个 GitHub 账号；失效的跳过，都失效抛 `Refused`。"""
        found: list[str] = []
        refused: Refused | None = None
        for value in self._values:
            try:
                _, me = await request(self._http, value, "GET", "/user")
            except Refused as exc:
                refused = exc
                continue
            found.append(str((me or {}).get("login") or ""))
        if not found:
            raise refused or Refused(0, "没有可用的令牌")
        return list(dict.fromkeys(found))
