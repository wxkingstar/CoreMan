"""全体成员在网页上看知识库：按主题浏览、搜索、看一页、报错。

看到的和 AI 员工查到的是同一份（见 `kb.search`）：扣下和隐藏的页、待确认的句、带敏感词的句都不在
里面。管理员打开「全体成员可浏览」之前，这里什么都不给。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import current_user, get_session
from coreman.api.errors import ApiError
from coreman.api.pagination import PageParams
from coreman.api.security import verify_csrf
from coreman.core.db.models import KNOWLEDGE_TOPICS, KnowledgeFeedback, User
from coreman.core.kb import access, filters, pages, registry, search
from coreman.core.kb import tools as kb_tools

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"], dependencies=[Depends(verify_csrf)])
SEARCH_LIMIT = 200
SNIPPETS = 3
SNIPPET_CHARS = 200


class ReportIn(BaseModel):
    target: str = Field(min_length=1, max_length=300)
    problem: str = Field(min_length=1, max_length=kb_tools.PROBLEM_CHARS)


async def _open(
    user: User = Depends(current_user), session: AsyncSession = Depends(get_session)
) -> access.Policy:
    policy = await access.policy(session)
    if not policy.web:
        raise ApiError(403, 403, "知识库还没有开放给全体成员")
    return policy


@router.get("")
async def overview(
    user: User = Depends(current_user), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    return {"code": 0, "data": {"open": (await access.policy(session)).web}}


def _registered(page: registry.Registry, snippets: list[str]) -> dict[str, Any]:
    return {
        "path": page.path,
        "title": page.title,
        "summary": page.summary,
        "topic": page.topic,
        "updated_at": None,
        "snippets": snippets,
    }


def _row(doc: search.PageDoc, snippets: list[str]) -> dict[str, Any]:
    return {
        "path": doc.path,
        "title": doc.title,
        "summary": doc.summary,
        "topic": doc.topic,
        "updated_at": doc.updated_at,
        "snippets": snippets,
    }


@router.get("/pages")
async def list_pages(
    topic: str | None = None,
    q: str | None = None,
    params: PageParams = Depends(),
    policy: access.Policy = Depends(_open),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if topic is not None and topic not in KNOWLEDGE_TOPICS:
        raise ApiError(422, 422, "筛选条件无效")
    index = await search.index(session, policy.keywords)
    listed = [page for page in await registry.load(session) if topic in (None, page.topic)]
    rows: list[dict[str, Any]] = []
    if q and (needle := q.strip()[: kb_tools.QUERY_CHARS]):
        found: dict[str, tuple[registry.Registry, list[str]]] = {}
        for page, entry in registry.match(listed, needle, SEARCH_LIMIT):
            found.setdefault(page.path, (page, []))[1].append(entry.text)
        rows = [
            _registered(page, [text[:SNIPPET_CHARS] for text in texts[:SNIPPETS]])
            for page, texts in found.values()
        ]
        topics = [topic] if topic else ()
        hits: dict[str, tuple[search.PageDoc, list[str]]] = {}
        for hit in index.search(needle, topics=topics, limit=SEARCH_LIMIT):
            texts = hits.setdefault(hit.section.page.path, (hit.section.page, []))[1]
            texts.extend(pages.plain(line.text)[:SNIPPET_CHARS] for line in hit.lines)
        rows += [_row(doc, texts[:SNIPPETS]) for doc, texts in hits.values()]
    else:
        rows = [_registered(page, []) for page in listed]
        rows += [_row(doc, []) for doc in index.pages.values() if topic in (None, doc.topic)]
    return {
        "code": 0,
        "data": {
            "items": rows[params.offset : params.offset + params.per_page],
            "total": len(rows),
            "page": params.page,
            "per_page": params.per_page,
        },
    }


@router.get("/page")
async def get_page(
    path: str,
    policy: access.Policy = Depends(_open),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if path.startswith(registry.PREFIX):
        for page in await registry.load(session):
            if page.path == path:
                row = {**_registered(page, []), "content": page.render(), "omitted": 0}
                return {"code": 0, "data": row}
    index = await search.index(session, policy.keywords)
    doc = index.pages.get(index.merged.get(path, path))
    if doc is None:
        raise ApiError(404, 404, "知识库里没有这一页，或还没有开放")
    return {
        "code": 0,
        "data": {
            **_row(doc, []),
            "content": kb_tools.render(doc.blocks),
            "omitted": doc.unconfirmed + doc.withheld,
        },
    }


@router.post("/feedback")
async def report(
    body: ReportIn,
    user: User = Depends(current_user),
    policy: access.Policy = Depends(_open),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """报一页有错。只记下来给管理员看，不改内容。"""
    if rule := filters.hit(body.problem):
        raise ApiError(422, 422, f"内容里有{rule}，请去掉后再提交")
    index = await search.index(session, policy.keywords)
    place = kb_tools.locate(index, index.pages, body.target)
    if place is None:
        raise ApiError(404, 404, "知识库里没有这一页，或还没有开放")
    target, page, quote = place
    session.add(
        KnowledgeFeedback(
            user_id=user.id, target=target, page=page, quote=quote, problem=body.problem.strip()
        )
    )
    await session.commit()
    return {"code": 0, "data": None}
