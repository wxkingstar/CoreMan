"""把中途补的话送进正在跑的这一轮：提问人自己补的（见 `core/chat/steering.py`），或任务里牵头的
调度员转来的（见 `core/work_tasks/lead_note.py`）。"""

from __future__ import annotations

import asyncio
import contextlib
import functools
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import sealed
from coreman.core.bus import outbox, tasks
from coreman.core.chat import busy_choice, steering
from coreman.core.chat.content import ContentBuilder
from coreman.core.db import outage
from coreman.core.db.models import Bot, InboundEvent, OutboxItem, Task
from coreman.core.i18n.messages import msg
from coreman.core.logging import failure_fields
from coreman.core.prompting import sanitize_user_input
from coreman.core.relay.client import RelayClient, RelayError
from coreman.core.work_tasks import lead_note, turns
from coreman.runtime.worker.chat import content, queued_batch
from coreman.runtime.worker.chat.inbound import joined_text, mentioned, strip_mention
from coreman.runtime.worker.chat.models import Prepared
from coreman.runtime.worker.context import TaskContext

POLL_SECONDS = 1.0
# 驱动没收（这一轮刚起步、正在压缩上下文）时隔这么久再送。
RETRY_SECONDS = 3.0
# 送进去这么久模型还没读到，多半是有条命令在跑：告诉他一声。
NOTICE_SECONDS = 30.0
MEDIA = ("image", "file")
# 任务里转来的补充没有原消息可回复，也不在群里说等着：进展卡上看得到（见 lead_note）。
WORK = "work"


def _notice_key(task_id: int) -> str:
    return f"task:{task_id}:steer_waiting"


@dataclass(frozen=True)
class Note:
    """准备好可以送的一条。"""

    # 送给驱动的：文字，或带图片、文件的 content parts。
    content: str | list[dict[str, Any]]
    # 给人看的那句：进度和对话记录里用。
    said: str
    # 并进这一轮时记下的（见 `queued_batch.Entry`）：文字，和它自己带的图片、文件。
    text: str
    media: list[dict[str, Any]]


class Steering:
    """一轮回复期间的插话：后台不停地看队列、送给驱动；模型读到时由主循环调 `read` 结掉那条。"""

    def __init__(self, ctx: TaskContext, pre: Prepared, client: RelayClient) -> None:
        self.ctx, self.pre, self.client = ctx, pre, client
        # 已送给驱动、模型还没读到的：任务号 → 送出的时刻。
        self._sent: dict[int, float] = {}
        # 送出去的、读到时要记账的；附件内容不留。
        self._notes: dict[int, Note] = {}
        # 附件没下载成的：留在队列里，轮到它自己那一轮时照常报给他。
        self._left: set[int] = set()
        self._media = False
        self._noticed = False
        self._job: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """真人直接发来的一轮，或任务里照常动手的一轮，节点又支持时才看队列。"""
        task = self.ctx.task
        if not queued_batch.is_plain(task) and not self._works(task):
            return
        async with self.ctx.session_factory() as session:
            if not await steering.supported(session, self.pre.relay):
                return
            self._media = await steering.supported(
                session, self.pre.relay, steering.MEDIA_CAPABILITY
            )
        self._job = asyncio.create_task(self._run())

    @staticmethod
    def _works(task: Task) -> bool:
        """任务会话里照常动手的一轮；讨论汇总、只读排查不以谁的身份做事，不收。"""
        return (
            task.kind == "chat"
            and bool(task.payload.get("work_task_id"))
            and not turns.limited(task)
        )

    async def close(self) -> None:
        if self._job is not None:
            self._job.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._job

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(POLL_SECONDS)
            try:
                delivered = await self._deliver()
            except Exception as exc:  # noqa: BLE001 没送进去的还在队列里，轮到时照常处理
                self.ctx.log.warning("steer_failed", **failure_fields(exc))
                delivered = False
            if not delivered:
                await asyncio.sleep(RETRY_SECONDS)

    async def _deliver(self) -> bool:
        """把排着的话按先后送给驱动；有一条没收就停在那里，返回 False。"""
        now = self.ctx.clock()
        for row, message_id in await self._waiting():
            task_id = row.id
            sent_at = self._sent.get(task_id)
            if sent_at is not None:
                if now - sent_at >= NOTICE_SECONDS and not self._noticed and message_id != WORK:
                    self._noticed = True
                    await self._notice(task_id, message_id)
                continue
            note = await self._prepare(row)
            if note is None:
                self._left.add(task_id)
                return False
            try:
                accepted = await self.client.steer(
                    self.pre.request.session_id, str(task_id), note.content
                )
            except RelayError as exc:
                self.ctx.log.warning("steer_failed", **failure_fields(exc))
                return False
            if not accepted:
                return False
            self._sent[task_id] = now
            self._notes[task_id] = replace(note, content="")
            self.ctx.log.info("steer_sent", steered_task_id=task_id)
        return True

    async def _waiting(self) -> list[tuple[Task, str | None]]:
        """提问人排着的、能插进来的话；遇到不能插的（语音、命令）就停，先后不乱。"""
        task = self.ctx.task
        async with self.ctx.session_factory() as session:
            rows = list(
                await session.scalars(
                    select(Task)
                    .where(
                        Task.bot_id == task.bot_id,
                        Task.session_key == task.session_key,
                        Task.kind == "chat",
                        Task.status == "queued",
                        Task.cancel_requested_at.is_(None),
                        Task.id > task.id,
                        Task.payload["platform_user_id"].astext
                        == str(task.payload.get("platform_user_id") or ""),
                    )
                    .order_by(Task.id)
                )
            )
            await sealed.open_rows(session, rows)
        out: list[tuple[Task, str | None]] = []
        for row in rows:
            if row.id in self._left or not self._takes(row):
                break
            if row.payload.get("work_task_id"):
                out.append((row, WORK))
                continue
            context = (row.payload.get("message") or {}).get("reply_context") or {}
            out.append((row, context.get("message_id")))
        return out

    def _takes(self, row: Task) -> bool:
        mine = self.ctx.task.payload.get("work_task_id")
        if not steering.joinable(row) or row.payload.get("work_task_id") != mine:
            return False
        if mine:
            return bool(row.payload.get("work_note"))
        return self._media or self._plain(row) is not None

    def _plain(self, row: Task) -> str | None:
        return queued_batch.mergeable_text(row, self.pre.intake.bot.name)

    async def _prepare(self, row: Task) -> Note | None:
        """备好要送的内容：带附件、引用的先下载、补全；附件拿不到返回 None。"""
        if row.payload.get("work_task_id") or not self._media:
            text = str(row.payload.get("work_note") or self._plain(row) or "")
            return Note(sanitize_user_input(text), text, text, [])
        async with self.ctx.session_factory() as session:
            event = await session.get(InboundEvent, row.inbound_event_id)
        if event is None:
            return None
        message = row.payload.get("message") or {}
        parts = [p for p in (message.get("parts") or []) if isinstance(p, dict)]
        text = strip_mention(
            joined_text(parts), self.pre.intake.bot.name, mentioned(message)
        ).strip()
        intake = replace(self.pre.intake, inbound=event, text=text)
        sources = await content.gather(self.ctx, replace(self.pre, intake=intake), parts)
        try:
            built = await ContentBuilder(
                sources.fetcher, locale=self.ctx.locale, platform=intake.bot.platform
            ).build(sources.parts, text=sources.text)
        finally:
            if sources.owned:
                await sources.fetcher.aclose()
        if built.failed is not None:
            self.ctx.log.info("steer_media_failed", steered_task_id=row.id, code=built.failed_code)
            return None
        media = [p for p in sources.parts if p.get("type") in MEDIA]
        names = [
            str(p.get("filename") or "") or msg("steered_image", self.ctx.locale) for p in media
        ]
        return Note(
            content.ContentStage._user_content(built),
            " ".join([text, *names]).strip() or built.text,
            built.text,
            media,
        )

    async def read(self, steer_id: str) -> str | None:
        """模型读到了这一条：那条消息并进这一轮，返回它的文字。"""
        if not steer_id.isdigit():
            return None
        text = await outage.retry(functools.partial(self._merge, int(steer_id)), what="steer_merge")
        self.ctx.log.info("steer_read", steered_task_id=int(steer_id), merged=text is not None)
        return text

    async def _merge(self, task_id: int) -> str | None:
        """和 `queued_batch.gather` 一样记账：这一轮放回队列重做时补的话还在。先锁本轮再锁那条。"""
        async with self.ctx.session_factory() as session:
            head = await session.get(Task, self.ctx.task.id, with_for_update=True)
            row = await session.get(Task, task_id, with_for_update=True)
            if (
                head is None
                or row is None
                or row.status != "queued"
                or (row.bot_id, row.session_key) != (head.bot_id, head.session_key)
            ):
                return None  # 他刚撤掉了这条
            if head.cancel_requested_at is not None and await self._goes_on_after(session, head):
                # 他点了「现在就停下改」：并进来就跟着这一轮一起停了，留给接着做的下一轮
                return None
            sent = self._notes.get(task_id)
            if sent is None or not self._takes(row):
                return None
            if head.payload.get("work_task_id"):
                note = str(row.payload[steering.STEER_KEY])
                await lead_note.read(session, head, row, base_url=self.ctx.public_base_url)
                await self._joined(session, head, row)
                return note
            received = await session.scalar(
                select(InboundEvent.received_at).where(InboundEvent.id == row.inbound_event_id)
            )
            merged = list(head.payload.get(queued_batch.MERGED) or [])
            merged.append(
                {
                    "text": sent.text,
                    "at": (received or datetime.now(UTC)).isoformat(),
                    **({"media": sent.media} if sent.media else {}),
                }
            )
            head.payload = {**head.payload, queued_batch.MERGED: merged}
            await self._settle_card(session, row)
            await self._joined(session, head, row)
        return sent.said

    @staticmethod
    async def _goes_on_after(session: AsyncSession, head: Task) -> bool:
        """这一轮是为了照补充接着改才停下的（见 `worker/busy_choice.py`），不是单纯叫停。"""
        waiting = list(
            await session.scalars(
                select(Task).where(
                    Task.bot_id == head.bot_id,
                    Task.session_key == head.session_key,
                    Task.status == "queued",
                    Task.id > head.id,
                    Task.payload["platform_user_id"].astext
                    == str(head.payload.get("platform_user_id") or ""),
                )
            )
        )
        # 个人助理的这个标记封存在密文里，SQL 筛不到：还原之后再看。
        await sealed.open_rows(session, waiting)
        return any(task.payload.get("stopped_to_adjust") for task in waiting)

    async def _settle_card(self, session: AsyncSession, row: Task) -> None:
        """已经读到：等的时候发过的卡换掉，「现在就停下改」不用再点。企微的卡只能在点击时改。"""
        sent = await session.scalar(
            select(OutboxItem).where(
                OutboxItem.bot_id == row.bot_id,
                OutboxItem.platform == "feishu",
                OutboxItem.dedupe_key == _notice_key(row.id),
                OutboxItem.status == "sent",
            )
        )
        message_id = sent.payload.get("_feishu_message_id") if sent is not None else None
        if sent is None or not message_id:
            return
        card_id = busy_choice.card_task_id(row.id)
        await outbox.add(
            session,
            bot_id=row.bot_id,
            platform="feishu",
            kind="card_update",
            dedupe_key=f"task:{row.id}:steer_read",
            target={
                "message_id": message_id,
                "chat_id": sent.target.get("chat_id"),
                "task_id": card_id,
            },
            payload={
                "card": busy_choice.result_card(
                    "feishu",
                    card_id,
                    title=msg("steer_read_title", self.ctx.locale),
                    desc=msg("steer_read_desc", self.ctx.locale),
                    locale=self.ctx.locale,
                )
            },
        )

    @staticmethod
    async def _joined(session: AsyncSession, head: Task, row: Task) -> None:
        await tasks.finish(
            session,
            row.id,
            status="cancelled",
            error_code=queued_batch.MERGED,
            result={"merged_into": head.id},
            bot_id=row.bot_id,
        )
        await session.commit()

    async def _notice(self, task_id: int, message_id: str | None) -> None:
        bot: Bot = self.pre.intake.bot
        target: dict[str, Any] = {"chat_id": self.pre.intake.chat_id}
        card = busy_choice.adjust_card(bot.platform, task_id, locale=self.ctx.locale)
        payload: dict[str, Any] = {"card": card}
        if bot.platform == "feishu" and message_id:
            target["message_id"] = message_id
            payload["_reply"] = True
        async with self.ctx.session_factory() as session:
            await outbox.add(
                session,
                bot_id=bot.id,
                platform=bot.platform,
                kind="send",
                dedupe_key=_notice_key(task_id),
                target=target,
                payload=payload,
            )
            await session.commit()
