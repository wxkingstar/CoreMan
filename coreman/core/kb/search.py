"""查知识库：能给 AI 员工和成员看的内容、每句可不可信、按小节检索。

全部在进程内算：中文按相邻两字切词，BM25 打分，不用数据库扩展、向量库和外部服务。索引按内容的
指纹缓存，内容变了（同步、隐藏或放开、清除条目、改敏感词）下一次查询就重建。

不给的内容在建索引时就挡在外面，搜索、读页、网页浏览用的是同一份：

- 扣下和隐藏的页；依据里有已清除条目的句。
- 待确认的句。没有正式来源、又像在定规矩的（必须、禁止、谁审批、额度）也按待确认处理。
- 带敏感词的句；管理员看过放开的页，放开时已有的敏感词不再挡。

「有依据」指句子的每一组来源标记里，都至少有一条来自规则文档、系统目录、名录、定时任务或调用
统计，而且是材料明确写了的；只有任务、群聊，或从上下文推断的（句里自己写着「（推断）」也算），都是
「仅供参考」。
"""

from __future__ import annotations

import asyncio
import math
import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import func, literal, select
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    KnowledgeCitation,
    KnowledgeItem,
    KnowledgePage,
    KnowledgeStatement,
)
from coreman.core.kb import pages, wiki
from coreman.core.text_search import tokens, units

K1 = 1.2
B = 0.6
FORMAL = frozenset({"rules", "catalog", "roster", "cron", "usage"})
READABLE = ("visible", "released")
BACKED, REFERENCE = "有依据", "仅供参考"
# 没有正式来源时，像在定规矩的说法要人确认了才给。
RULE = re.compile(r"必须|禁止|不得|不准|不允许|严禁|一律|审批|批准|放行|额度|限额")
# 查询里不带信息的说法；去掉后两边的字不会连成一个词。
_FILLER = re.compile(
    r"请问|怎么样|怎么|如何|什么|哪个|哪些|哪里|哪位|谁|多少|是不是|是否|可以|能不能|一下"
    r"|负责|归属|属于|意思|[的了吗呢吧啊是归找]"
)
# 决策流水页又长又杂，同样命中时排在专门的页后面。
_WEIGHTS = {"decisions": 0.6}
# 查询里有信息量的词命中不到这么多，就当没有。
MIN_COVERAGE = 0.34
TITLE_BONUS = 1.5
PER_PAGE = 2
LINES_PER_HIT = 3


@dataclass(frozen=True)
class Line:
    """给出去的最小一句：一行列表、一段话，或表格里的一行（带上表头）。"""

    id: int
    text: str
    backed: bool
    on: date | None


@dataclass
class Section:
    page: PageDoc
    trail: tuple[str, ...]
    history: bool
    lines: list[Line] = field(default_factory=list)

    @property
    def name(self) -> str:
        return " / ".join(self.trail)


@dataclass(frozen=True)
class Block:
    """整页显示用的一句，表格保持原样。"""

    section: str
    text: str
    backed: bool
    history: bool


@dataclass
class PageDoc:
    path: str
    title: str
    topic: str
    summary: str
    updated_at: datetime
    blocks: list[Block] = field(default_factory=list)
    # 没给出去的句数：待确认的，和带敏感词的。
    unconfirmed: int = 0
    withheld: int = 0
    # 标题的词：查询点到标题的页是专门讲它的。
    words: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Hit:
    section: Section
    lines: tuple[Line, ...]
    score: float


@dataclass(frozen=True)
class Source:
    """支持一句话的一条条目。"""

    formal: bool
    on: date | None


@dataclass(frozen=True)
class RawStatement:
    id: int
    section: str
    text: str
    status: str
    # 人写的或人确认过的：算有依据，日期是写下或确认的那天。
    human: bool = False
    on: date | None = None


@dataclass(frozen=True)
class RawPage:
    path: str
    title: str
    topic: str
    summary: str
    updated_at: datetime
    allowed_words: frozenset[str]
    statements: Sequence[RawStatement]


def backing(text: str, sources: Mapping[int, Source]) -> tuple[bool, date | None]:
    """这段话有没有依据，以及最近的依据日期。一段话里有几组来源标记的，每一组都要有。"""
    groups = [wiki.cited({"": marker}) for marker in pages.markers(text)]
    known = [[sources[item] for item in group if item in sources] for group in groups]
    formal = bool(groups) and all(any(s.formal for s in group) for group in known)
    backed = formal and "（推断" not in text
    used = [s for group in known for s in group if s.formal or not backed]
    return backed, max((s.on for s in used if s.on), default=None)


def _cells(row: str) -> list[str]:
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", row.strip().strip("|"))]


def split_table(text: str) -> Iterable[str]:
    """表格拆成行，每行带上表头，单独拿出来也看得懂；其余原样。"""
    rows = text.split("\n")
    if len(rows) < 3 or not rows[0].lstrip().startswith("|"):
        yield text
        return
    header = _cells(rows[0])
    for row in rows[2:]:
        cells = _cells(row)
        named = zip(header, cells, strict=False) if len(cells) == len(header) else ()
        yield "；".join(f"{n}：{c}" if n else c for n, c in named if c) or " ".join(cells)


def _linked(path: str, text: str, known: Mapping[str, str]) -> str:
    """链接换成能拿去 `knowledge_read` 的页面路径；打不开的页和站外地址只留文字。"""

    def swap(found: re.Match[str]) -> str:
        label, target = found[1], found[2].partition("#")[0]
        if "://" not in target and target.endswith(".md"):
            page = posixpath.normpath(posixpath.join(posixpath.dirname(path), target[:-3]))
            if page in known:
                return f"{label}〔页面 {known[page]}〕"
        return label

    return re.sub(r"!?\[([^\]]*)\]\(([^)\s]*)[^)]*\)", swap, text)


class Index:
    def __init__(
        self,
        raw: Sequence[RawPage],
        sources: Mapping[int, Source],
        keywords: Sequence[str],
        *,
        stamp: str = "",
        merged: Mapping[str, str] | None = None,
    ) -> None:
        self.stamp = stamp
        # 并进别的页的旧路径 → 现在的路径。
        self.merged = dict(merged or {})
        self.pages: dict[str, PageDoc] = {}
        self.lines: dict[int, tuple[str, str]] = {}
        self.sections: list[Section] = []
        self._postings: defaultdict[str, list[tuple[int, int]]] = defaultdict(list)
        self._lengths: list[int] = []
        known = {page.path: page.path for page in raw}
        known.update((old, new) for old, new in self.merged.items() if new in known)
        for page in raw:
            self._add(page, sources, keywords, known)
        self._average = sum(self._lengths) / len(self._lengths) if self._lengths else 0.0

    def _add(
        self,
        raw: RawPage,
        sources: Mapping[int, Source],
        keywords: Sequence[str],
        known: Mapping[str, str],
    ) -> None:
        words = [word for word in keywords if word not in raw.allowed_words]
        summary = "" if pages.words_in(raw.summary, words) else raw.summary
        doc = PageDoc(raw.path, raw.title, raw.topic, summary, raw.updated_at)
        doc.words = frozenset(tokens(raw.title))
        sections: dict[tuple[str, bool], Section] = {}
        for item in sorted(raw.statements, key=lambda row: pages.moved(row.section, row.status)):
            where = pages.shown_in(item.section, item.status)
            if pages.words_in(item.text, words):
                doc.withheld += 1
                continue
            backed = item.human or backing(item.text, sources)[0]
            if item.status == "unconfirmed" or (
                item.status == "current" and not backed and self._pending(item.text, sources)
            ):
                doc.unconfirmed += 1
                continue
            history = item.status == "superseded"
            text = _linked(raw.path, item.text, known)
            doc.blocks.append(Block(where, text, backed, history))
            self.lines[item.id] = (raw.path, item.text)
            trail = tuple(pages.plain(head.lstrip("#")) for head in where.split("\n") if head)
            section = sections.setdefault((where, history), Section(doc, trail, history))
            for part in split_table(text):
                basis = (True, item.on) if item.human else backing(part, sources)
                section.lines.append(Line(item.id, part, *basis))
        if doc.unconfirmed and RULE.search(summary):
            # 说明没有来源标记，说不清里面的规矩是不是扣下的那一句。
            doc.summary = ""
        if not doc.blocks:
            return
        self.pages[doc.path] = doc
        for section in sections.values():
            number = len(self.sections)
            self.sections.append(section)
            counts = Counter(tokens(section.page.title) * 3 + tokens(section.name) * 2)
            counts.update(tokens(section.page.summary))
            for line in section.lines:
                counts.update(tokens(pages.plain(line.text)))
            self._lengths.append(sum(counts.values()))
            for token, count in counts.items():
                self._postings[token].append((number, count))

    @staticmethod
    def _pending(text: str, sources: Mapping[int, Source]) -> bool:
        """没有正式来源、又像在定规矩：表格按行看，有一行这样就整张待确认。"""
        return any(
            RULE.search(pages.plain(part)) is not None and not backing(part, sources)[0]
            for part in split_table(text)
        )

    def _idf(self, token: str) -> float:
        seen = len(self._postings.get(token, ()))
        return math.log(1 + (len(self.sections) - seen + 0.5) / (seen + 0.5))

    def _words(self, part: set[str]) -> set[str]:
        """去掉两个词相接处凑出来的两个字：「订单系统」里的「单系」哪里都没有，不该算没命中。"""
        seen = {token for token in part if token in self._postings}
        ends, starts = {token[-1] for token in seen}, {token[0] for token in seen}
        return {
            token
            for token in part
            if token in seen or token[0] not in ends or token[-1] not in starts
        }

    def search(
        self,
        query: str,
        *,
        topics: Sequence[str] = (),
        history: bool = False,
        limit: int = 8,
        coverage: float = MIN_COVERAGE,
    ) -> list[Hit]:
        """按小节打分。命中程度相近的，有依据的在前，再看日期。"""
        parts = [self._words(part) for part in units(_FILLER.sub(" ", query))]
        wanted = {token: self._idf(token) for part in parts for token in part}
        # 命中了多少：查询里每个词、每段中文各占一份，免得一段长的说法盖过真正要找的那个词。
        shares: defaultdict[str, float] = defaultdict(float)
        for part in parts:
            whole = sum(wanted[token] for token in part) * len(parts)
            for token in part:
                shares[token] += wanted[token] / whole
        scores: defaultdict[int, float] = defaultdict(float)
        covered: defaultdict[int, float] = defaultdict(float)
        for token, idf in wanted.items():
            for number, count in self._postings.get(token, ()):
                norm = K1 * (1 - B + B * self._lengths[number] / self._average)
                scores[number] += idf * count * (K1 + 1) / (count + norm)
                covered[number] += shares[token]
        ranked: list[tuple[float, Section]] = []
        for number, score in scores.items():
            section, share = self.sections[number], covered[number]
            if (
                share >= coverage
                and (history or not section.history)
                and (not topics or section.page.topic in topics)
            ):
                named = sum(part for token, part in shares.items() if token in section.page.words)
                weight = _WEIGHTS.get(section.page.topic, 1.0) * (1 + TITLE_BONUS * named)
                ranked.append((score * share * weight, section))
        ranked.sort(key=lambda item: -item[0])
        ranked = ranked[: limit * 5]
        if not ranked:
            return []
        top = ranked[0][0]
        hits = [Hit(section, self._pick(section, wanted), score) for score, section in ranked]
        hits.sort(
            key=lambda hit: (
                -round(hit.score / top, 1),
                not any(line.backed for line in hit.lines),
                -max((line.on.toordinal() for line in hit.lines if line.on), default=0),
                -hit.score,
            )
        )
        out: list[Hit] = []
        per_page: Counter[str] = Counter()
        for hit in hits:
            if per_page[hit.section.page.path] < PER_PAGE:
                per_page[hit.section.page.path] += 1
                out.append(hit)
        return out[:limit]

    @staticmethod
    def _pick(section: Section, wanted: Mapping[str, float]) -> tuple[Line, ...]:
        """小节里最对得上查询的几句，按原来的顺序；靠标题命中的给开头几句。"""
        marks: list[tuple[float, int]] = []
        for number, line in enumerate(section.lines):
            found = set(tokens(pages.plain(line.text)))
            marks.append((-sum(idf for token, idf in wanted.items() if token in found), number))
        best = sorted(marks)[:LINES_PER_HIT]
        if best[0][0] < 0:
            best = [mark for mark in best if mark[0] < best[0][0] * 0.3]
        return tuple(section.lines[number] for _, number in sorted(best, key=lambda m: m[1]))

    def nearest(self, name: str, limit: int = 3) -> list[PageDoc]:
        """名字最像的几页，给打错路径的调用一个去处。"""
        asked = set(tokens(name))
        marks = [
            (-len(asked & set(tokens(f"{doc.title} {doc.path}"))), path)
            for path, doc in self.pages.items()
        ]
        return [self.pages[path] for mark, path in sorted(marks)[:limit] if mark < 0]


async def _stamp(session: AsyncSession, keywords: Sequence[str]) -> str:
    """内容的指纹。句有增删改时页的 `updated_at` 会变；清除条目、补上引用单独计数。"""
    mark = func.concat_ws(
        "|",
        KnowledgePage.id,
        KnowledgePage.path,
        KnowledgePage.title,
        KnowledgePage.summary,
        KnowledgePage.visibility,
        func.array_to_string(KnowledgePage.held_for, ","),
        KnowledgePage.updated_at,
        KnowledgePage.merged_into,
    )
    marks = func.string_agg(func.md5(mark), aggregate_order_by(literal(""), KnowledgePage.id))
    content = (
        select(func.md5(func.coalesce(marks, "")))
        .where(KnowledgePage.edition == "live")
        .scalar_subquery()
    )
    purged = (
        select(func.count())
        .where(KnowledgeItem.status.in_(("purged", "retracted")))
        .scalar_subquery()
    )
    cites = select(func.count()).select_from(KnowledgeCitation).scalar_subquery()
    row = (await session.execute(select(content, purged, cites))).one()
    return "|".join(str(part) for part in (*row, ",".join(keywords)))


async def _read(
    session: AsyncSession,
) -> tuple[list[RawPage], dict[int, Source], dict[str, str]]:
    settled = set(
        (await session.execute(select(KnowledgePage.id).where(pages.settled()))).scalars()
    )
    by_page: defaultdict[int, list[RawStatement]] = defaultdict(list)
    rows = await session.execute(
        select(
            KnowledgeStatement.page_id,
            KnowledgeStatement.id,
            KnowledgeStatement.section,
            KnowledgeStatement.text,
            KnowledgeStatement.status,
            KnowledgeStatement.origin == "human",
            KnowledgeStatement.changed_on,
        )
        .join(KnowledgePage, KnowledgePage.id == KnowledgeStatement.page_id)
        .where(
            KnowledgePage.edition == "live",
            KnowledgePage.visibility.in_(READABLE),
            KnowledgeStatement.status != "withdrawn",
            pages.readable(),
        )
        .order_by(KnowledgeStatement.page_id, KnowledgeStatement.position)
    )
    for page_id, *rest in rows.all():
        by_page[page_id].append(RawStatement(*rest))
    raw = [
        RawPage(
            path=row.path,
            title=row.title,
            topic=row.topic,
            summary=row.summary if row.id in settled else "",
            updated_at=row.updated_at,
            allowed_words=frozenset(row.held_for if row.visibility == "released" else ()),
            statements=by_page[row.id],
        )
        for row in (
            await session.execute(
                select(KnowledgePage)
                .where(
                    KnowledgePage.edition == "live",
                    KnowledgePage.visibility.in_(READABLE),
                    KnowledgePage.merged_into.is_(None),
                )
                .order_by(KnowledgePage.topic, KnowledgePage.path)
            )
        ).scalars()
    ]
    cited = select(KnowledgeCitation.item_id).distinct()
    sources = {
        item_id: Source(
            # 原文已经删掉或改掉的条目，不再是正式来源。
            kind in FORMAL and confidence == "stated" and status != "retracted",
            on,
        )
        for item_id, kind, confidence, status, on in (
            await session.execute(
                select(
                    KnowledgeItem.id,
                    KnowledgeItem.source_kind,
                    KnowledgeItem.confidence,
                    KnowledgeItem.status,
                    KnowledgeItem.occurred_on,
                ).where(KnowledgeItem.id.in_(cited))
            )
        ).all()
    }
    merged = {
        path: into
        for path, into in (
            await session.execute(
                select(KnowledgePage.path, KnowledgePage.merged_into).where(
                    KnowledgePage.edition == "live", KnowledgePage.merged_into.is_not(None)
                )
            )
        ).all()
    }
    return raw, sources, merged


_current: Index | None = None
_building: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}


async def index(session: AsyncSession, keywords: Sequence[str]) -> Index:
    """当前内容的索引；没变就用上一次建好的。"""
    global _current
    stamp = await _stamp(session, keywords)
    if _current is not None and _current.stamp == stamp:
        return _current
    async with _building.setdefault(asyncio.get_running_loop(), asyncio.Lock()):
        if _current is not None and _current.stamp == stamp:
            return _current
        raw, sources, merged = await _read(session)
        _current = await asyncio.to_thread(
            Index, raw, sources, list(keywords), stamp=stamp, merged=merged
        )
        return _current
