"""企业微信扫码会话与到期提醒：页面、后台轮询、两个调度进程撞在一起时，结果只取一次、消息不多不少。"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import (
    Bot,
    OutboxItem,
    User,
    UserIdentity,
    UserReached,
    WecomBotProvision,
    WecomPersonalBinding,
)
from coreman.core.db.session import make_session_factory
from coreman.core.wecom_bots import scan
from coreman.core.wecom_personal import binding, reminders, service
from tests.api import test_wecom_bot_provisions as provisions
from tests.api.test_scan_session_races import LIMIT, Held
from tests.api.test_wecom_binding import BASE, member, mock_wecom
from tests.api.test_wecom_binding_interruptions import remindable, stored
from tests.api.test_wecom_personal import PERSONAL_BOT, PERSONAL_SECRET, bind
from tests.integration.lockstep import at_once
from tests.integration.worker_helpers import seed_bot

PAGE = "https://coreman.example.com"


async def _meanwhile(
    engine: AsyncEngine,
    held: Held,
    first: Coroutine[Any, Any, Any],
    second: Coroutine[Any, Any, Any],
) -> tuple[Any, Any, bool]:
    """`first` 停在企业微信接口上（事务没提交）时做 `second`，等它做完或停在锁上再放行。

    返回两边的结果，和 `second` 有没有停下来等。"""
    tasks = [asyncio.create_task(first)]
    waited = False
    try:
        async with asyncio.timeout(LIMIT), engine.connect() as probe:
            await held.entered.wait()
            tasks.append(asyncio.create_task(second))
            while not tasks[1].done() and not waited:
                waited = bool(
                    await probe.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity"
                            " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                        )
                    )
                )
                await probe.rollback()  # 统计视图在一个事务里是快照
                await asyncio.sleep(0.01)
            held.release.set()
            one, two = await asyncio.gather(*tasks)
            return one, two, waited
    finally:
        held.release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _outbox(db_session: AsyncSession) -> list[OutboxItem]:
    rows = await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id))
    return list(rows)


# ---- 扫码创建机器人 ----------------------------------------------------------------------


async def test_a_new_code_does_not_throw_away_a_bot_that_was_just_created(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """他在手机上扫完、页面正在取结果时又要了一张新码：只作废没扫完的，建好的机器人还能用。"""
    provisions._fake(monkeypatch)
    held = Held(provisions._bound(), scan.Query("waiting", "init"))
    monkeypatch.setattr(scan, "query", held)
    await provisions._member(client, db_session)
    old = await provisions._start(client)
    await provisions._due(db_session, str(old["id"]))

    page, fresh, waited = await _meanwhile(
        db_engine,
        held,
        client.get(f"{provisions.BASE}/{old['id']}"),
        provisions._start(client, reuse=False),
    )

    assert waited and page.json()["data"]["status"] == "succeeded"
    assert fresh["status"] == "pending" and fresh["id"] != old["id"]
    # 再要一张码时还是只留一张没扫完的，建好的那个照样列出来给他用。
    again = await provisions._start(client, reuse=False)
    assert (await provisions._row(db_session, str(fresh["id"]))).status == "cancelled"
    assert (await provisions._row(db_session, str(again["id"]))).status == "pending"
    reused = await provisions._start(client)
    assert (reused["id"], reused["wecom_bot_id"]) == (old["id"], "aib-new")


# ---- 绑定本人的企业微信 ------------------------------------------------------------------


async def test_closing_the_window_while_the_first_code_is_made_cancels_it(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第一次绑定、二维码还在生成就关了窗口：等它生成完再取消，不留一张没人看的码在后台等扫。"""
    fake = provisions._fake(monkeypatch)
    user = await member(client, db_session)
    held = Held(await fake.generate())
    monkeypatch.setattr(scan, "generate", held)

    started, closed, waited = await _meanwhile(
        db_engine, held, client.post(BASE + "/scan"), client.delete(BASE + "/scan")
    )

    assert started.json()["data"]["scan"]["status"] == "pending"
    assert waited and closed.json()["data"]["scan"]["status"] == "cancelled"
    row = await stored(db_session, user)
    assert row.scan_status == "cancelled" and row.scan_enc is None


async def test_two_codes_for_a_new_bot_at_once_leave_only_the_later_one(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """扫码新建员工的二维码同时要了两次：先要的那张作废，不会两张都能扫。"""
    fake = provisions._fake(monkeypatch)
    await provisions._member(client, db_session)
    held = Held(await fake.generate(), await fake.generate())
    monkeypatch.setattr(scan, "generate", held)

    first, second, _ = await _meanwhile(
        db_engine,
        held,
        client.post(provisions.BASE, json={}),
        client.post(provisions.BASE, json={}),
    )

    assert (first.status_code, second.status_code) == (201, 201)
    statuses = dict(
        (await db_session.execute(select(WecomBotProvision.id, WecomBotProvision.status))).all()
    )
    assert {str(key): value for key, value in statuses.items()} == {
        first.json()["data"]["id"]: "cancelled",
        second.json()["data"]["id"]: "pending",
    }


async def test_one_persons_slow_code_does_not_hold_up_another(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """每人各排各的：有人的二维码迟迟生成不出来，别人的绑定照常打开。"""
    fake = provisions._fake(monkeypatch)
    await member(client, db_session)
    other = User(login_name="other", display_name="别人", source="sync")
    db_session.add(other)
    await db_session.commit()
    held = Held(await fake.generate())
    monkeypatch.setattr(scan, "generate", held)

    async def another() -> bool:
        async with make_session_factory(db_engine)() as session:
            row = await service.load(session, other.id, create=True)
            await session.commit()
            return row is not None

    started, opened, waited = await _meanwhile(
        db_engine, held, client.post(BASE + "/scan"), another()
    )

    assert opened and not waited
    assert started.json()["data"]["scan"]["status"] == "pending"


async def test_the_page_waits_for_the_scheduler_that_is_fetching_the_result(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """后台正在取扫码结果时他打开页面：直接看到已绑定，不再向企业微信要第二次。"""
    provisions._fake(monkeypatch)
    user = await member(client, db_session)
    assert (await client.post(BASE + "/scan")).status_code == 200
    row = await stored(db_session, user)
    row.scan_next_poll_at = None
    await db_session.commit()
    held = Held(provisions._bound(PERSONAL_BOT, PERSONAL_SECRET), scan.Query("waiting", "init"))
    monkeypatch.setattr(scan, "query", held)

    with respx.mock as mock:
        mock_wecom(mock)
        polled, page, waited = await _meanwhile(
            db_engine,
            held,
            binding.sweep(make_session_factory(db_engine), app.state.cipher),
            client.get(BASE + "/scan"),
        )

    assert polled == 1 and waited and held.calls == 1
    assert page.json()["data"]["scan"]["status"] == "succeeded"
    assert (await stored(db_session, user)).status == "bound"


async def test_the_scheduler_goes_on_to_others_while_a_page_is_polling(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有人的页面正在取自己的结果：后台跳过他，不替他再查、也不停下来等，照常查下一位的。"""
    fake = provisions._fake(monkeypatch)
    user = await member(client, db_session)
    assert (await client.post(BASE + "/scan")).status_code == 200
    row = await stored(db_session, user)
    row.scan_next_poll_at = None  # 排在最前面
    other = User(login_name="other", display_name="别人", source="sync")
    db_session.add(other)
    await db_session.flush()
    left = WecomPersonalBinding(user_id=other.id)
    db_session.add(left)
    await db_session.flush()
    await binding.start(app.state.cipher, left)
    left.scan_next_poll_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    assert len(fake.generated) == 2
    # 停住时钟：机器再慢，刚查过的那位也不会又到点。
    moment = datetime.now(UTC)
    monkeypatch.setattr(binding, "_now", lambda: moment)
    held = Held(scan.Query("waiting", "scanned"), scan.Query("waiting", "init"))
    monkeypatch.setattr(scan, "query", held)

    page, polled, waited = await _meanwhile(
        db_engine,
        held,
        client.get(BASE + "/scan"),
        binding.sweep(make_session_factory(db_engine), app.state.cipher),
    )

    assert not waited and polled == 1 and held.calls == 2
    assert page.json()["data"]["scan"]["upstream_status"] == "scanned"
    assert (await stored(db_session, other)).scan_upstream_status == "init"


async def test_every_binding_made_in_chat_is_announced_once(
    app: FastAPI, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两个人同一秒绑好，其中一位之后又重新绑一次：每次都各收到一条结果和一张档位卡。"""
    clock = [datetime.now(UTC)]
    monkeypatch.setattr(binding, "_now", lambda: clock[0])
    fake = provisions._fake(monkeypatch)
    bot, _, _ = await seed_bot(db_session)
    people = [User(login_name=n, display_name=n, source="sync") for n in ("ann", "ben")]
    db_session.add_all(people)
    await db_session.flush()
    rows = [WecomPersonalBinding(user_id=person.id) for person in people]
    db_session.add_all(
        [
            *rows,
            *(
                UserIdentity(user_id=p.id, platform="wecom", platform_user_id=f"wm_{p.login_name}")
                for p in people
            ),
        ]
    )
    await db_session.flush()

    async def bind_in_chat(row: WecomPersonalBinding, name: str) -> None:
        binding.remember_chat(row, bot_id=bot.id, chat_id=f"chat-{name}", task_id=1)
        await binding.start(app.state.cipher, row)
        fake.results.append(provisions._bound(PERSONAL_BOT, PERSONAL_SECRET))
        row.scan_next_poll_at = None
        with respx.mock as mock:
            mock_wecom(mock, authorizer=f"wm_{name}")
            await binding.refresh(db_session, app.state.cipher, row)
            # 页面、后台之后还会来查：结果已经说过，不再说一遍。
            await binding.refresh(db_session, app.state.cipher, row)
        await db_session.commit()
        assert row.status == "bound"

    async def told() -> list[tuple[str, str]]:
        return [
            (item.target["chat_id"], next(iter(item.payload))) for item in await _outbox(db_session)
        ]

    ann = [("chat-ann", "markdown"), ("chat-ann", "card")]
    ben = [("chat-ben", "markdown"), ("chat-ben", "card")]
    await bind_in_chat(rows[0], "ann")
    await bind_in_chat(rows[1], "ben")
    assert await told() == [*ann, *ben]
    clock[0] += timedelta(minutes=6)
    await bind_in_chat(rows[0], "ann")
    assert await told() == [*ann, *ben, *ann]


# ---- 到期提醒 ----------------------------------------------------------------------------


async def test_two_schedulers_send_one_expiry_reminder(
    app: FastAPI,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个调度进程同时轮到同一份绑定：他只收到一条；同时到期的别人、续期后的下一次照样各有一条。"""
    user = await remindable(db_session, app, left=timedelta(hours=12))
    row = await stored(db_session, user)
    capabilities = row.capabilities
    factory = make_session_factory(db_engine)
    ticks = itertools.count(1)

    class Clock(datetime):
        """每看一次过一秒：两个进程的时刻不会凑巧相同。"""

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return datetime.now(tz) + timedelta(seconds=next(ticks))

    monkeypatch.setattr(reminders, "datetime", Clock)

    await at_once(
        db_engine,
        select(WecomPersonalBinding.user_id).where(WecomPersonalBinding.user_id == user.id),
        reminders.remind(factory, PAGE),
        reminders.remind(factory, PAGE),
    )
    assert [item.target["chat_id"] for item in await _outbox(db_session)] == ["chat-remind"]

    bot = (await db_session.execute(select(Bot))).scalar_one()
    other = User(login_name="other", display_name="别人", source="sync")
    db_session.add(other)
    await db_session.flush()
    db_session.add(UserReached(bot_id=bot.id, user_id=other.id, platform_chat_id="chat-other"))
    await bind(db_session, app, other, capabilities=capabilities)
    row = await stored(db_session, user)
    service.mark_renewed(row)
    renewed = datetime.now(UTC) + timedelta(hours=18) - service.AUTH_TTL
    entry = {**row.capabilities["todo:read"], "authorized_at": renewed.isoformat()}
    row.capabilities = {**row.capabilities, "todo:read": entry}
    await db_session.commit()
    assert await reminders.remind(factory, PAGE) == 2
    sent = sorted(item.target["chat_id"] for item in await _outbox(db_session))
    assert sent == ["chat-other", "chat-remind", "chat-remind"]
