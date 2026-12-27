"""不起服务、不开真连接的企微 runner：只看它往连接里写了什么、往出站箱里放了什么。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import streams, tasks
from coreman.core.db.models import Bot
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_wecom.runner import BotInfo, BotRunner
from coreman.runtime.gateway_wecom.ws_client import DEFAULT_WS_CONFIG, DeliveryNotSent


class RecordingWs:
    """`state` 不是 subscribed 时一帧都写不出去。"""

    def __init__(self) -> None:
        self.state = "subscribed"
        self.frames: list[dict[str, Any]] = []

    async def send_confirmed(self, frame: dict[str, Any]) -> None:
        if self.state != "subscribed":
            raise DeliveryNotSent("offline")
        self.frames.append(frame)

    def stream_contents(self) -> list[tuple[str, bool]]:
        bodies = [f["body"]["stream"] for f in self.frames if f["cmd"] == "aibot_respond_msg"]
        return [(b["content"], b["finish"]) for b in bodies]

    def sent_texts(self) -> list[str]:
        return [
            f["body"]["markdown"]["content"] for f in self.frames if f["cmd"] == "aibot_send_msg"
        ]


def offline_runner(
    engine: AsyncEngine, bot: Bot, *, generation: int = 1
) -> tuple[BotRunner, RecordingWs]:
    service: Any = SimpleNamespace(
        factory=make_session_factory(engine), ws_config=DEFAULT_WS_CONFIG, instance_id="gw"
    )
    info = BotInfo(bot.id, bot.bot_key, bot.name, None, "bot1", "sec", "f")
    runner, ws = BotRunner(service, info, generation), RecordingWs()
    runner.ws = ws  # type: ignore[assignment]
    runner.errcode_grace = 0.0
    return runner, ws


async def open_stream(
    session: AsyncSession,
    bot_id: uuid.UUID,
    *,
    pending_text: str,
    session_url: str | None = None,
    generation: int = 1,
) -> int:
    task = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=bot_id, kind="chat", payload={}, session_key="zs", dedupe_key=uuid.uuid4().hex
        ),
    )
    assert task is not None
    await streams.create(
        session,
        task_id=task.id,
        bot_id=bot_id,
        platform="wecom",
        stream_id="s1",
        reply_context={"req_id": "r1", "chat_id": "zs"},
        lease_generation=generation,
        running_since=datetime.now(UTC),
        session_url=session_url,
    )
    await streams.update(session, task.id, pending_text=pending_text)
    await session.commit()
    return int(task.id)
