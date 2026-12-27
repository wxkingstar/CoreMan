"""同一轮里的调用按授权锁排队：排队期间用户点了停止，拿到锁之后不能再替他办事。"""

import asyncio
from datetime import UTC, datetime

import respx
from sqlalchemy import text, update

from coreman.core.db.models import Task
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import service as feishu_service
from coreman.core.wecom_personal import gateway
from coreman.core.wecom_personal import service as wecom_service
from tests.api import test_feishu_personal as feishu
from tests.api import test_wecom_personal as wecom

BLOCKED = text("SELECT count(*) FROM pg_stat_activity WHERE :pid = ANY (pg_blocking_pids(pid))")


async def stopped_while_waiting(db_engine, hold, request, task_id):
    """先占住授权锁，等调用排上队，再在同一个事务里停掉这一轮并放开锁，返回调用的应答。"""
    factory = make_session_factory(db_engine)
    async with asyncio.timeout(20), factory() as holder, factory() as observer:
        await hold(holder)
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        calling = asyncio.create_task(request)
        try:
            while not await observer.scalar(BLOCKED, {"pid": pid}):
                assert not calling.done(), "调用没有排队等授权锁"
                # pg_stat_activity 在一个事务里只取一次：不结束事务，之后才连上的看不到。
                await observer.rollback()
                await asyncio.sleep(0.01)
            await holder.execute(
                update(Task).where(Task.id == task_id).values(cancel_requested_at=datetime.now(UTC))
            )
            await holder.commit()
            return await calling
        finally:
            calling.cancel()


async def test_a_feishu_call_waiting_its_turn_stops_with_the_task(
    client, app, db_session, db_engine
):
    bot, user, task = await feishu.setup(db_session, app)
    await feishu.grant(db_session, app, bot, user)
    auth = await feishu.headers(app, task, user)
    with respx.mock as mock:
        response = await stopped_while_waiting(
            db_engine,
            lambda holder: feishu_service.lock(holder, bot.id, user.id),
            client.post(
                feishu.URL, headers=auth, json=feishu.rpc("feishu_search_messages", {"query": "x"})
            ),
            task.id,
        )
        assert not mock.calls
    assert response.status_code == 403


async def test_a_wecom_call_waiting_its_turn_stops_with_the_task(
    client, app, db_session, db_engine
):
    _, user, task = await wecom.setup(db_session, app)
    await wecom.bind(db_session, app, user, level="all")
    auth = await wecom.headers(app, task, user)
    with respx.mock as mock:
        sent = mock.post(gateway.BASE_URL + "/mail/send").mock(
            return_value=wecom.envelope({"ok": True})
        )
        response = await stopped_while_waiting(
            db_engine,
            lambda holder: wecom_service.load(holder, user.id),
            client.post(wecom.URL, headers=auth, json=wecom.call("mail.send", {"subject": "周报"})),
            task.id,
        )
        assert not sent.called and not mock.calls
    assert response.status_code == 403
