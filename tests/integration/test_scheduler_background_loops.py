"""调度器自己跑起来时，求助巡检和审批对账这两条循环真的在干活；不是主实例、没配 Tower 就不动。

每一步的规则由各自的用例核对。这里从启动整个调度器开始看：循环没挂上、传错参数、忘了提交，
都只会留一行日志，服务看起来一切正常。
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest
import respx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.bus.notify import asyncpg_dsn
from coreman.core.bus.tasks import NewTask
from coreman.core.config import reset_settings_cache
from coreman.core.db.models import ApiClient, Escalation, PlatformApp, User, UserIdentity
from coreman.core.db.models.cloud_proxy import CloudPendingApproval
from coreman.core.db.session import make_session_factory
from coreman.core.escalations import service as escalations
from coreman.runtime.scheduler.service import LOCK_SQL, SchedulerService
from tests.api.test_tower_callback import pending_chat
from tests.integration.worker_helpers import seed_bot

pytestmark = pytest.mark.usefixtures("runtime_settings")

TOWER = "https://tower.example.com"
KEY = "sender-key-for-tests"
WECOM = "https://qyapi.weixin.qq.com/cgi-bin"


class Scheduler(SchedulerService):
    """要看的循环（和替它们发通知的那条）不等满一个周期；记下各转了几圈、本来要歇多久。"""

    WATCHED = ("scheduler-escalations", "scheduler-tower-reconcile", "scheduler-notifications")

    def __init__(self) -> None:
        super().__init__(port=0, tick_seconds=0.5, leader_retry_seconds=0.1)
        self.rounds: Counter[str] = Counter()
        self.pauses: dict[str, float] = {}

    async def _sleep(self, seconds: float) -> None:
        current = asyncio.current_task()
        name = current.get_name() if current else ""
        if name in self.WATCHED:
            self.rounds[name] += 1
            self.pauses[name] = seconds
            seconds = 0.05
        await super()._sleep(seconds)


@asynccontextmanager
async def running() -> AsyncIterator[Scheduler]:
    svc = Scheduler()
    runner = asyncio.create_task(svc.run())
    try:
        yield svc
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(runner, 10)


async def until(what: Callable[[], Awaitable[bool]]) -> None:
    for _ in range(200):
        if await what():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("一直没等到")


async def rounds_after_now(svc: Scheduler, name: str, count: int = 3) -> None:
    """从现在起又完整转了几圈：这期间没做的，就是不会做。"""
    start = svc.rounds[name]

    async def enough() -> bool:
        return svc.rounds[name] >= start + count

    await until(enough)


@asynccontextmanager
async def another_leader(engine: AsyncEngine) -> AsyncIterator[None]:
    """另一个调度器正握着主实例的锁。"""
    url = engine.url.render_as_string(hide_password=False)
    conn = await asyncpg.connect(asyncpg_dsn(url))
    try:
        assert await conn.fetchval(LOCK_SQL)
        yield
    finally:
        await conn.close()


# ---- 求助 --------------------------------------------------------------------


async def _asked(session: AsyncSession, *questions: str) -> list[Escalation]:
    """同一位同事先后被问了几件事：第一件正在等他，其余排队。"""
    bot, _, cipher = await seed_bot(session)
    person = User(login_name="recipient", display_name="接收人")
    session.add(person)
    await session.flush()
    session.add_all(
        [
            UserIdentity(user_id=person.id, platform="wecom", platform_user_id="recipient"),
            ApiClient(app_key="esc", name="Caller", scopes=["escalations"], secret_enc="unused"),
        ]
    )
    app = PlatformApp(
        platform="wecom",
        name="Notify",
        capabilities=["notify", "callback"],
        corp_id="ww-loops",
        app_id="1000001",
        secret_enc=cipher.encrypt("unused", "platform_apps.secret_enc"),
    )
    session.add(app)
    await session.flush()
    rows = []
    for question in questions:
        rows += await escalations.create(
            session,
            client_key="esc",
            bot=bot,
            sender=None,
            recipients=[person],
            app=app,
            question=question,
            request_id=None,
            now=datetime.now(UTC),
        )
    await session.commit()
    return rows


async def _lost_attachment(session: AsyncSession, row: Escalation) -> None:
    """同事回了一个附件，下载它的任务已经没了。"""
    task = await tasks.enqueue(
        session,
        NewTask(
            bot_id=row.bot_id,
            kind="escalation_media",
            payload={"escalation_id": row.escalation_id, "message_id": "m1"},
        ),
    )
    assert task is not None
    await tasks.finish(session, task.id, status="failed", error_code="worker_lost")
    row.replies = [
        {
            "content": "[file]",
            "replied_at": datetime.now(UTC).isoformat(),
            "round": 0,
            "message_id": "m1",
            "media": {"type": "file", "status": "pending"},
        }
    ]
    row.status = "replied"
    await session.commit()


async def test_the_escalation_loop_moves_the_queue_and_gives_up_on_lost_attachments(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    received: list[str] = []

    def send(request: httpx.Request) -> httpx.Response:
        received.append(json.loads(request.content)["text"]["content"])
        return httpx.Response(200, json={"errcode": 0})

    first, second = await _asked(db_session, "第一件事", "第二件事")
    factory = make_session_factory(db_engine)

    async def shown(row: Escalation) -> Escalation:
        async with factory() as session:
            found = await session.get(Escalation, row.id)
            assert found is not None
            return found

    async def first_expired() -> bool:
        return (await shown(first)).status == "expired" and len(received) == 3

    async def attachment_settled() -> bool:
        replies = (await shown(second)).replies
        return bool(replies) and replies[0]["media"]["status"] == "failed"

    with respx.mock(assert_all_called=False) as api:
        token = {"errcode": 0, "access_token": "t", "expires_in": 7200}
        api.get(f"{WECOM}/gettoken").mock(return_value=httpx.Response(200, json=token))
        api.post(f"{WECOM}/message/send").mock(side_effect=send)
        async with running() as svc:

            async def asked() -> bool:
                return svc.is_leader and len(received) == 1

            await until(asked)
            assert "第一件事" in received[0]
            # 问的那个 AI 进程没了，再也没来查过。
            await db_session.execute(
                update(Escalation)
                .where(Escalation.id == first.id)
                .values(last_polled_at=datetime.now(UTC) - timedelta(seconds=301))
            )
            await db_session.commit()
            await until(first_expired)
            assert "这条求助已结束" in received[1] and "第二件事" in received[2]
            await db_session.refresh(second)
            await _lost_attachment(db_session, second)
            await until(attachment_settled)
    assert svc.pauses["scheduler-escalations"] == 30


async def test_a_standby_scheduler_leaves_escalations_alone(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    [row] = await _asked(db_session, "第一件事")
    row.last_polled_at = datetime.now(UTC) - timedelta(seconds=301)
    await db_session.commit()
    async with another_leader(db_engine), running() as svc:
        await rounds_after_now(svc, "scheduler-escalations")
        assert not svc.is_leader
    await db_session.refresh(row)
    assert row.status == "pending"


# ---- 审批对账 ----------------------------------------------------------------


@pytest.fixture
def tower(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    def configure(*, key: str | None = KEY) -> None:
        monkeypatch.setenv("TOWER_URL", TOWER)
        if key is None:
            monkeypatch.delenv("TOWER_SENDER_KEY", raising=False)
        else:
            monkeypatch.setenv("TOWER_SENDER_KEY", key)
        reset_settings_cache()

    return configure


def _approvals(api: Any, *, failures: int = 0) -> Any:
    """Tower 那边已经批了，只是回调没送到；头 `failures` 次连不上。"""
    item = {
        "approval_id": "apv-1",
        "external_id": "cm-1-aa",
        "status": "approved",
        "reason": "好",
        "decided_at": "2026-10-16T10:00:00Z",
    }
    page = {"items": [item], "next_cursor": "c1"}
    refused = iter([httpx.ConnectError("connection refused")] * failures)

    def answer(request: httpx.Request) -> httpx.Response:
        for error in refused:
            raise error
        return httpx.Response(200, json=page)

    return api.get(f"{TOWER}/v1/approvals").mock(side_effect=answer)


async def test_the_reconcile_loop_picks_up_a_decision_whose_callback_was_lost(
    db_engine: AsyncEngine, db_session: AsyncSession, tower: Callable[..., None]
) -> None:
    tower()
    await pending_chat(db_session)
    factory = make_session_factory(db_engine)

    async def approved() -> bool:
        async with factory() as session:
            row = await session.get(CloudPendingApproval, "cm-1-aa")
            return row is not None and row.status == "approved" and row.resume_task_id is not None

    with respx.mock(assert_all_called=False) as api:
        # 第一轮碰上 Tower 连不上，下一轮照样再试。
        route = _approvals(api, failures=1)
        async with running() as svc:
            await until(approved)
        assert route.calls[0].request.headers["X-API-Key"] == KEY
    assert svc.pauses["scheduler-tower-reconcile"] == 300


@pytest.mark.parametrize("why", ["standby", "no_key"])
async def test_the_reconcile_loop_does_not_call_tower_when_it_should_not(
    db_engine: AsyncEngine, db_session: AsyncSession, tower: Callable[..., None], why: str
) -> None:
    tower(key=None if why == "no_key" else KEY)
    await pending_chat(db_session)
    with respx.mock(assert_all_called=False) as api:
        route = _approvals(api)
        if why == "standby":
            async with another_leader(db_engine), running() as svc:
                await rounds_after_now(svc, "scheduler-tower-reconcile")
                assert not svc.is_leader
        else:
            async with running() as svc:

                async def leading() -> bool:
                    return svc.is_leader

                await until(leading)
                await rounds_after_now(svc, "scheduler-tower-reconcile")
        assert not route.called
    row = await db_session.scalar(
        select(CloudPendingApproval).execution_options(populate_existing=True)
    )
    assert row is not None and row.status == "pending"
