"""调度员知识库的管理接口（ai_committee / platform_admin）：设置、运行记录、群与黑名单、条目与清除。

抽取和编译都在后台跑（scheduler 每天一次，或命令行立即运行），这里不触发运行。清除条目和把群
加进黑名单只改库：Wiki 里对应的内容由 scheduler 在几分钟内起清除回合去掉。
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, get_session, get_store
from coreman.api.errors import ApiError
from coreman.api.pagination import PageParams, paginate
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.audit import diff_dict, record_audit
from coreman.core.db.models import (
    KNOWLEDGE_ITEM_STATUSES,
    KNOWLEDGE_KINDS,
    KNOWLEDGE_SOURCES,
    Bot,
    KnowledgeChat,
    KnowledgeItem,
    KnowledgeRun,
    User,
)
from coreman.core.kb import chats, notify, runner
from coreman.core.settings_store import SettingsStore

_require_managers = require_roles("ai_committee", "platform_admin")
router = APIRouter(
    prefix="/api/admin/knowledge",
    tags=["knowledge"],
    dependencies=[Depends(verify_csrf), Depends(_require_managers)],
)
SETTING_FIELDS = (
    "enabled",
    "bot_key",
    "schedule",
    "quota",
    "review",
    "review_recipient_id",
    "sensitive_keywords",
)
PURGE_MAX = 200


class SettingsIn(BaseModel):
    bot_key: str | None = Field(None, min_length=1, max_length=64)
    enabled: bool | None = None
    hour: int | None = Field(None, ge=0, le=23)
    timezone: str | None = Field(None, min_length=1, max_length=64)
    quota_7d: int | None = Field(None, ge=1, le=100)
    quota_5h: int | None = Field(None, ge=1, le=100)
    review: Literal["daily", "weekly", "off"] | None = None
    review_only_me: bool | None = None
    sensitive_keywords: list[str] | None = Field(None, max_length=100)


class ChatIn(BaseModel):
    platform: Literal["feishu", "wecom"]
    chat_id: str = Field(min_length=1, max_length=200)


class PurgeIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=PURGE_MAX)


async def _overview(
    request: Request, session: AsyncSession, store: SettingsStore
) -> dict[str, Any]:
    data = await runner.status(request.app.state.session_factory, store)
    data["review_recipient_id"] = await store.get(notify.RECIPIENT_KEY)
    # 只有调度员能承接知识库。
    rows = await session.execute(
        select(Bot.bot_key, Bot.name)
        .where(Bot.kind == "standard", Bot.enabled, Bot.group_role == "dispatcher")
        .order_by(Bot.name)
    )
    data["candidates"] = [{"bot_key": key, "name": name} for key, name in rows.all()]
    return data


async def _audit(
    request: Request,
    session: AsyncSession,
    user: User,
    action: str,
    target: str,
    before: dict[str, Any],
    after: dict[str, Any],
) -> None:
    await record_audit(
        session,
        action=action,
        actor_id=user.id,
        actor_login=user.login_name,
        target_type="knowledge",
        target_id=target,
        diff=diff_dict(before, after),
        ip=client_ip(request),
    )
    await session.commit()


@router.get("")
async def overview(
    request: Request,
    session: AsyncSession = Depends(get_session),
    store: SettingsStore = Depends(get_store),
) -> dict[str, Any]:
    return {"code": 0, "data": await _overview(request, session, store)}


@router.put("/settings")
async def update_settings(
    body: SettingsIn,
    request: Request,
    user: User = Depends(_require_managers),
    session: AsyncSession = Depends(get_session),
    store: SettingsStore = Depends(get_store),
) -> dict[str, Any]:
    factory = request.app.state.session_factory
    if body.review_only_me is not None and user.role != "platform_admin":
        raise ApiError(403, 403, "只有平台管理员可以修改知识库通知收件人")
    before = await runner.status(factory, store)
    before["review_recipient_id"] = await store.get(notify.RECIPIENT_KEY)
    try:
        await runner.configure(
            factory,
            store,
            bot_key=body.bot_key,
            enabled=body.enabled,
            hour=body.hour,
            timezone=body.timezone,
            seven_day=body.quota_7d,
            five_hour=body.quota_5h,
            review=body.review,
            keywords=body.sensitive_keywords,
        )
    except runner.KnowledgeError as exc:
        raise ApiError(422, 422, str(exc)) from exc
    if body.review_only_me is not None:
        await store.set(
            notify.RECIPIENT_KEY, str(user.id) if body.review_only_me else None, updated_by=user.id
        )
    data = await _overview(request, session, store)
    await _audit(
        request,
        session,
        user,
        "knowledge.settings.update",
        "settings",
        {key: before[key] for key in SETTING_FIELDS},
        {key: data[key] for key in SETTING_FIELDS},
    )
    return {"code": 0, "data": data}


def _run_out(row: KnowledgeRun) -> dict[str, Any]:
    return {
        "id": row.id,
        "mode": row.mode,
        "status": row.status,
        "provider": row.provider,
        "model": row.model,
        "batches": row.batches,
        "failed_batches": row.failed_batches,
        "extracted": row.extracted,
        "dropped": row.dropped,
        "compiled": row.compiled,
        "detail": row.detail,
        "summary": row.summary,
        "error": row.error,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
    }


@router.get("/runs")
async def list_runs(
    params: PageParams = Depends(), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    page = await paginate(session, select(KnowledgeRun).order_by(KnowledgeRun.id.desc()), params)
    return {"code": 0, "data": {**page, "items": [_run_out(row) for row in page["items"]]}}


def _chat_out(row: KnowledgeChat) -> dict[str, Any]:
    return {
        "platform": row.platform,
        "chat_id": row.chat_id,
        "name": row.name,
        "state": runner.chat_state(row),
        "checked_at": row.checked_at,
        "scan_from": row.scan_from,
        "excluded_at": row.excluded_at,
    }


@router.get("/chats")
async def list_chats(
    state: Literal["scanning", "skipped", "manual"] | None = None,
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    stmt = select(KnowledgeChat).order_by(KnowledgeChat.name, KnowledgeChat.chat_id)
    if state == "manual":
        stmt = stmt.where(KnowledgeChat.manual)
    elif state == "skipped":
        stmt = stmt.where(KnowledgeChat.manual.is_(False), KnowledgeChat.skip_reason.is_not(None))
    elif state == "scanning":
        stmt = stmt.where(KnowledgeChat.manual.is_(False), KnowledgeChat.skip_reason.is_(None))
    page = await paginate(session, stmt, params)
    return {"code": 0, "data": {**page, "items": [_chat_out(row) for row in page["items"]]}}


@router.post("/chats/exclude")
async def exclude_chat(
    body: ChatIn,
    request: Request,
    user: User = Depends(_require_managers),
    session: AsyncSession = Depends(get_session),
    store: SettingsStore = Depends(get_store),
) -> dict[str, Any]:
    purged = await runner.exclude_chat(
        request.app.state.session_factory, store, body.platform, body.chat_id, actor_id=user.id
    )
    target = chats.key(body.platform, body.chat_id)
    await _audit(
        request,
        session,
        user,
        "knowledge.chat.exclude",
        target,
        {"manual": False},
        {"manual": True, "purged_items": purged},
    )
    return {"code": 0, "data": {"purged_items": purged}}


@router.post("/chats/include")
async def include_chat(
    body: ChatIn,
    request: Request,
    user: User = Depends(_require_managers),
    session: AsyncSession = Depends(get_session),
    store: SettingsStore = Depends(get_store),
) -> dict[str, Any]:
    done = await runner.include_chat(
        request.app.state.session_factory, store, body.platform, body.chat_id
    )
    if not done:
        raise ApiError(404, 404, "这个群不在黑名单里")
    target = chats.key(body.platform, body.chat_id)
    await _audit(
        request,
        session,
        user,
        "knowledge.chat.include",
        target,
        {"manual": True},
        {"manual": False},
    )
    return {"code": 0, "data": None}


def _item_out(row: KnowledgeItem) -> dict[str, Any]:
    return {
        "id": row.id,
        "kind": row.kind,
        "topic": row.topic,
        "text": row.text,
        "occurred_on": row.occurred_on,
        "confidence": row.confidence,
        "source_kind": row.source_kind,
        "source_ref": row.source_ref,
        "status": row.status,
        "dropped_reason": row.dropped_reason,
        "compiled_at": row.compiled_at,
        "created_at": row.created_at,
    }


@router.get("/items")
async def list_items(
    source_kind: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    q: str | None = None,
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    for value, allowed in (
        (source_kind, KNOWLEDGE_SOURCES),
        (kind, KNOWLEDGE_KINDS),
        (status, KNOWLEDGE_ITEM_STATUSES),
    ):
        if value is not None and value not in allowed:
            raise ApiError(422, 422, "筛选条件无效")
    stmt = select(KnowledgeItem).order_by(KnowledgeItem.id.desc())
    if source_kind:
        stmt = stmt.where(KnowledgeItem.source_kind == source_kind)
    if kind:
        stmt = stmt.where(KnowledgeItem.kind == kind)
    if status:
        stmt = stmt.where(KnowledgeItem.status == status)
    if q and (needle := q.strip()):
        number = needle.upper().removeprefix("K-")
        if number.isdigit():
            stmt = stmt.where(KnowledgeItem.id == int(number))
        else:
            stmt = stmt.where(
                KnowledgeItem.topic.contains(needle, autoescape=True)
                | KnowledgeItem.text.contains(needle, autoescape=True)
            )
    page = await paginate(session, stmt, params)
    return {"code": 0, "data": {**page, "items": [_item_out(row) for row in page["items"]]}}


@router.post("/items/purge")
async def purge_items(
    body: PurgeIn,
    request: Request,
    user: User = Depends(_require_managers),
    session: AsyncSession = Depends(get_session),
    store: SettingsStore = Depends(get_store),
) -> dict[str, Any]:
    ids = sorted(set(body.ids))
    purged = await runner.purge_items(request.app.state.session_factory, store, ids)
    await _audit(
        request,
        session,
        user,
        "knowledge.item.purge",
        ",".join(f"K-{value}" for value in ids[:20]),
        {},
        {"requested": len(ids), "purged_items": purged},
    )
    return {"code": 0, "data": {"purged_items": purged}}
