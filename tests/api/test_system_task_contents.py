"""业务系统建的任务：背景和截止时间存得下来、同时重试不报错、换了执行人照实返回。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.crypto import Cipher
from coreman.core.db.models import ApiClient, Bot, OutboxItem, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.work_tasks import client_tasks, service
from tests.api.test_infra_work_tasks import BODY, URL, _count, _setup
from tests.integration.worker_helpers import MASTER

BASE = "http://testserver"


async def test_what_the_system_sent_is_what_people_and_the_system_get_back(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _setup(client, db_session)
    made = await client.post(URL, json=BODY)
    assert made.status_code == 201, made.text
    row = await db_session.scalar(select(WorkTask))
    assert row is not None
    # 证据链接写在背景里，收到卡的人靠它处理；到期提醒按截止时间算。
    assert row.brief == BODY["brief"] and row.summary == BODY["summary"]
    due = datetime(2099, 1, 5, 10, 0, tzinfo=UTC)
    assert row.due_at == due and row.priority == "high"
    got = (await client.get(f"{URL}/{row.code}")).json()["data"]
    assert datetime.fromisoformat(got["due_at"]) == due
    assert (got["title"], got["summary"], got["priority"]) == (
        BODY["title"],
        BODY["summary"],
        "high",
    )

    # 没带的不编：没有截止时间就是空的。
    plain = {k: v for k, v in BODY.items() if k not in ("due_at", "brief", "priority")}
    other = (await client.post(URL, json={**plain, "request_id": "finding-2"})).json()["data"]
    assert other["due_at"] is None and other["priority"] == "normal"


async def test_a_retry_that_arrives_while_the_first_is_still_saving_gets_the_same_task(
    client: httpx.AsyncClient, db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    await _setup(client, db_session)
    factory = make_session_factory(db_engine)
    due = datetime.fromisoformat(BODY["due_at"])
    fields = {k: v for k, v in BODY.items() if k != "due_at"}
    async with asyncio.timeout(20), factory() as first, factory() as observer:
        caller = await first.get(ApiClient, "watch")
        assert caller is not None
        row, created = await client_tasks.create(
            first,
            caller,
            base_url=BASE,
            due_at=due,
            assignee_type="human",
            chat_id=None,
            start=False,
            cipher=Cipher(MASTER),
            **fields,
        )
        assert created
        code = row.code
        pid = await first.scalar(text("SELECT pg_backend_pid()"))
        # 第一次还没提交，重试就到了：它要等前一次有结果，不能另建，也不能报冲突。
        retry = asyncio.create_task(client.post(URL, json=BODY))
        try:
            # 查 pg_locks：pg_stat_activity 在一个事务里只取一次，之后才连上的会话看不到。
            waiting = text(
                "SELECT count(*) FROM pg_locks"
                " WHERE NOT granted AND :pid = ANY (pg_blocking_pids(pid))"
            )
            while not await observer.scalar(waiting, {"pid": pid}):
                assert not retry.done(), "重试没有等前一次请求"
                await asyncio.sleep(0.01)
            await first.commit()
            again = await retry
        finally:
            retry.cancel()
    assert again.status_code == 200, again.text
    assert again.json()["data"]["code"] == code
    assert await _count(db_session, WorkTask) == 1
    cards = select(func.count()).select_from(OutboxItem).where(OutboxItem.kind == "send")
    assert await db_session.scalar(cards) == 1


async def test_the_system_sees_who_has_the_task_after_it_changes_hands(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice, bob = await _setup(client, db_session)
    code = (await client.post(URL, json=BODY)).json()["data"]["code"]
    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == code))
    assert row is not None and row.ask is not None

    async def seen() -> dict:
        reply = await client.get(f"{URL}/{code}")
        assert reply.status_code == 200, reply.text
        return reply.json()["data"]

    # 对方说不该他做：没人接了，回到提出人手上，不能还显示原来的人。
    await service.answer(
        db_session, row, bob, ask_id=row.ask["id"], option="decline", text="归支付组"
    )
    await db_session.commit()
    returned = await seen()
    assert returned["assignee"] is None and returned["status"] == "waiting"

    # 提出人改派给 AI 员工。
    bot = await db_session.scalar(select(Bot))
    assert bot is not None
    await service.assign(db_session, row, alice, service.Assignee("bot", bot.id))
    await db_session.commit()
    handed = await seen()
    assert handed["assignee"] == {"type": "bot", "login": None, "name": bot.name}
    assert handed["creator"] == "alice"
