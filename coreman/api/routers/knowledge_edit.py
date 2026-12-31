"""平台保管知识库之后，管理员在网页上改内容（ai_committee / platform_admin）：换正本、改句、确认、
撤下、合并页面、看历史和撤销，以及「待处理」一处看全。

正本还在工作目录里时只能看，不能改：改了也会被下一次同步盖掉。每次改动都记历史，写的时候核对页面
没有被别人改过。
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from coreman.api.deps import client_ip, get_session, get_store
from coreman.api.errors import ApiError
from coreman.api.pagination import PageParams, paginate
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.audit import record_audit
from coreman.core.db.models import (
    KnowledgeFeedback,
    KnowledgePage,
    KnowledgeRevision,
    KnowledgeRun,
    KnowledgeStatement,
    User,
)
from coreman.core.kb import access, changes, editions, filters, pages, runner
from coreman.core.settings_store import SettingsStore

_require_managers = require_roles("ai_committee", "platform_admin")
router = APIRouter(
    prefix="/api/admin/knowledge",
    tags=["knowledge"],
    dependencies=[Depends(verify_csrf), Depends(_require_managers)],
)
READ_ONLY = "正本还在承接员工的工作目录里，这里不能改；先切换到平台保管"
CHANGED = "这一页刚被改过，刷新后再试"
# 能撤销的改动；挪动、并页牵涉别的页，不能只退这一处。
UNDOABLE = frozenset(
    {
        "add",
        "cite",
        "revise",
        "supersede",
        "withdraw",
        "doubt",
        "affirm",
        "lose",
        "regain",
        "retire",
        "merge",
        "edit",
        "confirm",
        "restore",
        "undo",
    }
)


class SourceIn(BaseModel):
    to: Literal["platform", "workspace"]


class StatementIn(BaseModel):
    version: int
    section: str = Field("", max_length=80)
    text: str = Field(min_length=1, max_length=2_000)


class ChangeIn(BaseModel):
    """`edit` 换掉原文；`confirm` 确认它是对的；`withdraw` 撤下；`restore` 把撤下的、
    被取代的放回来。"""

    version: int
    action: Literal["edit", "confirm", "withdraw", "restore"]
    text: str | None = Field(None, min_length=1, max_length=2_000)
    reason: str = Field("", max_length=200)


class PageIn(BaseModel):
    version: int
    title: str | None = Field(None, min_length=1, max_length=80)
    summary: str | None = Field(None, max_length=pages.SUMMARY_CHARS)
    merge_into: str | None = Field(None, max_length=300)


@router.post("/source")
async def switch_source(
    body: SourceIn,
    request: Request,
    user: User = Depends(_require_managers),
    session: AsyncSession = Depends(get_session),
    store: SettingsStore = Depends(get_store),
) -> dict[str, Any]:
    """换正本。切到平台后旧的一份留 30 天，之内可以退回。"""
    factory = request.app.state.session_factory
    try:
        await runner.switch_source(factory, store, body.to, datetime.now(UTC))
    except runner.KnowledgeError as exc:
        raise ApiError(409, 409, str(exc)) from exc
    await _audit(request, session, user, "knowledge.source.switch", body.to, {})
    await session.commit()
    return {"code": 0, "data": (await runner.status(factory, store))["platform"]}


async def _audit(
    request: Request,
    session: AsyncSession,
    user: User,
    action: str,
    target: str,
    detail: dict[str, Any],
) -> None:
    await record_audit(
        session,
        action=action,
        actor_id=user.id,
        actor_login=user.login_name,
        target_type="knowledge",
        target_id=target,
        diff=detail,
        ip=client_ip(request),
    )


async def _editor(session: AsyncSession, user: User) -> editions.Editor:
    """锁上，确认正本在平台，读出来准备改。"""
    await editions.lock(session)
    if await editions.source_of(session) != editions.PLATFORM:
        raise ApiError(409, 409, READ_ONLY)
    return editions.Editor(
        session,
        await editions.load(session, editions.LIVE),
        await editions.names(session),
        datetime.now(UTC).date(),
        (await access.policy(session)).keywords,
        user_id=user.id,
    )


def _page(editor: editions.Editor, page_id: int, version: int) -> KnowledgePage:
    page = next((row for row in editor.book.pages.values() if row.id == page_id), None)
    if page is None:
        raise ApiError(404, 404, "知识库里没有这一页")
    if page.version != version:
        raise ApiError(409, 409, CHANGED)
    return page


def _text(raw: str) -> str:
    """人写的一句：一行，不带来源编号，过一遍规则过滤。"""
    try:
        return changes.sentence(raw)
    except editions.EditError as exc:
        raise ApiError(422, 422, str(exc).replace("text", "这句话")) from exc


def _clean(raw: str, what: str) -> str:
    text = " ".join(raw.split())
    if rule := filters.hit(text):
        raise ApiError(422, 422, f"{what}里有{rule}，去掉后再保存")
    return text


@router.post("/pages/{page_id}/statements")
async def add_statement(
    page_id: int,
    body: StatementIn,
    request: Request,
    user: User = Depends(_require_managers),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """在一页里写一句。人写的句，编译不会改它。"""
    editor = await _editor(session, user)
    page = _page(editor, page_id, body.version)
    section = _clean(body.section, "小节名")
    row = await editor.add(page, section, _text(body.text), [], origin="human")
    await editor.finish()
    await _audit(request, session, user, "knowledge.statement.add", f"S-{row.id}", {})
    await session.commit()
    return {"code": 0, "data": {"id": row.id, "version": page.version}}


@router.patch("/statements/{statement_id}")
async def change_statement(
    statement_id: int,
    body: ChangeIn,
    request: Request,
    user: User = Depends(_require_managers),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    editor = await _editor(session, user)
    row = editor.book.statements.get(statement_id)
    if row is None:
        raise ApiError(404, 404, "知识库里没有这一句")
    page = _page(editor, row.page_id, body.version)
    if not pages.plain(row.text):
        raise ApiError(409, 409, "这一句的内容已经清除，不能再改")
    reason = _clean(body.reason, "原因")
    human = {"origin": "human", "changed_on": editor.today, "disputes": None, "lost_on": None}
    if body.action == "edit":
        if body.text is None:
            raise ApiError(422, 422, "写上改好的这句话")
        table = row.text.lstrip().startswith("|")
        if table:
            raise ApiError(422, 422, "表格不能按句改：撤下它，再把要留的行写成句子")
        await editor.revise(
            row, _text(body.text), [], action="edit", reason=reason, status="current", **human
        )
    elif body.action == "confirm":
        # 和它冲突的那句由管理员自己决定撤不撤，这里不替人选。
        editor.change(row, "confirm", reason, status="current", **human)
    elif body.action == "withdraw":
        editor.withdraw(row, reason)
    else:
        editor.change(row, "restore", reason, status="current", superseded_by=None, **human)
    await editor.finish()
    await _audit(request, session, user, f"knowledge.statement.{body.action}", f"S-{row.id}", {})
    await session.commit()
    return {"code": 0, "data": {"id": row.id, "version": page.version}}


@router.patch("/pages/{page_id}")
async def change_page(
    page_id: int,
    body: PageIn,
    request: Request,
    user: User = Depends(_require_managers),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """改标题、说明，或把整页并进另一页。"""
    editor = await _editor(session, user)
    page = _page(editor, page_id, body.version)
    title = _clean(body.title, "标题") if body.title is not None else None
    summary = _clean(body.summary, "说明") if body.summary is not None else None
    editor.describe(page, title=title, summary=summary)
    into = page
    if body.merge_into:
        found = editor.book.pages.get(body.merge_into)
        if found is None or found is page:
            raise ApiError(422, 422, "要并进的页不存在")
        if editor.book.open(found) and not editor.book.open(page):
            raise ApiError(409, 409, "这一页隐藏着或还没放开，并过去内容就公开了；先放开它")
        editor.merge_page(page, found, "管理员合并")
        into = found
    await editor.finish()
    await _audit(request, session, user, "knowledge.page.edit", page.path, {"into": into.path})
    await session.commit()
    return {"code": 0, "data": {"path": into.path, "version": into.version}}


def _revision_out(row: KnowledgeRevision, who: str | None) -> dict[str, Any]:
    def text(side: dict[str, Any] | None) -> str | None:
        return pages.plain(str(side["text"])) if side and side.get("text") else None

    return {
        "id": row.id,
        "page": row.page,
        "statement": f"S-{row.statement_id}" if row.statement_id else None,
        "action": row.action,
        "before": text(row.before),
        "after": text(row.after),
        "reason": row.reason,
        "user": who,
        "run_id": row.run_id,
        "undoable": row.statement_id is not None
        and row.action in UNDOABLE
        and row.after is not None,
        "created_at": row.created_at,
    }


@router.get("/revisions")
async def list_revisions(
    path: str | None = None,
    edition: Literal["live", "shadow"] = "live",
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """改动历史，新的在前。`path` 不给就看全部。"""
    stmt = (
        select(KnowledgeRevision)
        .where(KnowledgeRevision.edition == edition)
        .order_by(KnowledgeRevision.id.desc())
    )
    if path:
        stmt = stmt.where(KnowledgeRevision.page == path)
    found = await paginate(session, stmt, params)
    rows: list[KnowledgeRevision] = found["items"]
    names = await _names(session, rows)
    return {
        "code": 0,
        "data": {
            **found,
            "items": [_revision_out(row, names.get(row.user_id)) for row in rows],
        },
    }


async def _names(session: AsyncSession, rows: list[KnowledgeRevision]) -> dict[Any, str]:
    found = await session.execute(
        select(User.id, User.display_name).where(User.id.in_({row.user_id for row in rows}))
    )
    return {user_id: name for user_id, name in found.all()}


@router.post("/revisions/{revision_id}/undo")
async def undo(
    revision_id: int,
    request: Request,
    user: User = Depends(_require_managers),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """把一句退回到某次改动之前。之后又改过的不能退：先退后面的。"""
    editor = await _editor(session, user)
    found = await session.get(KnowledgeRevision, revision_id)
    if found is None or found.edition != editions.LIVE:
        raise ApiError(404, 404, "没有这条改动")
    row = editor.book.statements.get(found.statement_id or 0)
    if row is None or found.after is None or found.action not in UNDOABLE:
        raise ApiError(409, 409, "这处改动不能撤销")
    # 整理页面时会换小节，不算改过内容。
    now, then = editions.snapshot(row), dict(found.after)
    if {**now, "section": ""} != {**then, "section": ""}:
        raise ApiError(409, 409, "这句话之后又改过，先撤销后面的改动")
    if found.before is None:
        editor.withdraw(row, "撤销新增")
    else:
        try:
            await editor.undo(row, found.action, found.before)
        except editions.EditError as exc:
            raise ApiError(409, 409, str(exc)) from exc
    await editor.finish()
    await _audit(request, session, user, "knowledge.revision.undo", str(found.id), {})
    await session.commit()
    return {"code": 0, "data": {"id": row.id}}


@router.get("/todo")
async def todo(
    params: PageParams = Depends(), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """等管理员定的：待确认的句（不同说法的带上原来那句），以及反馈、扣下的页各有多少。"""
    other = aliased(KnowledgeStatement)
    stmt = (
        select(KnowledgeStatement)
        .join(KnowledgePage, KnowledgePage.id == KnowledgeStatement.page_id)
        .where(
            KnowledgePage.edition == editions.LIVE,
            KnowledgeStatement.status == "unconfirmed",
            KnowledgeStatement.lost_on.is_(None),
            pages.readable(),
        )
        # 和现行说法冲突的最要紧。
        .order_by(KnowledgeStatement.disputes.is_(None), KnowledgeStatement.id.desc())
    )
    found = await paginate(session, stmt, params)
    rows: list[KnowledgeStatement] = found["items"]
    where = {
        page.id: page
        for page in (
            await session.execute(
                select(KnowledgePage).where(KnowledgePage.id.in_({row.page_id for row in rows}))
            )
        ).scalars()
    }
    against = {
        row.id: row
        for row in (
            await session.execute(
                select(other).where(other.id.in_({row.disputes for row in rows if row.disputes}))
            )
        ).scalars()
    }

    def item(row: KnowledgeStatement) -> dict[str, Any]:
        page = where[row.page_id]
        rival = against.get(row.disputes or 0)
        return {
            "id": row.id,
            "page": page.path,
            "title": page.title,
            "version": page.version,
            "text": pages.plain(row.text),
            "sources": sources_of(row.text),
            "against": None
            if rival is None
            else {
                "id": rival.id,
                "text": pages.plain(rival.text),
                "sources": sources_of(rival.text),
            },
        }

    return {
        "code": 0,
        "data": {
            **found,
            "items": [item(row) for row in rows],
            "editable": await editions.source_of(session) == editions.PLATFORM,
            "feedback": await _count(
                session, KnowledgeFeedback, KnowledgeFeedback.status == "open"
            ),
            "held": await _count(
                session,
                KnowledgePage,
                KnowledgePage.edition == editions.LIVE,
                KnowledgePage.visibility == "held",
                KnowledgePage.merged_into.is_(None),
            ),
        },
    }


async def _count(session: AsyncSession, model: Any, *where: Any) -> int:
    return int(await session.scalar(select(func.count()).select_from(model).where(*where)) or 0)


def sources_of(text: str) -> str:
    """来源标记里给人看的部分，不带条目编号。"""
    found = [re.sub(r"[，,、]?\s*K-\d+", "", mark[1:-1]) for mark in pages.markers(text)]
    return "；".join(dict.fromkeys(part.strip("；， ") for part in found if part.strip("；， ")))


@router.get("/compare")
async def compare(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """影子版和现在大家看到的那一份对照：页数、句数、每天要看多少字，以及只在一边有的页。"""
    data: dict[str, Any] = {}
    paths: dict[str, set[str]] = {}
    for edition in (editions.LIVE, editions.SHADOW):
        rows = (
            await session.execute(
                select(
                    KnowledgePage.path,
                    func.count(KnowledgeStatement.id).filter(
                        KnowledgeStatement.status == "current"
                    ),
                    func.count(KnowledgeStatement.id).filter(
                        KnowledgeStatement.status == "unconfirmed"
                    ),
                    func.coalesce(
                        func.sum(func.length(KnowledgeStatement.text)).filter(
                            KnowledgeStatement.status == "current"
                        ),
                        0,
                    ),
                )
                .outerjoin(KnowledgeStatement, KnowledgeStatement.page_id == KnowledgePage.id)
                .where(KnowledgePage.edition == edition, KnowledgePage.merged_into.is_(None))
                .group_by(KnowledgePage.path)
            )
        ).all()
        paths[edition] = {row[0] for row in rows}
        data[edition] = {
            "pages": len(rows),
            "current": sum(row[1] for row in rows),
            "unconfirmed": sum(row[2] for row in rows),
            "chars": int(sum(row[3] for row in rows)),
        }
    placed = (
        await session.execute(
            select(KnowledgeRun.started_at, KnowledgeRun.detail)
            .where(KnowledgeRun.detail.has_key("platform"))
            .order_by(KnowledgeRun.id.desc())
            .limit(14)
        )
    ).all()
    data["only_live"] = sorted(paths[editions.LIVE] - paths[editions.SHADOW])[:50]
    data["only_shadow"] = sorted(paths[editions.SHADOW] - paths[editions.LIVE])[:50]
    data["waiting"] = await editions.waiting(session)
    data["runs"] = [
        {"at": at, "error": detail.get("shadow_error"), "results": detail.get("platform") or []}
        for at, detail in placed
    ]
    return {"code": 0, "data": data}
