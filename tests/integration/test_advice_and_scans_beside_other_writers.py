"""「给我的建议」和企微扫码会话撞上别处的改动：一份只由一个进程生成，已交付的不改回过期。"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from coreman.core import usage_advice
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, OutboxItem, UsageAdvice, User, WecomBotProvision
from coreman.core.db.session import make_session_factory
from coreman.core.kb import rounds
from coreman.core.wecom_bots import scan, verify
from coreman.core.wecom_bots import service as provisions
from tests.api import test_wecom_bot_provisions as wecom
from tests.api.test_scan_session_races import Held, _overlap
from tests.integration.overlap import alongside, uncommitted
from tests.integration.test_usage_advice import REPORT, seed

CIPHER = Cipher(b"0" * 32)


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """假模型：开始生成时报到，放行才交结果。"""
    started, release = asyncio.Event(), asyncio.Event()

    async def run_round(backend, **_):  # type: ignore[no-untyped-def]
        started.set()
        await release.wait()
        return json.dumps(REPORT, ensure_ascii=False)

    async def can_purge(relay) -> bool:  # type: ignore[no-untyped-def]
        return True

    monkeypatch.setattr(rounds, "run_round", run_round)
    monkeypatch.setattr(rounds, "can_purge", can_purge)
    return started, release


async def _pending(session, *users: User) -> list[int]:  # type: ignore[no-untyped-def]
    rows = [UsageAdvice(user_id=user.id) for user in users]
    for row in rows:
        session.add(row)
        await session.flush()
    await session.commit()
    return [row.id for row in rows]


async def test_two_generators_take_different_requests(db_session, db_engine) -> None:
    lin = await seed(db_session)
    zhou = await db_session.scalar(select(User).where(User.login_name == "zhou"))
    wu = User(login_name="wu", display_name="小吴", source="manual", status="active")
    db_session.add(wu)
    await db_session.flush()
    oldest, following, _ = await _pending(db_session, lin, zhou, wu)
    factory, now = make_session_factory(db_engine), datetime.now(UTC)
    async with uncommitted(db_engine) as first:
        # 另一个进程正在认领最早的那份：跳过它拿下一份，不停下来等。
        row = await first.get(UsageAdvice, oldest, with_for_update=True)
        row.status, row.started_at, row.attempts = "running", now, 1
        await first.flush()
        claimed, waited = await alongside(
            db_engine, first, lambda _: usage_advice._claim(factory, now)
        )
    assert waited is False and claimed is not None and claimed[0] == following
    rows = await db_session.execute(
        select(UsageAdvice.status, UsageAdvice.attempts).order_by(UsageAdvice.id)
    )
    assert [tuple(row) for row in rows] == [("running", 1), ("running", 1), ("pending", 0)]


@pytest.mark.parametrize("settled", ["running", "failed"])
async def test_a_result_arriving_as_the_request_is_taken_over_is_dropped(
    db_session, db_engine, model, settled
) -> None:
    """这一份正被重新领走、或试够次数正被记成失败：旧的那次交来的结果不算。"""
    started, release = model
    [advice_id] = await _pending(db_session, await seed(db_session))
    factory, now = make_session_factory(db_engine), datetime.now(UTC)
    started_at = now + timedelta(hours=1) if settled == "running" else now
    running = asyncio.create_task(usage_advice.run_one(factory, "https://example.com", now))
    try:
        async with uncommitted(db_engine) as first:
            await started.wait()
            # 别的进程的改动还没提交，旧的那次这时交结果。
            row = await first.get(UsageAdvice, advice_id, with_for_update=True)
            row.status, row.started_at, row.attempts = settled, started_at, 2
            await first.flush()
            release.set()
            result, waited = await alongside(db_engine, first, lambda _: running)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert waited and result is None
    row = await db_session.get(UsageAdvice, advice_id, populate_existing=True)
    assert (row.status, row.started_at, row.report) == (settled, started_at, None)
    assert await db_session.scalar(select(OutboxItem)) is None


async def test_each_finished_request_notifies_its_person_once(db_session, db_engine, model) -> None:
    """同一个人先后要两次：两次各通知一条，都做完以后不再发。"""
    user, factory = await seed(db_session), make_session_factory(db_engine)
    model[1].set()
    for _ in range(2):
        await _pending(db_session, user)
        for expected in ("done", None):
            done = await usage_advice.run_one(factory, "https://example.com", datetime.now(UTC))
            assert done == expected
    sent = list(await db_session.scalars(select(OutboxItem)))
    assert [item.target["platform_user_id"] for item in sent] == ["ou_lin", "ou_lin"]


async def test_a_page_asking_during_the_sweep_waits_for_its_result(
    db_session, db_engine, monkeypatch
) -> None:
    """巡检正在向企业微信取结果时页面也来问：等它提交，不再取第二次（结果只给一次）。"""
    wecom._fake(monkeypatch)
    held = Held(wecom._bound(), scan.Query("waiting", "init"))
    monkeypatch.setattr(scan, "query", held)
    checked = Held(None)
    checked.release.set()
    monkeypatch.setattr(verify, "verify_credentials", checked)
    user, factory = await seed(db_session), make_session_factory(db_engine)
    row = await provisions.start(db_session, CIPHER, user)
    row.next_poll_at = None
    await db_session.commit()

    async def page() -> tuple[str, str | None]:
        async with factory() as session:
            seen = await provisions.load(session, user, row.id)
            await provisions.refresh(CIPHER, seen)
            await session.commit()
            return seen.status, seen.wecom_bot_id

    counts, shown = await _overlap(
        db_engine, held, "wecom_bot_provisions", lambda: provisions.sweep(factory, CIPHER), page
    )
    assert counts["wecom_provisions_polled"] == 1 and held.calls == 1
    assert shown == ("succeeded", "aib-new")


async def test_a_secret_being_used_right_now_is_not_marked_expired(db_session, db_engine) -> None:
    """暂存刚到期的一刻员工正好建成：清理等它提交，仍记成已交付；没人用的那份照常清掉。"""
    await seed(db_session)
    bot = await db_session.scalar(select(Bot))
    past = datetime.now(UTC) - timedelta(seconds=1)

    def scanned() -> WecomBotProvision:
        return WecomBotProvision(
            id=uuid.uuid4(),
            user_id=bot.created_by,
            status="succeeded",
            wecom_bot_id="aib-demo",
            secret_enc="sealed",
            expires_at=past,
        )

    used, unused = scanned(), scanned()
    db_session.add_all([used, unused])
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        row = await first.get(WecomBotProvision, used.id, with_for_update=True)
        provisions.consume(row, bot.id)
        await first.flush()
        counts, waited = await alongside(
            db_engine, first, lambda _: provisions.sweep(make_session_factory(db_engine), CIPHER)
        )
    assert waited and counts["wecom_secrets_expired"] == 1
    for row in (used, unused):
        await db_session.refresh(row)
    assert (used.status, used.bot_id, used.error) == ("consumed", bot.id, None)
    assert (unused.status, unused.secret_enc, unused.error) == ("expired", None, "secret_expired")
