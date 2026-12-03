"""读一篇群里的文档时用哪个身份：A 层应用身份（先证明本群看得到），B 层提问人放行。

A 层只靠「应用读得到」不够：应用读得到的还有共享给它所在其他群的文档、被单独加为文档应用
的文档。所以先查本群是不是协作者、或链接分享对本群成员是否开放，证明不了就不用应用身份读。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    BotAllowedUser,
    FeishuGroupAction,
    FeishuPersonalGrant,
    InboundEvent,
    Task,
)
from coreman.core.feishu_docs.links import Link
from coreman.core.feishu_docs.policy import DocsScope
from coreman.core.feishu_personal import endpoints, policy, service
from coreman.core.feishu_personal.service import PersonalError
from coreman.core.platforms.feishu import FeishuClient, FeishuError

# 应用身份只用这几个只读接口（与个人工具共用登记表里的路径与参数校验）。
APP_ENDPOINTS = frozenset(
    {
        "docx.raw",
        "wiki.node",
        "sheets.query",
        "sheets.read",
        "bitable.tables",
        "bitable.fields",
        "bitable.search",
        "bitable.dashboard_blocks",
        "bitable.dashboard_block",
        "bitable.dashboard_block_data",
    }
)
# 每种文档读正文/清单要用的接口：提问人的档位与权限要够得着才谈得上放行。
READ_ENDPOINTS: dict[str, tuple[str, ...]] = {
    "docx": ("docs.fetch",),
    "wiki": ("wiki.node", "docs.fetch"),
    "sheets": ("sheets.query", "sheets.read"),
    "base": ("bitable.tables", "bitable.search"),
}
SHARE_ENDPOINT = "drive.share"
_CHAT_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_ANYONE = frozenset({"anyone_readable", "anyone_editable"})
_TENANT = frozenset({"tenant_readable", "tenant_editable"})
RECENT_LINKS = timedelta(hours=24)
# 自己建的文档信多久：提意见、改稿常隔天或跨一个周末，24 小时不够；一周之后文档多半已经
# 被别人接着改过，不再当成「机器人自己的」，要改就请提问人贴链接（贴了仍可局部修改）。
OWN_DOCUMENTS = timedelta(days=7)


def app_client(cipher: Cipher, scope: DocsScope) -> FeishuClient:
    try:
        app_id, secret = policy.app_credentials(cipher, scope.bot)
    except ValueError:
        raise PersonalError("feishu_app_unavailable") from None
    return FeishuClient(app_id, secret)


class AppCall:
    """与个人工具的 `Call` 同一个调用约定，但以应用身份调用，只放行 `APP_ENDPOINTS`。"""

    def __init__(self, client: FeishuClient) -> None:
        self.client = client

    async def __call__(
        self,
        key: str,
        *,
        path: dict[str, str] | None = None,
        params: Any = None,
        json: Any = None,
    ) -> dict[str, Any]:
        if key not in APP_ENDPOINTS:
            raise PersonalError("invalid_tool_or_arguments")
        endpoint = endpoints.ENDPOINTS[key]
        try:
            built = endpoints.build(endpoint, **(path or {}))
        except ValueError:
            raise PersonalError("invalid_tool_or_arguments") from None
        kwargs: dict[str, Any] = {"params": params}
        if json is not None:
            kwargs["json"] = json
        try:
            body = await self.client.call(endpoint.method, "/open-apis" + built, **kwargs)
        except FeishuError as exc:
            raise PersonalError("app_read_failed", upstream_code=exc.code) from None
        data = body.get("data")
        return data if isinstance(data, dict) else {}


async def chat_can_see(client: FeishuClient, link: Link, chat_id: str) -> bool:
    """本群看得到这篇文档：本群是协作者，或链接分享对本群成员开放。查不了一律算看不到。"""
    if not _CHAT_ID.fullmatch(chat_id):
        return False
    base = f"/open-apis/drive/v1/permissions/{link.token}"
    params = {"type": link.permission_type}
    try:
        members = await client.call("GET", base + "/members", params=params)
        items = (members.get("data") or {}).get("items") or []
        if any(
            isinstance(item, dict)
            and item.get("member_type") == "openchat"
            and item.get("member_id") == chat_id
            for item in items
        ):
            return True
    except FeishuError:
        pass
    try:
        public = await client.call("GET", base + "/public", params=params)
    except FeishuError:
        return False
    setting = (public.get("data") or {}).get("permission_public") or {}
    entity = setting.get("link_share_entity") if isinstance(setting, dict) else None
    if entity in _ANYONE:
        return True
    if entity not in _TENANT:
        return False
    # 组织内可读：外部群里有组织外的人，他们打不开，不能替他们读。
    try:
        chat = await client.call("GET", f"/open-apis/im/v1/chats/{chat_id}")
    except FeishuError:
        return False
    return (chat.get("data") or {}).get("external") is False


def group_scope(cipher: Cipher, scope: DocsScope) -> policy.Scope:
    """群里发授权卡用的本人身份；身份字段来自已校验的原始事件。"""
    if scope.speaker_user_id is None:
        raise PersonalError("authorization_unavailable")
    raw = scope.event.payload.get("raw") or {}
    header, source = raw.get("header") or {}, raw.get("event") or {}
    tenant = header.get("tenant_key") or (source.get("operator") or {}).get("tenant_key")
    if not tenant:
        raise PersonalError("authorization_unavailable")
    try:
        app_id, _ = policy.app_credentials(cipher, scope.bot)
    except ValueError:
        raise PersonalError("feishu_app_unavailable") from None
    return policy.Scope(
        scope.task,
        scope.bot,
        scope.speaker_user_id,
        str(tenant),
        app_id,
        str(scope.event.sender_open_id),
        str(scope.event.sender_platform_user_id),
        scope.chat_id,
        scope.event,
    )


@dataclass(frozen=True)
class Requester:
    """连接过飞书的提问人：个人工具的 Scope 与他当前的档位、权限。"""

    scope: policy.Scope
    level: str
    granted: frozenset[str]

    def reaches(self, *keys: str) -> bool:
        return all(
            endpoints.denied(endpoints.ENDPOINTS[key], self.level, self.granted) is None
            for key in keys
        )


async def requester(session: AsyncSession, scope: DocsScope) -> Requester | None:
    """提问人连接过飞书、身份对得上、仍是本机器人的使用者时，返回他的个人授权。"""
    if scope.speaker_user_id is None:
        return None
    grant = await session.get(
        FeishuPersonalGrant, (scope.bot.id, scope.speaker_user_id), populate_existing=True
    )
    if (
        grant is None
        or grant.status != "connected"
        or not grant.token_enc
        or grant.platform_user_id != scope.event.sender_platform_user_id
        or grant.open_id != scope.event.sender_open_id
    ):
        return None
    allowed = list(
        await session.scalars(
            select(BotAllowedUser.user_id).where(BotAllowedUser.bot_id == scope.bot.id)
        )
    )
    if allowed and scope.speaker_user_id not in allowed:
        return None
    personal = policy.Scope(
        scope.task,
        scope.bot,
        scope.speaker_user_id,
        grant.tenant_key,
        grant.app_id,
        grant.open_id,
        grant.platform_user_id,
        scope.chat_id,
        scope.event,
    )
    granted = frozenset(grant.requested_scopes or []) & frozenset(grant.scopes or [])
    return Requester(personal, grant.authorization_level, granted)


async def allowed_tokens(
    session: AsyncSession, scope: DocsScope, now: datetime | None = None
) -> set[str]:
    """可以以提问人身份读取的文档：本群真人消息（含引用、合并转发）里出现过的链接。

    本条消息之外，再算上本群近 24 小时里真人发过的：用户常在后面一句才说「按文档改」。
    文档正文里出现的链接不算，免得被文档内容带着去读别的。
    """
    found = _tokens(scope.task.payload)
    since = (now or datetime.now(UTC)) - RECENT_LINKS
    rows = await session.scalars(
        select(Task.payload)
        .join(InboundEvent, InboundEvent.id == Task.inbound_event_id)
        .where(
            Task.bot_id == scope.bot.id,
            Task.payload.has_key("doc_links"),
            InboundEvent.bot_id == scope.bot.id,
            InboundEvent.chat_id == scope.chat_id,
            InboundEvent.received_at >= since,
        )
        .limit(200)
    )
    for payload in rows:
        found |= _tokens(payload)
    return found


async def own_documents(
    session: AsyncSession, scope: DocsScope, now: datetime | None = None
) -> set[str]:
    """本机器人近期在本群为这位提问人建成功的东西：读和改都算可信，不用他再贴链接。

    三样都要对上：同一个机器人、同一位提问人、同一个群。只认审计表里建成功的记录，
    模型自己报的 token 不算；别人建的、别的群里建的、过了时间窗的照旧。
    """
    if scope.speaker_user_id is None:
        return set()
    since = (now or datetime.now(UTC)) - OWN_DOCUMENTS
    rows = await session.scalars(
        select(FeishuGroupAction.target)
        .where(
            FeishuGroupAction.bot_id == scope.bot.id,
            FeishuGroupAction.user_id == scope.speaker_user_id,
            FeishuGroupAction.chat_id == scope.chat_id,
            FeishuGroupAction.category == "create",
            FeishuGroupAction.status == "succeeded",
            FeishuGroupAction.target.is_not(None),
            FeishuGroupAction.created_at >= since,
        )
        .limit(200)
    )
    return {str(item) for item in rows}


def _tokens(payload: dict[str, Any] | None) -> set[str]:
    raw = (payload or {}).get("doc_links")
    return {str(item) for item in raw} if isinstance(raw, list) else set()


@dataclass(frozen=True)
class AskerState:
    """提问人能不能以本人身份读：connected 时带上授权；其余给出具体原因。"""

    status: str
    requester: Requester | None = None


async def asker_state(session: AsyncSession, cipher: Cipher, scope: DocsScope) -> AskerState:
    """提问人的飞书授权现状。授权正在进行时顺手查一次结果，点完同意就能直接用。"""
    if scope.speaker_user_id is None:
        return AskerState("unknown_speaker")
    who = await requester(session, scope)
    if who is not None:
        return AskerState("connected", who)
    grant = await session.get(
        FeishuPersonalGrant, (scope.bot.id, scope.speaker_user_id), populate_existing=True
    )
    if grant is None or grant.platform_user_id != scope.event.sender_platform_user_id:
        return AskerState("not_connected")
    if grant.status != "pending":
        return AskerState("not_connected")
    personal = policy.Scope(
        scope.task,
        scope.bot,
        scope.speaker_user_id,
        grant.tenant_key,
        grant.app_id,
        grant.open_id,
        grant.platform_user_id,
        scope.chat_id,
        None,
    )
    try:
        await service.authorization_status(session, cipher, personal)
    except (PersonalError, ValueError):
        return AskerState("not_connected")
    who = await requester(session, scope)
    if who is not None:
        return AskerState("connected", who)
    still = await session.get(
        FeishuPersonalGrant, (scope.bot.id, scope.speaker_user_id), populate_existing=True
    )
    return AskerState(
        "authorization_pending" if still and still.status == "pending" else "not_connected"
    )
