"""把中途补的话送进正在跑的这一轮：提问人自己补的（见 `core/chat/steering.py`），或任务里牵头的
调度员转来的（见 `core/work_tasks/lead_note.py`）。"""

from __future__ import annotations

import asyncio
import contextlib
import functools
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import sealed
from coreman.core.bus import outbox, tasks
from coreman.core.chat import steering
from coreman.core.db import outage
from coreman.core.db.models import Bot, InboundEvent, Task
from coreman.core.i18n.messages import msg
from coreman.core.logging import failure_fields
from coreman.core.prompting import sanitize_user_input
from coreman.core.relay.client import RelayClient, RelayError
from coreman.core.work_tasks import lead_note, turns
from coreman.runtime.worker.chat import queued_batch
from coreman.runtime.worker.chat.models import Prepared
from coreman.runtime.worker.context import TaskContext

POLL_SECONDS = 1.0
# 驱动没收（这一轮刚起步、正在压缩上下文）时隔这么久再送。
RETRY_SECONDS = 3.0
# 送进去这么久模型还没读到，多半是有条命令在跑：告诉他一声。
NOTICE_SECONDS = 30.0
# 任务里转来的补充没有原消息可回复，也不在群里说等着：进展卡上看得到（见 lead_note）。
WORK = "work"


class Steering:
    """一轮回复期间的插话：后台不停地看队列、送给驱动；模型读到时由主循环调 `read` 结掉那条。"""

    def __init__(self, ctx: TaskContext, pre: Prepared, client: RelayClient) -> None:
        self.ctx, self.pre, self.client = ctx, pre, client
        # 已送给驱动、模型还没读到的：任务号 → 送出的时刻。
        self._sent: dict[int, float] = {}
        self._noticed = False
        self._job: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """真人直接发来的一轮，或任务里照常动手的一轮，节点又支持时才看队列。"""
        task = self.ctx.task
        if not queued_batch.is_plain(task) and not self._works(task):
            return
        async with self.ctx.session_factory() as session:
            if not await steering.supported(session, self.pre.intake.bot, self.pre.relay):
                return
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
        for task_id, text, message_id in await self._waiting():
            sent_at = self._sent.get(task_id)
            if sent_at is not None:
                if now - sent_at >= NOTICE_SECONDS and not self._noticed and message_id != WORK:
                    self._noticed = True
                    await self._notice(task_id, message_id)
                continue
            try:
                accepted = await self.client.steer(
                    self.pre.request.session_id, str(task_id), sanitize_user_input(text)
                )
            except RelayError as exc:
                self.ctx.log.warning("steer_failed", **failure_fields(exc))
                return False
            if not accepted:
                return False
            self._sent[task_id] = now
            self.ctx.log.info("steer_sent", steered_task_id=task_id)
        return True

    async def _waiting(self) -> list[tuple[int, str, str | None]]:
        """提问人排着的、能插进来的话；遇到不能插的（图片、引用、命令）就停，先后不乱。"""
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
        out: list[tuple[int, str, str | None]] = []
        for row in rows:
            text = self._text(row)
            if text is None:
                break
            if row.payload.get("work_task_id"):
                out.append((row.id, text, WORK))
                continue
            context = (row.payload.get("message") or {}).get("reply_context") or {}
            out.append((row.id, text, context.get("message_id")))
        return out

    def _text(self, row: Task) -> str | None:
        mine = self.ctx.task.payload.get("work_task_id")
        if not steering.joinable(row) or row.payload.get("work_task_id") != mine:
            return None
        if mine:
            return str(row.payload.get("work_note") or "") or None
        return queued_batch.mergeable_text(row, self.pre.intake.bot.name)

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
            text = self._text(row)
            if text is None:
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
            merged.append({"text": text, "at": (received or datetime.now(UTC)).isoformat()})
            head.payload = {**head.payload, queued_batch.MERGED: merged}
            await self._joined(session, head, row)
        return text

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
        payload: dict[str, Any] = {"text": msg("steer_waiting", self.ctx.locale)}
        if bot.platform == "feishu" and message_id:
            target["message_id"] = message_id
            payload["_reply"] = True
        async with self.ctx.session_factory() as session:
            await outbox.add(
                session,
                bot_id=bot.id,
                platform=bot.platform,
                kind="send",
                dedupe_key=f"task:{task_id}:steer_waiting",
                target=target,
                payload=payload,
            )
            await session.commit()
