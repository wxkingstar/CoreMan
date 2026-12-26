"""管理台发起的后台切换：入队、当场拒绝、同一员工只能有一个、排队中可取消。"""

import asyncio
import uuid

from sqlalchemy import select, text

from coreman.core.bus import instances, tasks
from coreman.core.db.models import Task, User
from coreman.core.db.session import make_session_factory
from tests.api.conftest import login_existing
from tests.fakes.runtime_node import add_node_relay
from tests.integration.worker_helpers import seed_bot


async def test_background_switch_endpoint_queues_one_job(client, db_session):
    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    target = await add_node_relay(db_session, name="target")
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    url = f"/api/admin/bots/{bot.id}/switch-relay?background=true"
    body = {"relay_server_id": str(target.id)}
    first = await client.post(url, json=body, headers={"If-Match": str(bot.version)})
    assert first.status_code == 202, first.text
    task_id = first.json()["data"]["task_id"]
    job = await db_session.get(Task, task_id)
    assert job.kind == "relay_switch" and job.payload["origin"] == "admin"
    assert job.lane == "normal"
    # 同一员工同时只能有一个切换。
    again = await client.post(url, json=body, headers={"If-Match": str(bot.version)})
    assert again.status_code == 409
    status = await client.get(f"/api/admin/bots/{bot.id}/switch-jobs/{task_id}")
    assert status.json()["data"]["status"] == "queued"
    # 还在排队的取消即作废，员工没被动过。
    cancel = await client.post(f"/api/admin/bots/{bot.id}/switch-jobs/{task_id}/cancel")
    assert cancel.status_code == 200
    await db_session.refresh(job)
    assert job.status == "cancelled"
    await db_session.refresh(bot)
    assert bot.workspace_state == "ready"


async def test_background_switch_refuses_unknown_target_on_the_spot(client, db_session):
    bot, _, _ = await seed_bot(db_session)
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay?background=true",
        json={"relay_server_id": str(uuid.uuid4())},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 422
    assert await db_session.scalar(select(Task.id).where(Task.kind == "relay_switch")) is None


async def test_cancel_racing_with_the_claim_still_stops_the_switch(client, db_session, db_engine):
    """点取消时作业正好被认领：执行的一方要收到取消，不能页面显示已取消、切换照样做完。"""
    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    target = await add_node_relay(db_session, name="target")
    await instances.register(
        db_session, instance_id="w1", service="worker", version="test", capacity=2
    )
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    started = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay?background=true",
        json={"relay_server_id": str(target.id)},
        headers={"If-Match": str(bot.version)},
    )
    task_id = started.json()["data"]["task_id"]
    factory = make_session_factory(db_engine)
    async with factory() as worker, factory() as watcher:
        # 认领了还没提交：接口此刻读到的仍是「排队」。
        claimed = await tasks.claim(worker, lane="normal", instance_id="w1")
        assert claimed is not None and claimed.id == task_id
        cancel = asyncio.create_task(
            client.post(f"/api/admin/bots/{bot.id}/switch-jobs/{task_id}/cancel")
        )
        async with asyncio.timeout(10):
            while not await watcher.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            ):
                assert not cancel.done()
                await watcher.rollback()
                await asyncio.sleep(0.01)
        await worker.commit()
        assert (await cancel).status_code == 200
    assert (await tasks.heartbeat(db_session, task_id))[0] is tasks.Heartbeat.CANCELLED
