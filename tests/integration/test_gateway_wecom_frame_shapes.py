"""企微网关发出去的帧整个长什么样：类型和同名的正文字段对不上，企业微信会拒收。

假服务端对什么帧都回成功，所以这里按整帧比对。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import streams
from coreman.core.db.models import Bot, BotLease, Task
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_gateway_wecom import _bot, _start, _wait


@asynccontextmanager
async def _gateway() -> AsyncIterator[tuple[GatewayWecomService, FakeWeComWs]]:
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    service, runner = await _start(await fake.start())
    try:
        await _wait(lambda: "bot1" in fake.connections)
        yield service, fake
    finally:
        service.request_stop("test")
        await asyncio.wait_for(runner, 15)
        await fake.stop()


async def _open_stream(
    engine: AsyncEngine, bot: Bot, service: GatewayWecomService, req: str
) -> int:
    """等消息入队，再像 worker 那样为它开一条流；返回任务号。"""
    factory = make_session_factory(engine)

    async def queued() -> bool:
        async with factory() as s:
            return (await s.execute(select(Task))).scalar_one_or_none() is not None

    await _wait(queued)
    async with factory() as s:
        task = (await s.execute(select(Task))).scalar_one()
        lease = await s.get(BotLease, bot.id)
        assert lease
        await streams.create(
            s,
            task_id=task.id,
            bot_id=bot.id,
            platform="wecom",
            stream_id="s1",
            reply_context={"gateway_instance": service.instance_id, "req_id": req},
            lease_generation=lease.generation,
            running_since=datetime.now(UTC),
        )
        await streams.update(s, task.id, pending_text="正在看")
        await s.commit()
        return int(task.id)


async def test_reply_goes_out_as_stream_frames(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    bot = await _bot(db_session)
    async with _gateway() as (service, fake):
        req = await fake.send_message("bot1", text="hi", msgid="m1")
        task_id = await _open_stream(db_engine, bot, service, req)
        first = await fake.wait_frame(lambda f: f["cmd"] == "aibot_respond_msg")
        async with make_session_factory(db_engine)() as s:
            await streams.complete(s, task_id, final_text="完成")
            await s.commit()
        last = await fake.wait_frame(
            lambda f: f["cmd"] == "aibot_respond_msg" and f["body"]["stream"]["finish"]
        )

    def frame(content: str, finish: bool) -> dict:
        return {
            "cmd": "aibot_respond_msg",
            "headers": {"req_id": req},
            "body": {
                "msgtype": "stream",
                "stream": {"id": "s1", "finish": finish, "content": content},
            },
        }

    assert first == frame("正在看" + msg("running_indicator"), False)
    assert last == frame("完成", True)


async def test_welcome_goes_out_as_a_text_reply_to_the_event(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    await _bot(db_session, welcome="欢迎！")
    async with _gateway() as (_, fake):
        req = await fake.send_event("bot1", "enter_chat", msgid="e1")
        sent = await fake.wait_frame(lambda f: f["cmd"] == "aibot_respond_welcome_msg")
    assert sent == {
        "cmd": "aibot_respond_welcome_msg",
        "headers": {"req_id": req},
        "body": {"msgtype": "text", "text": {"content": "欢迎！"}},
    }
