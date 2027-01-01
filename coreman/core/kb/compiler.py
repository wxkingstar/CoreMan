"""平台自己编译知识库的一次运行：条目落句 → 依据失效 → 按架构文档复核 → 整理。

由 runner 在收集和抽取之后调用。正本在工作目录里时，它写影子版，不影响大家看到的；切到平台后写
正本。每一步都是「给模型看一份、它回一份清单、程序核对后在一个事务里写」，模型读不到也写不了库。
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.db.models import Bot, KnowledgeItem, KnowledgePage
from coreman.core.kb import changes, editions, extract, sources, upkeep, wiki
from coreman.core.logging import get_logger
from coreman.core.settings_store import SettingsStore

log = get_logger(__name__)

RECHECK_KEY = "knowledge.platform_recheck"
SEEN_KEY = "knowledge.platform_tidy"
SEEN_KEPT = 4_000
# 每晚合并重复的句最多问几轮。
PAIR_ROUNDS = 4
ACTIONS = {
    "new_page": "新建 {} 页",
    "add": "新增 {} 句",
    "cite": "补依据 {} 句",
    "revise": "改写 {} 句",
    "supersede": "取代 {} 句",
    "merge": "合并 {} 句",
    "move": "归位 {} 句",
    "merge_page": "并掉 {} 页",
    "retire": "收进历史 {} 句",
    "doubt": "标待确认 {} 句",
    "affirm": "确认 {} 句",
    "lose": "依据失效 {} 句",
    "regain": "恢复 {} 句",
    "withdraw": "撤下 {} 句",
}

# 问一轮模型：（系统提示，正文）→ 回复。
Ask = Callable[[str, str], Awaitable[str]]


class Stopped(Exception):
    """额度不够或到时间了：做到哪算哪，剩下的下次接着。"""


@dataclass
class Job:
    factory: async_sessionmaker[AsyncSession]
    store: SettingsStore
    bot: Bot
    edition: str
    today: date
    keywords: Sequence[str]
    run_id: int
    ask: Ask
    counts: Counter[str] = field(default_factory=Counter)
    placed: int = 0
    skipped: int = 0
    failed: int = 0
    downgraded: int = 0
    rechecked: list[str] = field(default_factory=list)

    @property
    def settle(self) -> bool:
        return self.edition == editions.LIVE

    def report(self) -> dict[str, Any]:
        return {
            "edition": self.edition,
            "placed": self.placed,
            "skipped": self.skipped,
            "failed": self.failed,
            "downgraded": self.downgraded,
            "changes": dict(self.counts),
            "rechecked": self.rechecked,
        }

    def summary(self) -> str:
        done = [
            text.format(self.counts[name]) for name, text in ACTIONS.items() if self.counts[name]
        ]
        waiting = [f"依据不够、先待确认 {self.downgraded} 句"] if self.downgraded else []
        return "、".join(done + waiting)

    async def editor(self, session: AsyncSession, given: Sequence[changes.View]) -> editions.Editor:
        return await upkeep.fresh(
            session,
            self.edition,
            given,
            today=self.today,
            keywords=self.keywords,
            run_id=self.run_id,
        )


async def prepare(factory: async_sessionmaker[AsyncSession]) -> dict[str, int] | None:
    """还没有影子版就从现在的内容复制一份；已经有了返回 None。"""
    async with factory() as session:
        found = await session.scalar(
            select(func.count())
            .select_from(KnowledgePage)
            .where(KnowledgePage.edition == editions.SHADOW)
        )
        if found:
            return None
        counts = await editions.start_shadow(session)
        await session.commit()
        return counts


async def place(job: Job) -> None:
    """把还没有去处的条目一批批落到句子上。"""
    tried: set[int] = set()
    while True:
        async with job.factory() as session:
            items = list(
                (
                    await session.execute(
                        select(KnowledgeItem)
                        .where(editions.unplaced(), KnowledgeItem.id.not_in(tried))
                        .order_by(KnowledgeItem.id)
                        .limit(changes.CHUNK)
                    )
                ).scalars()
            )
            if not items:
                return
            book = await editions.load(session, job.edition)
            named = await editions.names(session)
            session.expunge_all()
        tried.update(item.id for item in items)
        for attempt in range(2):
            try:
                await _place(job, book, items, named)
                break
            except editions.Conflict:
                # 刚有人在网页上改过：重新看一遍再来，还撞上就留到下次。
                if attempt:
                    log.info("kb_place_conflict", items=len(items))
                    break
                async with job.factory() as session:
                    book = await editions.load(session, job.edition)
                    left = await session.scalars(
                        select(KnowledgeItem)
                        .where(
                            editions.unplaced(), KnowledgeItem.id.in_([item.id for item in items])
                        )
                        .order_by(KnowledgeItem.id)
                    )
                    items = list(left)
                    session.expunge_all()
                if not items:
                    break


def better(
    old: list[changes.Op], new: list[changes.Op], errors: Sequence[str], field_: str
) -> list[changes.Op]:
    """重问之后用哪一次的：新的没有问题就用它，不然用安排得更全的那次。"""

    def covered(ops: list[changes.Op]) -> int:
        return len({value for op in ops for value in getattr(op, field_)})

    return new if not errors or covered(new) >= covered(old) else old


async def _place(
    job: Job, book: editions.Book, items: Sequence[KnowledgeItem], named: dict[str, str]
) -> None:
    finder = await asyncio.to_thread(changes.Finder, book)
    given = changes.view(
        book, [finder.find(f"{item.topic} {item.text}", changes.PER_ITEM) for item in items]
    )
    ids = {item.id for item in items}
    text = changes.content(book, given, items, job.today, named)
    ops: list[changes.Op] = []
    errors: list[str] = []
    for attempt in range(2):
        output = await job.ask(changes.PROMPT, text + (changes.problems(errors) if attempt else ""))
        try:
            found, errors = changes.parse(output, book, given, ids)
        except extract.ParseError as exc:
            found, errors = [], [str(exc)]
        ops = better(ops, found, errors, "items")
        if not errors:
            break
    if errors:
        log.warning("kb_changes_rejected", errors=errors[:10])
    async with job.factory() as session:
        editor = await job.editor(session, [given])
        locked = await changes.lock_items(session, ids)
        done = await changes.apply(editor, ops, locked, settle=job.settle)
        results = Counter(item.placed for item in locked.values())
        await session.commit()
    job.counts.update(done.counts)
    job.downgraded += done.downgraded
    job.placed += results["done"]
    job.skipped += results["skipped"]
    job.failed += results["failed"]


async def lapse(job: Job, present: Mapping[str, frozenset[str]]) -> None:
    """规则文档里删掉、改掉的段：条目失效，全靠它们的句转为待确认；太久没有新依据的撤下。"""
    async with job.factory() as session:
        editor = await job.editor(session, [])
        gone = await editions.retract(session, present, settle=job.settle)
        for value in gone:
            if value in editor.book.items:
                await session.refresh(editor.book.items[value])
        editions.refresh(editor)
        editor.judge()
        await editor.finish()
        await session.commit()
    job.counts.update(editor.counts)


async def recheck(
    job: Job, docs: Mapping[str, tuple[str, str]], order: Callable[..., list[str]], state: Any
) -> None:
    """架构现状文档变了的员工，按文档复核它管得到的句；一次最多几个，其余的下次接着。"""
    seen = state(await job.store.get(RECHECK_KEY))
    for key in order(docs, seen):
        name, doc = docs[key]
        mark = sources.digest(f"{wiki.RECHECK_RULES}\n{doc}")
        if seen.get(key, {}).get("mark") == mark:
            continue
        if len(job.rechecked) >= wiki.RECHECK_PER_RUN:
            return
        async with job.factory() as session:
            book = await editions.load(session, job.edition)
            session.expunge_all()
        given = await asyncio.to_thread(upkeep.about, book, key, name, doc)
        if given.statements:
            output = await job.ask(
                upkeep.RECHECK_PROMPT,
                upkeep.recheck_content(book, given, name, doc, job.today.isoformat()),
            )
            try:
                ops, errors = upkeep.parse_recheck(output, given)
            except extract.ParseError as exc:
                ops, errors = [], [str(exc)]
            if errors:
                log.warning("kb_recheck_rejected", bot_key=key, errors=errors[:10])
            try:
                async with job.factory() as session:
                    editor = await job.editor(session, [given])
                    await upkeep.recheck(editor, ops, key, doc, job.run_id, job.bot.id)
                    await session.commit()
            except editions.Conflict:
                continue
            job.counts.update(editor.counts)
        job.rechecked.append(key)
        seen[key] = {"mark": mark, "at": datetime.now().astimezone().isoformat()}
        await job.store.set(RECHECK_KEY, seen)


async def tidy(job: Job) -> None:
    """合并重复的句，归并决策流水页、碎页和太长的页；看过决定不动的记下来，不再每晚重问。"""
    raw = await job.store.get(SEEN_KEY)
    seen: list[str] = [str(item) for item in raw] if isinstance(raw, list) else []

    async def remember(marks: Sequence[str]) -> None:
        seen.extend(marks)
        del seen[:-SEEN_KEPT]
        await job.store.set(SEEN_KEY, seen)

    async with job.factory() as session:
        editor = await job.editor(session, [])
        upkeep.fold_changed(editor)
        await editor.finish()
        await session.commit()
    job.counts.update(editor.counts)
    for _ in range(PAIR_ROUNDS):
        book = await _book(job)
        found = await asyncio.to_thread(upkeep.similar, book, set(seen))
        if not found:
            break
        rows = [book.statements[value] for pair in found for value in pair]
        given = changes.View(rows, {row.page_id: book.page_of(row).version for row in rows})
        output = await job.ask(upkeep.PAIRS_PROMPT, upkeep.pairs_content(book, found))
        try:
            merges = upkeep.parse_pairs(output, found)
        except extract.ParseError:
            log.warning("kb_pairs_unparsed")
            break
        try:
            async with job.factory() as session:
                editor = await job.editor(session, [given])
                for keep, drop in merges:
                    await upkeep.merge(editor, keep, drop)
                await editor.finish()
                await session.commit()
        except editions.Conflict:
            break
        job.counts.update(editor.counts)
        await remember([upkeep.pair_key(pair) for pair in found])
    for _ in range(upkeep.PAGES_PER_RUN):
        book = await _book(job)
        waiting = upkeep.jobs(book, set(seen))
        if not waiting:
            return
        page = book.pages[waiting[0].path]
        await _regroup(job, book, waiting[0])
        # 版本变了（挪走过几句）下次还会再看；没动的不再问。
        await remember([f"{page.path}@{page.version}"])


async def _regroup(job: Job, book: editions.Book, task: upkeep.Job) -> None:
    mine, near = await asyncio.to_thread(upkeep.page_view, book, task)
    system, text = upkeep.page_content(book, task, mine, near)
    ops: list[changes.Op] = []
    errors: list[str] = []
    for attempt in range(2):
        output = await job.ask(system, text + (changes.problems(errors) if attempt else ""))
        try:
            found, errors = upkeep.parse_page(output, book, task, mine, near)
        except extract.ParseError as exc:
            found, errors = [], [str(exc)]
        ops = better(ops, found, errors, "s")
        if not errors:
            break
    if errors:
        log.warning("kb_regroup_incomplete", page=task.path, errors=errors[:10])
    if pairs := upkeep.merging(book, ops):
        # 话题相近不等于说了同一件事：要删的逐句再核对一遍，会丢信息的改成挪过去。
        output = await job.ask(upkeep.SAME_PROMPT, upkeep.same_content(book, pairs.values()))
        try:
            same = upkeep.parse_same(output)
        except extract.ParseError:
            log.warning("kb_same_unparsed", page=task.path)
            same = set()
        ops = upkeep.keep_details(book, ops, pairs, same)
    try:
        async with job.factory() as session:
            editor = await job.editor(session, [mine, near])
            await upkeep.regroup(editor, task, ops)
            await session.commit()
    except editions.Conflict:
        return
    job.counts.update(editor.counts)


async def _book(job: Job) -> editions.Book:
    async with job.factory() as session:
        book = await editions.load(session, job.edition)
        session.expunge_all()
    return book
