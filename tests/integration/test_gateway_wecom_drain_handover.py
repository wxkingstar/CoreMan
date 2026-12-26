"""worker 刚切后台、收尾帧还没推就轮到排空或换手：交接位置以 worker 记的为准，不重复也不漏。"""

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import streams
from coreman.core.db.models import OutboxItem, TaskStream
from coreman.core.db.session import make_session_factory
from tests.integration.test_gateway_wecom import _bot
from tests.integration.wecom_runner_helpers import offline_runner, open_stream

BEFORE, AFTER = "交接之前写的。", "交接之后写的。"
SUFFIX = "（已转后台）"


async def _handed_over(session: AsyncSession, bot_id, *, generation: int = 1) -> int:  # type: ignore[no-untyped-def]
    task_id = await open_stream(session, bot_id, pending_text=BEFORE, generation=generation)
    state = {"mode": "incremental", "offset": len(BEFORE), "finish_suffix": SUFFIX}
    await streams.update(session, task_id, delivery_mode="proactive", background_state=state)
    await streams.update(session, task_id, pending_text=BEFORE + AFTER)
    await session.commit()
    return task_id


async def _after(engine: AsyncEngine, task_id: int) -> tuple[TaskStream, list[str]]:
    async with make_session_factory(engine)() as s:
        row = await streams.get(s, task_id)
        assert row is not None
        items = (await s.scalars(select(OutboxItem).order_by(OutboxItem.id))).all()
        return row, [str(item.payload["markdown"]) for item in items]


@pytest.mark.parametrize("online", [True, False], ids=["online", "offline"])
@pytest.mark.parametrize("complete", [False, True], ids=["running", "complete"])
async def test_draining_keeps_the_handover_point(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, online: bool, complete: bool
) -> None:  # type: ignore[no-untyped-def]
    bot = await _bot(db_session)
    task_id = await _handed_over(db_session, bot.id)
    if complete:
        await streams.complete(db_session, task_id, final_text=BEFORE + AFTER)
        await db_session.commit()
    runner, ws = offline_runner(db_engine, bot)
    if not online:
        ws.state = "disconnected"
    await runner.drain()

    row, queued = await _after(db_engine, task_id)
    streamed = [text for text, _finish in ws.stream_contents()]
    seen = "".join(streamed + queued)
    # 交接位置之后的由 worker 接着推；之前的那段必须有人送到，且只送一次。
    assert seen.count(BEFORE) == 1 and AFTER not in seen
    assert row.background_state["offset"] == len(BEFORE)
    assert row.delivery_mode == "proactive" and row.finish_pushed_at is not None
    if online:
        assert queued == [] and streamed[-1].endswith(SUFFIX) and ws.stream_contents()[-1][1]


async def test_taking_over_from_a_dead_gateway_keeps_the_handover_point(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    bot = await _bot(db_session)
    task_id = await _handed_over(db_session, bot.id, generation=1)
    runner, ws = offline_runner(db_engine, bot, generation=2)
    await runner.pusher.push_pending()

    row, queued = await _after(db_engine, task_id)
    assert ws.stream_contents() == [] and queued == [BEFORE]
    assert row.background_state["offset"] == len(BEFORE) and row.finish_pushed_at is not None
