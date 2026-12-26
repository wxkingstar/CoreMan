"""盯消息：平台以所有者的身份轮询飞书，把别人发给他的消息分级写进收件箱。不经模型。

scheduler 的 `_assistant_watch_loop` 每 5 秒调一次 `tick`。每位助理一个自己的短事务：认领
（`FOR UPDATE SKIP LOCKED`）、过门槛、列一次会话、读有新动静的会话、入箱、记下游标与下次
轮询的时刻，然后提交——刷新令牌的锁（`feishu_personal.service.lock` 与授权行的行锁）随之
释放，不会被别人的轮询占着。

一轮里调过飞书之后不回滚：刷新令牌一次性使用，这一轮里换到的新令牌必须落库。读到一半失败
（`PersonalError`）时，已入箱的条目与已读完的会话的游标照常提交，下一轮接着来；重读由游标
与收件箱的唯一索引去重。只有意外的异常才回滚，再另开事务把这一行往后推。

消息内容只在这里的内存里：出去的只有加密的摘要（`watch_inbox`）、加密的会话顺序与加密的游标
（各会话读到的编号和时间）。日志只带代码与计数。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.assistants import chat_guard, followups, runtime, sealed, sent
from coreman.core.assistants import settings as assistant_settings
from coreman.core.assistants import watch_feed as feed
from coreman.core.assistants import watch_inbox as inbox
from coreman.core.assistants.records import is_assistant
from coreman.core.assistants.watch_grade import (
    HOLD_WINDOW,
    Context,
    Item,
    Level,
    grade,
    release_at,
)
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AssistantFollowup,
    AssistantInbox,
    AssistantSettings,
    AssistantWatch,
    Bot,
    FeishuPersonalGrant,
    Task,
    User,
    UserIdentity,
)
from coreman.core.feishu_personal import ratelimit
from coreman.core.feishu_personal import service as personal
from coreman.core.feishu_personal.message_text import without_marker
from coreman.core.feishu_personal.permissions import NO_MESSAGES
from coreman.core.feishu_personal.policy import Scope
from coreman.core.feishu_personal.service import PersonalError
from coreman.core.feishu_personal.toolbase import Call
from coreman.core.logging import failure_fields, get_logger
from coreman.core.timeutils import aware_utc, utcnow

__all__ = [
    "Context",
    "Item",
    "Level",
    "finish_round",
    "grade",
    "owner_scope",
    "restart_chats",
    "restart_except",
    "stop",
    "tick",
]

log = get_logger(__name__)
# 轮询间隔（秒）；用量接近上限时成倍拉长，不超过 MAX_INTERVAL。
BASE_INTERVAL = 60
MAX_INTERVAL = 3600
# 一次 tick 最多认领多少位助理、同时轮询几位（scheduler 进程的连接池是 5 + 5）。
BATCH = 40
CONCURRENCY = 4
# 一轮最多读多少次历史、最多用多久。到点不取消正在进行的调用（取消一次正在进行的令牌刷新
# 会把刷新令牌用掉却拿不到新的），只是不再发起新的；没读完的会话下一轮先读。
MAX_READS = 12
ROUND_SECONDS = 30.0
# 顺序没变的会话从头逐个探，最多探这么多个。
CHAIN_MAX = 10
# 每轮直接读的重点群数。
FOCUS_MAX = 5
# 普通发言攒半小时；可能在回复待跟进的交给下一轮核对。
OWNER_SAID_WINDOW = timedelta(minutes=30)
# 普通发言压成单行后不足这么多字的不收，可能在回复待跟进时保留短句。
OWNER_SAID_MIN_CHARS = 4
OWNER_SAID_TYPES = frozenset({"text", "post"})
# 一位助理一个当地自然日至多入箱这么多条所有者自己的话，极健谈的人超出的不再提取。
OWNER_SAID_DAILY = 100
ERROR_BACKOFF_MAX = 900
# 同一个会话连续这么多轮读不了（飞书拒绝：没有权限、会话不让读）就先放下它，隔 PARK 再试：
# 一个读不了的会话不该让这位助理的整个轮询一直退避。
CHAT_STRIKES = 3
PARK = timedelta(hours=1)
# 游标里没有的会话（所有者刚被拉进一个有历史的群、游标只留最近的 `feed.CURSOR_CHATS` 个而被
# 挤掉的会话又活跃了）从多久以前读起：回看 7 天，不早于开始盯的那一刻，也不读这个会话的整段
# 历史。从忽略名单移出的会话不走这条路：游标当场置为移出的时刻（`restart_chats`）。一个会话
# 7 天的积压一轮读不完时，每轮读 `feed.MAX_PAGES` 页，下一轮从游标接着读。
LOOKBACK = timedelta(days=7)
# 比这更早的消息不入箱，只前移游标：一个会话停读了 7 天以上（被放下、挤出游标后又出现），积下
# 的旧消息对所有者已经没有「刚发生」的意义。上一次成功轮询之后才发来的消息平台没见过，按
# `_oldest` 取两者里更早的那个（周末、请假之后的第一轮照常入箱），但都不早于 `MAX_LOOKBACK`。
MAX_AGE = timedelta(days=7)
# 回看的硬上限：轮询停了很久（助理被暂停、授权失效了两三周）之后恢复，回看起点与年龄截止点
# 都不早于这么久以前。周末、几天的假期照常补回；更早的对所有者已经是旧事，整批倒进收件箱
# 只会淹没恢复后真正要看的。
MAX_LOOKBACK = timedelta(days=7)
# 刷新令牌约 7 天不用就失效：不轮询的助理每这么久强制刷新一次。
KEEPALIVE = timedelta(hours=24)
# 用量流水（`feishu_rate_usage`）多久清一次旧行；上次清理的时刻（进程内，单调时钟）。
PURGE_SECONDS = 60.0
_purged = 0.0
# 循环被叫停（scheduler 退出）时，正在进行的那一位助理最多再等这么久把事务提交完。
STOP_GRACE = 20.0


async def finish_round[T](work: Coroutine[Any, Any, T]) -> T:
    """跑完一位助理的一轮；自己被取消时不就地打断它，等它做完（最多 `STOP_GRACE` 秒）再往上传。

    一轮里可能正在刷新令牌：刷新令牌一次性使用，换到的新令牌要当场提交
    （`personal._refresh` 也用它护住那一步）。scheduler 停止时会取消各条循环，这时就地打断，
    旧的刷新令牌已经用掉、新的没存下，授权就此作废；这一轮记下的别的内容也会回滚。所以把
    这一轮放进它自己的任务里护住，取消到来时等它提交完。到了上限还没做完（飞书一直不应答）
    才放弃，那时令牌可能丢，但进程不能一直不退。
    """
    job = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        if not job.done():
            await asyncio.wait({job}, timeout=STOP_GRACE)
        if not job.done():
            job.cancel()
            log.warning("assistant_round_abandoned_on_stop")
        elif not job.cancelled() and (failure := job.exception()) is not None:
            # 取走异常，免得解释器抱怨没人看；这一轮的结局已经由它自己记在库里。
            log.warning("assistant_round_failed_on_stop", **failure_fields(failure))
        raise


@dataclass
class Outcome:
    """一位助理这一次的结果，只供 `tick` 汇总。"""

    state: str
    items: int = 0
    kept_alive: bool = False
    app_id: str = ""
    load: float = 0.0


def phase(bot_id: uuid.UUID, interval: int = BASE_INTERVAL) -> int:
    """这位助理在一个间隔里的相位（秒）：各人不同，轮询时刻就错开了。"""
    return bot_id.int % interval


def slot(now: datetime, interval: int, offset: int) -> datetime:
    """`now` 之后、落在相位 `offset` 上的下一个时刻（最多一个间隔之后）。"""
    wait = (offset - int(now.timestamp())) % interval
    return now.replace(microsecond=0) + timedelta(seconds=wait or interval)


def _schedule(row: AssistantWatch, now: datetime, interval: int) -> None:
    row.interval = max(BASE_INTERVAL, min(MAX_INTERVAL, interval))
    row.next_poll_at = slot(now, row.interval, phase(row.bot_id, row.interval))


def _rest(row: AssistantWatch, now: datetime, state: str, code: str | None) -> Outcome:
    """这一轮不轮询，也没出错：过一个间隔再来看。"""
    row.state, row.last_error, row.failures = state, code, 0
    _schedule(row, now, BASE_INTERVAL)
    return Outcome(state)


def _failed(row: AssistantWatch, now: datetime, code: str, wait: int | None = None) -> Outcome:
    """这一轮出了错：记下代码，按连续失败次数退避（2、4、8 分钟，最多 15 分钟）。"""
    row.failures += 1
    row.state, row.last_error = "backoff", sealed.code_only(code)
    if wait is None:
        wait = min(ERROR_BACKOFF_MAX, BASE_INTERVAL * 2 ** min(row.failures, 4))
    row.next_poll_at = now + timedelta(seconds=wait)
    return Outcome("backoff")


async def owner_scope(
    session: AsyncSession, bot: Bot, prefs: AssistantSettings
) -> tuple[Scope | None, str]:
    """以所有者身份调飞书用的核验结果；不成立时返回 (None, 原因代码)。

    给平台自己的循环用（盯消息、投递层顺带的检查）：没有任务、没有入站事件，身份取自开通时
    记下的设置。拿到的 scope 只能交给不读 `scope.task` 的调用（`toolbase.Call` 的读接口、
    `service.keep_alive`）。

    轮询循环里没有任务：`Scope.task` 照 `provisioning._grant_scope` 的做法留空，调用链
    （`Call` → `service.api_request` / `keep_alive`）不读它。身份取自开通时记下的设置，
    并照 `platform_turns.scope_for` 的做法先核对：授权行与记下的身份对不上时在这里拒绝，
    不交给 `service._locked`——它遇到不一致会清空令牌，一条写错的设置不该把授权清掉。
    """
    owner = await session.get(User, bot.owner_id, populate_existing=True) if bot.owner_id else None
    if owner is None or owner.status != "active" or owner.source == "bootstrap":
        return None, "personal_permission_revoked"
    bound = await session.scalar(
        select(UserIdentity.user_id)
        .where(
            UserIdentity.user_id == owner.id,
            UserIdentity.platform == "feishu",
            UserIdentity.platform_user_id == prefs.platform_user_id,
        )
        .limit(1)
    )
    if bound is None:
        return None, "personal_grant_required"
    grant = await session.get(FeishuPersonalGrant, (bot.id, owner.id), populate_existing=True)
    if grant is None or grant.status != "connected" or not grant.token_enc:
        return None, "authorization_required"
    if (grant.platform_user_id, grant.open_id, grant.tenant_key) != (
        prefs.platform_user_id,
        prefs.open_id,
        prefs.tenant_key,
    ):
        return None, "personal_grant_required"
    scope = Scope(
        cast(Task, None),
        bot,
        owner.id,
        prefs.tenant_key,
        grant.app_id,
        prefs.open_id,
        prefs.platform_user_id,
        prefs.chat_id,
        platform=True,
    )
    return scope, ""


async def _resting(
    session: AsyncSession, bot: Bot, prefs: AssistantSettings, now: datetime
) -> tuple[str, str | None] | None:
    """这位助理现在为什么不轮询：(状态, 代码)；该轮询返回 None。"""
    if not prefs.watch_enabled:
        return "idle", None
    if prefs.cold_start_done_at is None:
        return "idle", "cold_start_pending"
    if not assistant_settings.on_shift(prefs, now):
        return "idle", None
    blocker = await runtime.turn_blocker(session, bot)
    return ("paused", blocker) if blocker is not None else None


async def _keep_alive(
    session: AsyncSession, cipher: Cipher, scope: Scope, row: AssistantWatch, now: datetime
) -> bool:
    """不轮询的这段时间里把令牌续上；距上次确认它还活着不满 `KEEPALIVE` 就什么都不做。

    轮询成功也算确认过（轮询期间访问令牌每两小时过期，自然会刷新）。从没确认过的从这一行
    建出来的时刻算起。
    """
    last = row.keepalive_at or row.created_at
    if aware_utc(last) + KEEPALIVE > now:
        return False
    await personal.keep_alive(session, cipher, scope)
    row.keepalive_at = now
    return True


@dataclass
class _Round:
    """一位助理的一轮。读到的消息只在这里的内存里。"""

    session: AsyncSession
    call: feed.Reader
    bot_id: uuid.UUID
    prefs: AssistantSettings
    now: datetime
    listed: feed.Listed
    cursor: dict[str, Any]
    deadline: float
    # 游标里没有的会话从这一刻读起（毫秒）：见 `LOOKBACK`。
    floor: int = 0
    # 早于这一刻的消息不入箱（毫秒）：见 `MAX_AGE`。
    oldest: int = 0
    reads: int = 0
    items: int = 0
    # 缺编号或读不出时间、没法处理的消息数：只记个数。
    skipped: int = 0
    # 正在读的会话：读失败时记到它头上。
    reading: str = ""
    # 这一轮读到了页数上限、后面还有消息的会话：下一轮接着读。
    more: list[str] = field(default_factory=list)
    # 这一轮读完了的会话。
    done: set[str] = field(default_factory=set)

    def spent(self) -> bool:
        return self.reads >= MAX_READS or time.monotonic() >= self.deadline

    async def recall(self, message_id: str) -> None:
        """对方撤回了这条消息：还没交回的条目作废，由它引起的待跟进自动关闭。"""
        voided = await inbox.void_message(self.session, self.bot_id, message_id, "recalled")
        closed = await followups.close_for_message(self.session, self.bot_id, message_id)
        if voided or closed:
            log.info(
                "assistant_watch_recalled",
                bot_id=str(self.bot_id),
                voided=voided,
                followups=len(closed),
            )

    async def reply_candidates(self, item: Item) -> tuple[int, ...]:
        """引用回复按原消息找；普通发言只给出同会话的候选，是否办完由助理读上下文判断。"""
        stmt = select(AssistantFollowup.seq).where(
            AssistantFollowup.bot_id == self.bot_id,
            AssistantFollowup.status.in_(followups.LIVE),
        )
        if item.parent_id or item.root_id:
            origins = [mid for mid in (item.parent_id, item.root_id) if mid]
            stmt = stmt.where(AssistantFollowup.origin_message_id.in_(origins))
        else:
            stmt = stmt.join(
                AssistantInbox, AssistantInbox.message_id == AssistantFollowup.origin_message_id
            ).where(
                AssistantInbox.bot_id == self.bot_id,
                AssistantInbox.kind.in_(("message", "owner_said")),
                AssistantInbox.chat_id == item.chat_id,
                AssistantInbox.thread_id == item.thread_id,
                AssistantInbox.message_at < item.created_at,
            )
        return tuple(
            await self.session.scalars(stmt.order_by(AssistantFollowup.seq.desc()).limit(10))
        )

    async def owner_said(self, item: Item, entry: dict[str, Any]) -> None:
        """所有者亲自发的一句话入箱：核对待跟进，提取承诺与索要。

        与助理自己的私聊、对方以应用身份发过言的私聊（见 `take`）、非文本、无候选的短句不收；
        太老的同样不收（与别人的消息同一条截止线，见 `take`）；
        今天已经收够 `OWNER_SAID_DAILY` 条的不收。
        """
        if item.chat_id == self.prefs.chat_id or item.msg_type not in OWNER_SAID_TYPES:
            return
        if item.chat_kind == "p2p" and entry.get("b"):
            # 对方以应用身份发过言的私聊（`take` 置位）：他在这里下的指令是对机器人说的，不是自己
            # 的承诺；真人私聊里的系统消息等不算。已知限制：机器人还没说过话的全新私聊里，他的
            # 第一句话可能入箱，由提示词规则兜底。
            return
        oldest = min(self.oldest, int(entry.get("a") or self.oldest))
        if item.at_ms < max(oldest, _week_ago(self.now)):
            return
        text = " ".join(without_marker(item.text).split())
        if not text:
            return
        candidates = await self.reply_candidates(item)
        if len(text) < OWNER_SAID_MIN_CHARS and not candidates:
            return
        day = assistant_settings.local_today(self.prefs, self.now)
        midnight = assistant_settings.local_at(self.prefs, day, "00:00")
        if await inbox.count_since(self.session, self.bot_id, "owner_said", midnight) >= (
            OWNER_SAID_DAILY
        ):
            return
        until = None
        if not candidates:
            until = await inbox.batch_until(self.session, self.bot_id, self.now, kind="owner_said")
            until = until or self.now + OWNER_SAID_WINDOW
        await inbox.add(
            self.session,
            self.bot_id,
            item,
            Level.BATCH,
            owner_open_id=self.prefs.open_id,
            hold_until=until,
            kind="owner_said",
            candidates=candidates,
        )

    async def take(self, item: Item, entry: dict[str, Any]) -> None:
        """处理游标之后的一条消息：撤回的作废，所有者亲自发的压住这个会话，其余分级入箱。"""
        owner = self.prefs.open_id
        if item.deleted:
            await self.recall(item.message_id)
            return
        if item.chat_kind == "p2p" and item.sender_type == "app" and item.msg_type != "system":
            entry["b"] = 1  # 对方以应用身份在私聊里发过言：这是与机器人的会话，见 `owner_said`
        if item.sender_type == "user" and item.sender_id == owner:
            if await sent.ours(self.session, self.bot_id, item.message_id):
                # 审批通过后平台代他发的：发送人是所有者，但不是他亲自发言——不压这个会话，
                # 也不更新「所有者上次发言」。
                return
            entry["o"] = max(int(entry.get("o") or 0), item.at_ms)
            await inbox.hold_chat(
                self.session, self.bot_id, item.chat_id, item.created_at + HOLD_WINDOW
            )
            await self.owner_said(item, entry)
            return
        oldest = min(self.oldest, int(entry.get("a") or self.oldest))
        if item.at_ms < max(oldest, _week_ago(self.now)):
            # 太老了：不入箱，游标照常越过它。排过队的会话按排队那一轮的截止点算（`put_off`），
            # 同样不早于 `MAX_LOOKBACK` 之前。
            return
        spoke = int(entry.get("o") or 0)
        context = Context(
            now=self.now,
            owner_spoke_at=datetime.fromtimestamp(spoke / 1000, UTC) if spoke else None,
        )
        level = grade(item, self.prefs, context)
        if level is Level.IGNORE:
            return
        batch_until = (
            await inbox.batch_until(self.session, self.bot_id, self.now)
            if level is Level.BATCH
            else None
        )
        added = await inbox.add(
            self.session,
            self.bot_id,
            item,
            level,
            owner_open_id=owner,
            hold_until=release_at(level, context, batch_until=batch_until),
        )
        self.items += int(added)

    async def chat(self, chat_id: str) -> bool:
        """读一个会话游标之后的消息（主线，再加跟着的话题）；返回有没有新消息。

        游标（`t`、`m`、`th`）在整个会话读完之后才写回 `entry`：读到一半失败，这个会话下一轮
        从原来的位置重读。游标里还没有这个会话时从 `floor` 读起（不从开始盯的那一刻读），并
        当场把这个起点记进游标：这一次没读成，之后重试仍从同一刻读，不会越试越晚。
        """
        chats: dict[str, dict[str, Any]] = self.cursor["chats"]
        entry = chats.get(chat_id)
        if entry is None:
            entry = chats[chat_id] = {"t": self.floor}
        self.reading = chat_id
        last = int(entry.get("t") or self.floor)
        same = [str(one) for one in entry.get("m") or []]
        kind = entry.get("k") or self.listed.kinds.get(chat_id)
        name = self.listed.names.get(chat_id, "")
        if kind is None:
            kind, fetched = await feed.chat_kind(self.call, chat_id)
            name = name or fetched
        entry["k"] = kind
        raws, calls = await feed.read_main(self.call, chat_id, last)
        self.reads += calls
        if len(raws) >= feed.PAGE * feed.MAX_PAGES:
            self.more.append(chat_id)
            # 剩下的下一轮接着读，仍按这一轮的年龄截止点算。
            entry.setdefault("a", self.oldest)
        threads = {str(key): int(value) for key, value in (entry.get("th") or {}).items()}
        new = False
        for raw in raws:
            item = feed.to_item(raw, chat_id=chat_id, chat_kind=kind, chat_name=name)
            if item is None:
                self.skipped += 1
                continue
            if not feed.fresh(last, same, item):
                continue
            new = True
            if item.at_ms > last:
                last, same = item.at_ms, []
            same.append(item.message_id)
            await self.take(item, entry)
            if item.thread_id:
                threads[item.thread_id] = max(threads.get(item.thread_id, 0), item.at_ms)
        followed = sorted(threads, key=lambda key: threads[key], reverse=True)
        followed = followed[: feed.THREADS_TRACKED]
        for thread_id in followed:
            if self.spent():
                break
            seen = threads[thread_id]
            self.reads += 1
            for raw in await feed.read_thread(self.call, thread_id):
                item = feed.to_item(
                    raw, chat_id=chat_id, chat_kind=kind, chat_name=name, thread_id=thread_id
                )
                if item is None:
                    self.skipped += 1
                    continue
                if item.at_ms <= seen:
                    continue
                new = True
                threads[thread_id] = max(threads[thread_id], item.at_ms)
                await self.take(item, entry)
        entry["t"], entry["m"] = last, same
        entry["th"] = {thread_id: threads[thread_id] for thread_id in followed}
        # 读成了：之前记的读失败次数作废。
        entry.pop("f", None)
        entry.pop("x", None)
        if chat_id not in self.more:
            entry.pop("a", None)
        self.reading = ""
        self.done.add(chat_id)
        return new

    def put_off(self, chat_id: str) -> None:
        """这一轮读不到这个会话了，留给下一轮：当场把这一轮的起点记进游标。

        这一轮成功之后「上一次成功轮询」就是现在：到下一轮才算起点，回看起点与年龄截止点都
        会往后挪（各自只剩 `LOOKBACK`、`MAX_AGE`）。所以游标里还没有它时把 `floor` 写成读到的
        位置，并记下这一轮的年龄截止点（`a`，读完后去掉）。
        """
        entry = self.cursor["chats"].setdefault(chat_id, {})
        if not entry.get("t"):
            entry["t"] = self.floor
        entry.setdefault("a", self.oldest)

    def strike(self, code: str) -> None:
        """正在读的会话被飞书拒绝了：记一次；连续 `CHAT_STRIKES` 次就放下它一段时间。

        只算飞书对这次读取的拒绝（`feishu_read_failed`）；授权失效、限频、上游不可用与哪个
        会话无关，不记。
        """
        entry = self.cursor["chats"].get(self.reading)
        if code != "feishu_read_failed" or entry is None:
            return
        entry["f"] = int(entry.get("f") or 0) + 1
        if entry["f"] >= CHAT_STRIKES:
            entry["f"] = CHAT_STRIKES - 1
            entry["x"] = int((self.now + PARK).timestamp() * 1000)
            log.warning("assistant_watch_chat_parked", bot_id=str(self.bot_id))


def _week_ago(now: datetime) -> int:
    """回看的硬上限（毫秒）：见 `MAX_LOOKBACK`。"""
    return int((aware_utc(now) - MAX_LOOKBACK).timestamp() * 1000)


def _floor(since: int, last_ok_at: datetime | None, now: datetime) -> int:
    """游标里没有的会话从哪一刻读起（毫秒）：回看 `LOOKBACK`；轮询停了更久就回看到上一次成功
    轮询，但不早于开始盯的时刻，也不早于 `MAX_LOOKBACK` 之前。"""
    back = aware_utc(now) - LOOKBACK
    if last_ok_at is not None:
        back = min(back, aware_utc(last_ok_at))
    return max(since, int(back.timestamp() * 1000), _week_ago(now))


def _oldest(last_ok_at: datetime | None, now: datetime, owed: int = 0) -> int:
    """早于哪一刻的消息不入箱（毫秒）：`MAX_AGE` 之前，与上一次成功轮询两者里更早的那个。

    下班后不轮询：下班到下一次上班之间发来的消息都晚于上一次成功轮询，不能按 `MAX_AGE` 丢掉。
    丢的只是上一次成功轮询时就已经超过 `MAX_AGE` 的。无论如何不早于 `MAX_LOOKBACK` 之前：
    停了两三周后恢复，只交回最近 7 天的。

    Args:
        owed: 之前有一轮没探完时那一轮的截止点（毫秒，没有传 0）：那一轮算成功，「上一次
            成功轮询」已经变成它，没探到的会话仍要按它的截止点算，取更早的
    """
    back = aware_utc(now) - MAX_AGE
    if last_ok_at is not None:
        back = min(back, aware_utc(last_ok_at))
    at = int(back.timestamp() * 1000)
    if owed:
        at = min(at, owed)
    return max(at, _week_ago(now))


def _owed(left: list[str], state: _Round, skip: set[str]) -> list[str]:
    """没探到的那一段里还欠着的会话：这一轮经别的路读过的、不读的去掉。

    读过的必须去掉：它之后再被探到时没有新消息，会被当成「这一段到头了」，后面的就丢了。
    """
    return [chat for chat in left if chat not in state.done and chat not in skip]


async def _round(
    session: AsyncSession,
    call: feed.Reader,
    row: AssistantWatch,
    prefs: AssistantSettings,
    now: datetime,
    *,
    message_range: str = "all",
) -> int:
    """轮询一轮，返回新入箱的条数。做法见 spec 第五节与实现计划「设计选择」1–11。"""
    stored = dict(row.cursor_enc or {})
    listed = await feed.list_chats(call)
    if not isinstance(stored.get("since"), int):
        # 第一轮只记基线：从现在起盯，不把之前的历史倒进收件箱。
        row.cursor_enc = {"since": int(now.timestamp() * 1000), "chats": {}, "todo": []}
        row.head_enc = listed.order
        return 0
    cursor = feed.load(stored)
    # 所有者与助理自己的私聊、他设为不托管的会话：不读，也不打断下面的逐个探测。不托管的会话
    # 个人令牌的入口也会拦（`chat_guard`），这里先排除，免得被当成读不了的会话记次数。
    rules = chat_guard.rules_of(prefs, message_range)
    seen = {*listed.order, *cursor["todo"], *cursor["p"], *cursor["chats"]}
    seen |= set(prefs.focus_chats_enc or [])
    skip = {prefs.chat_id, *(chat for chat in seen if rules.denies(chat))}
    # 只群聊或只单聊：另一类会话不读（类型已知的才在这里排除，未知的由入口拦）。
    kinds = {chat: entry.get("k") for chat, entry in cursor["chats"].items()} | listed.kinds
    skip |= {chat for chat in seen if kinds.get(chat) and rules.denies_kind(kinds[chat])}
    # 连续读不了、先放下的会话，到点之前同样对待。
    now_ms = int(now.timestamp() * 1000)
    skip |= {chat for chat, entry in cursor["chats"].items() if int(entry.get("x") or 0) > now_ms}
    focus = list(prefs.focus_chats_enc or [])[:FOCUS_MAX]
    moved, rest = feed.split(listed.order, list(row.head_enc or []))
    # 上一轮没读完的、这一轮排到前面的、重点群：都读。
    queue = [chat for chat in dict.fromkeys([*cursor["todo"], *moved, *focus]) if chat not in skip]
    state = _Round(
        session,
        call,
        row.bot_id,
        prefs,
        now,
        listed,
        cursor,
        time.monotonic() + ROUND_SECONDS,
        floor=_floor(cursor["since"], row.last_ok_at, now),
        oldest=_oldest(row.last_ok_at, now, cursor["a"] if cursor["p"] else 0),
    )
    # 排队时记下的年龄截止点只对还在排队的会话有效：被放下、被忽略而离队的不留着它。
    for chat_id, entry in cursor["chats"].items():
        if chat_id not in queue or chat_id not in cursor["todo"]:
            entry.pop("a", None)
    todo: list[str] = []
    try:
        for chat_id in queue:
            if state.spent():
                todo.append(chat_id)
                state.put_off(chat_id)
            else:
                await state.chat(chat_id)
        # 顺序没变的会话里，藏着新消息的只可能是开头连续的一段：从头探，探到没有新消息的为止。
        # 之前有一轮没探完（时间或次数用完）时接着那一段探，不从头来：排在它前面的会话那一轮
        # 已经读过，从头探会停在它们身上，后面的就再也探不到了。
        owed = set(cursor["p"])
        chain = [chat for chat in rest if chat in owed] if owed else rest
        left: list[str] = []
        probes = 0
        for index, chat_id in enumerate(chain):
            if chat_id in skip or chat_id in queue:
                continue
            if state.spent() or probes >= CHAIN_MAX:
                left = chain[index:]
                break
            probes += 1
            if not await state.chat(chat_id):
                break
        cursor["p"] = _owed(left, state, skip)
        cursor["a"] = state.oldest
        for chat_id in cursor["p"]:
            # 与排队的会话一样当场记下回看起点：到下一轮再算，起点就跟着往后挪了。
            entry = cursor["chats"].setdefault(chat_id, {})
            if not entry.get("t"):
                entry["t"] = state.floor
        if time.monotonic() < state.deadline:
            waiting = await inbox.pending_messages(session, row.bot_id)
            for message_id in await feed.recalled(call, waiting):
                await state.recall(message_id)
    except PersonalError as exc:
        # 读到一半失败：已读完的会话的进度留下，顺序不存，下一轮重新比。
        state.strike(exc.code)
        cursor["p"] = _owed(cursor["p"], state, skip)
        row.cursor_enc = feed.dump(cursor, cursor["todo"])
        raise
    finally:
        if state.skipped:
            log.info(
                "assistant_watch_messages_skipped", bot_id=str(row.bot_id), count=state.skipped
            )
    row.cursor_enc = feed.dump(cursor, list(dict.fromkeys([*todo, *state.more])))
    row.head_enc = listed.order
    return state.items


async def _grant(session: AsyncSession, bot: Bot) -> FeishuPersonalGrant | None:
    if bot.owner_id is None:
        return None
    return await session.get(FeishuPersonalGrant, (bot.id, bot.owner_id), populate_existing=True)


async def _finish_grant(
    session: AsyncSession,
    cipher: Cipher,
    bot: Bot,
    prefs: AssistantSettings,
    grant: FeishuPersonalGrant,
    now: datetime,
) -> bool:
    """授权还在进行中（链接没过期）：到点就查一次飞书的结果。返回真表示仍在等所有者。

    开通时由开通流程自己查；之后所有者改消息范围重新授权，没有别的流程替他查，由这里查。
    """
    if (
        grant.status != "pending"
        or grant.pending_expires_at is None
        or grant.pending_expires_at <= now
    ):
        return False
    if grant.next_poll_at is None or grant.next_poll_at <= now:
        scope = Scope(
            cast(Task, None),
            bot,
            grant.user_id,
            prefs.tenant_key,
            grant.app_id,
            prefs.open_id,
            prefs.platform_user_id,
            prefs.chat_id,
            None,
        )
        try:
            await personal.authorization_status(session, cipher, scope)
        except PersonalError:
            # 被拒、身份对不上：授权行已清空，下一轮按没有授权处理。
            return False
    return grant.status == "pending"


async def _step(
    session: AsyncSession, cipher: Cipher, row: AssistantWatch, now: datetime
) -> Outcome:
    """认领到的一位助理：过门槛，轮询一轮，记下结果与下次的时刻。"""
    bot = await session.get(Bot, row.bot_id, populate_existing=True)
    if bot is None or not is_assistant(bot) or not bot.enabled or bot.assistant_state != "active":
        return _rest(row, now, "idle", None)
    prefs = await assistant_settings.get(session, bot.id)
    if not assistant_settings.identified(prefs):
        return _rest(row, now, "idle", "identity_missing")
    grant = await _grant(session, bot)
    if grant is not None and await _finish_grant(session, cipher, bot, prefs, grant, now):
        # 所有者改了消息范围、正在重新授权：替他查结果，查到之前不算失败、不退避。
        return _rest(row, now, "idle", "authorization_pending")
    scope, code = await owner_scope(session, bot, prefs)
    if scope is None:
        return _failed(row, now, code)
    message_range = grant.message_range if grant is not None else "all"
    resting = await _resting(session, bot, prefs, now)
    if resting is None and message_range == NO_MESSAGES:
        resting = "idle", "messages_not_granted"
    if resting is not None:
        # 下班、冷启动没做完、运行时暂停、所有者没授权消息：不轮询，但授权不能因此过期。
        kept = await _keep_alive(session, cipher, scope, row, now)
        outcome = _rest(row, now, *resting)
        outcome.kept_alive = kept
        return outcome
    # 飞书按应用限频，全员共用：先看这个应用最近一分钟用了多少。
    budget = ratelimit.Budget(scope.app_id)
    load = await budget.load(session, now)
    factor = ratelimit.stretch(load)
    if factor is None:
        # 额度已满（或有人刚被限频）：这一轮一次都不调，过一个间隔再看。不算这位助理的失败。
        row.state, row.last_error = "backoff", "budget_exhausted"
        _schedule(row, now, BASE_INTERVAL)
        return Outcome("backoff", app_id=scope.app_id, load=load)
    try:
        items = await _round(
            session, Call(session, cipher, scope), row, prefs, now, message_range=message_range
        )
    except ratelimit.RateLimited as exc:
        if exc.category is not None:
            # 记一笔占满额度、等待结束才滑出窗口的用量：同一应用的人这段时间都不调。
            await budget.exhaust(session, exc.category, now, exc.retry_after)
        log.warning(
            "assistant_watch_rate_limited",
            bot_id=str(row.bot_id),
            category=exc.category,
            retry_after=exc.retry_after,
        )
        outcome = _failed(row, now, exc.code, wait=exc.retry_after)
        outcome.app_id, outcome.load = scope.app_id, 1.0
        return outcome
    row.state, row.last_error, row.failures = "polling", None, 0
    row.last_ok_at = row.keepalive_at = now
    # 接近上限时拉长间隔：每个人都按同一个用量算，所以是所有人一起变慢。
    _schedule(row, now, BASE_INTERVAL * factor)
    return Outcome("polling", items=items, app_id=scope.app_id, load=load)


async def _visit(
    factory: async_sessionmaker[AsyncSession], cipher: Cipher, bot_id: uuid.UUID, now: datetime
) -> Outcome:
    """一位助理一个事务。被别人认领着、或已经不到期的跳过。"""
    async with factory() as session:
        await sealed.guard_logs(session, bot_id)
        # 这个会话只处理这一位助理：上一轮的顺序与游标解不开时按没有处理（重新记基线），
        # 不让它卡住这一行。
        sealed.tolerate_undecryptable(session)
        row = await session.scalar(
            select(AssistantWatch)
            .where(
                AssistantWatch.bot_id == bot_id,
                AssistantWatch.state != "stopped",
                AssistantWatch.next_poll_at <= now,
            )
            .with_for_update(skip_locked=True)
        )
        if row is None:
            return Outcome("skipped")
        try:
            outcome = await _step(session, cipher, row, now)
        except PersonalError as exc:
            # 不回滚：这一轮里刷新过的令牌、已入箱的条目照常提交。刷新令牌时被限频的
            # （不属于哪一类接口）也到这里，按它给的秒数等。
            wait = exc.retry_after if isinstance(exc, ratelimit.RateLimited) else None
            outcome = _failed(row, now, exc.code, wait=wait)
        except Exception as exc:  # noqa: BLE001 只记类型
            # 意外出错也先试着提交：这一轮里可能已经刷新过令牌（旧的刷新令牌已经用掉），回滚
            # 会让授权就此作废。会话本身坏了（数据库错误）时提交会再抛，由 `tick` 另开事务
            # 把这一行往后推。
            log.warning("assistant_watch_failed", bot_id=str(bot_id), **failure_fields(exc))
            _failed(row, now, type(exc).__name__, wait=ERROR_BACKOFF_MAX)
            outcome = Outcome("failed")
        row.updated_at = now
        await session.commit()
        return outcome


async def _push_back(
    factory: async_sessionmaker[AsyncSession], bot_id: uuid.UUID, code: str, now: datetime
) -> None:
    """`_visit` 连提交都没成（事务已回滚）：另开事务把这一行往后推，免得它每 5 秒重来一次。"""
    try:
        async with factory() as session:
            await session.execute(
                update(AssistantWatch)
                .where(AssistantWatch.bot_id == bot_id, AssistantWatch.state != "stopped")
                .values(
                    state="backoff",
                    last_error=sealed.code_only(code),
                    failures=AssistantWatch.failures + 1,
                    next_poll_at=now + timedelta(seconds=ERROR_BACKOFF_MAX),
                    updated_at=now,
                )
            )
            await session.commit()
    except Exception as exc:  # noqa: BLE001 兜底本身出错也不能让循环停下
        log.warning("assistant_watch_push_back_failed", **failure_fields(exc))


async def _enroll(session: AsyncSession, now: datetime) -> int:
    """给启用中的 active 助理补上盯消息的行；第一次轮询落在各自的相位上。"""
    missing = list(
        await session.scalars(
            select(Bot.id)
            .outerjoin(AssistantWatch, AssistantWatch.bot_id == Bot.id)
            .where(
                Bot.kind == "assistant",
                Bot.enabled.is_(True),
                Bot.assistant_state == "active",
                AssistantWatch.bot_id.is_(None),
            )
            .limit(200)
        )
    )
    if not missing:
        return 0
    await session.execute(
        insert(AssistantWatch)
        .values(
            [
                {"bot_id": bot_id, "next_poll_at": slot(now, BASE_INTERVAL, phase(bot_id))}
                for bot_id in missing
            ]
        )
        .on_conflict_do_nothing(index_elements=[AssistantWatch.bot_id])
    )
    return len(missing)


async def tick(
    factory: async_sessionmaker[AsyncSession], cipher: Cipher, now: datetime
) -> dict[str, int]:
    """登记缺行的助理，认领到期的各轮询一次；返回这一次的计数。"""
    global _purged
    now = aware_utc(now)
    async with factory() as session:
        enrolled = await _enroll(session, now)
        if time.monotonic() - _purged >= PURGE_SECONDS:
            # 用量只看最近一分钟：更早的流水没用了，顺手清掉。
            _purged = time.monotonic()
            await ratelimit.purge(session, now)
        due = list(
            await session.scalars(
                select(AssistantWatch.bot_id)
                .where(AssistantWatch.state != "stopped", AssistantWatch.next_poll_at <= now)
                .order_by(AssistantWatch.next_poll_at, AssistantWatch.bot_id)
                .limit(BATCH)
            )
        )
        await session.commit()
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(bot_id: uuid.UUID) -> Outcome:
        async with gate:
            try:
                return await finish_round(_visit(factory, cipher, bot_id, now))
            except Exception as exc:  # noqa: BLE001 一位出错不挡别人；只记类型
                log.warning("assistant_watch_failed", bot_id=str(bot_id), **failure_fields(exc))
                await _push_back(factory, bot_id, type(exc).__name__, now)
                return Outcome("failed")

    outcomes = await asyncio.gather(*(one(bot_id) for bot_id in due))
    counts = {
        "assistant_watch_enrolled": enrolled,
        "assistant_watch_polled": 0,
        "assistant_watch_items": 0,
        "assistant_watch_backoff": 0,
        "assistant_watch_failed": 0,
        "assistant_watch_keepalives": 0,
    }
    for outcome in outcomes:
        if outcome.state == "polling":
            counts["assistant_watch_polled"] += 1
        elif outcome.state in ("backoff", "failed"):
            counts[f"assistant_watch_{outcome.state}"] += 1
        counts["assistant_watch_items"] += outcome.items
        counts["assistant_watch_keepalives"] += int(outcome.kept_alive)
    tight: dict[str, float] = {}
    for outcome in outcomes:
        if outcome.app_id and outcome.load >= ratelimit.TIGHT:
            tight[outcome.app_id] = max(tight.get(outcome.app_id, 0.0), outcome.load)
    for app_id, load in tight.items():
        # 每次 tick 每个应用一条：人数多到一个应用撑不住时，这条日志会持续出现。
        log.warning(
            "assistant_watch_budget_tight",
            app_id=app_id,
            load=round(load, 2),
            stretch=ratelimit.stretch(load) or 0,
        )
    return counts


async def restart_chats(
    session: AsyncSession, bot_id: uuid.UUID, chat_ids: list[str], now: datetime
) -> None:
    """这些会话从现在起重新盯：游标置为 `now`，之前的消息不再读。调用方提交。

    所有者把会话从忽略名单移出时调用（`settings.update`）：忽略期间的消息是他明说不要的，
    不能在移出之后补进收件箱。取这一行的行锁：正在进行的一轮提交之后才改，免得被它覆盖。
    还没记过基线的（没开始盯、已停用、游标读不出来）不用改。
    """
    row = await session.get(AssistantWatch, bot_id, with_for_update=True, populate_existing=True)
    stored = row.cursor_enc if row is not None else None
    if row is None or not chat_ids or not isinstance(stored, dict):
        return
    if not isinstance(stored.get("since"), int):
        return
    cursor = feed.load(stored)
    at = int(aware_utc(now).timestamp() * 1000)
    for chat_id in chat_ids:
        entry = cursor["chats"].setdefault(chat_id, {})
        entry["t"], entry["m"], entry["th"] = at, [], {}
    row.cursor_enc = feed.dump(cursor, cursor["todo"])
    row.updated_at = utcnow()


async def restart_except(
    session: AsyncSession, bot_id: uuid.UUID, keep: set[str], now: datetime
) -> None:
    """除 `keep` 之外的会话都从现在起重新盯。调用方提交。

    所有者从「只托管名单」改回「托管全部」时调用：名单之外的会话说不出是哪些，把开始盯的时刻
    挪到 `now`（游标里没有的会话不早于它读起），游标里已有的不在 `keep` 里的也置为 `now`。
    """
    row = await session.get(AssistantWatch, bot_id, with_for_update=True, populate_existing=True)
    stored = row.cursor_enc if row is not None else None
    if row is None or not isinstance(stored, dict) or not isinstance(stored.get("since"), int):
        return
    cursor = feed.load(stored)
    at = int(aware_utc(now).timestamp() * 1000)
    cursor["since"] = max(cursor["since"], at)
    for chat_id, entry in cursor["chats"].items():
        if chat_id not in keep:
            entry["t"], entry["m"], entry["th"] = at, [], {}
    cursor["p"] = [chat for chat in cursor["p"] if chat in keep]
    row.cursor_enc = feed.dump(cursor, [chat for chat in cursor["todo"] if chat in keep])
    row.updated_at = utcnow()


async def forget(session: AsyncSession, bot_id: uuid.UUID) -> None:
    """切换主动模式或不再授权消息：清掉游标与会话顺序，未交回的消息作废。调用方提交。

    之后再授权消息时按第一轮处理（只记基线），不把中间这段的历史倒进收件箱。提醒类条目
    （待跟进到期等）不是消息，照常交回。取这一行的行锁：正在进行的一轮提交之后才改。
    """
    row = await session.get(AssistantWatch, bot_id, with_for_update=True, populate_existing=True)
    if row is not None and row.state != "stopped":
        row.cursor_enc, row.head_enc = {}, None
        row.state, row.last_error, row.last_ok_at = "idle", None, None
        row.updated_at = utcnow()
    await inbox.void_messages(session, bot_id, "messages_off")


async def stop(session: AsyncSession, bot_id: uuid.UUID) -> None:
    """这位助理不再被盯：停用流程在叫停任务之前调用。幂等；调用方提交。

    状态改成 `stopped`（`tick` 不认领、也不会重新登记），游标与保存的会话顺序清掉，还没交回
    的条目作废。正在进行的一轮持有这一行的锁：这里等它提交，它入箱的条目随后一并作废。
    """
    row = await session.get(AssistantWatch, bot_id, with_for_update=True)
    if row is not None and row.state != "stopped":
        row.state, row.last_error, row.failures = "stopped", None, 0
        row.cursor_enc, row.head_enc = {}, None
        row.updated_at = utcnow()
    await inbox.void_all(session, bot_id, "stopped")
