"""谁能查知识库：开放设置，以及这一轮所在的会话有没有公司外部的人。

设置直接读库，不走进程内缓存：管理员关掉后，下一次调用就取不到。

外部群里不给：AI 员工会在群里复述，等于发给外部的人。查不到群信息的按外部群处理；企业微信的群
查不到，所以也不给。每次调用都由服务端按任务判断，不靠提示词。
"""

from __future__ import annotations

import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat import alert_sources
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    KNOWLEDGE_TOPICS,
    Bot,
    CronJob,
    InboundEvent,
    KnowledgeChat,
    Setting,
    Task,
    WorkTask,
)
from coreman.core.kb import chats

READERS_KEY = "knowledge.readers"
TOPICS_KEY = "knowledge.reader_topics"
WEB_KEY = "knowledge.members_can_browse"
KEYWORDS_KEY = "knowledge.sensitive_keywords"
READER_MODES = ("off", "selected", "all")
TURN_KINDS = ("chat", "cron_run")
# 查不到群信息时隔多久再查；查到的结论记多久（和知识库读群对话的周期一样）。
FAILURE_SECONDS = 300.0
CACHE_SECONDS = chats.CHECK_TTL.total_seconds()
_CACHE_LIMIT = 4096
# （平台，群）→（到期时刻，群里有没有外部的人）
_CACHE: OrderedDict[tuple[str, str], tuple[float, bool]] = OrderedDict()

EXTERNAL = (
    "这个会话里有公司外部的人，或者查不到群信息，不能查知识库。不要在这里转述知识库的内容；"
    "需要时请提问人私聊你，或到内部群里问。"
)
NOT_THIS_TURN = "这一轮不能查知识库，用别的途径完成。"
CLOSED = "知识库没有对你开放，或刚被管理员关闭。用别的途径完成，不要重试。"


@dataclass(frozen=True)
class Policy:
    mode: str = "off"
    bot_ids: tuple[str, ...] = ()
    # 开放的主题；空表示全部。
    topics: tuple[str, ...] = ()
    # 全体成员能不能在网页上浏览。
    web: bool = False
    keywords: tuple[str, ...] = chats.DEFAULT_KEYWORDS

    def allows(self, bot: Bot) -> bool:
        if bot.kind != "standard" or not bot.enabled:
            return False
        return self.mode == "all" or (self.mode == "selected" and str(bot.id) in self.bot_ids)


def parse(values: Mapping[str, Any]) -> Policy:
    readers = values.get(READERS_KEY)
    readers = readers if isinstance(readers, dict) else {}
    mode, bots, topics = readers.get("mode"), readers.get("bot_ids"), values.get(TOPICS_KEY)
    return Policy(
        mode=mode if mode in READER_MODES else "off",
        bot_ids=tuple(str(item) for item in bots) if isinstance(bots, list) else (),
        topics=tuple(item for item in topics if item in KNOWLEDGE_TOPICS)
        if isinstance(topics, list)
        else (),
        web=values.get(WEB_KEY) is True,
        keywords=chats.keywords_of(values.get(KEYWORDS_KEY)),
    )


async def policy(session: AsyncSession) -> Policy:
    keys = (READERS_KEY, TOPICS_KEY, WEB_KEY, KEYWORDS_KEY)
    rows = await session.execute(select(Setting.key, Setting.value).where(Setting.key.in_(keys)))
    return parse({key: value for key, value in rows.all()})


async def open_to(session: AsyncSession, bot: Bot) -> bool:
    return (await policy(session)).allows(bot)


def forget() -> None:
    """清空缓存（测试用）。"""
    _CACHE.clear()


async def refusal(session: AsyncSession, cipher: Cipher, task: Task, bot: Bot) -> str | None:
    """这一轮为什么不能查知识库；能查返回 None。"""
    from coreman.core.chat.dispatch import DISCUSSION

    payload = task.payload or {}
    if (
        task.kind not in TURN_KINDS
        or payload.get("origin") == alert_sources.ORIGIN
        or payload.get("work_mode") == DISCUSSION
    ):
        return NOT_THIS_TURN
    for platform, chat_id, asked in await _groups(session, task, bot):
        if await _external(session, cipher, platform, chat_id, asked):
            return EXTERNAL
    return None


async def _groups(
    session: AsyncSession, task: Task, bot: Bot
) -> list[tuple[str, str, Sequence[Bot]]]:
    """这一轮的回复会发到哪些群，以及可以用哪几个 AI 员工的应用去查它。"""
    payload = task.payload or {}
    found: dict[tuple[str, str], list[Bot]] = {}
    if task.kind == "cron_run":
        config = payload.get("config")
        targets = list((config if isinstance(config, dict) else {}).get("target_chats") or [])
        job = await session.get(CronJob, uuid.UUID(str(payload["cron_job_id"])))
        for chat_id in [*targets, *(job.target_chats if job is not None else [])]:
            found.setdefault((bot.platform, str(chat_id)), [bot])
    event = (
        await session.get(InboundEvent, task.inbound_event_id)
        if task.inbound_event_id is not None
        else None
    )
    # 不出声的任务回合用 `work:<编号>` 占位，真正的群在任务上。
    if event is not None and event.chat_type == "group" and event.chat_id:
        if not event.chat_id.startswith("work:"):
            found.setdefault((event.platform, event.chat_id), [bot])
    if isinstance(work_id := payload.get("work_task_id"), int):
        row = await session.get(WorkTask, work_id)
        root = await session.get(WorkTask, row.root_id) if row is not None and row.root_id else None
        for item in (row, root):
            # 没有调度员的任务，`chat_id` 是和某个人的私聊。
            if item is None or item.dispatcher_bot_id is None or not item.chat_id:
                continue
            lead = await session.get(Bot, item.dispatcher_bot_id)
            asked = found.setdefault((item.platform or "feishu", item.chat_id), [bot])
            if lead is not None and lead.id != bot.id:
                asked.insert(0, lead)
    return [(platform, chat_id, asked) for (platform, chat_id), asked in found.items()]


async def _external(
    session: AsyncSession, cipher: Cipher, platform: str, chat_id: str, asked: Sequence[Bot]
) -> bool:
    row = await session.get(KnowledgeChat, (platform, chat_id), populate_existing=True)
    if (
        row is not None
        and row.checked_at is not None
        and datetime.now(UTC) - row.checked_at < chats.CHECK_TTL
        and row.skip_reason != "unknown"
    ):
        return row.skip_reason == "external"
    key, now = (platform, chat_id), time.monotonic()
    cached = _CACHE.get(key)
    if cached is not None and cached[0] > now:
        return cached[1]
    info = None
    for bot in asked:
        if (info := await chats.lookup(cipher, bot, chat_id)) is not None:
            break
    external = info is None or info.external
    _CACHE[key] = (now + (FAILURE_SECONDS if info is None else CACHE_SECONDS), external)
    _CACHE.move_to_end(key)
    while len(_CACHE) > _CACHE_LIMIT:
        _CACHE.popitem(last=False)
    return external
