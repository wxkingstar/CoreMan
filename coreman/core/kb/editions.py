"""平台自己保管的知识库：版本、改动和历史。

见 docs/superpowers/specs/2026-12-31-knowledge-base-design.md §5、§6。知识库有三个版本：`live` 是
大家看到、查到的；`shadow` 是平台自己编的一份，和 live 并行对照；`archive` 是切换前的 live，留着
退回。正本在哪由 `knowledge.source` 决定：

- `workspace`：正本在承接员工的工作目录，live 每次运行后从那里同步；
- `platform`：live 就是正本，由程序按改动清单（changes.py）和管理员在网页上的编辑写入。

所有改动都经过 `Editor`：它改句子、对齐引用、记历史、重排顺序、给页面加版本号，在调用者的事务里
做完，要么全成要么全不成。
"""

from __future__ import annotations

import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import Text, cast, delete, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots.rules_backup import ARCH_DOC
from coreman.core.db.models import (
    KNOWLEDGE_TOPICS,
    Bot,
    BusinessSystem,
    KnowledgeCitation,
    KnowledgeItem,
    KnowledgePage,
    KnowledgeRevision,
    KnowledgeStatement,
    Setting,
)
from coreman.core.kb import pages, search, wiki
from coreman.core.kb.pages import PLATFORM as PLATFORM
from coreman.core.kb.pages import SOURCE_KEY as SOURCE_KEY
from coreman.core.kb.pages import lock as lock
from coreman.core.kb.pages import source_of as source_of

LIVE, SHADOW, ARCHIVE = "live", "shadow", "archive"
SHADOW_KEY = "knowledge.shadow"
SWITCHED_KEY = "knowledge.switched_at"
# 依据全部失效以后，等新依据等这么久；还没有就撤下。
LOST_DAYS = 30
# 切换之后旧的一份留这么久，之内可以退回。
ARCHIVE_DAYS = 30
STATEMENT_CHARS = 400
# 按编号在历史里找原文时，一次找这么多条。
PURGE_CHUNK = 500
# 依据的强弱：先比它，再比日期。
HUMAN, REGISTERED, DOCUMENT, TASK, CHAT, INFERRED = 5, 4, 3, 2, 1, 0
_PAGE_PATH = re.compile(r"^(?:company|systems|bots|playbooks)/[^/\\\s]{1,60}$")
_SPLIT = re.compile(r"[，,、；;]")
_ITEM = re.compile(r"^\s*K-(\d+)\s*$")
# 页首解释「待确认」记号的那一行；平台按状态区分，不需要它。
_LEGEND = re.compile(r"^\s*(?:>\s*)?(?:[-*]\s+)?「（待确认）」表示")
_PREFIX = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+)?(?:（待确认）\s*)?")


class Conflict(Exception):
    """页面在读出来之后被别人改过。"""


class EditError(Exception):
    """这处改动不成立；`str()` 可以给人看，也会告诉模型。"""


@dataclass
class Book:
    """一个版本的全部内容。"""

    edition: str
    pages: dict[str, KnowledgePage] = field(default_factory=dict)
    merged: dict[str, str] = field(default_factory=dict)
    statements: dict[int, KnowledgeStatement] = field(default_factory=dict)
    on_page: defaultdict[int, list[KnowledgeStatement]] = field(
        default_factory=lambda: defaultdict(list)
    )
    cites: defaultdict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    items: dict[int, KnowledgeItem] = field(default_factory=dict)

    def page_of(self, statement: KnowledgeStatement) -> KnowledgePage:
        return self._ids[statement.page_id]

    def __post_init__(self) -> None:
        self._ids: dict[int, KnowledgePage] = {}

    def put(self, page: KnowledgePage) -> None:
        self._ids[page.id] = page
        if page.merged_into:
            self.merged[page.path] = page.merged_into
        else:
            self.pages[page.path] = page

    @staticmethod
    def open(page: KnowledgePage) -> bool:
        """给大家看的页。隐藏、扣下的页里的句不能搬到别处去。"""
        return page.visibility in search.READABLE

    def basis(self, statement: KnowledgeStatement) -> tuple[int, date | None]:
        """（依据的强弱，最近的依据日期）。失效和清除了的条目不算。"""
        if statement.origin == "human":
            return HUMAN, statement.changed_on
        live = [
            item
            for value in self.cites[statement.id]
            if (item := self.items.get(value)) is not None and usable(item)
        ]
        best = max((strength(item) for item in live), default=INFERRED)
        return best, max((item.occurred_on for item in live if item.occurred_on), default=None)


def usable(item: KnowledgeItem) -> bool:
    return item.status not in ("purged", "retracted") and not item.lapsed


def strength(item: KnowledgeItem) -> int:
    if item.confidence != "stated":
        return INFERRED
    if item.source_kind in ("roster", "catalog", "cron", "usage"):
        return REGISTERED
    if item.source_kind == "rules":
        arch = [part.rpartition("#")[0].endswith(ARCH_DOC) for part in item.source_parts or ()]
        return REGISTERED if arch and all(arch) else DOCUMENT
    return TASK if item.source_kind == "task" else CHAT


def formal(item: KnowledgeItem) -> bool:
    return strength(item) >= DOCUMENT


async def names(session: AsyncSession) -> dict[str, str]:
    """来源标记里用的名字：员工标识、系统标识换成名字。"""
    out = {
        f"{kind}:{key}": name
        for key, name in (await session.execute(select(Bot.bot_key, Bot.name))).all()
        for kind in ("rules", "cron")
    }
    rows = await session.execute(select(BusinessSystem.key, BusinessSystem.name))
    out.update({f"{kind}:{key}": name for key, name in rows.all() for kind in ("catalog", "usage")})
    return out


async def load(session: AsyncSession, edition: str) -> Book:
    book = Book(edition)
    rows = await session.execute(
        select(KnowledgePage).where(KnowledgePage.edition == edition).order_by(KnowledgePage.path)
    )
    for page in rows.scalars():
        book.put(page)
    mine = select(KnowledgePage.id).where(KnowledgePage.edition == edition)
    for row in (
        await session.execute(
            select(KnowledgeStatement)
            .where(KnowledgeStatement.page_id.in_(mine))
            .order_by(KnowledgeStatement.page_id, KnowledgeStatement.position)
        )
    ).scalars():
        book.statements[row.id] = row
        book.on_page[row.page_id].append(row)
    links = (
        select(KnowledgeCitation.statement_id, KnowledgeCitation.item_id)
        .join(KnowledgeStatement, KnowledgeStatement.id == KnowledgeCitation.statement_id)
        .where(KnowledgeStatement.page_id.in_(mine))
    )
    for statement_id, item_id in (await session.execute(links)).all():
        book.cites[statement_id].add(item_id)
    cited = links.with_only_columns(KnowledgeCitation.item_id)
    for item in (
        await session.execute(select(KnowledgeItem).where(KnowledgeItem.id.in_(cited)))
    ).scalars():
        book.items[item.id] = item
    return book


def clear(text_: str) -> str:
    """去掉句首的「（待确认）」：平台按状态区分，显示时再加。"""
    found = _PREFIX.match(text_)
    assert found is not None
    return (found[1] or "") + text_[found.end() :]


def _label(item: KnowledgeItem, named: Mapping[str, str]) -> str:
    # 标记里用括号和逗号分隔，名字里带这些会认错。
    return re.sub(r"[（）()，,、；;]", " ", wiki.source_label(item, named)).strip()


def marker(items: Iterable[KnowledgeItem], named: Mapping[str, str]) -> str:
    grouped: dict[str, list[int]] = {}
    for item in sorted(items, key=lambda one: (-strength(one), one.id)):
        grouped.setdefault(_label(item, named), []).append(item.id)
    parts = [f"{label}，{'，'.join(f'K-{i}' for i in ids)}" for label, ids in grouped.items()]
    return f"（{'；'.join(parts)}）" if parts else ""


def attach(text_: str, items: Sequence[KnowledgeItem], named: Mapping[str, str]) -> str:
    """给句子补上来源：并进最后一组标记，没有标记就加在句末。"""
    new = marker(items, named)
    if not new:
        return text_
    found = pages.markers(text_)
    if not found:
        return f"{text_.rstrip()}{new}"
    head, _, tail = text_.rpartition(found[-1])
    return f"{head}{found[-1][:-1]}；{new[1:]}{tail}"


def without(text_: str, gone: Collection[int]) -> str | None:
    """从来源标记里去掉这些条目。有一组标记一条都不剩时返回 None：说不清哪部分内容是它的。"""
    for mark in pages.markers(text_):
        out: list[str] = []
        label = ""
        for part in _SPLIT.split(mark[1:-1]):
            number = _ITEM.match(part)
            if number is None:
                label = part.strip()
            elif int(number[1]) not in gone:
                if label:
                    out.append(("；" if out else "") + label)
                    label = ""
                out.append(f"，K-{number[1]}")
        if not out:
            return None
        text_ = text_.replace(mark, f"（{''.join(out).lstrip('，')}）", 1)
    return text_


def check_path(path: str) -> None:
    """新页的路径合不合规矩。

    Raises:
        EditError: 不合
    """
    if not _PAGE_PATH.match(path):
        raise EditError(
            f"页面路径 {path} 不行：写成 company、systems、bots 或 playbooks 下的一级，不带空格"
        )


def headings(section: str) -> list[str]:
    return [head.lstrip("#").strip() for head in section.split("\n") if head]


def snapshot(row: KnowledgeStatement) -> dict[str, Any]:
    return {
        "section": row.section,
        "text": row.text,
        "status": row.status,
        "origin": row.origin,
    }


class Editor:
    """在一个事务里改一个版本。用完调 `finish`。"""

    def __init__(
        self,
        session: AsyncSession,
        book: Book,
        named: Mapping[str, str],
        today: date,
        keywords: Sequence[str],
        *,
        run_id: int | None = None,
        user_id: uuid.UUID | None = None,
    ) -> None:
        self.session, self.book, self.named, self.today = session, book, named, today
        self.keywords, self.run_id, self.user_id = keywords, run_id, user_id
        self.counts: Counter[str] = Counter()
        self._touched: dict[int, KnowledgePage] = {}
        self._links: set[tuple[int, int]] = set()

    def _record(
        self,
        action: str,
        page: str,
        row: KnowledgeStatement | None,
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
        reason: str = "",
    ) -> None:
        self.counts[action] += 1
        self.session.add(
            KnowledgeRevision(
                edition=self.book.edition,
                page=page,
                statement_id=row.id if row is not None else None,
                action=action,
                before=before,
                after=after,
                reason=reason[:300],
                run_id=self.run_id,
                user_id=self.user_id,
            )
        )

    def touch(self, page: KnowledgePage) -> None:
        self._touched[page.id] = page

    def change(self, row: KnowledgeStatement, action: str, reason: str = "", **to: Any) -> None:
        """改一句的若干列并记历史；没有变化就什么都不做。"""
        if all(getattr(row, name) == value for name, value in to.items()):
            return
        before = snapshot(row)
        for name, value in to.items():
            setattr(row, name, value)
        row.updated_at = datetime.now(UTC)
        page = self.book.page_of(row)
        self.touch(page)
        self._record(action, page.path, row, before, snapshot(row), reason)

    async def _link(self, row: KnowledgeStatement, items: Iterable[KnowledgeItem]) -> None:
        fresh = [item for item in items if item.id not in self.book.cites[row.id]]
        for item in fresh:
            self.book.items[item.id] = item
            self.book.cites[row.id].add(item.id)
        if fresh:
            await self.session.execute(
                insert(KnowledgeCitation),
                [{"statement_id": row.id, "item_id": item.id} for item in fresh],
            )

    async def cite(self, row: KnowledgeStatement, items: Sequence[KnowledgeItem]) -> None:
        fresh = [item for item in items if item.id not in self.book.cites[row.id]]
        if not fresh:
            return
        # 表格的来源写在单元格里，补在表格后面会把表格弄坏：只记引用。
        table = row.text.lstrip().startswith("|")
        changed = row.text if table else attach(row.text, fresh, self.named)
        await self._link(row, fresh)
        to: dict[str, Any] = {"text": changed}
        if row.lost_on is not None:
            to.update(status="current", lost_on=None)
        self.change(row, "cite", **to)

    async def revise(
        self,
        row: KnowledgeStatement,
        new: str,
        items: Sequence[KnowledgeItem],
        *,
        action: str = "revise",
        reason: str = "",
        **to: Any,
    ) -> None:
        """换掉措辞：原来的来源都留着，再补上新的。"""
        await self._link(row, items)
        kept = [
            item
            for value in self.book.cites[row.id]
            if (item := self.book.items.get(value)) is not None and usable(item)
        ]
        prefix = _PREFIX.match(row.text)
        lead = (prefix[1] if prefix else "") or ""
        self.change(row, action, reason, text=f"{lead}{new}{marker(kept, self.named)}", **to)

    async def add(
        self,
        page: KnowledgePage,
        section: str,
        new: str,
        items: Sequence[KnowledgeItem],
        *,
        status: str = "current",
        origin: str = "compiled",
        disputes: int | None = None,
        after: KnowledgeStatement | None = None,
        reason: str = "",
    ) -> KnowledgeStatement:
        rows = self.book.on_page[page.id]
        found = after.section if after is not None else self._section(rows, section)
        row = KnowledgeStatement(
            page_id=page.id,
            section=found,
            position=len(rows),
            text=f"- {new}{marker(items, self.named)}",
            status=status,
            origin=origin,
            disputes=disputes,
            changed_on=self.today if origin == "human" else None,
        )
        self.session.add(row)
        await self.session.flush()
        self.book.statements[row.id] = row
        self._insert(rows, row, after)
        await self._link(row, items)
        self.touch(page)
        self._record("add", page.path, row, None, snapshot(row), reason)
        return row

    @staticmethod
    def _section(rows: Sequence[KnowledgeStatement], wanted: str) -> str:
        """小节名对上已有的（写全路径或只写最后一级都行），对不上就是新小节。"""
        wanted = " ".join(wanted.replace("#", " ").split())
        if not wanted:
            return ""
        known = list(dict.fromkeys(row.section for row in rows if row.section))
        last = wanted.rpartition(" / ")[2]
        whole = [section for section in known if " / ".join(headings(section)) == wanted]
        found = whole or [section for section in known if headings(section)[-1] == last]
        return found[0] if found else f"## {last[:60]}"

    @staticmethod
    def _insert(
        rows: list[KnowledgeStatement], row: KnowledgeStatement, after: KnowledgeStatement | None
    ) -> None:
        """放在 `after` 后面，或同一小节的最后；新小节放在整页最后。"""
        if after is not None and after in rows:
            rows.insert(rows.index(after) + 1, row)
            return
        same = [n for n, other in enumerate(rows) if other.section == row.section]
        if same:
            rows.insert(same[-1] + 1, row)
        elif not row.section:
            rows.insert(0, row)
        else:
            rows.append(row)

    async def supersede(
        self, row: KnowledgeStatement, new: str, items: Sequence[KnowledgeItem], reason: str = ""
    ) -> KnowledgeStatement:
        fresh = await self.add(self.book.page_of(row), "", new, items, after=row, reason=reason)
        self.shelve(row, "supersede", reason, superseded_by=fresh.id)
        return fresh

    def shelve(self, row: KnowledgeStatement, action: str, reason: str, **to: Any) -> None:
        """收进历史。从没确认过的不算历史：历史是给大家看的，它只能撤下。"""
        never = row.status == "unconfirmed" and row.lost_on is None
        status = "withdrawn" if never else "superseded"
        self.change(row, action, reason, status=status, changed_on=self.today, lost_on=None, **to)

    async def undo(self, row: KnowledgeStatement, action: str, before: dict[str, Any]) -> None:
        """退回到某次改动之前：依据和那时的对齐，那次写的新说法撤下。所在的页和小节不变。

        Raises:
            EditError: 那时的依据里有已经清除的
        """
        wanted = wiki.cited({"": str(before["text"])})
        items = (
            await self.session.execute(select(KnowledgeItem).where(KnowledgeItem.id.in_(wanted)))
        ).scalars()
        found = list(items)
        if any(item.status == "purged" for item in found):
            raise EditError("那时的依据已经清除，不能恢复")
        if action in ("supersede", "merge") and row.superseded_by is not None:
            successor = self.book.statements.get(row.superseded_by)
            if action == "supersede" and successor is not None:
                self.withdraw(successor, "撤销取代")
        extra = wiki.cited({"": row.text}) - wanted
        if extra:
            await self.session.execute(
                delete(KnowledgeCitation).where(
                    KnowledgeCitation.statement_id == row.id,
                    KnowledgeCitation.item_id.in_(extra),
                )
            )
            self.book.cites[row.id] -= extra
        await self._link(row, found)
        to = {name: value for name, value in before.items() if name in ("text", "status", "origin")}
        self.change(row, "undo", "", **to, superseded_by=None, disputes=None, lost_on=None)

    def withdraw(self, row: KnowledgeStatement, reason: str) -> None:
        self.change(row, "withdraw", reason, status="withdrawn", changed_on=self.today)

    def new_page(self, path: str, title: str, summary: str) -> KnowledgePage:
        check_path(path)
        if path in self.book.pages or path in self.book.merged:
            raise EditError(f"页面 {path} 已经有了")
        topic = path.partition("/")[0]
        assert topic in KNOWLEDGE_TOPICS
        return KnowledgePage(
            edition=self.book.edition,
            path=path,
            title=title[:80],
            topic=topic,
            summary=summary[: pages.SUMMARY_CHARS],
        )

    def describe(
        self, page: KnowledgePage, *, title: str | None = None, summary: str | None = None
    ) -> None:
        """改标题和说明。"""
        before = {"title": page.title, "summary": page.summary}
        page.title = page.title if title is None else title
        page.summary = page.summary if summary is None else summary
        after = {"title": page.title, "summary": page.summary}
        if after != before:
            self.touch(page)
            self._record("describe", page.path, None, before, after)

    async def create(self, page: KnowledgePage, reason: str = "") -> KnowledgePage:
        self.session.add(page)
        await self.session.flush()
        self.book.put(page)
        self.touch(page)
        self._record("new_page", page.path, None, None, {"title": page.title}, reason)
        return page

    def move(
        self, row: KnowledgeStatement, page: KnowledgePage, section: str, reason: str = ""
    ) -> None:
        """挪到别的页或小节；编号、来源和状态不变。"""
        old = self.book.page_of(row)
        before = {**snapshot(row), "page": old.path}
        self.book.on_page[old.id].remove(row)
        rows = self.book.on_page[page.id]
        row.page_id, row.section = page.id, self._section(rows, section)
        row.updated_at = datetime.now(UTC)
        self._insert(rows, row, None)
        self.touch(old)
        self.touch(page)
        self._record("move", page.path, row, before, {**snapshot(row), "page": page.path}, reason)

    async def merge(
        self, keep: KnowledgeStatement, drop: Sequence[KnowledgeStatement], reason: str = ""
    ) -> None:
        """几句说的是同一件事：留一句，其余的来源并过来。"""
        for row in drop:
            items = [
                item
                for value in self.book.cites[row.id]
                if (item := self.book.items.get(value)) is not None and usable(item)
            ]
            await self.cite(keep, items)
            self.shelve(row, "merge", reason, superseded_by=keep.id)

    def merge_page(self, page: KnowledgePage, into: KnowledgePage, reason: str = "") -> None:
        """整页并过去：小节名不变，旧路径留着指向新页。"""
        for row in list(self.book.on_page[page.id]):
            self.move(row, into, " / ".join(headings(row.section)) or page.title, reason)
        self.close(page, into, reason)

    def close(self, page: KnowledgePage, into: KnowledgePage, reason: str = "") -> None:
        page.merged_into = into.path
        for other in self.book._ids.values():
            if other.merged_into == page.path:
                other.merged_into = into.path
        self.book.pages.pop(page.path, None)
        self.book.merged[page.path] = into.path
        self.touch(page)
        self._record(
            "merge_page", page.path, None, {"page": page.path}, {"page": into.path}, reason
        )

    def _judge(self, page: KnowledgePage) -> None:
        shown = [row for row in self.book.on_page[page.id] if row.status != "withdrawn"]
        named = f"{page.path}\n{page.title}\n" + "\n".join(row.section for row in shown)
        words = pages.words_in(named, self.keywords)
        page.visibility, page.held_for = pages.visibility(page, words)
        page.mentions = [
            word
            for word in pages.words_in("\n".join(row.text for row in shown), self.keywords)
            if word not in words
        ]

    def judge(self) -> None:
        """敏感词名单可能改过：每一页都重新判断。"""
        for page in self.book.pages.values():
            self._judge(page)

    async def finish(self) -> None:
        """重排顺序、加版本号、重新判断敏感词。"""
        for page in self._touched.values():
            for position, row in enumerate(self.book.on_page[page.id]):
                if row.position != position:
                    row.position = position
            self._judge(page)
            page.version = (page.version or 1) + 1
            page.updated_at = datetime.now(UTC)
        await self.session.flush()


async def start_shadow(session: AsyncSession) -> dict[str, int]:
    """从 live 复制出一份影子版；原来的影子版丢掉。已经编进 live 的条目不再编一遍。

    带来源的表格拆成一行一句：表格里哪一行错了就改哪一行。
    """
    await lock(session)
    await session.execute(delete(KnowledgePage).where(KnowledgePage.edition == SHADOW))
    book = await load(session, LIVE)
    copied = 0
    for page in list(book.pages.values()):
        twin = KnowledgePage(
            edition=SHADOW,
            **{
                name: getattr(page, name)
                for name in ("path", "title", "summary", "topic", "visibility", "held_for")
            },
            mentions=page.mentions,
        )
        session.add(twin)
        await session.flush()
        fresh: list[tuple[KnowledgeStatement, set[int]]] = []
        for row in book.on_page[page.id]:
            if _LEGEND.match(row.text):
                continue
            cites = book.cites[row.id]
            parts = [row.text]
            if row.text.lstrip().startswith("|") and pages.markers(row.text):
                parts = [f"- {part}" for part in search.split_table(row.text)]
            for part in parts:
                own = cites if len(parts) == 1 else wiki.cited({"": part}) & cites
                fresh.append(
                    (
                        KnowledgeStatement(
                            page_id=twin.id,
                            section=row.section,
                            position=len(fresh),
                            text=clear(part),
                            status=row.status,
                        ),
                        own,
                    )
                )
        session.add_all(row for row, _ in fresh)
        await session.flush()
        links = [{"statement_id": row.id, "item_id": i} for row, ids in fresh for i in ids]
        if links:
            await session.execute(insert(KnowledgeCitation), links)
        copied += len(fresh)
    cited = (
        select(KnowledgeCitation.item_id)
        .join(KnowledgeStatement, KnowledgeStatement.id == KnowledgeCitation.statement_id)
        .join(KnowledgePage, KnowledgePage.id == KnowledgeStatement.page_id)
        .where(KnowledgePage.edition == SHADOW)
    )
    # 没落进 live 的条目由平台重新处理一遍：旧流程说它不值得写，新流程不一定这么看。
    await session.execute(update(KnowledgeItem).values(placed=None, place_attempts=0))
    await session.execute(
        update(KnowledgeItem).where(KnowledgeItem.id.in_(cited)).values(placed="done")
    )
    await session.execute(
        update(KnowledgeItem)
        .where(
            KnowledgeItem.placed.is_(None),
            KnowledgeItem.status.in_(("compiled", "dropped")),
            KnowledgeItem.created_at < datetime.now(UTC) - timedelta(days=7),
        )
        .values(placed="skipped")
    )
    # 工作目录里还没清掉的内容不能带过来：之后清除时不会再轮到它们。
    purged = await session.scalars(
        select(KnowledgeItem.id).where(
            KnowledgeItem.id.in_(cited), KnowledgeItem.status == "purged"
        )
    )
    await purge(session, purged.all(), live=False)
    return {"pages": len(book.pages), "statements": copied}


async def _rename(session: AsyncSession, old: str, new: str) -> None:
    for model in (KnowledgePage, KnowledgeRevision):
        await session.execute(update(model).where(model.edition == old).values(edition=new))


async def share_visibility(
    session: AsyncSession, page: KnowledgePage, keywords: Sequence[str]
) -> None:
    """管理员隐藏、放开 live 的一页：别的版本跟着变，换正本之后不会又露出来。

    隐藏时，影子版里已经从这一页挪走的句先挪回来：它们散在别的页上就藏不住。
    """
    found = await session.scalars(
        select(KnowledgePage.edition).where(
            KnowledgePage.edition.in_((SHADOW, ARCHIVE)), KnowledgePage.path == page.path
        )
    )
    for edition in found.all():
        book = await load(session, edition)
        editor = Editor(session, book, {}, datetime.now(UTC).date(), keywords)
        twin = next(row for row in book._ids.values() if row.path == page.path)
        if page.visibility == "hidden":
            await _gather(editor, twin)
        elif twin.merged_into is not None:
            continue
        else:
            # 只算管理员看过的词；这一份里多出来的敏感词仍然扣下。
            twin.held_for = list(page.held_for)
        twin.visibility = page.visibility
        editor.touch(twin)
        await editor.finish()


async def _gather(editor: Editor, page: KnowledgePage) -> None:
    """把从这一页挪走的句挪回来；整页并掉了的重新立起来。"""
    book = editor.book
    if page.merged_into is not None:
        page.merged_into = None
        book.merged.pop(page.path, None)
        book.put(page)
    left = await editor.session.scalars(
        select(KnowledgeRevision.statement_id).where(
            KnowledgeRevision.edition == book.edition,
            KnowledgeRevision.action == "move",
            KnowledgeRevision.before["page"].astext == page.path,
        )
    )
    for value in sorted({value for value in left if value is not None}):
        row = book.statements.get(value)
        if row is not None and row.page_id != page.id:
            editor.move(row, page, " / ".join(headings(row.section)), "原来的页隐藏了")


async def switch(session: AsyncSession, to: str, now: datetime) -> None:
    """换正本。去平台：影子版成为 live，原来的 live 存档；退回：反过来，平台那份仍是影子版。

    Raises:
        EditError: 没有可以换上去的那一份
    """
    await lock(session)
    if await source_of(session) == to:
        raise EditError("正本已经在那边了，没有切换")
    since = await switched_at(session)
    for key, value in ((SOURCE_KEY, to), (SWITCHED_KEY, now.isoformat())):
        await session.execute(
            upsert(Setting)
            .values(key=key, value=value)
            .on_conflict_do_update(
                index_elements=[Setting.key],
                set_={"value": value, "updated_at": func.clock_timestamp()},
            )
        )
    wanted = SHADOW if to == PLATFORM else ARCHIVE
    has = await session.scalar(
        select(func.count()).select_from(KnowledgePage).where(KnowledgePage.edition == wanted)
    )
    if not has:
        raise EditError(
            "还没有影子版，先打开「平台编译（影子）」跑几天再切换"
            if to == PLATFORM
            else "切换前的那一份已经清理掉了，不能退回"
        )
    if to == PLATFORM:
        await session.execute(delete(KnowledgePage).where(KnowledgePage.edition == ARCHIVE))
        await _rename(session, LIVE, ARCHIVE)
        await _rename(session, SHADOW, LIVE)
        # 工作目录那一套不再编译：排着队的条目按平台的结果记。
        await session.execute(
            update(KnowledgeItem)
            .where(KnowledgeItem.status == "pending", KnowledgeItem.placed == "done")
            .values(status="compiled", compiled_at=now)
        )
        await session.execute(
            update(KnowledgeItem)
            .where(KnowledgeItem.lapsed, KnowledgeItem.status.in_(("pending", "compiled")))
            .values(status="retracted")
        )
        await session.execute(
            update(KnowledgeItem).where(KnowledgeItem.lapsed).values(lapsed=False)
        )
        return
    await session.execute(delete(KnowledgePage).where(KnowledgePage.edition == SHADOW))
    await _rename(session, LIVE, SHADOW)
    await _rename(session, ARCHIVE, LIVE)
    # 切到平台之后才编进去的条目，工作目录里没有：重新排队。
    if since is not None:
        # 平台判断失效的，对工作目录里原有的内容不算数。
        await session.execute(
            update(KnowledgeItem)
            .where(KnowledgeItem.status == "retracted", KnowledgeItem.compiled_at < since)
            .values(status="compiled", lapsed=True)
        )
        await session.execute(
            update(KnowledgeItem)
            .where(KnowledgeItem.status == "compiled", KnowledgeItem.compiled_at >= since)
            .values(status="pending", attempts=0, compiled_at=None)
        )


async def switched_at(session: AsyncSession) -> datetime | None:
    """上一次换正本的时间。"""
    value = await session.scalar(select(Setting.value).where(Setting.key == SWITCHED_KEY))
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


async def drop_archive(session: AsyncSession, now: datetime) -> int:
    """切换满期后删掉旧的一份，返回删了几页。"""
    switched = await switched_at(session)
    if switched is None or now - switched < timedelta(days=ARCHIVE_DAYS):
        return 0
    result = await session.execute(delete(KnowledgePage).where(KnowledgePage.edition == ARCHIVE))
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


async def purge(session: AsyncSession, gone: Collection[int], *, live: bool) -> int:
    """把已清除的条目从平台保管的各个版本里去掉，历史里的正文也一起清空；返回动了几句。

    `live` 为假时不动 live：正本在工作目录里，由清除回合去掉再同步过来。
    """
    if not gone:
        return 0
    editions = [SHADOW, ARCHIVE] + ([LIVE] if live else [])
    rows = (
        await session.execute(
            select(KnowledgeStatement)
            .join(KnowledgeCitation, KnowledgeCitation.statement_id == KnowledgeStatement.id)
            .join(KnowledgePage, KnowledgePage.id == KnowledgeStatement.page_id)
            .where(KnowledgePage.edition.in_(editions), KnowledgeCitation.item_id.in_(gone))
            .distinct()
        )
    ).scalars()
    touched = list(rows)
    ids = [row.id for row in touched]
    # 改过又撤销的，句子上已经没有这条依据，历史里还有当时的原文。
    values = sorted(gone)
    where = [KnowledgeRevision.statement_id.in_(ids)]
    for start in range(0, len(values), PURGE_CHUNK):
        listed = "|".join(str(value) for value in values[start : start + PURGE_CHUNK])
        where += [
            func.coalesce(cast(side, Text), "").op("~")(rf"K-({listed})\M")
            for side in (KnowledgeRevision.before, KnowledgeRevision.after)
        ]
    for one in where:
        await session.execute(
            update(KnowledgeRevision).where(one).values(before=None, after=None, reason="已清除")
        )
    if not ids:
        return 0
    for row in touched:
        left = without(row.text, gone)
        if left is not None:
            row.text = left
            continue
        # 同一句里别的来源跟着没了着落，重新编。
        await session.execute(
            update(KnowledgeItem)
            .where(
                KnowledgeItem.id.in_(
                    select(KnowledgeCitation.item_id).where(
                        KnowledgeCitation.statement_id == row.id
                    )
                ),
                KnowledgeItem.id.not_in(gone),
                KnowledgeItem.status.in_(("pending", "compiled")),
            )
            .values(placed=None, place_attempts=0)
        )
        row.text, row.status, row.changed_on = "", "withdrawn", datetime.now(UTC).date()
        row.disputes = None
    touched_pages = {row.page_id for row in touched}
    # 说明是从正文取的，说不清有没有带出来：一并清空。
    await session.execute(
        update(KnowledgePage)
        .where(KnowledgePage.id.in_(touched_pages))
        .values(summary="", version=KnowledgePage.version + 1, updated_at=func.now())
    )
    await session.execute(
        delete(KnowledgeCitation).where(
            KnowledgeCitation.item_id.in_(gone), KnowledgeCitation.statement_id.in_(ids)
        )
    )
    return len(ids)


async def retract(
    session: AsyncSession, present: Mapping[str, Collection[str]], *, settle: bool
) -> list[int]:
    """规则文档里已经没有的段：只由它们支持的条目失效。`present` 是每个员工现在全部的段。

    `settle` 为假时正本还在工作目录里：只记在影子版一侧，不影响大家查到的。

    段挪了位置、内容没变的，在这个员工的全部文档里还找得到同样的哈希，不算没了。
    """
    gone: list[int] = []
    for key, hashes in present.items():
        rows = await session.execute(
            select(KnowledgeItem.id, KnowledgeItem.source_parts).where(
                KnowledgeItem.source_kind == "rules",
                KnowledgeItem.source_ref == f"rules:{key}",
                KnowledgeItem.status.in_(("pending", "compiled")),
                ~KnowledgeItem.lapsed,
                func.cardinality(KnowledgeItem.source_parts) > 0,
            )
        )
        gone += [
            item_id
            for item_id, parts in rows.all()
            if not any(part.rpartition("#")[2] in hashes for part in parts)
        ]
    if gone:
        mark: dict[str, Any] = {"status": "retracted"} if settle else {"lapsed": True}
        await session.execute(
            update(KnowledgeItem).where(KnowledgeItem.id.in_(gone)).values(**mark)
        )
    return gone


def refresh(editor: Editor) -> None:
    """依据全部失效的句转为待确认；有了新依据的恢复；太久没有新依据的撤下。"""
    book = editor.book
    for row in list(book.statements.values()):
        if row.origin == "human" or row.status not in ("current", "unconfirmed"):
            continue
        cites = [book.items[value] for value in book.cites[row.id] if value in book.items]
        if not cites:
            continue
        if any(usable(item) for item in cites):
            if row.lost_on is not None:
                editor.change(row, "regain", status="current", lost_on=None)
        elif row.lost_on is None and row.status == "current":
            editor.change(
                row, "lose", "依据的原文已经删掉或改掉", status="unconfirmed", lost_on=editor.today
            )
        elif row.lost_on and editor.today - row.lost_on >= timedelta(days=LOST_DAYS):
            editor.withdraw(row, f"{LOST_DAYS} 天没有新的依据")


async def compare(session: AsyncSession) -> dict[str, dict[str, int]]:
    """各个版本有多少页、多少句，给管理员对照。"""
    out: dict[str, dict[str, int]] = {}
    rows = await session.execute(
        select(KnowledgePage.edition, func.count())
        .where(KnowledgePage.merged_into.is_(None))
        .group_by(KnowledgePage.edition)
    )
    for edition, count in rows.all():
        out[edition] = {"pages": count}
    rows = await session.execute(
        select(KnowledgePage.edition, KnowledgeStatement.status, func.count())
        .join(KnowledgeStatement, KnowledgeStatement.page_id == KnowledgePage.id)
        .group_by(KnowledgePage.edition, KnowledgeStatement.status)
    )
    for edition, status, count in rows.all():
        out.setdefault(edition, {"pages": 0})[status] = count
    return out


async def waiting(session: AsyncSession) -> int:
    """平台这一份还没处理的条目数。"""
    return int(
        await session.scalar(select(func.count()).select_from(KnowledgeItem).where(unplaced())) or 0
    )


def unplaced() -> Any:
    """平台还没给去处的条目；命中规则过滤的（没有正文）、清除和失效的不算。"""
    return (
        KnowledgeItem.placed.is_(None)
        & ~KnowledgeItem.lapsed
        & (KnowledgeItem.text != "")
        & or_(
            KnowledgeItem.status.in_(("pending", "compiled")),
            KnowledgeItem.dropped_reason == "not_compiled",
        )
    )
