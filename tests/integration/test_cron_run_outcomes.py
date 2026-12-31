"""定时执行的结局：推到群 Webhook、取消不误报失败、触发人失去权限停不停任务、两个进程同时补记录。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core import notification_channels
from coreman.core.bus import tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    BotMember,
    CronJob,
    CronRun,
    OutboxItem,
    Task,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.scheduler.cron import recover_runs, run_tick
from coreman.runtime.scheduler.notifications import deliver_one
from coreman.runtime.worker.cron_handler import CronRunHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_cron_handler import claim
from tests.integration.test_cron_scheduler import job
from tests.integration.worker_helpers import MASTER, build_ctx

HOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=synthetic-job-key"


async def _all(session: AsyncSession, model):  # type: ignore[no-untyped-def]
    rows = await session.scalars(select(model).execution_options(populate_existing=True))
    return list(rows)


# ---- 结果推到群 Webhook ------------------------------------------------------------------


@pytest.mark.parametrize("errcode", [0, 93000])
async def test_result_reaches_the_group_webhook(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, errcode: int
) -> None:
    cipher = Cipher(MASTER)
    requests: list[httpx.Request] = []
    destinations: list[tuple[object, ...]] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"errcode": errcode, "errmsg": "synthetic-job-key"})

    def transport(host: str, port: int, *, scheme: str) -> httpx.MockTransport:
        destinations.append((scheme, host, port))
        return httpx.MockTransport(answer)

    monkeypatch.setattr(notification_channels, "RegisteredTransport", transport)
    now = datetime.now(UTC)
    await job(
        db_session,
        now,
        notify_webhook=True,
        notify_webhook_url_enc=cipher.encrypt(HOOK, "notifications.webhook_url"),
    )
    factory = make_session_factory(db_engine)
    await run_tick(factory, now)
    task = await claim(db_session)
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)

    # 执行收尾只入队，由看护进程的通知循环发出去。
    assert requests == []
    assert await deliver_one(factory, cipher)
    [request] = requests
    assert request.method == "POST" and str(request.url) == HOOK
    assert destinations == [("https", "qyapi.weixin.qq.com", 443)]
    sent = json.loads(request.content)
    assert sent["msgtype"] == "markdown_v2"
    [run] = await _all(db_session, CronRun)
    assert run.status == "success"
    assert sent["markdown_v2"]["content"].startswith("**日报**") and run.reply
    assert run.reply in sent["markdown_v2"]["content"]
    [item] = await _all(db_session, OutboxItem)
    assert run.delivery["outbox_ids"] == [item.id]
    if errcode == 0:
        assert item.status == "sent" and item.last_error is None
    else:
        # 被拒的留着重试，记下错误码；平台回的原文可能带密钥，不落库。
        assert item.status == "pending" and item.attempts == 1
        assert item.last_error == "企微群通知被拒绝（错误码 93000）"


# ---- 取消的执行 --------------------------------------------------------------------------


@pytest.mark.parametrize("when", ["before_start", "while_running"])
async def test_cancelled_run_is_not_announced_as_a_failure(
    db_engine: AsyncEngine, db_session: AsyncSession, when: str
) -> None:
    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    # 逐段吐字的间隔放得很长：不取消就跑不完。
    fake = FakeRelay("slow", chunk_delay=60)
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    if when == "before_start":
        await tasks.request_cancel(db_session, task.id, "cron_cancelled")
        await db_session.commit()
        await CronRunHandler().run(ctx)
    else:
        running = asyncio.create_task(CronRunHandler().run(ctx))
        for _ in range(1000):
            if fake.requests:
                break
            await asyncio.sleep(0.01)
        assert fake.requests
        ctx.request_cancel("cron_cancelled")
        await asyncio.wait_for(running, 10)
    [run] = await _all(db_session, CronRun)
    assert (run.status, run.error_message) == ("failed", "cancelled")
    assert run.finished_at is not None and run.delivery == {}
    await db_session.refresh(task)
    await db_session.refresh(row)
    assert task.status == "cancelled" and row.running_task_id is None and row.enabled
    # 自己取消的，群里不该收到「执行失败」。
    assert await _all(db_session, OutboxItem) == []


@pytest.mark.parametrize("status", ["cancelled", "failed"])
async def test_recovery_announces_lost_runs_but_not_cancelled_ones(
    db_engine: AsyncEngine, db_session: AsyncSession, status: str
) -> None:
    """任务已经结束、执行记录没关：补上记录；只有不是取消的才告诉接收人。"""
    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    factory = make_session_factory(db_engine)
    await run_tick(factory, now)
    task = await claim(db_session)
    await tasks.finish(db_session, task.id, status=status, error_code="left_behind")
    await db_session.commit()
    assert await recover_runs(factory, now, Cipher(MASTER)) == 1
    [run] = await _all(db_session, CronRun)
    assert (run.status, run.error_message, run.finished_at) == ("failed", "left_behind", now)
    await db_session.refresh(row)
    assert row.running_task_id is None and row.enabled
    pushed = [item.payload["markdown"] for item in await _all(db_session, OutboxItem)]
    lost = msg("cron_failed", name="日报", bot="销售", reason=msg("cron_worker_lost"))
    lost += msg("cron_failed_first")
    assert pushed == ([] if status == "cancelled" else [lost])


# ---- 触发人失去权限 ----------------------------------------------------------------------


async def _member(session: AsyncSession, bot_id, name: str) -> User:  # type: ignore[no-untyped-def]
    user = User(login_name=name, display_name=name)
    session.add(user)
    await session.flush()
    session.add_all(
        [
            BotMember(bot_id=bot_id, user_id=user.id),
            UserIdentity(user_id=user.id, platform="wecom", platform_user_id=name),
        ]
    )
    await session.commit()
    return user


async def _drop(session: AsyncSession, model, user: User) -> None:  # type: ignore[no-untyped-def]
    await session.execute(model.__table__.delete().where(model.user_id == user.id))


async def test_run_now_by_someone_who_lost_access_leaves_the_job_on(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    due = now + timedelta(hours=1)
    row = await job(db_session, due)
    clicker = await _member(db_session, row.bot_id, "clicker")
    row.force_run_at, row.force_run_by = now, clicker.id
    # 点完立即运行、还没轮到触发，就被移出了管理员。
    await _drop(db_session, BotMember, clicker)
    await db_session.commit()
    factory = make_session_factory(db_engine)
    await run_tick(factory, now)
    assert await _all(db_session, Task) == []
    await db_session.refresh(row)
    assert (row.force_run_at, row.force_run_by, row.last_status) == (None, None, "skipped")
    assert row.enabled and row.next_run_at == due

    # 创建者自己的周期照常：下次到点以创建者的身份跑。
    assert await run_tick(factory, due) == 1
    [task] = await _all(db_session, Task)
    assert task.user_id == row.created_by


@pytest.mark.parametrize(
    "change", ["creator_disabled", "creator_removed", "creator_unbound", "bot_disabled"]
)
async def test_recurring_job_is_switched_off_once_nobody_may_run_it(
    db_engine: AsyncEngine, db_session: AsyncSession, change: str
) -> None:
    now = datetime.now(UTC)
    row = await job(db_session, now)
    creator = await _member(db_session, row.bot_id, "job-creator")
    row.created_by = creator.id
    await db_session.commit()
    factory = make_session_factory(db_engine)
    # 一切正常时照常触发，任务归创建者。
    assert await run_tick(factory, now) == 1
    [task] = await _all(db_session, Task)
    assert task.user_id == creator.id
    await tasks.finish(db_session, task.id, status="failed", error_code="x")
    await db_session.commit()
    await recover_runs(factory, now, Cipher(MASTER))

    if change == "creator_disabled":
        creator.status = "disabled"
    elif change == "creator_removed":
        await _drop(db_session, BotMember, creator)
    elif change == "creator_unbound":
        await _drop(db_session, UserIdentity, creator)
    else:
        bot = await db_session.get(Bot, row.bot_id)
        assert bot is not None
        bot.enabled = False
    await db_session.commit()
    await db_session.refresh(row)
    assert row.enabled and row.next_run_at is not None
    await run_tick(factory, row.next_run_at)
    assert len(await _all(db_session, Task)) == 1
    await db_session.refresh(row)
    assert not row.enabled and row.last_status == "skipped"


# ---- 两个进程同时补记录 ------------------------------------------------------------------


async def test_two_schedulers_recover_the_same_lost_run_only_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    await job(db_session, now, target_chats=["test-group"])
    factory, cipher = make_session_factory(db_engine), Cipher(MASTER)
    await run_tick(factory, now)
    task = await claim(db_session)
    await tasks.finish(db_session, task.id, status="failed", error_code="worker_lost")
    await db_session.commit()
    handled, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def paused() -> AsyncIterator[AsyncSession]:
        """第一个进程停在「都写好了、还没提交」。"""
        async with factory() as session:
            commit = session.commit

            async def held() -> None:
                await session.flush()
                handled.set()
                await release.wait()
                await commit()

            session.commit = held  # type: ignore[method-assign]
            yield session

    first = asyncio.create_task(recover_runs(paused, now, cipher))  # type: ignore[arg-type]
    try:
        async with asyncio.timeout(10):
            await handled.wait()
        # 另一个进程这时来补：那一条有人在处理，让开，不等也不报错。
        async with asyncio.timeout(5):
            assert await recover_runs(factory, now, cipher) == 0
    finally:
        release.set()
        recovered = await first
    assert recovered == 1
    assert await recover_runs(factory, now, cipher) == 0
    [run] = await _all(db_session, CronRun)
    assert run.status == "failed" and run.error_message == "worker_lost"
    [notice] = await _all(db_session, OutboxItem)
    assert run.delivery["outbox_ids"] == [notice.id]
    [row] = await _all(db_session, CronJob)
    assert row.running_task_id is None and row.enabled
