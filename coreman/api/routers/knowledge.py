"""调度员知识库的管理接口（ai_committee / platform_admin）：页面、设置、运行记录、群与黑名单、
条目与清除。

抽取和编译都在后台跑（scheduler 每天一次，或命令行立即运行），这里不触发运行。清除条目和把群
加进黑名单只改库：Wiki 里对应的内容由 scheduler 在几分钟内起清除回合去掉。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import ColumnElement, func, select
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
    KNOWLEDGE_TOPICS,
    KNOWLEDGE_VISIBILITIES,
    Bot,
    KnowledgeChat,
    KnowledgeCitation,
    KnowledgeFeedback,
    KnowledgeItem,
    KnowledgePage,
    KnowledgeQuery,
    KnowledgeRun,
    KnowledgeStatement,
    User,
)
from coreman.core.kb import access, chats, editions, notify, pages, runner
from coreman.core.kb import tools as kb_tools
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
    "readers",
    "shadow",
)
PURGE_MAX = 200
# 搜索结果里每页最多带几句命中的原文，每句最多多长。
SNIPPETS = 3
SNIPPET_CHARS = 200
USAGE_ROWS = 20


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
    readers: Literal["off", "selected", "all"] | None = None
    reader_bots: list[str] | None = Field(None, max_length=500)
    reader_topics: list[str] | None = Field(None, max_length=20)
    members_can_browse: bool | None = None
    shadow: bool | None = None


class ChatIn(BaseModel):
    platform: Literal["feishu", "wecom"]
    chat_id: str = Field(min_length=1, max_length=200)


class VisibilityIn(BaseModel):
    hidden: bool


class FeedbackIn(BaseModel):
    status: Literal["open", "resolved", "dismissed"]


class PurgeIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=PURGE_MAX)


async def _overview(
    request: Request, session: AsyncSession, store: SettingsStore
) -> dict[str, Any]:
    data = await runner.status(request.app.state.session_factory, store)
    data["review_recipient_id"] = await store.get(notify.RECIPIENT_KEY)
    rows = (
        await session.execute(
            select(Bot.bot_key, Bot.name, Bot.group_role)
            .where(Bot.kind == "standard", Bot.enabled)
            .order_by(Bot.name)
        )
    ).all()
    data["reader_candidates"] = [{"bot_key": key, "name": name} for key, name, _ in rows]
    # 只有调度员能承接知识库。
    data["candidates"] = [
        {"bot_key": key, "name": name} for key, name, role in rows if role == "dispatcher"
    ]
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
    before["shadow"] = before["platform"]["shadow"]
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
            readers=body.readers,
            reader_bots=body.reader_bots,
            reader_topics=body.reader_topics,
            members_can_browse=body.members_can_browse,
            shadow=body.shadow,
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
        {key: {**data, **data["platform"]}[key] for key in SETTING_FIELDS},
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


def _page_out(row: KnowledgePage, settled: bool) -> dict[str, Any]:
    return {
        "id": row.id,
        "path": row.path,
        "title": row.title,
        "summary": row.summary if settled else "",
        "topic": row.topic,
        "visibility": row.visibility,
        "held_for": row.held_for,
        "mentions": row.mentions,
        "updated_at": row.updated_at,
    }


async def _settled(session: AsyncSession, page_ids: list[int]) -> set[int]:
    rows = await session.execute(
        select(KnowledgePage.id).where(KnowledgePage.id.in_(page_ids), pages.settled())
    )
    return set(rows.scalars())


async def _statement_counts(
    session: AsyncSession, page_ids: list[int]
) -> dict[int, dict[str, int]]:
    shown = ("current", "unconfirmed", "superseded")
    counts = {page_id: dict.fromkeys(shown, 0) for page_id in page_ids}
    for page_id, status, count in (
        await session.execute(
            select(KnowledgeStatement.page_id, KnowledgeStatement.status, func.count())
            .where(
                KnowledgeStatement.page_id.in_(page_ids),
                KnowledgeStatement.status.in_(shown),
                pages.readable(),
            )
            .group_by(KnowledgeStatement.page_id, KnowledgeStatement.status)
        )
    ).all():
        counts[page_id][status] = count
    return counts


@router.get("/pages")
async def list_pages(
    topic: str | None = None,
    visibility: str | None = None,
    edition: Literal["live", "shadow"] = "live",
    q: str | None = None,
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """知识库的页面。`q` 找标题、说明和正文，也可以是条目编号。"""
    for value, allowed in ((topic, KNOWLEDGE_TOPICS), (visibility, KNOWLEDGE_VISIBILITIES)):
        if value is not None and value not in allowed:
            raise ApiError(422, 422, "筛选条件无效")
    stmt = (
        select(KnowledgePage)
        .where(KnowledgePage.edition == edition, KnowledgePage.merged_into.is_(None))
        .order_by(KnowledgePage.topic, KnowledgePage.path)
    )
    if topic:
        stmt = stmt.where(KnowledgePage.topic == topic)
    if visibility:
        stmt = stmt.where(KnowledgePage.visibility == visibility)
    hit: ColumnElement[bool] | None = None
    if q and (needle := q.strip()):
        number = needle.upper().removeprefix("K-")
        if number.isdigit() and int(number) < 2**63:
            hit = KnowledgeStatement.id.in_(
                select(KnowledgeCitation.statement_id).where(
                    KnowledgeCitation.item_id == int(number)
                )
            )
        else:
            hit = KnowledgeStatement.text.icontains(needle, autoescape=True)
        within = KnowledgePage.id.in_(
            select(KnowledgeStatement.page_id).where(hit, pages.readable())
        )
        stmt = stmt.where(
            within
            | KnowledgePage.title.icontains(needle, autoescape=True)
            | (KnowledgePage.summary.icontains(needle, autoescape=True) & pages.settled())
        )
    page = await paginate(session, stmt, params)
    ids = [row.id for row in page["items"]]
    counts = await _statement_counts(session, ids)
    settled = await _settled(session, ids)
    snippets: dict[int, list[str]] = {page_id: [] for page_id in ids}
    if hit is not None:
        rows = await session.execute(
            select(KnowledgeStatement.page_id, KnowledgeStatement.text)
            .where(KnowledgeStatement.page_id.in_(ids), hit, pages.readable())
            .order_by(KnowledgeStatement.page_id, KnowledgeStatement.position)
        )
        for page_id, text in rows.all():
            if len(snippets[page_id]) < SNIPPETS:
                snippets[page_id].append(pages.plain(text)[:SNIPPET_CHARS])
    items = [
        {
            **_page_out(row, row.id in settled),
            "counts": counts[row.id],
            "snippets": snippets[row.id],
        }
        for row in page["items"]
    ]
    return {"code": 0, "data": {**page, "items": items}}


async def _page_detail(session: AsyncSession, row: KnowledgePage) -> dict[str, Any]:
    statements = (
        await session.execute(
            select(KnowledgeStatement)
            .where(KnowledgeStatement.page_id == row.id, pages.readable())
            .order_by(KnowledgeStatement.position)
        )
    ).scalars()
    rows = [item for item in statements if item.text]
    return {
        **_page_out(row, row.id in await _settled(session, [row.id])),
        "counts": (await _statement_counts(session, [row.id]))[row.id],
        "content": pages.show(rows),
        "version": row.version,
        "editable": row.edition == "live"
        and await editions.source_of(session) == editions.PLATFORM,
        # 撤下的也给：管理员可以放回来。
        "statements": [
            {
                "id": item.id,
                "section": " / ".join(editions.headings(item.section)),
                "text": pages.plain(item.text),
                "status": item.status,
                "origin": item.origin,
                "disputes": item.disputes,
                "table": item.text.lstrip().startswith("|"),
            }
            for item in rows
        ],
    }


# 页面之间用路径互相链接，所以按路径取，不用编号。
@router.get("/page")
async def get_page(
    path: str,
    edition: Literal["live", "shadow"] = "live",
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    async def find(wanted: str) -> KnowledgePage | None:
        rows = await session.execute(
            select(KnowledgePage).where(
                KnowledgePage.path == wanted, KnowledgePage.edition == edition
            )
        )
        return rows.scalar_one_or_none()

    row = await find(path)
    if row is not None and row.merged_into:
        row = await find(row.merged_into)
    if row is None:
        raise ApiError(404, 404, "知识库里没有这一页")
    return {"code": 0, "data": await _page_detail(session, row)}


@router.post("/pages/{page_id}/visibility")
async def set_page_visibility(
    page_id: int,
    body: VisibilityIn,
    request: Request,
    user: User = Depends(_require_managers),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """隐藏一页，或看过之后放开。只记在库里，不改 Wiki，之后的同步也不会改回去。"""
    # 和正在进行的整理互斥：等模型时隐藏的页，内容不能再被搬走。
    await editions.lock(session)
    row = (
        await session.execute(
            select(KnowledgePage)
            .where(KnowledgePage.id == page_id, KnowledgePage.edition == "live")
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise ApiError(404, 404, "知识库里没有这一页")
    before = row.visibility
    row.visibility = "hidden" if body.hidden else "released"
    if not body.hidden:
        # 放开就是整页都看过了：正文里已有的敏感词也不再挡，之后新出现的照样挡。
        row.held_for = list(dict.fromkeys([*row.held_for, *row.mentions]))
    row.version += 1
    await editions.share_visibility(session, row, (await access.policy(session)).keywords)
    data = await _page_detail(session, row)
    await _audit(
        request,
        session,
        user,
        "knowledge.page.visibility",
        row.path,
        {"visibility": before},
        {"visibility": row.visibility},
    )
    return {"code": 0, "data": data}


@router.get("/feedback")
async def list_feedback(
    status: Literal["open", "resolved", "dismissed"] | None = None,
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """AI 员工和成员报的错、报的缺。"""
    stmt = select(KnowledgeFeedback).order_by(KnowledgeFeedback.id.desc())
    if status:
        stmt = stmt.where(KnowledgeFeedback.status == status)
    page = await paginate(session, stmt, params)
    return {"code": 0, "data": {**page, "items": await _feedback_out(session, page["items"])}}


async def _feedback_out(
    session: AsyncSession, rows: list[KnowledgeFeedback]
) -> list[dict[str, Any]]:
    bots = {
        key: name
        for key, name in (
            await session.execute(
                select(Bot.id, Bot.name).where(Bot.id.in_({row.bot_id for row in rows}))
            )
        ).all()
    }
    people = {
        key: name
        for key, name in (
            await session.execute(
                select(User.id, User.display_name).where(
                    User.id.in_({value for row in rows for value in (row.user_id, row.handled_by)})
                )
            )
        ).all()
    }
    return [
        {
            "id": row.id,
            "bot": bots.get(row.bot_id) if row.bot_id else None,
            "user": people.get(row.user_id) if row.user_id else None,
            "target": row.target,
            "page": row.page,
            "quote": pages.plain(row.quote),
            "problem": row.problem,
            "evidence": row.evidence,
            "status": row.status,
            "handled_by": people.get(row.handled_by) if row.handled_by else None,
            "handled_at": row.handled_at,
            "created_at": row.created_at,
        }
        for row in rows
    ]


@router.post("/feedback/{feedback_id}")
async def handle_feedback(
    feedback_id: int,
    body: FeedbackIn,
    request: Request,
    user: User = Depends(_require_managers),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """把一条反馈记为处理过了、不用处理，或重新打开。"""
    row = await session.get(KnowledgeFeedback, feedback_id, with_for_update=True)
    if row is None:
        raise ApiError(404, 404, "没有这条反馈")
    before = row.status
    row.status = body.status
    row.handled_by, row.handled_at = (
        (None, None) if body.status == "open" else (user.id, datetime.now(UTC))
    )
    await _audit(
        request,
        session,
        user,
        "knowledge.feedback.handle",
        str(row.id),
        {"status": before},
        {"status": row.status},
    )
    return {"code": 0, "data": (await _feedback_out(session, [row]))[0]}


@router.get("/usage")
async def usage(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """近 30 天 AI 员工查了多少次、查到没有、打开没有，以及最常查不到的说法。"""
    missed = func.cardinality(KnowledgeQuery.pages) == 0
    opened = func.cardinality(KnowledgeQuery.opened) > 0
    total, tasks, empty, read = (
        await session.execute(
            select(
                func.count(),
                func.count(func.distinct(KnowledgeQuery.task_id)),
                func.count().filter(missed),
                func.count().filter(opened),
            )
        )
    ).one()
    bots = await session.execute(
        select(Bot.name, func.count())
        .join(KnowledgeQuery, KnowledgeQuery.bot_id == Bot.id)
        .group_by(Bot.name)
        .order_by(func.count().desc(), Bot.name)
        .limit(USAGE_ROWS)
    )
    queries = await session.execute(
        select(KnowledgeQuery.query, func.count())
        .where(missed, KnowledgeQuery.query != kb_tools.HIDDEN)
        .group_by(KnowledgeQuery.query)
        .order_by(func.count().desc(), func.max(KnowledgeQuery.id).desc())
        .limit(USAGE_ROWS)
    )
    return {
        "code": 0,
        "data": {
            "searches": total,
            "tasks": tasks,
            "missed": empty,
            "opened": read,
            "bots": [{"name": name, "count": count} for name, count in bots.all()],
            "missed_queries": [{"query": text, "count": count} for text, count in queries.all()],
        },
    }
