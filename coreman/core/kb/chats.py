"""知识库的群对话来源：哪些群读、哪些不读，以及把一个群一天的对话整理成材料。

人说的话取自入站事件（同一条消息被几个 AI 员工各收到一次，按平台消息 id 去重），AI 员工的回复
取自对话记录。入站事件只留 90 天，更早的日子只剩对话记录里的问与答。

永不读：私聊、个人助理的任何记录、挂了本人工具的回合（`chat_logs.private`）、群里还只有一个人时说的话
（后来进了人也不补读，见 `_alone`）。群另有四层排除：
管理员的黑名单、外部群、群名敏感、其实只有一个人的群。后三种由平台自己判断，结果记在
`knowledge_chats` 里，每 24 小时重查一次；查不到群信息的按外部群处理，不读。

只读已经过完的日子（按知识库设置的时区），进度按群记到「读到哪一天」。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from sqlalchemy import Date, cast, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.api_tasks import SYNTHETIC_PREFIX, WORK_SYNTHETIC_PREFIX
from coreman.core.bots.secrets import CREDENTIALS_AAD, decrypt_json
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    ChatLog,
    GroupObserveDecision,
    InboundEvent,
    KnowledgeChat,
    Task,
    User,
    UserIdentity,
)
from coreman.core.kb.sources import BATCH_CHARS, Batch, Collected, Unit, clip, consulted, pack
from coreman.core.logging import failure_fields, get_logger
from coreman.core.platforms.feishu import FeishuClient
from coreman.core.platforms.feishu_content import mention_names, render

log = get_logger(__name__)

SOURCE = "group"
CHECK_TTL = timedelta(hours=24)
LOOKUP_SECONDS = 5.0
DEFAULT_KEYWORDS = (
    "人事",
    "薪酬",
    "薪资",
    "绩效",
    "面试",
    "招聘",
    "财务",
    "融资",
    "法务",
    "hr",
    "salary",
    "payroll",
    "compensation",
    "performance",
    "interview",
    "recruit",
    "finance",
    "funding",
    "legal",
)
LINE_CHARS = 1_000
REPLY_CHARS = 1_500
# 一个群一天最多读这么多条消息；一天的对话不到这么多字就不值得起一轮抽取。
DAY_MESSAGES = 3_000
MIN_DAY_CHARS = 200
# 一次运行最多查这么多个群的群信息（每个要调一次飞书接口）。
CHECKS_PER_RUN = 200
HINT = (
    "一个工作群在 {day} 这一天的对话，按时间顺序，每行是「时间 发言人：内容」。"
    "闲聊、寒暄、催办、进度同步都不抽；只抽这一天里定下来的分工、规则、结论和口径"
)


@dataclass(frozen=True)
class Info:
    """飞书给出的群信息。"""

    name: str
    external: bool
    humans: int


def key(platform: str, chat_id: str) -> str:
    return f"{platform}:{chat_id}"


def ref(platform: str, chat_id: str, day: date) -> str:
    """群对话条目的来源：只存在平台库里，不写进 Wiki、不给模型看。"""
    return f"{SOURCE}:{platform}:{chat_id}:{day.isoformat()}"


def ref_prefix(platform: str, chat_id: str) -> str:
    return f"{SOURCE}:{platform}:{chat_id}:"


def keywords_of(value: object) -> tuple[str, ...]:
    """设置里的敏感群名关键词；没设或格式不对用默认的。"""
    if isinstance(value, list):
        found = tuple(item.strip().lower() for item in value if isinstance(item, str))
        return tuple(item for item in found if item)
    return DEFAULT_KEYWORDS


def sensitive(name: str, keywords: Sequence[str]) -> bool:
    return any(_named(name, word) for word in keywords)


def _named(name: str, word: str) -> bool:
    """群名里有没有这个词。`hr` 这样的短词夹在英文单词中间时不算，如 Chrome、Three。"""
    if not re.fullmatch(r"[a-z]{1,3}", word):
        return word in name.lower()
    return any(
        not (
            found.group().islower()
            and re.search(r"[A-Za-z]$", name[: found.start()])
            and re.match(r"[a-z]", name[found.end() :])
        )
        for found in re.finditer(word, name, re.IGNORECASE)
    )


def verdict(info: Info | None, keywords: Sequence[str]) -> str | None:
    """这个群为什么不读；可以读返回 None。"""
    if info is None:
        return "unknown"
    if info.external:
        return "external"
    if info.humans <= 1:
        return "solo"
    if sensitive(info.name, keywords):
        return "sensitive_name"
    return None


async def lookup(cipher: Cipher | None, bot: Bot, chat_id: str) -> Info | None:
    """用群里某个 AI 员工自己的飞书应用查群信息；查不到（含非飞书、没有密钥）返回 None。"""
    if cipher is None or bot.platform != "feishu":
        return None
    try:
        config = decrypt_json(cipher, bot.credentials_enc, CREDENTIALS_AAD)
        client = FeishuClient(config["app_id"], config["app_secret"])
    except Exception as exc:  # noqa: BLE001 查不到一律不读这个群
        log.warning("kb_chat_lookup_failed", **failure_fields(exc))
        return None
    try:
        async with asyncio.timeout(LOOKUP_SECONDS):
            data = (
                await client.call("GET", f"/open-apis/im/v1/chats/{quote(chat_id, safe='')}")
            ).get("data") or {}
        external, count = data.get("external"), data.get("user_count")
        if not isinstance(external, bool) or count is None:
            return None
        return Info(name=str(data.get("name") or ""), external=external, humans=int(count))
    except Exception as exc:  # noqa: BLE001 查不到一律不读这个群
        log.warning("kb_chat_lookup_failed", **failure_fields(exc))
        return None
    finally:
        await client.aclose()


def message_text(payload: Mapping[str, Any]) -> str:
    """一条入站消息里人说的话：飞书按原始事件渲染，其余取文本和语音转写。"""
    message = ((payload.get("raw") or {}).get("event") or {}).get("message")
    if isinstance(message, dict):
        rendered = render(
            str(message.get("message_type") or ""),
            message.get("content"),
            names=mention_names(message.get("mentions")),
        )
        if rendered is not None:
            return rendered.text().strip()
    found: list[str] = []
    for part in payload.get("parts") or []:
        if isinstance(part, dict):
            value = part.get("text") if part.get("type") == "text" else part.get("transcript")
            if isinstance(value, str) and value.strip():
                found.append(value.strip())
    return "\n".join(found)


@dataclass(frozen=True)
class _Day:
    platform: str
    chat_id: str
    day: date


def _bounds(day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, tzinfo=zone)
    return start.astimezone(UTC), (start + timedelta(days=1)).astimezone(UTC)


async def _days(
    session: AsyncSession, zone: ZoneInfo, today: date
) -> tuple[list[_Day], dict[tuple[str, str], int]]:
    """有群对话的（群，日子），按日子从早到晚；以及每个群里说过话的人数。"""
    until = datetime.combine(today, time.min, tzinfo=zone)
    standard = select(Bot.id).where(Bot.kind == "standard")
    inbound_day = cast(func.timezone(zone.key, InboundEvent.received_at), Date)
    found: set[_Day] = set()
    humans: dict[tuple[str, str], int] = {}
    for platform, chat_id, day in (
        await session.execute(
            select(InboundEvent.platform, InboundEvent.chat_id, inbound_day)
            .where(
                InboundEvent.chat_type == "group",
                InboundEvent.kind == "message",
                InboundEvent.chat_id.is_not(None),
                InboundEvent.received_at < until,
                InboundEvent.bot_id.in_(standard),
            )
            .group_by(InboundEvent.platform, InboundEvent.chat_id, inbound_day)
        )
    ).all():
        found.add(_Day(platform, chat_id, day))
    for platform, chat_id, count in (
        await session.execute(
            select(
                InboundEvent.platform,
                InboundEvent.chat_id,
                func.count(func.distinct(InboundEvent.sender_platform_user_id)),
            )
            .where(
                InboundEvent.chat_type == "group",
                InboundEvent.kind == "message",
                InboundEvent.chat_id.is_not(None),
                InboundEvent.sender_platform_user_id.is_not(None),
                InboundEvent.bot_id.in_(standard),
            )
            .group_by(InboundEvent.platform, InboundEvent.chat_id)
        )
    ).all():
        humans[(platform, chat_id)] = count
    log_day = cast(func.timezone(zone.key, ChatLog.request_at), Date)
    for platform, chat_id, day in (
        await session.execute(
            select(ChatLog.platform, ChatLog.chat_id, log_day)
            .where(
                ChatLog.chat_type == "group",
                ChatLog.private.is_(False),
                ChatLog.status == "success",
                ChatLog.chat_id.is_not(None),
                ChatLog.request_at < until,
                ChatLog.bot_id.in_(standard),
            )
            .group_by(ChatLog.platform, ChatLog.chat_id, log_day)
        )
    ).all():
        found.add(_Day(platform, chat_id, day))
    return sorted(found, key=lambda item: (item.day, item.platform, item.chat_id)), humans


async def _check(
    factory: async_sessionmaker[AsyncSession],
    cipher: Cipher | None,
    wanted: Sequence[tuple[str, str]],
    humans: Mapping[tuple[str, str], int],
    keywords: Sequence[str],
    now: datetime,
) -> dict[tuple[str, str], str | None]:
    """这些群各自读不读：返回不读的原因（黑名单是 `manual`），可以读的是 None。

    群信息过期的重查一次并记回 `knowledge_chats`；一次运行查的群数有上限，没轮到的沿用上次的
    结论，从没查过的这次先不读。
    """
    out: dict[tuple[str, str], str | None] = {}
    async with factory() as session:
        known = {
            (row.platform, row.chat_id): row
            for row in (await session.execute(select(KnowledgeChat))).scalars()
        }
        session.expunge_all()
    stale = [
        item
        for item in wanted
        if not (row := known.get(item))
        or (not row.manual and (row.checked_at is None or now - row.checked_at >= CHECK_TTL))
    ]
    fresh: dict[tuple[str, str], tuple[str | None, str | None]] = {}
    for platform, chat_id in stale[:CHECKS_PER_RUN]:
        async with factory() as session:
            # 用最近在这个群里收到过消息的 AI 员工去查：它在群里，查得到。
            bot = (
                await session.execute(
                    select(Bot)
                    .join(InboundEvent, InboundEvent.bot_id == Bot.id)
                    .where(
                        InboundEvent.platform == platform,
                        InboundEvent.chat_id == chat_id,
                        Bot.kind == "standard",
                        Bot.enabled,
                    )
                    .order_by(InboundEvent.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            session.expunge_all()
        info = await lookup(cipher, bot, chat_id) if bot is not None else None
        reason = verdict(info, keywords)
        if reason is None and humans.get((platform, chat_id), 0) < 2:
            # 飞书说不止一个人，但留存期内只有一个人说过话：按单人群，不读。
            reason = "solo"
        fresh[(platform, chat_id)] = (reason, info.name if info else None)
    if fresh:
        async with factory() as session:
            for (platform, chat_id), (reason, name) in fresh.items():
                values: dict[str, Any] = {"skip_reason": reason, "checked_at": now}
                if name:
                    values["name"] = name
                await session.execute(
                    insert(KnowledgeChat)
                    .values(platform=platform, chat_id=chat_id, **values)
                    .on_conflict_do_update(index_elements=["platform", "chat_id"], set_=values)
                )
            await session.commit()
    for item in wanted:
        row = known.get(item)
        if row is not None and row.manual:
            out[item] = "manual"
        elif item in fresh:
            out[item] = fresh[item][0]
        elif row is not None and row.checked_at is not None:
            out[item] = row.skip_reason
        else:
            out[item] = "unknown"
    return out


async def still_readable(session: AsyncSession, unit: Unit) -> bool:
    """收集之后管理员可能拉黑了这个群（或又移了出来）：收进来的这一天现在还能不能读。

    锁住群的这一行直到事务结束：同时进来的拉黑要等入库提交，再把刚入库的条目一并清掉。
    """
    ((chat, day),) = unit.marks.items()
    platform, _, chat_id = chat.partition(":")
    row = (
        await session.execute(
            select(KnowledgeChat)
            .where(KnowledgeChat.platform == platform, KnowledgeChat.chat_id == chat_id)
            .with_for_update(read=True)
        )
    ).scalar_one_or_none()
    if row is None or row.manual:
        return False
    return row.scan_from is None or day > row.scan_from.isoformat()


@dataclass(frozen=True)
class _Alone:
    """一个群里只有一个人的时段（含起点、不含终点；终点为空表示直到现在），以及每条消息最早收到的时刻。"""

    windows: tuple[tuple[datetime, datetime | None], ...] = ()
    first: Mapping[str, datetime] = field(default_factory=dict)

    def at(self, moment: datetime) -> bool:
        return any(start <= moment and (end is None or moment < end) for start, end in self.windows)


def alone_windows(
    said: Sequence[tuple[datetime, str]], alone: Sequence[tuple[datetime, str | None]]
) -> tuple[tuple[datetime, datetime | None], ...]:
    """群里只有一个人的那些时段。

    `said` 是按时间排好的（时刻, 发言人），`alone` 是当时认出「群里只有他一个人」的时刻（说不准是谁
    的留空）。把连着由同一个人说的话算一段，中间没有别人开过口：第一段（第二个人还没开口）一律算，
    其余的段里有一句当时认出来的才算——多人群里的人退到只剩一个，后来又进了人。
    """
    runs: list[tuple[datetime, str]] = []
    for at, who in said:
        if not runs or runs[-1][1] != who:
            runs.append((at, who))
    hidden = {0} if runs else set()
    for at, whose in alone:
        mine = [
            i for i, (start, speaker) in enumerate(runs) if whose in (None, speaker) and start <= at
        ]
        if mine:
            hidden.add(mine[-1])
    return tuple(
        (runs[i][0], runs[i + 1][0] if i + 1 < len(runs) else None) for i in sorted(hidden)
    )


async def _alone(session: AsyncSession, platform: str, chat_id: str) -> _Alone:
    """这个群只有一个人的时段：那时是当私聊说的，后来进了人也不能补读。"""
    here = (
        InboundEvent.platform == platform,
        InboundEvent.chat_id == chat_id,
        InboundEvent.chat_type == "group",
        InboundEvent.kind == "message",
        InboundEvent.sender_platform_user_id.is_not(None),
        # 任务开工、API 发起的是平台代写的，署名的人不一定在群里，不算有人开口。
        InboundEvent.platform_msg_id.not_like(f"{SYNTHETIC_PREFIX}%"),
        InboundEvent.platform_msg_id.not_like(f"{WORK_SYNTHETIC_PREFIX}%"),
    )
    first: dict[str, datetime] = {}
    said: list[tuple[datetime, str]] = []
    for msg_id, at, who in await session.execute(
        select(
            InboundEvent.platform_msg_id,
            InboundEvent.received_at,
            InboundEvent.sender_platform_user_id,
        )
        .where(*here, InboundEvent.bot_id.in_(select(Bot.id).where(Bot.kind == "standard")))
        .order_by(InboundEvent.received_at, InboundEvent.id)
    ):
        # 同一条消息别的员工可能晚些才收到：按最早的一份算。
        if msg_id not in first:
            first[msg_id] = at
            said.append((at, who))
    # 按私聊处理的一轮：看它答的是哪句话。续接的轮次开始得晚，同样认当初那句。
    private = await session.execute(
        select(InboundEvent.platform_msg_id, InboundEvent.sender_platform_user_id)
        .join(Task, Task.inbound_event_id == InboundEvent.id)
        .join(ChatLog, ChatLog.task_id == Task.id)
        .where(*here, ChatLog.private.is_(True))
    )
    alone: set[tuple[datetime, str | None]] = {
        (first[msg_id], who) for msg_id, who in private if msg_id in first
    }
    # 调度员的一轮不按私聊处理，但它判断过群里是不是只有一个人：记在判断上和它排的那一轮上。
    # 触发判断的可能是机器人的消息，按时刻归到那时在说话的人。
    group = (InboundEvent.platform == platform, InboundEvent.chat_id == chat_id)
    for stmt in (
        select(InboundEvent.received_at)
        .join(GroupObserveDecision, GroupObserveDecision.event_id == InboundEvent.id)
        .where(*group, GroupObserveDecision.state["solo"].as_boolean().is_(True)),
        select(InboundEvent.received_at)
        .join(Task, Task.inbound_event_id == InboundEvent.id)
        .where(*group, Task.payload["solo"].as_boolean().is_(True)),
    ):
        alone.update((at, None) for at in await session.scalars(stmt))
    return _Alone(alone_windows(said, list(alone)), first)


async def _render(
    session: AsyncSession,
    item: _Day,
    zone: ZoneInfo,
    alone: _Alone,
) -> list[str]:
    """一个群一天的对话，一行一条；群里只有一个人时说的不要。没有内容返回空。"""
    start, end = _bounds(item.day, zone)
    standard = select(Bot.id).where(Bot.kind == "standard")
    events = (
        await session.execute(
            select(InboundEvent.platform_msg_id, InboundEvent.received_at, InboundEvent.payload)
            .where(
                InboundEvent.platform == item.platform,
                InboundEvent.chat_id == item.chat_id,
                InboundEvent.chat_type == "group",
                InboundEvent.kind == "message",
                InboundEvent.received_at >= start,
                InboundEvent.received_at < end,
                InboundEvent.bot_id.in_(standard),
            )
            .order_by(InboundEvent.received_at, InboundEvent.id)
            .limit(DAY_MESSAGES)
        )
    ).all()
    logs = (
        await session.execute(
            select(
                ChatLog.request_at,
                ChatLog.response_at,
                ChatLog.user_name,
                ChatLog.message_content,
                ChatLog.response_content,
                ChatLog.task_id,
                Bot.name,
                Bot.group_role,
                InboundEvent.received_at,
            )
            .join(Bot, Bot.id == ChatLog.bot_id)
            .outerjoin(Task, Task.id == ChatLog.task_id)
            .outerjoin(InboundEvent, InboundEvent.id == Task.inbound_event_id)
            .where(
                ChatLog.platform == item.platform,
                ChatLog.chat_id == item.chat_id,
                ChatLog.chat_type == "group",
                ChatLog.private.is_(False),
                ChatLog.status == "success",
                ChatLog.request_at >= start,
                ChatLog.request_at < end,
                Bot.kind == "standard",
            )
            .order_by(ChatLog.request_at)
            .limit(DAY_MESSAGES)
        )
    ).all()
    seen: set[str] = set()
    said: list[tuple[datetime, str, str]] = []
    for msg_id, received_at, payload in events:
        payload = payload or {}
        sender = payload.get("sender") or {}
        # 别的机器人发的卡片在事件里读不出正文，AI 员工的回复统一从对话记录取。
        if (
            msg_id in seen
            or sender.get("sender_type") == "bot"
            or alone.at(alone.first.get(msg_id, received_at))
        ):
            continue
        seen.add(msg_id)
        text = message_text(payload)
        if text:
            who = str(sender.get("platform_user_id") or sender.get("open_id") or msg_id)
            said.append((received_at, who, clip(text, LINE_CHARS)))
    ids = {who for _, who, _ in said}
    names: dict[str, str] = {}
    if ids:
        names = {
            str(uid): str(name)
            for uid, name in (
                await session.execute(
                    select(UserIdentity.platform_user_id, User.display_name)
                    .join(User, User.id == UserIdentity.user_id)
                    .where(
                        UserIdentity.platform == item.platform,
                        UserIdentity.platform_user_id.in_(ids),
                    )
                )
            ).all()
            if uid and name
        }
    aliases: dict[str, str] = {}
    lines: list[tuple[datetime, str]] = []
    for at, who, text in said:
        label = names.get(who) or aliases.setdefault(who, f"同事 {len(aliases) + 1}")
        lines.append((at, f"{label}：{text}"))
    informed = await consulted(session, {row.task_id for row in logs if row.task_id is not None})
    for (
        request_at,
        response_at,
        user_name,
        question,
        answer,
        task_id,
        bot_name,
        role,
        asked_at,
    ) in logs:
        # 排过队的一轮开始得晚：按它答的那句话是什么时候说的算。
        if alone.at(asked_at or request_at):
            continue
        # 入站事件已经过了保留期的日子，人的话只剩对话记录里的这一问。
        if not events and question:
            lines.append((request_at, f"{user_name or '同事'}：{clip(question, LINE_CHARS)}"))
        # 调度员按 Wiki 说话，别的员工查过知识库的那一轮也是：再抽这些回复，Wiki 就成了自己的依据。
        if answer and role != "dispatcher" and task_id not in informed:
            reply = clip(answer, REPLY_CHARS)
            lines.append((response_at or request_at, f"AI 员工「{bot_name}」：{reply}"))
    lines.sort(key=lambda row: row[0])
    return [f"{at.astimezone(zone):%H:%M} {text}" for at, text in lines]


async def collect(
    factory: async_sessionmaker[AsyncSession],
    cipher: Cipher | None,
    cursor: Mapping[str, Any],
    *,
    zone: ZoneInfo,
    today: date,
    now: datetime,
    keywords: Sequence[str],
    limit: int,
) -> Collected:
    """还没读过、已经过完的群对话，按日子从早到晚，最多 `limit` 批。

    `cursor` 是每个群读到的最后一天。自动跳过的群进度不动：以后放开了从它没读的地方接着读，
    群里只有一个人的时段除外（`_alone`）。
    移出黑名单的群只读移出那天之后的（`KnowledgeChat.scan_from`）。
    """
    out = Collected()
    async with factory() as session:
        days, humans = await _days(session, zone, today)
        resumed = {
            (row.platform, row.chat_id): row.scan_from
            for row in (
                await session.execute(
                    select(KnowledgeChat).where(KnowledgeChat.scan_from.is_not(None))
                )
            ).scalars()
        }
    todo: list[_Day] = []
    for item in days:
        done = cursor.get(key(item.platform, item.chat_id))
        after = resumed.get((item.platform, item.chat_id))
        if isinstance(done, str) and item.day.isoformat() <= done:
            continue
        if after is not None and item.day <= after:
            continue
        todo.append(item)
    if not todo:
        return out
    wanted = list(dict.fromkeys((item.platform, item.chat_id) for item in todo))
    reasons = await _check(factory, cipher, wanted, humans, keywords, now)
    for chat in wanted:
        if reasons[chat] is not None:
            out.note(f"group_skipped_{reasons[chat]}")
    batches = 0
    alone: dict[tuple[str, str], _Alone] = {}
    async with factory() as session:
        for item in todo:
            if reasons[(item.platform, item.chat_id)] is not None:
                continue
            if batches >= limit:
                out.more = True
                break
            chat = (item.platform, item.chat_id)
            if chat not in alone:
                alone[chat] = await _alone(session, *chat)
            lines = await _render(session, item, zone, alone[chat])
            mark = {key(item.platform, item.chat_id): item.day.isoformat()}
            if sum(len(line) for line in lines) < MIN_DAY_CHARS:
                out.note("group_days_thin")
                out.units.append(Unit(source=SOURCE, marks=mark))
                continue
            source_ref = ref(item.platform, item.chat_id, item.day)
            chunks = pack(lines, BATCH_CHARS)
            batches += len(chunks)
            out.units.append(
                Unit(
                    source=SOURCE,
                    marks=mark,
                    batches=tuple(
                        Batch(
                            source=SOURCE,
                            refs=(source_ref,),
                            label=HINT.format(day=item.day.isoformat()),
                            text=chunk,
                            dates={source_ref: item.day},
                            alias=f"群聊 {item.day.isoformat()}",
                        )
                        for chunk in chunks
                    ),
                )
            )
    return out
