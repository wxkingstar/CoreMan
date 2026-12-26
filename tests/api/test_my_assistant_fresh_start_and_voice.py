"""「我的助理」页的两个动作：从现在开始（不再投回旧结论）、重新生成口吻页（不占着授权锁）。"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import jobs, settings
from coreman.core.assistants.kinds import COLD_START_KIND, JOB_RESULT_KIND
from coreman.core.db.models import AssistantJob, Bot
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import service as personal
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_existing
from tests.api.my_assistant_helpers import URL
from tests.api.test_assistant_approval_gate import FEISHU, ok, owner_turn
from tests.integration.assistant_helpers import identified
from tests.integration.job_helpers import owner_with_key, reloaded, spawned, tasks_of
from tests.integration.test_assistant_platform_turn_handler import assistant

pytestmark = pytest.mark.usefixtures("assistant_master")


async def _finished(
    session: AsyncSession, bot: Bot, title: str, *, ok: bool = True
) -> AssistantJob:
    """一件结束了的子任务（`ok` 为假是没做成）：助理能跑时结论随即投回主会话，暂停着就先留着。"""
    job = await spawned(session, bot, title=title)
    assert job.last_task_id is not None
    done = await jobs.complete(
        session, bot, job.id, task_id=job.last_task_id, ok=ok, result="查到了" if ok else ""
    )
    await session.commit()
    assert done is not None and done.status == ("done" if ok else "failed")
    return done


async def test_conclusions_still_waiting_are_not_reported_after_a_fresh_start(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, owner = await assistant(db_session)
    reporting = await _finished(db_session, bot, "正在投回的")
    assert reporting.result_task_id is not None
    # 暂停期间做完的：结论留着，恢复之后由对账投回。
    prefs = await settings.get(db_session, bot.id)
    prefs.paused_at = utcnow()
    waiting = await _finished(db_session, bot, "还没投回的")
    # 没做成的同样留着要告诉他，也一并不提。
    broken = await _finished(db_session, bot, "没做成的", ok=False)
    prefs.paused_at = None
    # 多次投不进去、早已放弃投回的，和另一位助理还没投回的。
    given_up = await _finished(db_session, bot, "放弃投回的")
    assert given_up.result_task_id is not None
    given_up.report_failures = jobs.MAX_REPORT_FAILURES - 1
    await jobs.settle_report(db_session, given_up.result_task_id, "failed", "handler_crashed")
    other_bot, _ = await owner_with_key(
        db_session, chat_id="oc_other", platform_user_id="other_pid", open_id="ou_other"
    )
    others = await _finished(db_session, other_bot, "别人的")
    for row in (waiting, broken, others):
        assert row.result_task_id is None and row.reported_at is None
    await db_session.commit()
    given_up_at = (await reloaded(db_session, given_up)).reported_at
    assert given_up_at is not None
    await login_existing(client, db_session, owner)

    response = await client.post(f"{URL}/reset", json={"confirm": True})
    assert response.status_code == 200, response.text
    # 已经做完的不算「取消」。
    assert response.json()["data"]["jobs"] == 0

    waiting = await reloaded(db_session, waiting)
    assert waiting.report_code == "not_needed" and waiting.reported_at is not None
    assert waiting.status == "done" and waiting.result_enc == "查到了"
    broken = await reloaded(db_session, broken)
    assert (broken.status, broken.report_code) == ("failed", "not_needed")
    assert broken.reported_at is not None
    # 正在投回的那一轮照常走完；早已收口的、别人的都不动。
    bound = await reloaded(db_session, reporting)
    assert (bound.report_code, bound.reported_at) == (None, None)
    assert bound.result_task_id == reporting.result_task_id
    kept = await reloaded(db_session, given_up)
    assert (kept.report_code, kept.reported_at) == (jobs.UNDELIVERABLE, given_up_at)
    others = await reloaded(db_session, others)
    assert (others.report_code, others.reported_at) == (None, None)

    # 之后对账也不会再把它投回来。
    before = len(await tasks_of(db_session, bot, JOB_RESULT_KIND))
    await jobs.reconcile(db_session, utcnow() + timedelta(minutes=10))
    await db_session.commit()
    assert len(await tasks_of(db_session, bot, JOB_RESULT_KIND)) == before == 2


async def _until_waiting(session: AsyncSession, pid: int) -> None:
    """等到那条连接确实在排授权锁的队。"""
    waiting = text(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND pid = :pid"
    )
    for _ in range(500):
        if await session.scalar(waiting, {"pid": pid}):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the other turn never queued for the lock")


async def test_the_authorization_is_freed_after_every_read_of_a_new_voice_page(
    client: httpx.AsyncClient, app: Any, db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """重新生成口吻页要读好几个会话：每读完一次就放开所有者的授权锁，助理在跑的那一轮
    最多等一次读取，不用等全部读完。"""
    bot, owner, _ = await owner_turn(db_session, app, assistant=True)
    await identified(
        db_session, bot, open_id="ou_human", tenant_key="tenant-test", platform_user_id="human"
    )
    prefs = await settings.get(db_session, bot.id)
    prefs.cold_start_started_at = prefs.cold_start_done_at = utcnow()
    prefs.cold_start_outcome = "completed"
    await db_session.commit()
    bot_id, owner_id = bot.id, owner.id
    await login_existing(client, db_session, owner)

    factory = make_session_factory(db_engine)
    reads, turns = 0, []

    async def another_turn(ready: asyncio.Future[int]) -> int:
        """助理的另一次飞书调用：要拿同一把授权锁。返回拿到时已经读了几次。"""
        async with factory() as session:
            ready.set_result(int(await session.scalar(text("SELECT pg_backend_pid()")) or 0))
            await personal.lock(session, bot_id, owner_id)
            return reads

    async def during(data: dict[str, Any]) -> httpx.Response:
        nonlocal reads
        reads += 1
        ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        turns.append(asyncio.create_task(another_turn(ready)))
        async with factory() as watcher:
            await _until_waiting(watcher, await ready)
        return ok(data)

    async def chats(_request: httpx.Request) -> httpx.Response:
        names = ("oc_li", "oc_team", "oc_ops")
        return await during({"items": [{"chat_id": n, "chat_mode": "group"} for n in names]})

    async def history(request: httpx.Request) -> httpx.Response:
        chat_id = request.url.params["container_id"]
        at = str(int((utcnow() - timedelta(hours=1)).timestamp() * 1000))
        return await during(
            {
                "items": [
                    {
                        "message_id": f"om_{chat_id}_{n}",
                        "msg_type": "text",
                        "create_time": at,
                        "sender": {"id": "ou_human", "id_type": "open_id", "sender_type": "user"},
                        "body": {"content": json.dumps({"text": f"收到，我看一下 {n}"})},
                    }
                    for n in range(2)
                ]
            }
        )

    with respx.mock as mock:
        mock.get(f"{FEISHU}/im/v1/chats").mock(side_effect=chats)
        mock.get(f"{FEISHU}/im/v1/messages").mock(side_effect=history)
        response = await asyncio.wait_for(client.post(f"{URL}/voice/regenerate"), 20)
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"queued": True, "left_today": 2}
    assert len(await tasks_of(db_session, bot, COLD_START_KIND)) == 1
    # 列会话一次、三个会话各读一次：在第 N 次读取时来排队的，那一次读完就拿到了锁。
    assert await asyncio.wait_for(asyncio.gather(*turns), 5) == [1, 2, 3, 4]
