"""知识库的一次运行：清除 → 编译存量 → 收集 → 抽取 → 规则过滤 → 入库 → 编译 → 检查 → 体检。

先做清除（有条目被管理员删掉或所在的群进了黑名单），再把上次没编完的条目编进去，然后才读新的
材料：额度紧的时候，已经抽出来的东西先落页。

配置和进度都在 settings 表里（键以 `knowledge.` 开头）：承接员工、开关、额度阈值、每天几点跑、
审阅频率、敏感群名关键词、各来源的进度位置、最近一次运行。运行记录在 `knowledge_runs`，见过的群
在 `knowledge_chats`。

冷启动就是把进度清空后按同一套流程跑：批次上限更高，没跑完的后面每晚接着跑，跑完自动回到
日常上限。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.bots import rules_backup
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    KNOWLEDGE_TOPICS,
    Bot,
    BusinessSystem,
    KnowledgeChat,
    KnowledgeItem,
    KnowledgeRun,
)
from coreman.core.kb import (
    access,
    activity,
    changes,
    chats,
    compiler,
    editions,
    extract,
    filters,
    notify,
    pages,
    rounds,
    sources,
    wiki,
)
from coreman.core.logging import get_logger
from coreman.core.relay.agent_client import AgentError
from coreman.core.settings_store import SettingsStore

log = get_logger(__name__)

BOT_KEY = "knowledge.bot_id"
ENABLED_KEY = "knowledge.enabled"
QUOTA_KEY = "knowledge.quota"
SCHEDULE_KEY = "knowledge.schedule"
COLD_KEY = "knowledge.cold_start"
STATE_KEY = "knowledge.last_run"
REVIEW_KEY = "knowledge.review"
KEYWORDS_KEY = "knowledge.sensitive_keywords"
CURSOR_PREFIX = "knowledge.cursor."
# 规则文档里没抽成的段各试过几次；试够了就不再等。
UNPARSED_KEY = "knowledge.unparsed"
EXTRACT_TRIES = 3
DEFAULT_SCHEDULE = {"hour": 2, "timezone": "Asia/Shanghai"}
DAILY_BATCHES = 200
COLD_BATCHES = 500
MAX_RUN_SECONDS = 4 * 3600.0
# 运行中每隔这么久记一次心跳；心跳停了这么久的运行按已中断处理（发布滚动更新会把进程杀掉）。
HEARTBEAT_SECONDS = 60.0
STALE_RUNNING = timedelta(minutes=10)
INTERRUPTED = "进程中断，这次运行没有正常结束"
# 没跑成（额度不够、节点离线、出错）时隔多久再试，以及每天从约定时间起最多试到多久之后。
RETRY = timedelta(hours=1)
RETRY_WINDOW = timedelta(hours=6)
NOT_COMPILED = "not_compiled"
FIX_MAX_TURNS = 40
# 有条目被清除、Wiki 里可能还留着它们的内容：下一次运行先清。
PURGE_KEY = "knowledge.purge_pending"
PURGE_RETRY = "retry"
# 上一次整理回合处理的是哪些问题、试过几次：同一批问题修不好就不再每晚重试。
TIDY_KEY = "knowledge.tidy"
TIDY_TRIES = 2
# 各员工上次复核时架构现状文档的哈希：文档变了才复核。
RECHECK_KEY = "knowledge.arch_recheck"
LINT_KEPT = 50
# 整理回合修得了的问题；长期没更新的页只报告。
TIDY_KINDS = frozenset({"routes_too_long", "page_too_long", "broken_link", "orphan"})


class KnowledgeError(Exception):
    """str() 是可以直接给管理员看的固定文案。"""


@dataclass(frozen=True)
class Config:
    bot_id: uuid.UUID | None
    enabled: bool
    quota: dict[str, Any]
    hour: int
    timezone: str
    cold_start: bool
    review: str = "daily"
    # 平台自己也编一份，和工作目录里的并行对照。
    shadow: bool = False
    keywords: tuple[str, ...] = chats.DEFAULT_KEYWORDS

    @property
    def zone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo(DEFAULT_SCHEDULE["timezone"])  # type: ignore[arg-type]


async def load_config(store: SettingsStore) -> Config:
    raw = await store.get(BOT_KEY)
    try:
        bot_id = uuid.UUID(raw) if isinstance(raw, str) and raw else None
    except ValueError:
        bot_id = None
    quota = await store.get(QUOTA_KEY)
    schedule = await store.get(SCHEDULE_KEY)
    schedule = {**DEFAULT_SCHEDULE, **(schedule if isinstance(schedule, dict) else {})}
    hour = schedule["hour"] if isinstance(schedule["hour"], int) else DEFAULT_SCHEDULE["hour"]
    review = await store.get(REVIEW_KEY)
    return Config(
        review=review if review in notify.REVIEW_MODES else "daily",
        keywords=chats.keywords_of(await store.get(KEYWORDS_KEY)),
        bot_id=bot_id,
        enabled=await store.get(ENABLED_KEY) is True,
        quota={**rounds.DEFAULT_QUOTA, **(quota if isinstance(quota, dict) else {})},
        hour=min(max(int(hour), 0), 23),  # type: ignore[call-overload]
        timezone=str(schedule["timezone"]),
        cold_start=await store.get(COLD_KEY) is True,
        shadow=await store.get(editions.SHADOW_KEY) is True,
    )


def usable(bot: Bot | None) -> str | None:
    """这个员工现在能不能承接知识库；不能时返回原因。"""
    if bot is None:
        return "还没有指定承接知识库的 AI 员工"
    if bot.kind != "standard" or bot.group_role != "dispatcher":
        return "承接知识库的 AI 员工必须是调度员"
    if not bot.enabled:
        return "承接知识库的 AI 员工已停用"
    if not bot.working_dir or bot.workspace_state != "ready":
        return "承接知识库的 AI 员工工作目录还没有就绪"
    return None


async def _open_to(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    mode: str | None,
    bot_keys: list[str] | None,
) -> None:
    """改哪些 AI 员工能查知识库。"""
    async with factory() as session:
        current = await access.policy(session)
        bot_ids = list(current.bot_ids)
        if bot_keys is not None:
            found = {
                key: str(bot_id)
                for key, bot_id in (
                    await session.execute(
                        select(Bot.bot_key, Bot.id).where(
                            Bot.bot_key.in_(bot_keys), Bot.kind == "standard"
                        )
                    )
                ).all()
            }
            if missing := [key for key in bot_keys if key not in found]:
                raise KnowledgeError(f"没有标识为 {missing[0]} 的 AI 员工")
            bot_ids = list(dict.fromkeys(found[key] for key in bot_keys))
    mode = current.mode if mode is None else mode
    if mode not in access.READER_MODES:
        raise KnowledgeError("开放范围只能是 off、selected 或 all")
    if mode == "selected" and not bot_ids:
        raise KnowledgeError("先选能查知识库的 AI 员工")
    await store.set(access.READERS_KEY, {"mode": mode, "bot_ids": bot_ids})


async def configure(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    *,
    bot_key: str | None = None,
    enabled: bool | None = None,
    hour: int | None = None,
    timezone: str | None = None,
    seven_day: int | None = None,
    five_hour: int | None = None,
    review: str | None = None,
    keywords: list[str] | None = None,
    readers: str | None = None,
    reader_bots: list[str] | None = None,
    reader_topics: list[str] | None = None,
    members_can_browse: bool | None = None,
    shadow: bool | None = None,
) -> None:
    """改知识库的设置；只改给了值的项。

    `reader_bots` 是员工标识，换掉整份名单；`reader_topics` 空列表表示全部主题。
    """
    if readers is not None or reader_bots is not None:
        await _open_to(factory, store, readers, reader_bots)
    if reader_topics is not None:
        if not set(reader_topics) <= set(KNOWLEDGE_TOPICS):
            raise KnowledgeError("没有这个主题")
        await store.set(access.TOPICS_KEY, list(dict.fromkeys(reader_topics)))
    if members_can_browse is not None:
        await store.set(access.WEB_KEY, members_can_browse)
    if shadow is not None:
        await store.set(editions.SHADOW_KEY, shadow)
    if review is not None:
        if review not in notify.REVIEW_MODES:
            raise KnowledgeError("审阅频率只能是 daily、weekly 或 off")
        await store.set(REVIEW_KEY, review)
    if keywords is not None:
        cleaned = list(dict.fromkeys(word.strip().lower() for word in keywords if word.strip()))
        if len(cleaned) > 100 or any(len(word) > 40 for word in cleaned):
            raise KnowledgeError("敏感群名关键词最多 100 个，每个不超过 40 字")
        await store.set(KEYWORDS_KEY, cleaned)
    if bot_key is not None:
        async with factory() as session:
            bot = (
                await session.execute(select(Bot).where(Bot.bot_key == bot_key))
            ).scalar_one_or_none()
        if bot is None:
            raise KnowledgeError(f"没有标识为 {bot_key} 的 AI 员工")
        if (reason := usable(bot)) is not None:
            raise KnowledgeError(reason)
        await store.set(BOT_KEY, str(bot.id))
    if hour is not None or timezone is not None:
        current = await load_config(store)
        if hour is not None and not 0 <= hour <= 23:
            raise KnowledgeError("小时要在 0 到 23 之间")
        if timezone is not None:
            try:
                ZoneInfo(timezone)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise KnowledgeError(f"不认识的时区：{timezone}") from exc
        await store.set(
            SCHEDULE_KEY,
            {
                "hour": current.hour if hour is None else hour,
                "timezone": current.timezone if timezone is None else timezone,
            },
        )
    if seven_day is not None or five_hour is not None:
        quota = dict((await load_config(store)).quota)
        for name, value in (("seven_day", seven_day), ("five_hour", five_hour)):
            if value is not None:
                if not 1 <= value <= 100:
                    raise KnowledgeError("额度阈值要在 1 到 100 之间")
                quota[name] = value
        await store.set(QUOTA_KEY, quota)
    if enabled is not None:
        if enabled and (await load_config(store)).bot_id is None:
            raise KnowledgeError("先指定承接知识库的 AI 员工，再开启")
        await store.set(ENABLED_KEY, enabled)


async def cursors(store: SettingsStore) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for source in sources.SOURCES:
        value = await store.get(CURSOR_PREFIX + source)
        out[source] = dict(value) if isinstance(value, dict) else {}
    return out


async def collect(
    factory: async_sessionmaker[AsyncSession],
    bot: Bot,
    cursor: dict[str, dict[str, Any]],
    today: Any,
    *,
    config: Config,
    now: datetime,
    cipher: Cipher | None = None,
    groups: bool = False,
    limit: int = DAILY_BATCHES,
) -> sources.Collected:
    """按顺序收集各来源这次要处理的单元：先结构化的来源搭骨架，任务和群对话在后。

    `groups` 为假时不读群对话：节点还不能在抽取之后删掉会话记录，群里的原话不该留在节点上。
    """
    out = sources.Collected()
    parts = [await sources.rules(factory, bot, cursor["rules"], today)]
    async with factory() as session:
        parts.append(await sources.catalog(session, cursor["catalog"], today))
        parts.append(await sources.roster(session, bot, cursor["roster"], today))
        parts.append(await sources.tasks(session, cursor["task"]))
        parts.append(await activity.reports(session, bot, cursor["cron"], today))
        parts.append(await activity.usage(session, cursor["usage"], today, now))
        session.expunge_all()
    if groups:
        parts.append(
            await chats.collect(
                factory,
                cipher,
                cursor["group"],
                zone=config.zone,
                today=today,
                now=now,
                keywords=config.keywords,
                limit=limit,
            )
        )
    for part in parts:
        out.units.extend(part.units)
        out.more = out.more or part.more
        out.arch_docs.update(part.arch_docs)
        out.present.update(part.present)
        for name, count in part.notes.items():
            out.note(name, count)
    return out


def planned(units: list[sources.Unit]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for unit in units:
        if unit.batches:
            row = out.setdefault(unit.source, {"units": 0, "batches": 0})
            row["units"] += 1
            row["batches"] += len(unit.batches)
    return out


async def _repick(
    factory: async_sessionmaker[AsyncSession], bot: Bot, quota: dict[str, Any], now: datetime
) -> tuple[rounds.Backend | None, str]:
    async with factory() as session:
        picked, reason = await rounds.pick(session, bot, quota, now)
        session.expunge_all()
    return picked, reason


async def _round(backend: rounds.Backend, **kwargs: Any) -> str:
    """跑一轮；节点或驱动出错时再试一次。"""
    try:
        return await rounds.run_round(backend, **kwargs)
    except rounds.RoundError as exc:
        log.warning("kb_round_retry", provider=backend.provider, error=str(exc))
        return await rounds.run_round(backend, **kwargs)


async def extract_batch(
    backend: rounds.Backend,
    batch: sources.Batch,
    factory: async_sessionmaker[AsyncSession] | None = None,
    *,
    purge: bool = False,
) -> list[extract.Draft]:
    """抽一批；输出不是约定格式时再抽一次，仍不是就抛 ParseError。"""
    for attempt in range(2):
        output = await _round(
            backend,
            system_prompt=extract.SYSTEM_PROMPT,
            content=extract.content(batch),
            working_dir=extract.SCRATCH_DIR,
            max_turns=extract.MAX_TURNS,
            limit_seconds=extract.TIMEOUT_SECONDS,
            factory=factory,
            purge=purge,
        )
        try:
            return extract.parse(output, batch)
        except extract.ParseError:
            if attempt:
                raise
    raise extract.ParseError("unreachable")


class _Run:
    """一次运行里边走边记的数。"""

    def __init__(self, now: datetime) -> None:
        self.at = now
        self.batches = 0
        self.failed_batches = 0
        self.extracted = 0
        self.dropped = 0
        self.compiled = 0
        self.purged = 0
        # 节点能在抽取之后删掉会话记录。
        self.purge_sessions = False
        self.purge_left: list[int] = []
        # Wiki 没读全而停下：马上通知管理员，不等连续几天没跑成。
        self.incomplete = False
        self.lost: list[int] = []
        self.lint: list[wiki.Problem] = []
        self.reasons: Counter[str] = Counter()
        self.hits: list[dict[str, Any]] = []
        self.summaries: list[str] = []
        self.more = False
        self.stopped: str | None = None
        self.started = time.monotonic()
        # 各阶段累计耗时（秒）：读材料、清除、抽取、编译、整理；编译一次运行里可能跑两段。
        self.timings: dict[str, float] = {}
        # 这次按架构现状文档复核过 Wiki 的员工标识。
        self.rechecked: list[str] = []
        # 平台自己编译的结果，一次运行里可能有两段。
        self.platform: list[dict[str, Any]] = []
        # 平台也在编（影子版或正本）：规则文档没抽成的下次重抽，那之前不判断它的依据没了。
        self.retry_rules = False
        self.unread: set[str] = set()

    @contextlib.asynccontextmanager
    async def timed(self, phase: str) -> AsyncIterator[None]:
        start = time.monotonic()
        try:
            yield
        finally:
            spent = self.timings.get(phase, 0.0) + time.monotonic() - start
            self.timings[phase] = round(spent, 1)

    def out_of_time(self) -> bool:
        return time.monotonic() - self.started > MAX_RUN_SECONDS

    def now(self) -> datetime:
        """运行开始时传入的时刻加上已经过去的时间。"""
        return self.at + timedelta(seconds=time.monotonic() - self.started)


async def _extract(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    bot: Bot,
    backend: rounds.Backend,
    units: list[sources.Unit],
    cursor: dict[str, dict[str, Any]],
    quota: dict[str, Any],
    run_id: int,
    cap: int,
    state: _Run,
) -> rounds.Backend:
    """逐个单元抽取、过滤、入库并推进进度；返回最后在用的后端。"""
    for unit in units:
        if unit.batches and (state.batches >= cap or state.out_of_time()):
            state.more = True
            break
        drafts: list[extract.Draft] = []
        blocked = False
        unparsed: list[str] = []
        for batch in unit.batches:
            # 材料是运行开始时收进来的，群可能在这之后被拉黑：不再交给模型。
            if unit.source == chats.SOURCE:
                async with factory() as session:
                    blocked = not await chats.still_readable(session, unit)
                if blocked:
                    break
            # 每一批之前都重新看额度：上一轮用掉的已经记上了。超过阈值就换后端，都不够就停，
            # 把余量留给调度回合。
            picked, reason = await _repick(factory, bot, quota, state.now())
            if picked is None:
                state.more, state.stopped = True, reason
                return backend
            backend = picked
            state.batches += 1
            try:
                drafts.extend(
                    await extract_batch(backend, batch, factory, purge=state.purge_sessions)
                )
            except extract.ParseError:
                state.failed_batches += 1
                unparsed += batch.parts
                log.warning("kb_extract_unparsed", source=batch.source, refs=list(batch.refs)[:5])
        if blocked:
            continue
        marks = unit.marks
        if state.retry_rules and (held := await _hold(store, unparsed)):
            # 旧写法会因为原文没了而失效，新写法不能就这么漏掉：没抽成的段下次再抽。
            state.unread.update(ref.removeprefix("rules:") for b in unit.batches for ref in b.refs)
            marks = {
                key: [part for part in seen if part not in held] for key, seen in marks.items()
            }
        async with factory() as session:
            # 抽取要几分钟，入库前在同一个事务里再看一次。
            if unit.source == chats.SOURCE and not await chats.still_readable(session, unit):
                continue
            for draft in drafts:
                rule = filters.hit(f"{draft.topic}\n{draft.text}")
                session.add(
                    KnowledgeItem(
                        bot_id=bot.id,
                        kind=draft.kind,
                        # 命中规则的条目不留正文：留着就等于把该丢的东西存了下来；主题里有也一样。
                        topic="" if filters.hit(draft.topic) else draft.topic,
                        text="" if rule else draft.text,
                        occurred_on=draft.occurred_on,
                        confidence=draft.confidence,
                        source_kind=unit.source,
                        source_ref=draft.source_ref,
                        source_parts=list(draft.parts),
                        status="dropped" if rule else "pending",
                        dropped_reason=rule,
                        run_id=run_id,
                    )
                )
                state.extracted += 1
                if rule:
                    state.dropped += 1
                    state.reasons[rule] += 1
            await session.commit()
        cursor[unit.source].update(marks)
        await store.set(CURSOR_PREFIX + unit.source, cursor[unit.source])
    return backend


async def _hold(store: SettingsStore, keys: Sequence[str]) -> set[str]:
    """没抽成的段里还要再试的（哈希）。同一段连着几晚都抽不出来就放弃，照常往后走。"""
    failed = {key.rpartition("#")[2] for key in keys if key}
    if not failed:
        return set()
    raw = await store.get(UNPARSED_KEY)
    tries: dict[str, int] = dict(raw) if isinstance(raw, dict) else {}
    counts = {part: tries.pop(part, 0) + 1 for part in failed}
    held = {part for part, count in counts.items() if count < EXTRACT_TRIES}
    tries.update({part: counts[part] for part in held})
    await store.set(UNPARSED_KEY, dict(list(tries.items())[-1_000:]))
    if gave_up := failed - held:
        log.warning("kb_extract_gave_up", parts=len(gave_up))
    return held


async def _compile(
    factory: async_sessionmaker[AsyncSession],
    bot: Bot,
    backend: rounds.Backend,
    quota: dict[str, Any],
    today: str,
    state: _Run,
) -> rounds.Backend:
    """把还没编译的条目分批并进 Wiki，每批之后做一次检查；返回最后在用的后端。"""
    async with factory() as session:
        pending = list(
            (
                await session.execute(
                    select(KnowledgeItem.id)
                    .where(KnowledgeItem.bot_id == bot.id, KnowledgeItem.status == "pending")
                    .order_by(KnowledgeItem.id)
                )
            ).scalars()
        )
        names = {
            f"{kind}:{key}": name
            for key, name in (await session.execute(select(Bot.bot_key, Bot.name))).all()
            for kind in ("rules", "cron")
        }
        names.update(
            {
                f"{kind}:{key}": name
                for key, name in (
                    await session.execute(select(BusinessSystem.key, BusinessSystem.name))
                ).all()
                for kind in ("catalog", "usage")
            }
        )
    if not pending:
        return backend
    before = await wiki.read_tree(backend.relay, bot)
    for start in range(0, len(pending), wiki.CHUNK):
        if state.out_of_time():
            state.more = True
            return backend
        picked, reason = await _repick(factory, bot, quota, state.now())
        if picked is None:
            state.more, state.stopped = True, reason
            return backend
        backend = picked
        # 前面几批编译期间可能有条目被清除：只取现在还待编译的。
        async with factory() as session:
            chunk = list(
                (
                    await session.execute(
                        select(KnowledgeItem)
                        .where(
                            KnowledgeItem.id.in_(pending[start : start + wiki.CHUNK]),
                            KnowledgeItem.status == "pending",
                        )
                        .order_by(KnowledgeItem.id)
                    )
                ).scalars()
            )
            session.expunge_all()
        if not chunk:
            continue
        output = await _round(
            backend,
            system_prompt=wiki.SYSTEM_PROMPT,
            content=wiki.content(chunk, today, names),
            working_dir=bot.working_dir,
            max_turns=wiki.MAX_TURNS,
            limit_seconds=wiki.TIMEOUT_SECONDS,
            factory=factory,
        )
        if text := wiki.summary(output):
            state.summaries.append(text)
        after = await wiki.read_tree(backend.relay, bot)
        hits = wiki.check(before, after)
        for _ in range(wiki.MAX_FIXES):
            if not hits:
                break
            await _round(
                backend,
                system_prompt=wiki.FIX_PROMPT,
                content=wiki.fix_content(hits),
                working_dir=bot.working_dir,
                max_turns=FIX_MAX_TURNS,
                limit_seconds=wiki.FIX_TIMEOUT_SECONDS,
                factory=factory,
            )
            after = await wiki.read_tree(backend.relay, bot)
            hits = wiki.check(before, after)
        state.hits.extend({"path": h.path, "line": h.line, "rule": h.rule} for h in hits)
        present = wiki.cited(after)
        now = datetime.now(UTC)
        async with factory() as session:
            # 这一批编译期间被清除的保持已清除，已经写进 Wiki 的由下一次清除回合去掉。
            rows = (
                await session.execute(
                    select(KnowledgeItem)
                    .where(
                        KnowledgeItem.id.in_([item.id for item in chunk]),
                        KnowledgeItem.status == "pending",
                    )
                    .order_by(KnowledgeItem.id)
                    .with_for_update()
                )
            ).scalars()
            for row in rows:
                row.attempts += 1
                if row.id in present:
                    row.status, row.compiled_at = "compiled", now
                    state.compiled += 1
                elif row.attempts >= wiki.MAX_ATTEMPTS:
                    # 几次都没落页：多半和已有内容重复或被判断为不该写，不再重试。
                    row.status, row.dropped_reason = "dropped", NOT_COMPILED
            await session.commit()
        before = after
    return backend


async def _cleanup(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    bot: Bot,
    backend: rounds.Backend,
    quota: dict[str, Any],
    today: str,
    state: _Run,
) -> rounds.Backend:
    """把已清除的条目从 Wiki 里去掉：起清除回合，再核对这些编号确实不在了，最多补两轮。"""
    if await store.get(PURGE_KEY) not in (True, PURGE_RETRY):
        return backend
    async with factory() as session:
        purged = set(
            (
                await session.execute(
                    select(KnowledgeItem.id).where(
                        KnowledgeItem.bot_id == bot.id, KnowledgeItem.status == "purged"
                    )
                )
            ).scalars()
        )
    tree = await wiki.read_tree(backend.relay, bot)
    left = sorted(wiki.still_cited(tree) & purged)
    for _ in range(1 + wiki.MAX_FIXES):
        if not left:
            break
        for start in range(0, len(left), wiki.PURGE_CHUNK):
            if state.out_of_time():
                state.more = True
                return backend
            picked, reason = await _repick(factory, bot, quota, state.now())
            if picked is None:
                state.more, state.stopped = True, reason
                return backend
            backend = picked
            await _round(
                backend,
                system_prompt=wiki.PURGE_PROMPT,
                content=wiki.purge_content(left[start : start + wiki.PURGE_CHUNK], today),
                working_dir=bot.working_dir,
                max_turns=wiki.MAX_TURNS,
                limit_seconds=wiki.TIMEOUT_SECONDS,
                factory=factory,
            )
        after = await wiki.read_tree(backend.relay, bot)
        state.hits.extend(
            {"path": h.path, "line": h.line, "rule": h.rule} for h in wiki.check(tree, after)
        )
        remaining = sorted(wiki.still_cited(after) & purged)
        state.purged += len(left) - len(remaining)
        tree, left = after, remaining
    # 两轮都没清干净：告警，留到下一次每日运行再试，不在十分钟一次的检查里反复起回合。
    state.purge_left = left
    await store.set(PURGE_KEY, PURGE_RETRY if left else False)
    # 清的过程中又有条目被清除：标志重新打开，下一次接着清。要在改完标志之后再查，否则查完到
    # 改标志之间清除的条目会漏掉。
    async with factory() as session:
        late = set(
            (
                await session.execute(
                    select(KnowledgeItem.id).where(
                        KnowledgeItem.bot_id == bot.id,
                        KnowledgeItem.status == "purged",
                        KnowledgeItem.id.not_in(purged),
                    )
                )
            ).scalars()
        )
    if late & wiki.still_cited(tree):
        await store.set(PURGE_KEY, True)
    return backend


async def _platform(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    bot: Bot,
    backend: rounds.Backend,
    config: Config,
    edition: str,
    run_id: int,
    day: date,
    state: _Run,
    found: sources.Collected | None,
) -> rounds.Backend:
    """平台自己编译。`found` 为空时只处理排着队的条目（抽取之前先做一遍）。"""
    using = backend

    async def ask(system: str, content: str) -> str:
        nonlocal using
        if state.out_of_time():
            state.more = True
            raise compiler.Stopped
        picked, reason = await _repick(factory, bot, config.quota, state.now())
        if picked is None:
            state.more, state.stopped = True, reason
            raise compiler.Stopped
        using = picked
        return await _round(
            using,
            system_prompt=system,
            content=content,
            working_dir=extract.SCRATCH_DIR,
            max_turns=changes.MAX_TURNS,
            limit_seconds=changes.TIMEOUT_SECONDS,
            factory=factory,
            purge=state.purge_sessions,
        )

    job = compiler.Job(factory, store, bot, edition, day, config.keywords, run_id, ask)
    try:
        await compiler.place(job)
        if found is not None:
            # 没抽完的来源里可能有同一件事的新写法：抽完了再判断哪些依据没了。
            present = {k: v for k, v in found.present.items() if k not in state.unread}
            await compiler.lapse(job, {} if state.more else present)
            await compiler.recheck(job, found.arch_docs, recheck_order, recheck_state)
            await compiler.tidy(job)
    except compiler.Stopped:
        pass
    finally:
        state.platform.append(job.report())
    if job.settle:
        state.compiled += job.placed
        state.dropped += job.skipped + job.failed
        if text := job.summary():
            state.summaries.append(text)
    return using


async def _shadow(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    bot: Bot,
    backend: rounds.Backend,
    config: Config,
    run_id: int,
    day: date,
    state: _Run,
    found: sources.Collected,
    report: dict[str, Any],
) -> rounds.Backend:
    """给影子版编一遍。它只是对照：出错不算这次运行失败。"""
    try:
        async with state.timed("shadow"):
            if (started := await compiler.prepare(factory)) is not None:
                report["shadow_started"] = started
            return await _platform(
                factory, store, bot, backend, config, editions.SHADOW, run_id, day, state, found
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("kb_shadow_failed", bot_key=bot.bot_key, exc_info=True)
        report["shadow_error"] = _failure(exc)
        return backend


async def _publish(
    factory: async_sessionmaker[AsyncSession],
    bot: Bot,
    backend: rounds.Backend,
    keywords: Sequence[str],
    report: dict[str, Any],
    state: _Run,
) -> None:
    """把这一刻的 Wiki 同步进数据库，给管理台浏览。同步不成不算这次运行失败，下一次再来。"""
    try:
        async with state.timed("publish"):
            tree = await wiki.read_tree(backend.relay, bot)
            report["published"] = await pages.sync(factory, tree, keywords)
    except Exception as exc:  # noqa: BLE001
        log.warning("kb_publish_failed", bot_key=bot.bot_key, exc_info=True)
        report["published"] = {"error": _failure(exc)}


async def _stale(
    factory: async_sessionmaker[AsyncSession], tree: Mapping[str, str], now: datetime
) -> list[wiki.Problem]:
    """长期没更新的页：它引用的条目里最新的一条也是很久以前编进来的。"""
    pages = {path: ids for path, ids in wiki.cited_by_page(tree).items() if ids}
    wanted = {value for ids in pages.values() for value in ids}
    if not wanted:
        return []
    async with factory() as session:
        when: dict[int, datetime] = {
            item_id: compiled_at
            for item_id, compiled_at in (
                await session.execute(
                    select(KnowledgeItem.id, KnowledgeItem.compiled_at).where(
                        KnowledgeItem.id.in_(wanted)
                    )
                )
            ).all()
            if compiled_at is not None
        }
    out: list[wiki.Problem] = []
    for path in sorted(pages):
        times = [when[value] for value in pages[path] if value in when]
        if times and now - max(times) >= timedelta(days=wiki.STALE_DAYS):
            out.append(
                wiki.Problem("stale", path, f"引用的条目最近一次编入是 {max(times):%Y-%m-%d}")
            )
    return out


async def _recheck(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    bot: Bot,
    backend: rounds.Backend,
    quota: dict[str, Any],
    docs: Mapping[str, tuple[str, str]],
    today: str,
    state: _Run,
) -> rounds.Backend:
    """架构现状文档变了的员工，按文档复核 Wiki 里它负责的系统页。

    抽取只把文档里新增、改动的段并进 Wiki；文档没写到的旧说法（比如群聊里「要做」被写成了现状）
    不会因此改正，所以文档一变就整体对照一次。一次最多复核几个员工，其余的下次接着做。
    """
    seen = recheck_state(await store.get(RECHECK_KEY))
    for key in recheck_order(docs, seen):
        name, doc = docs[key]
        mark = sources.digest(f"{wiki.RECHECK_RULES}\n{doc}")
        if seen.get(key, {}).get("mark") == mark:
            continue
        if len(state.rechecked) >= wiki.RECHECK_PER_RUN or state.out_of_time():
            break
        picked, reason = await _repick(factory, bot, quota, state.now())
        if picked is None:
            state.more, state.stopped = True, reason
            break
        backend = picked
        before = await wiki.read_tree(backend.relay, bot)
        output = await _round(
            backend,
            system_prompt=wiki.RECHECK_PROMPT,
            content=wiki.recheck_content(name, doc, today),
            working_dir=bot.working_dir,
            max_turns=wiki.RECHECK_MAX_TURNS,
            limit_seconds=wiki.RECHECK_TIMEOUT_SECONDS,
            factory=factory,
        )
        if text := wiki.summary(output):
            state.summaries.append(f"按「{name}」的架构现状复核：{text}")
        after = await wiki.read_tree(backend.relay, bot)
        # 复核只该改写和加标记：有条目编号不见了，或带进了不该有的内容，都要人看。
        state.lost.extend(sorted(wiki.cited(before) - wiki.cited(after)))
        state.hits.extend(
            {"path": h.path, "line": h.line, "rule": h.rule} for h in wiki.check(before, after)
        )
        state.rechecked.append(key)
        seen[key] = {"mark": mark, "at": state.now().isoformat()}
        await store.set(RECHECK_KEY, seen)
    return backend


def recheck_state(stored: Any) -> dict[str, dict[str, str]]:
    """读出每个员工上次复核的文档指纹和时间；旧格式只存了指纹，时间记为空（当作最早）。"""
    out: dict[str, dict[str, str]] = {}
    for key, value in (stored or {}).items() if isinstance(stored, dict) else ():
        if isinstance(value, dict):
            out[key] = {"mark": str(value.get("mark") or ""), "at": str(value.get("at") or "")}
        else:
            out[key] = {"mark": str(value), "at": ""}
    return out


def recheck_order(keys: Iterable[str], seen: Mapping[str, Mapping[str, str]]) -> list[str]:
    """从没复核过的员工排最前，其余按上次复核时间从早到晚。

    文档天天改的员工复核完就排到最后，不会一直插在前面，让别的员工长期轮不上。
    """
    return sorted(keys, key=lambda k: (k in seen, seen.get(k, {}).get("at", ""), k))


async def _tidy(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    bot: Bot,
    backend: rounds.Backend,
    quota: dict[str, Any],
    state: _Run,
) -> rounds.Backend:
    """Wiki 体检：超长、断链、孤立页由一轮整理回合修；修不了的和长期没更新的页只报告。"""
    now = datetime.now(UTC)
    tree = await wiki.read_tree(backend.relay, bot)
    problems = wiki.lint(tree)
    fixable = [problem for problem in problems if problem.kind in TIDY_KINDS]
    if fixable:
        signature = sources.digest("\n".join(f"{p.kind}|{p.path}" for p in fixable))
        seen = await store.get(TIDY_KEY)
        tries = (
            int(seen.get("tries") or 0)
            if isinstance(seen, dict) and seen.get("signature") == signature
            else 0
        )
        # 同一批问题整理过几次都没修好，就不再每晚重试，留给人看。
        picked = None
        if tries < TIDY_TRIES and not state.out_of_time():
            picked, _ = await _repick(factory, bot, quota, state.now())
        if picked is not None:
            backend = picked
            await _round(
                backend,
                system_prompt=wiki.TIDY_PROMPT,
                content=wiki.tidy_content(fixable),
                working_dir=bot.working_dir,
                max_turns=wiki.TIDY_MAX_TURNS,
                limit_seconds=wiki.TIDY_TIMEOUT_SECONDS,
                factory=factory,
            )
            after = await wiki.read_tree(backend.relay, bot)
            # 整理只该动结构：有条目编号不见了，或带进了不该有的内容，都要人看。
            state.lost.extend(sorted(wiki.cited(tree) - wiki.cited(after)))
            state.hits.extend(
                {"path": h.path, "line": h.line, "rule": h.rule} for h in wiki.check(tree, after)
            )
            tree, problems = after, wiki.lint(after)
            # 修好了就把次数清掉：以后再出同样的问题照样修。
            fixed = not any(problem.kind in TIDY_KINDS for problem in problems)
            await store.set(TIDY_KEY, {} if fixed else {"signature": signature, "tries": tries + 1})
    state.lint = problems + await _stale(factory, tree, now)
    return backend


@contextlib.asynccontextmanager
async def _alive(factory: async_sessionmaker[AsyncSession], run_id: int) -> AsyncIterator[None]:
    """运行期间定时记心跳。进程被杀后心跳停下，下一次运行据此把这一行当作已中断。"""

    async def beat() -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            try:
                async with factory() as session:
                    await session.execute(
                        update(KnowledgeRun)
                        .where(KnowledgeRun.id == run_id)
                        .values(heartbeat_at=func.now())
                    )
                    await session.commit()
            except Exception:  # noqa: BLE001 记不上心跳不该打断运行
                log.warning("kb_heartbeat_failed", run_id=run_id, exc_info=True)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _quiet(session: AsyncSession) -> None:
    """锁上运行登记，确认现在没有运行；心跳早就停了的顺带记成中断。

    Raises:
        KnowledgeError: 已有一次运行在进行
    """
    alive = func.coalesce(KnowledgeRun.heartbeat_at, KnowledgeRun.started_at)
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended("knowledge-run", 0)))
    )
    await session.execute(
        update(KnowledgeRun)
        .where(KnowledgeRun.status == "running", alive < datetime.now(UTC) - STALE_RUNNING)
        .values(status="failed", error=INTERRUPTED, finished_at=func.now())
    )
    busy = (
        await session.execute(select(KnowledgeRun.id).where(KnowledgeRun.status == "running"))
    ).first()
    if busy is not None:
        await session.commit()
        raise KnowledgeError("已有一次知识库运行在进行，等它结束再试")


async def _start(
    factory: async_sessionmaker[AsyncSession],
    bot: Bot,
    mode: str,
    backend: rounds.Backend | None,
    why: str,
) -> int:
    """登记一次运行，返回它的编号；心跳早就停了的运行顺带记成中断。

    查有没有在跑和登记在同一把锁里做：同时开始的两次只有一次登记得上。

    Raises:
        KnowledgeError: 已有一次运行在进行
    """
    async with factory() as session:
        await _quiet(session)
        row = KnowledgeRun(
            bot_id=bot.id,
            mode=mode,
            status="running" if backend else "skipped",
            provider=backend.provider if backend else None,
            model=backend.model if backend else None,
            error=None if backend else why,
            heartbeat_at=func.now() if backend else None,
            finished_at=None if backend else func.now(),
        )
        session.add(row)
        await session.commit()
        return row.id


def _failure(exc: Exception) -> str:
    error = str(exc) or type(exc).__name__
    if isinstance(exc, AgentError) and exc.detail:
        error = f"{error}：{exc.detail}"
    return error


async def _finish(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    bot: Bot,
    config: Config,
    run_id: int,
    backend: rounds.Backend,
    report: dict[str, Any],
    state: _Run,
    status: str,
    error: str | None,
    now: datetime,
) -> dict[str, Any]:
    """把这次运行的结果写进运行记录和状态，并按审阅频率通知管理员。"""
    if status == "ok" and (state.hits or state.purge_left or state.lost):
        status = "needs_review"
    if status != "failed" and state.stopped:
        error = f"中途停下：{state.stopped}"
    report.update(
        status=status,
        error=error,
        provider=backend.provider,
        model=backend.model,
        batches=state.batches,
        failed_batches=state.failed_batches,
        extracted=state.extracted,
        dropped=state.dropped,
        compiled=state.compiled,
        purged=state.purged,
        more=state.more,
        dropped_reasons=dict(state.reasons),
        hits=state.hits[:50],
        purge_left=state.purge_left[:50],
        lost=state.lost[:50],
        lint=[{"kind": p.kind, "path": p.path, "detail": p.detail} for p in state.lint[:LINT_KEPT]],
        summary="\n\n".join(state.summaries)[: wiki.SUMMARY_CHARS],
        timings=dict(state.timings),
        rechecked=state.rechecked,
        platform=state.platform,
        incomplete=state.incomplete,
    )
    kept = (
        "published",
        "timings",
        "rechecked",
        "platform",
        "shadow_started",
        "shadow_error",
        "sources",
        "notes",
        "dropped_reasons",
        "hits",
        "more",
        "purged",
        "purge_left",
        "lost",
        "lint",
    )
    async with factory() as session:
        saved = await session.get(KnowledgeRun, run_id)
        assert saved is not None
        saved.status, saved.error, saved.finished_at = status, error, datetime.now(UTC)
        saved.provider, saved.model = backend.provider, backend.model
        saved.batches, saved.failed_batches = state.batches, state.failed_batches
        saved.extracted, saved.dropped, saved.compiled = (
            state.extracted,
            state.dropped,
            state.compiled,
        )
        saved.summary = "\n\n".join(state.summaries)[: 4 * wiki.SUMMARY_CHARS]
        saved.detail = {key: report[key] for key in kept if key in report}
        await session.commit()
    if report.get("mode") != "purge":
        await store.set(STATE_KEY, report)
    await _review(factory, store, bot, config, run_id, report, now)
    return report


async def _review(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    bot: Bot,
    config: Config,
    run_id: int,
    report: dict[str, Any],
    now: datetime,
) -> None:
    try:
        await notify.review(
            factory,
            store,
            bot,
            report,
            run_id=run_id,
            mode=config.review,
            day=now.astimezone(config.zone).date().isoformat(),
            now=now,
        )
    except Exception:  # noqa: BLE001 通知发不出去不算这次运行失败
        log.warning("kb_review_not_sent", run_id=run_id, exc_info=True)


async def run(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    now: datetime,
    *,
    apply: bool = True,
    cold_start: bool = False,
    limit: int | None = None,
    cipher: Cipher | None = None,
) -> dict[str, Any]:
    """跑一次，返回可以写进状态与日志的摘要（不含材料和条目正文）。

    `apply=False` 只看这次会读哪些来源、多少批，不调用模型、不写任何东西。`cold_start` 把进度
    清空后从头来。`cipher` 用来读群信息（要解开 AI 员工的飞书应用密钥）；不给就不读群对话。

    Raises:
        KnowledgeError: 没有可用的承接员工，或已有一次运行在进行
    """
    config = await load_config(store)
    async with factory() as session:
        bot = await session.get(Bot, config.bot_id) if config.bot_id else None
        if (reason := usable(bot)) is not None:
            raise KnowledgeError(reason)
        assert bot is not None
        backend, why = await rounds.pick(session, bot, config.quota, now)
        waiting = (
            await session.execute(
                select(func.count())
                .select_from(KnowledgeItem)
                .where(KnowledgeItem.bot_id == bot.id, KnowledgeItem.status == "pending")
            )
        ).scalar_one()
        session.expunge_all()
    today = now.astimezone(config.zone).date()
    cold = cold_start or config.cold_start
    cap = limit or (COLD_BATCHES if cold else DAILY_BATCHES)
    report: dict[str, Any] = {
        "at": now.isoformat(),
        "mode": "cold_start" if cold else "daily",
        "bot_key": bot.bot_key,
        "provider": backend.provider if backend else None,
        "model": backend.model if backend else None,
        "sources": {},
        "notes": {},
        "batch_limit": cap,
    }

    async def gather() -> tuple[dict[str, dict[str, Any]], sources.Collected, bool]:
        """读进度、收材料；返回进度、材料，以及节点能不能在抽取之后删掉会话记录。"""
        purge_sessions = backend is not None and await rounds.can_purge(backend.relay)
        cursor = {source: {} for source in sources.SOURCES} if cold_start else await cursors(store)
        found = await collect(
            factory,
            bot,
            cursor,
            today,
            config=config,
            now=now,
            cipher=cipher,
            groups=purge_sessions and cipher is not None,
            limit=cap,
        )
        if cipher is not None and backend is not None and not purge_sessions:
            # 节点还不能在抽取之后删掉会话记录：群对话先不读，升级节点后自动开始。
            found.note("group_needs_node_upgrade")
        report.update(sources=planned(found.units), notes=found.notes)
        return cursor, found, purge_sessions

    if not apply:
        await gather()
        return {**report, "preview": True, "pending_items": waiting, "skip_reason": why or None}
    # 先登记再收材料：收材料可能要几分钟，这期间别的运行要看得到已经有一次在跑。
    run_id = await _start(factory, bot, report["mode"], backend, why)
    if backend is None:
        # 没有可用的后端就什么都不读：读了也用不上。
        report.update(status="skipped", error=why)
        await store.set(STATE_KEY, report)
        await _review(factory, store, bot, config, run_id, report, now)
        return report
    state = _Run(now)
    found = sources.Collected()
    async with factory() as session:
        platform = await pages.source_of(session) == pages.PLATFORM
    state.retry_rules = platform or config.shadow
    status: str = "ok"
    error: str | None = None
    crash: Exception | None = None
    day = today.isoformat()
    try:
        async with _alive(factory, run_id):
            async with state.timed("collect"):
                cursor, found, state.purge_sessions = await gather()
            if cold_start:
                for source in sources.SOURCES:
                    await store.set(CURSOR_PREFIX + source, {})
                await store.set(COLD_KEY, True)
            async with state.timed("cleanup"):
                backend = await _cleanup(factory, store, bot, backend, config.quota, day, state)

            async def compile_pending(backend: rounds.Backend) -> rounds.Backend:
                if platform:
                    return await _platform(
                        factory,
                        store,
                        bot,
                        backend,
                        config,
                        editions.LIVE,
                        run_id,
                        today,
                        state,
                        None,
                    )
                return await _compile(factory, bot, backend, config.quota, day, state)

            if state.stopped is None:
                async with state.timed("compile"):
                    backend = await compile_pending(backend)
            if state.stopped is None and not state.more:
                async with state.timed("extract"):
                    backend = await _extract(
                        factory,
                        store,
                        bot,
                        backend,
                        found.units,
                        cursor,
                        config.quota,
                        run_id,
                        cap,
                        state,
                    )
                if state.stopped is None and not platform:
                    async with state.timed("compile"):
                        backend = await compile_pending(backend)
            if platform:
                if state.stopped is None and not state.out_of_time():
                    async with state.timed("compile"):
                        backend = await _platform(
                            factory,
                            store,
                            bot,
                            backend,
                            config,
                            editions.LIVE,
                            run_id,
                            today,
                            state,
                            found,
                        )
                async with factory() as session:
                    if gone := await editions.drop_archive(session, now):
                        report["archive_dropped"] = gone
                    await session.commit()
            elif found.arch_docs and state.stopped is None and not state.out_of_time():
                async with state.timed("recheck"):
                    backend = await _recheck(
                        factory, store, bot, backend, config.quota, found.arch_docs, day, state
                    )
            if not platform:
                if state.stopped is None and not state.out_of_time():
                    async with state.timed("tidy"):
                        backend = await _tidy(factory, store, bot, backend, config.quota, state)
                await _publish(factory, bot, backend, config.keywords, report, state)
                if config.shadow and state.stopped is None and not state.out_of_time():
                    backend = await _shadow(
                        factory, store, bot, backend, config, run_id, today, state, found, report
                    )
    except (rounds.RoundError, AgentError, rules_backup.BackupError) as exc:
        status, error = "failed", _failure(exc)
        state.incomplete = isinstance(exc, wiki.WikiIncomplete)
        state.more = True
    except Exception as exc:
        # 没料到的错：照样把这次运行收尾（否则它一直是「进行中」，挡住后面的运行），再抛出去。
        status, error, crash = "failed", type(exc).__name__, exc
        state.more = True
    state.more = state.more or found.more
    if cold and not state.more and status != "failed":
        await store.set(COLD_KEY, False)
    await _finish(factory, store, bot, config, run_id, backend, report, state, status, error, now)
    if crash is not None:
        raise crash
    return report


async def cleanup(
    factory: async_sessionmaker[AsyncSession], store: SettingsStore, now: datetime
) -> dict[str, Any] | None:
    """有待清除的条目时单独跑一次清除（不抽取、不编译）；没有、或现在没有可用的后端返回 None。

    Raises:
        KnowledgeError: 没有可用的承接员工，或已有一次运行在进行
    """
    if await store.get(PURGE_KEY) is not True:
        return None
    config = await load_config(store)
    async with factory() as session:
        bot = await session.get(Bot, config.bot_id) if config.bot_id else None
        if (reason := usable(bot)) is not None:
            raise KnowledgeError(reason)
        assert bot is not None
        backend, why = await rounds.pick(session, bot, config.quota, now)
        session.expunge_all()
    if backend is None:
        return None
    report: dict[str, Any] = {"at": now.isoformat(), "mode": "purge", "bot_key": bot.bot_key}
    run_id = await _start(factory, bot, "purge", backend, why)
    state = _Run(now)
    status: str = "ok"
    error: str | None = None
    crash: Exception | None = None
    try:
        async with _alive(factory, run_id):
            backend = await _cleanup(
                factory,
                store,
                bot,
                backend,
                config.quota,
                now.astimezone(config.zone).date().isoformat(),
                state,
            )
            await _publish(factory, bot, backend, config.keywords, report, state)
    except (rounds.RoundError, AgentError, rules_backup.BackupError) as exc:
        status, error = "failed", _failure(exc)
        state.incomplete = isinstance(exc, wiki.WikiIncomplete)
    except Exception as exc:
        status, error, crash = "failed", type(exc).__name__, exc
    await _finish(factory, store, bot, config, run_id, backend, report, state, status, error, now)
    if crash is not None:
        raise crash
    return report


async def purge_items(
    factory: async_sessionmaker[AsyncSession], store: SettingsStore, ids: list[int]
) -> int:
    """清除指定的条目：正文清空、标为已清除，Wiki 里的内容由下一次清除回合去掉。返回清了几条。"""
    if not ids:
        return 0
    async with factory() as session:
        await pages.lock(session)
        result = await session.execute(
            update(KnowledgeItem)
            .where(KnowledgeItem.id.in_(ids), KnowledgeItem.status != "purged")
            .values(status="purged", text="", lapsed=False)
        )
        # 平台保管的几份当场去掉；工作目录里的由清除回合去掉。
        await editions.purge(session, ids, live=await pages.source_of(session) == pages.PLATFORM)
        await session.commit()
    count = int(result.rowcount or 0)  # type: ignore[attr-defined]
    if count:
        await store.set(PURGE_KEY, True)
    return count


async def exclude_chat(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    platform: str,
    chat_id: str,
    *,
    actor_id: uuid.UUID | None = None,
) -> int:
    """把一个群加进黑名单：以后不读，已经从它抽出来的条目全部清除。返回清了几条。"""
    values = {"manual": True, "excluded_by": actor_id, "excluded_at": func.now(), "scan_from": None}
    async with factory() as session:
        await session.execute(
            insert(KnowledgeChat)
            .values(platform=platform, chat_id=chat_id, **values)
            .on_conflict_do_update(index_elements=["platform", "chat_id"], set_=values)
        )
        ids = list(
            (
                await session.execute(
                    select(KnowledgeItem.id).where(
                        KnowledgeItem.source_kind == chats.SOURCE,
                        KnowledgeItem.source_ref.startswith(
                            chats.ref_prefix(platform, chat_id), autoescape=True
                        ),
                        KnowledgeItem.status != "purged",
                    )
                )
            ).scalars()
        )
        await session.commit()
    return await purge_items(factory, store, ids)


async def switch_source(
    factory: async_sessionmaker[AsyncSession], store: SettingsStore, to: str, now: datetime
) -> None:
    """换正本：`platform` 是平台自己编的那一份，`workspace` 是退回工作目录。

    Raises:
        KnowledgeError: 有运行在进行，或没有可以换上去的那一份
    """
    async with factory() as session:
        await _quiet(session)
        raw = await store.get(BOT_KEY)
        bot = await session.get(Bot, uuid.UUID(raw)) if isinstance(raw, str) and raw else None
        if to == pages.PLATFORM and (bot is None or not (await access.policy(session)).allows(bot)):
            # 切换后它的 docs/ 不再更新，只能用工具查。
            raise KnowledgeError("先把知识库开放给承接员工：切换之后它也要用工具查")
        try:
            await editions.switch(session, to, now)
        except editions.EditError as exc:
            raise KnowledgeError(str(exc)) from exc
        await session.commit()
    store.invalidate(pages.SOURCE_KEY)


async def include_chat(
    factory: async_sessionmaker[AsyncSession], store: SettingsStore, platform: str, chat_id: str
) -> bool:
    """把一个群移出黑名单：从今天之后的对话读起，中间的不补。不在黑名单里返回 False。"""
    config = await load_config(store)
    today = datetime.now(UTC).astimezone(config.zone).date()
    async with factory() as session:
        row = await session.get(KnowledgeChat, (platform, chat_id))
        if row is None or not row.manual:
            return False
        row.manual, row.excluded_by, row.excluded_at = False, None, None
        # 重新判断一次它是不是外部群、群名是否敏感。
        row.scan_from, row.checked_at = today, None
        await session.commit()
    return True


def chat_state(row: KnowledgeChat) -> str:
    """一个群现在的状态：`manual`（黑名单）、自动跳过的原因，或 `scanning`。"""
    return "manual" if row.manual else row.skip_reason or "scanning"


async def chat_rows(factory: async_sessionmaker[AsyncSession]) -> list[dict[str, Any]]:
    """知识库见过的群和它们各自的状态，给管理员看。"""
    async with factory() as session:
        rows = (
            (
                await session.execute(
                    select(KnowledgeChat).order_by(KnowledgeChat.platform, KnowledgeChat.chat_id)
                )
            )
            .scalars()
            .all()
        )
    return [
        {
            "platform": row.platform,
            "chat_id": row.chat_id,
            "name": row.name,
            "state": chat_state(row),
            "checked_at": row.checked_at.isoformat() if row.checked_at else None,
            "scan_from": row.scan_from.isoformat() if row.scan_from else None,
        }
        for row in rows
    ]


def due(config: Config, last: dict[str, Any], now: datetime) -> bool:
    """现在该不该跑：每天约定时间之后跑一次；没跑成的，在之后几小时里每小时再试。"""
    local = now.astimezone(config.zone)
    slot = local.replace(hour=config.hour, minute=0, second=0, microsecond=0)
    if local < slot:
        slot -= timedelta(days=1)
    try:
        at = datetime.fromisoformat(last["at"]) if last.get("at") else None
    except (TypeError, ValueError):
        at = None
    if at is None or at < slot:
        return True
    if last.get("status") in ("failed", "skipped"):
        return now - at >= RETRY and now - slot <= RETRY_WINDOW
    return False


async def run_due(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    now: datetime,
    *,
    cipher: Cipher | None = None,
) -> dict[str, Any] | None:
    """开着且到点了就跑一次并记下结果；没开或没到点返回 None。"""
    config = await load_config(store)
    if not config.enabled or config.bot_id is None:
        return None
    last = await store.get(STATE_KEY)
    if not due(config, last if isinstance(last, dict) else {}, now):
        # 没到每天的运行时间，但有条目等着从 Wiki 里清掉：不等到夜里。清不了（承接员工不可用、
        # 有运行在进行）就下次再看，不记成一次失败的每日运行。
        try:
            return await cleanup(factory, store, now)
        except KnowledgeError as exc:
            log.info("kb_cleanup_deferred", reason=str(exc))
            return None
    try:
        return await run(factory, store, now, cipher=cipher)
    except KnowledgeError as exc:
        report = {"at": now.isoformat(), "status": "failed", "error": str(exc)}
        await store.set(STATE_KEY, report)
        return report


async def status(factory: async_sessionmaker[AsyncSession], store: SettingsStore) -> dict[str, Any]:
    """设置、条目计数和最近几次运行，给管理员看。"""
    config = await load_config(store)
    async with factory() as session:
        bot = await session.get(Bot, config.bot_id) if config.bot_id else None
        policy = await access.policy(session)
        reader_bots = (
            await session.execute(
                select(Bot.bot_key)
                .where(Bot.id.in_([uuid.UUID(item) for item in policy.bot_ids]))
                .order_by(Bot.bot_key)
            )
        ).scalars()
        readers = {
            "mode": policy.mode,
            "bot_keys": list(reader_bots),
            "topics": list(policy.topics),
            "members_can_browse": policy.web,
        }
        platform = {
            "source": await pages.source_of(session),
            "switched_at": when.isoformat()
            if (when := await editions.switched_at(session))
            else None,
            "shadow": config.shadow,
            "editions": await editions.compare(session),
            "waiting": await editions.waiting(session),
        }
        counts: dict[str, int] = {}
        for name, count in (
            await session.execute(
                select(KnowledgeItem.status, func.count()).group_by(KnowledgeItem.status)
            )
        ).all():
            counts[name] = count
        runs = (
            (await session.execute(select(KnowledgeRun).order_by(KnowledgeRun.id.desc()).limit(5)))
            .scalars()
            .all()
        )
        recent = [
            {
                "id": row.id,
                "mode": row.mode,
                "status": row.status,
                "provider": row.provider,
                "started_at": row.started_at.isoformat(),
                "batches": row.batches,
                "extracted": row.extracted,
                "dropped": row.dropped,
                "compiled": row.compiled,
                "error": row.error,
            }
            for row in runs
        ]
    return {
        "enabled": config.enabled,
        "bot_key": bot.bot_key if bot else None,
        "bot_problem": usable(bot),
        "schedule": {"hour": config.hour, "timezone": config.timezone},
        "quota": config.quota,
        "review": config.review,
        "sensitive_keywords": list(config.keywords),
        "readers": readers,
        "platform": platform,
        "cold_start": config.cold_start,
        "purge_pending": await store.get(PURGE_KEY) in (True, PURGE_RETRY),
        "items": counts,
        "runs": recent,
        "last_run": await store.get(STATE_KEY),
    }
