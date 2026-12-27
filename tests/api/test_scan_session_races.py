"""同一扫码会话两处同时处理：后到的等前一个提交，结果只取一次、凭证只交付一次。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD, decrypt_json
from coreman.core.db.models import Bot
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_apps import registration
from coreman.core.wecom_bots import scan, verify
from coreman.core.wecom_bots import service as provisions
from tests.api import test_feishu_app_registrations as feishu
from tests.api import test_wecom_bot_provisions as wecom

LIMIT = 10  # 秒，只在出错时兜底


class Held:
    """外部接口的第一次调用停在半路，直到放行；之后的调用立即返回。"""

    def __init__(self, first: Any, later: Any = None) -> None:
        self.calls = 0
        self.entered, self.release, self.again = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self._first, self._later = first, later

    async def __call__(self, *args: object, **kwargs: object) -> Any:
        self.calls += 1
        if self.calls > 1:
            self.again.set()
            return self._later
        self.entered.set()
        await self.release.wait()
        return self._first


async def _overlap(
    engine: AsyncEngine,
    held: Held,
    table: str,
    first: Callable[[], Coroutine[Any, Any, httpx.Response]],
    second: Callable[[], Coroutine[Any, Any, httpx.Response]],
) -> tuple[httpx.Response, httpx.Response]:
    """第一个请求停在外部接口上（事务未提交）时发第二个，确认它在等这张表的行锁再放行。"""
    tasks = [asyncio.create_task(first())]
    try:
        async with asyncio.timeout(LIMIT), engine.connect() as probe:
            await held.entered.wait()
            tasks.append(asyncio.create_task(second()))
            waiting = text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                " AND wait_event_type = 'Lock' AND query LIKE :query"
            )
            while not await probe.scalar(waiting, {"query": f"SELECT {table}.%"}):
                await probe.rollback()  # 统计视图在一个事务里是快照，重开一个才看得到变化
                assert not tasks[1].done(), "第二个请求没有等第一个提交"
                await asyncio.sleep(0.01)
            held.release.set()
            one, two = await asyncio.gather(*tasks)
            return one, two
    finally:
        held.release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _delivered(db_session: AsyncSession) -> dict[str, str]:
    db_session.expire_all()
    bot = (await db_session.execute(select(Bot))).scalar_one()
    return decrypt_json(feishu.CIPHER, bot.credentials_enc, CREDENTIALS_AAD)


async def test_two_feishu_polls_fetch_the_result_once(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    feishu._fake(monkeypatch)
    # 设备码只能换一次结果：再问一次得到的是过期。
    held = Held(
        registration.Poll("succeeded", "cli_new", "app-secret-value", "ou"),
        registration.Poll("expired"),
    )
    monkeypatch.setattr(registration, "poll", held)
    await feishu._member(client, db_session)
    r = await client.post("/api/admin/feishu-app-registrations", json={"purpose": "create"})
    started = r.json()["data"]

    def page() -> Coroutine[Any, Any, httpx.Response]:
        return client.get(f"/api/admin/feishu-app-registrations/{started['id']}")

    for response in await _overlap(db_engine, held, "feishu_app_registrations", page, page):
        data = response.json()["data"]
        assert (data["status"], data["app_id"]) == ("succeeded", "cli_new")
    assert held.calls == 1

    r = await client.post(
        "/api/admin/bots", json=feishu._body(feishu_registration_id=started["id"])
    )
    assert r.status_code == 201, r.text
    assert await _delivered(db_session) == {"app_id": "cli_new", "app_secret": "app-secret-value"}


async def test_two_wecom_polls_fetch_the_result_once(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wecom._fake(monkeypatch)
    held = Held(wecom._bound(), scan.Query("waiting", "init"))
    monkeypatch.setattr(scan, "query", held)
    await wecom._member(client, db_session)
    started = await wecom._start(client)
    await wecom._due(db_session, str(started["id"]))

    def page() -> Coroutine[Any, Any, httpx.Response]:
        return client.get(f"{wecom.BASE}/{started['id']}")

    for response in await _overlap(db_engine, held, "wecom_bot_provisions", page, page):
        data = response.json()["data"]
        assert (data["status"], data["wecom_bot_id"]) == ("succeeded", "aib-new")
    assert held.calls == 1


async def test_the_scheduler_leaves_a_session_being_polled_by_its_page_alone(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wecom._fake(monkeypatch)
    held = Held(wecom._bound(), scan.Query("waiting", "init"))
    monkeypatch.setattr(scan, "query", held)
    await wecom._member(client, db_session)
    started = await wecom._start(client)
    await wecom._due(db_session, str(started["id"]))

    page = asyncio.create_task(client.get(f"{wecom.BASE}/{started['id']}"))
    tasks: list[asyncio.Task[Any]] = [page]
    try:
        async with asyncio.timeout(LIMIT):
            await held.entered.wait()
            sweep = asyncio.create_task(
                provisions.sweep(make_session_factory(db_engine), wecom.CIPHER)
            )
            again = asyncio.create_task(held.again.wait())
            tasks += [sweep, again]
            # 跳过别人锁着的行：不重复查，也不停下来等页面那边结束。
            await asyncio.wait([sweep, again], return_when=asyncio.FIRST_COMPLETED)
            assert held.calls == 1 and sweep.done()
            assert sweep.result()["wecom_provisions_polled"] == 0
            held.release.set()
            assert (await page).json()["data"]["status"] == "succeeded"
    finally:
        held.release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_one_scanned_bot_goes_to_only_one_of_two_simultaneous_employees(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = wecom._fake(monkeypatch)
    await wecom._member(client, db_session)
    started = await wecom._start(client)
    fake.results.append(wecom._bound())
    await wecom._due(db_session, str(started["id"]))
    r = await client.get(f"{wecom.BASE}/{started['id']}")
    assert r.json()["data"]["status"] == "succeeded"
    # 上次校验过了有效期：建员工前要再连一次企业微信，第一个请求停在这里。
    row = await wecom._row(db_session, str(started["id"]))
    row.verified_at = None
    await db_session.commit()
    held = Held(None)
    monkeypatch.setattr(verify, "verify_credentials", held)

    def create(name: str) -> Callable[[], Coroutine[Any, Any, httpx.Response]]:
        body = wecom._body(
            bot_key=f"wecom_{name}",
            working_dir=f"/data/skills/{name}",
            wecom_provision_id=started["id"],
        )
        return lambda: client.post("/api/admin/bots", json=body)

    winner, loser = await _overlap(
        db_engine, held, "wecom_bot_provisions", create("one"), create("two")
    )
    assert winner.status_code == 201, winner.text
    assert loser.status_code == 422 and "重新扫码" in loser.json()["message"]
    assert await db_session.scalar(select(func.count()).select_from(Bot)) == 1
    assert await _delivered(db_session) == {"bot_id": "aib-new", "secret": "bot-secret-value"}
