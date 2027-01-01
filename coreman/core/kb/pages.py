"""把 Wiki 同步进数据库：一页拆成句，每句对上支持它的条目。

见 docs/superpowers/specs/2026-12-31-knowledge-base-design.md §11 第 1 期。这一期正本仍是承接员工
的工作目录，每次运行后把读到的内容镜像过来：目录里没了的页和句在库里删掉，没变的保持原来的编号。
全由程序做，不经模型。
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import ColumnElement, delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.db.models import (
    KNOWLEDGE_TOPICS,
    KnowledgeCitation,
    KnowledgeItem,
    KnowledgePage,
    KnowledgeStatement,
    Setting,
)
from coreman.core.kb import wiki

SUMMARY_CHARS = 300
# 页首固定的那句说明，解释页里的标记，不是一条待确认的说法。
UNCONFIRMED = re.compile(r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?（待确认）")
CHANGED = "已变更"
# 旧编译日志和目录页：前者停用，后者只是链接，一句话说明取来当页面的说明。
_SKIPPED = re.compile(r"^(?:log|index)(?:-.*)?$")
_ENTRY = re.compile(r"^\s*[-*]\s+\[[^\]]*\]\(([^)#\s]+)[^)]*\)\s*(?:—|–|--|：|:|-)\s*(.+)$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_LIST = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
# 句末的来源标记，只在取说明时去掉。
_MARKER = re.compile(r"（[^（）]*(?:（[^（）]*）[^（）]*)*K-\d+[^（）]*）")


# 正本在哪：workspace 是承接员工的工作目录，platform 是这几张表自己（见 editions.py）。
SOURCE_KEY = "knowledge.source"
WORKSPACE, PLATFORM = "workspace", "platform"


async def source_of(session: AsyncSession) -> str:
    """直接读库，不走进程内缓存：切换之后马上生效。"""
    value = await session.scalar(select(Setting.value).where(Setting.key == SOURCE_KEY))
    return PLATFORM if value == PLATFORM else WORKSPACE


async def lock(session: AsyncSession) -> None:
    """改知识库的事务互相排队：同步、编译、清除、网页编辑、切换不同时写。"""
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended("knowledge-edit", 0)))
    )


class EmptyWiki(Exception):
    """读到的 Wiki 一页都没有，而库里有：多半换了承接员工，不能当成全部删掉。"""


@dataclass
class Statement:
    section: str
    text: str
    status: str
    cites: frozenset[int]


@dataclass
class Page:
    path: str
    title: str
    topic: str
    summary: str = ""
    statements: list[Statement] = field(default_factory=list)


def _blocks(text: str) -> Iterable[tuple[str, str]]:
    """按行切成（种类，原文）：标题、整张表格、整个代码块、一行列表、一段话。"""
    kind = ""
    held: list[str] = []

    def flush() -> Iterable[tuple[str, str]]:
        nonlocal kind, held
        if held:
            yield kind, "\n".join(held)
        kind, held = "", []

    for line in text.splitlines():
        if kind == "code":
            held.append(line)
            if line.strip().startswith("```"):
                yield from flush()
            continue
        if line.strip().startswith("```"):
            yield from flush()
            kind, held = "code", [line]
        elif not line.strip():
            yield from flush()
        elif _HEADING.match(line):
            yield from flush()
            yield "heading", line.strip()
        elif line.lstrip().startswith("|"):
            if kind != "table":
                yield from flush()
            kind = "table"
            held.append(line)
        elif _LIST.match(line):
            yield from flush()
            kind, held = "list", [line.rstrip()]
        elif kind == "list" and line[0].isspace():
            # 列表项折行写的后半截。
            held.append(line.rstrip())
        else:
            if kind != "text":
                yield from flush()
            kind = "text"
            held.append(line.rstrip())
    yield from flush()


def _topic(path: str) -> str:
    head, _, rest = path.partition("/")
    if rest:
        return head if head in KNOWLEDGE_TOPICS else "other"
    return "roles" if head == "roles" or head.startswith("roles-") else "other"


def parse(path: str, text: str) -> Page:
    """一页 Markdown 拆成句。`path` 不带 `docs/` 和扩展名。"""
    page = Page(path=path, title=path.rsplit("/", 1)[-1], topic=_topic(path))
    changed_page = CHANGED in path
    titled = False
    trail: list[str] = []  # 当前小节的各级标题行

    def add(body: str) -> None:
        if UNCONFIRMED.match(body):
            # 放在「已变更」里也一样：没确认过的说法不能当成曾经生效的历史给出去。
            status = "unconfirmed"
        elif changed_page or any(CHANGED in heading for heading in trail):
            status = "superseded"
        else:
            status = "current"
        page.statements.append(
            Statement("\n".join(trail), body, status, frozenset(wiki.cited({path: body})))
        )

    for kind, body in _blocks(text):
        if kind != "heading":
            add(body)
            continue
        found = _HEADING.match(body)
        assert found is not None
        level = len(found[1])
        if level == 1 and not titled:
            page.title, titled = found[2] or page.title, True
            continue
        trail = [heading for heading in trail if len(heading) - len(heading.lstrip("#")) < level]
        trail.append(body)
        if wiki.cited({path: body}):
            # 标题自己带来源：标题本身就是一句知识，记下来，不然它的条目没有着落。
            add(body)
    return page


def plain(text: str) -> str:
    """去掉来源标记和链接地址，只留给人看的话。"""
    text = _LINK.sub(r"\1", _MARKER.sub("", text))
    return " ".join(re.sub(r"^\s*[-*+]\s+", "", text).split())


def markers(text: str) -> list[str]:
    """句子里的来源标记，如「（T-128，K-345）」。"""
    return _MARKER.findall(text)


def moved(section: str, status: str) -> bool:
    """平台里被取代的句留在原来的小节，显示时归到页末的「已变更」。"""
    return status == "superseded" and CHANGED not in section


def shown_in(section: str, status: str) -> str:
    return f"## {CHANGED}" if moved(section, status) else section


def strip_markers(text: str) -> str:
    return _MARKER.sub("", text)


def parse_tree(tree: Mapping[str, str]) -> list[Page]:
    """整套 Wiki 拆成页；目录页里的一句话说明成为页面的说明。"""
    pages: list[Page] = []
    notes: dict[str, str] = {}
    for file in sorted(tree):
        if not (file.startswith(wiki.DOCS) and file.endswith(".md")):
            continue
        path = file[len(wiki.DOCS) : -len(".md")]
        if not _SKIPPED.match(path):
            pages.append(parse(path, tree[file]))
        elif path.startswith("index"):
            for line in tree[file].splitlines():
                if entry := _ENTRY.match(line):
                    notes.setdefault(posixpath.normpath(entry[1]).removesuffix(".md"), entry[2])
    for page in pages:
        first = next((s.text for s in page.statements if s.status == "current"), "")
        page.summary = plain(notes.get(page.path, first))[:SUMMARY_CHARS]
    return pages


def render(statements: Sequence[tuple[str, str]]) -> str:
    """（小节，原文）按顺序拼回 Markdown。"""
    out: list[str] = []
    before: list[str] = []
    listed = False
    for section, text in statements:
        trail = section.split("\n") if section else []
        if trail != before:
            same = 0
            while same < min(len(trail), len(before)) and trail[same] == before[same]:
                same += 1
            out.extend(f"\n{heading}\n" for heading in trail[same:])
            before, listed = trail, False
        if trail and text == trail[-1]:
            continue
        item = _LIST.match(text) is not None
        if out and not (item and listed):
            out.append("")
        out.append(text)
        listed = item
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"


def show(rows: Sequence[KnowledgeStatement]) -> str:
    """一页的 Markdown：被取代的归到页末，待确认的标出来，撤下的不列。"""
    shown = sorted(
        (row for row in rows if row.status != "withdrawn"),
        key=lambda row: moved(row.section, row.status),
    )
    return render(
        [
            (
                shown_in(row.section, row.status),
                _waiting(row.text)
                if row.status == "unconfirmed" and not UNCONFIRMED.match(row.text)
                else row.text,
            )
            for row in shown
        ]
    )


def _waiting(text: str) -> str:
    if text.lstrip().startswith("|"):
        return f"（待确认）\n\n{text}"
    head = _LIST.match(text)
    start = head.end() if head else 0
    return f"{text[:start]}（待确认）{text[start:]}"


def readable() -> ColumnElement[bool]:
    """可以给人看的句：依据里没有已清除的条目。

    条目清除后，Wiki 里的内容要等清除回合去掉、再同步过来；这几分钟里先不显示。
    """
    return ~(
        select(KnowledgeCitation.item_id)
        .join(KnowledgeItem, KnowledgeItem.id == KnowledgeCitation.item_id)
        .where(
            KnowledgeCitation.statement_id == KnowledgeStatement.id,
            KnowledgeItem.status == "purged",
        )
        .exists()
    )


def settled() -> ColumnElement[bool]:
    """没有待清除内容的页：说明是从正文或目录里取的，清干净之前连说明也不显示。"""
    return ~(
        select(KnowledgeCitation.item_id)
        .join(KnowledgeStatement, KnowledgeStatement.id == KnowledgeCitation.statement_id)
        .join(KnowledgeItem, KnowledgeItem.id == KnowledgeCitation.item_id)
        .where(KnowledgeStatement.page_id == KnowledgePage.id, KnowledgeItem.status == "purged")
        .exists()
    )


def words_in(text: str, keywords: Sequence[str]) -> list[str]:
    """文字里出现的敏感词。英文词按整词算：`hr` 不该匹配到 `chrome`。"""
    lowered = text.lower()
    return [
        word
        for word in keywords
        if (
            re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", lowered)
            if word.isascii()
            else word in lowered
        )
    ]


def visibility(row: KnowledgePage | None, words: list[str]) -> tuple[str, list[str]]:
    """这一页的可见状态和扣下它的词。管理员隐藏的不动；放开过的，出现新的敏感词才重新扣下。"""
    if row is not None and row.visibility == "hidden":
        return "hidden", words
    if row is not None and row.visibility == "released" and set(words) <= set(row.held_for):
        return "released", row.held_for
    return ("held" if words else "visible"), words


async def sync(
    factory: async_sessionmaker[AsyncSession], tree: Mapping[str, str], keywords: Sequence[str]
) -> dict[str, Any]:
    """让库里的页和句与 `tree` 一致，在一个事务里做完；返回条数。

    Raises:
        EmptyWiki: 读到的一页都没有，而库里有
    """
    pages = parse_tree(tree)
    now = datetime.now(UTC)
    counts: Counter[str] = Counter()
    async with factory() as session:
        await lock(session)
        if await source_of(session) == PLATFORM:
            # 运行途中切到了平台：正本已经不在工作目录里，不能再盖回来。
            return {}
        rows = {
            row.path: row
            for row in (
                await session.execute(select(KnowledgePage).where(KnowledgePage.edition == "live"))
            ).scalars()
        }
        if rows and not pages:
            raise EmptyWiki("Wiki 里没有任何页面，没有同步")
        cites: defaultdict[int, set[int]] = defaultdict(set)
        for statement_id, item_id in (
            await session.execute(
                select(KnowledgeCitation.statement_id, KnowledgeCitation.item_id)
                .join(KnowledgeStatement, KnowledgeStatement.id == KnowledgeCitation.statement_id)
                .where(KnowledgeStatement.page_id.in_([row.id for row in rows.values()]))
            )
        ).all():
            cites[statement_id].add(item_id)
        kept: defaultdict[int, list[KnowledgeStatement]] = defaultdict(list)
        for old in (
            await session.execute(
                select(KnowledgeStatement)
                .where(KnowledgeStatement.page_id.in_([row.id for row in rows.values()]))
                .order_by(KnowledgeStatement.position)
            )
        ).scalars():
            kept[old.page_id].append(old)
        wanted = {value for page in pages for s in page.statements for value in s.cites}
        known = set(
            (
                await session.execute(select(KnowledgeItem.id).where(KnowledgeItem.id.in_(wanted)))
            ).scalars()
        )
        links: list[tuple[KnowledgeStatement, frozenset[int]]] = []
        for page in pages:
            row = rows.pop(page.path, None)
            names = f"{page.path}\n{page.title}\n" + "\n".join(s.section for s in page.statements)
            words = words_in(names, keywords)
            state, held_for = visibility(row, words)
            if row is None:
                row = KnowledgePage(path=page.path, title=page.title, topic=page.topic)
                session.add(row)
                await session.flush()
            row.title, row.topic, row.summary = page.title, page.topic, page.summary
            row.visibility, row.held_for = state, held_for
            row.mentions = [
                word
                for word in words_in("\n".join(s.text for s in page.statements), keywords)
                if word not in words
            ]
            touched = await _sync_statements(
                session, row.id, page.statements, kept.pop(row.id, []), cites, known, links, now
            )
            counts.update(touched)
            if touched["added"] or touched["changed"] or touched["removed"]:
                row.updated_at = now
            counts["held"] += state == "held"
        if rows:
            await session.execute(
                delete(KnowledgePage).where(KnowledgePage.id.in_([row.id for row in rows.values()]))
            )
        await session.flush()
        if values := [
            {"statement_id": row.id, "item_id": value} for row, ids in links for value in ids
        ]:
            await session.execute(insert(KnowledgeCitation), values)
        await session.commit()
    return {
        "pages": len(pages),
        "statements": sum(len(page.statements) for page in pages),
        "pages_removed": len(rows),
        # Wiki 里写了、条目表里却没有的编号：模型写错的。
        "unknown_items": sorted(wanted - known)[:50],
        **{name: counts[name] for name in ("added", "changed", "removed", "held")},
    }


async def _sync_statements(
    session: AsyncSession,
    page_id: int,
    fresh: Sequence[Statement],
    old: Sequence[KnowledgeStatement],
    cites: Mapping[int, set[int]],
    known: set[int],
    links: list[tuple[KnowledgeStatement, frozenset[int]]],
    now: datetime,
) -> Counter[str]:
    """一页里的句：先按小节加原文对上，再按同一组来源对上改过措辞的，其余新增或删除。"""
    counts: Counter[str] = Counter()
    by_text: defaultdict[tuple[str, str], deque[KnowledgeStatement]] = defaultdict(deque)
    for row in old:
        by_text[(row.section, row.text)].append(row)
    matched: list[KnowledgeStatement | None] = [
        found.popleft() if (found := by_text[(s.section, s.text)]) else None for s in fresh
    ]
    by_cites: defaultdict[frozenset[int], deque[KnowledgeStatement]] = defaultdict(deque)
    used = {row.id for row in matched if row is not None}
    for row in old:
        if row.id not in used and cites.get(row.id):
            by_cites[frozenset(cites[row.id])].append(row)
    for position, statement in enumerate(fresh):
        ids = statement.cites & known
        same_row = matched[position]
        if same_row is None and ids and (left := by_cites[frozenset(ids)]):
            same_row = left.popleft()
            used.add(same_row.id)
        if same_row is None:
            row = KnowledgeStatement(
                page_id=page_id,
                section=statement.section,
                position=position,
                text=statement.text,
                status=statement.status,
            )
            session.add(row)
            counts["added"] += 1
            links.append((row, ids))
            continue
        row = same_row
        same = (row.section, row.text, row.status) == (
            statement.section,
            statement.text,
            statement.status,
        )
        row.position = position
        if not same:
            row.section, row.text, row.status = statement.section, statement.text, statement.status
            row.updated_at = now
            counts["changed"] += 1
        # 条目可能是后来才有、或已经删掉的：原文没变，引用也要对齐。
        before = cites.get(row.id, set())
        if gone := before - ids:
            await session.execute(
                delete(KnowledgeCitation).where(
                    KnowledgeCitation.statement_id == row.id, KnowledgeCitation.item_id.in_(gone)
                )
            )
        links.append((row, ids - before))
    if dropped := [row.id for row in old if row.id not in used]:
        await session.execute(delete(KnowledgeStatement).where(KnowledgeStatement.id.in_(dropped)))
        counts["removed"] += len(dropped)
    return counts
