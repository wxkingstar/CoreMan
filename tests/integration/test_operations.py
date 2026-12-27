import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from coreman.core.bus import instances
from coreman.core.db.models import BotLease, ProcessInstance
from coreman.core.db.session import make_session_factory
from coreman.operations import drain, ready
from tests.integration.test_gateway_wecom import _bot


async def test_drain_requires_replacement_and_never_kills_running_instance(db_engine, db_session):
    factory = make_session_factory(db_engine)
    source, target = "worker-a:old:", "worker-b:new:"
    await instances.register(
        db_session, instance_id=source + "1", service="worker", version="old", capacity=1
    )
    await db_session.commit()
    with pytest.raises(ValueError):
        await drain(factory, source, 0.05, target)
    row = await db_session.scalar(select(ProcessInstance))
    assert row.drain_requested_at is None
    await instances.register(
        db_session, instance_id=target + "1", service="worker", version="new", capacity=1
    )
    await db_session.commit()
    assert await ready(factory, target)
    with pytest.raises(TimeoutError):
        await drain(factory, source, 0.05, target)
    await db_session.refresh(row)
    assert row.drain_requested_at is not None and row.stopped_at is None
    row.stopped_at = datetime.now(UTC)
    await db_session.commit()
    await drain(factory, source, 1, target)


@pytest.mark.parametrize(("before", "blocks"), [("subscribed", True), ("auth_failed", False)])
async def test_drain_waits_only_for_bots_that_were_connected_before(
    db_engine, db_session, before, blocks
):
    """原来连得上的机器人没在新侧连上，仍算切换没完成；原来就连不上的不算。"""
    factory = make_session_factory(db_engine)
    source, target = "gateway-wecom-a:old:", "gateway-wecom-b:new:"
    for identity in (source + "1", target + "1"):
        await instances.register(
            db_session, instance_id=identity, service="gateway-wecom", version="v", capacity=None
        )
    bot = await _bot(db_session)
    lease = BotLease(
        bot_id=bot.id, platform="wecom", holder_instance=source + "1", connection_state=before
    )
    db_session.add(lease)
    await db_session.commit()
    handoff = asyncio.create_task(drain(factory, source, 3, target))
    old = await db_session.get(ProcessInstance, source + "1")
    while old.drain_requested_at is None:
        await asyncio.sleep(0.01)
        await db_session.refresh(old)
    old.stopped_at = datetime.now(UTC)
    lease.holder_instance, lease.connection_state = target + "1", "auth_failed"
    await db_session.commit()
    if blocks:
        with pytest.raises(TimeoutError):
            await handoff
    else:
        await handoff
