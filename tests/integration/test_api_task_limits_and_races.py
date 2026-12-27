"""API 任务的名额和重复：同时到达的请求只建一条、挤不破上限；撞额度后多久重试、等多久放弃；
群别名改名与被别的群占用。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.api_tasks import aliases, groups, quota, service, tokens
from coreman.core.api_tasks.tokens import TokenError
from coreman.core.bus import tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    ApiClient,
    ApiClientGroupRoute,
    ApiTask,
    Bot,
    BotConversationAlias,
    ChatLog,
    OutboxItem,
    PersonalAccessToken,
    RelayServer,
    Task,
    TaskStream,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.relay.quota import Quota, QuotaWindow, save_quota
from coreman.core.timeutils import utcnow
from tests.fakes.fake_relay import FakeRelay
from tests.integration import test_api_task_client_groups as group_client
from tests.integration import test_api_task_clients as member_client
from tests.integration import test_api_tasks as by_token
from tests.integration.test_api_tasks import _claim, _run, _trigger_sent
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import MASTER

Act = Callable[[AsyncSession], Awaitable[Any]]


async def _overlap(engine: AsyncEngine, first: Act, second: Act) -> tuple[Any, Any]:
    """两个请求撞在一起：第一个已经写进自己的事务、还没提交时第二个到。

    等第二个卡在第一个后面（没有锁的话它会直接做完）再提交第一个；返回两边的结果，
    第二个被拒绝时是那个异常。
    """
    factory = make_session_factory(engine)
    async with factory() as early, factory() as late, factory() as observer:
        done = await first(early)
        pid = await late.scalar(text("SELECT pg_backend_pid()"))

        async def run() -> Any:
            result = await second(late)
            await late.commit()
            return result

        running = asyncio.create_task(run())
        try:
            async with asyncio.timeout(10):
                while not running.done():
                    if await observer.scalar(
                        text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": pid}
                    ):
                        break
                await early.commit()
                await asyncio.wait({running})
        finally:
            running.cancel()
            (result,) = await asyncio.gather(running, return_exceptions=True)
    return done, result


async def _count(session: AsyncSession, model: Any) -> int:
    return int(await session.scalar(select(func.count()).select_from(model)) or 0)


def _refused(result: Any) -> tuple[int, str]:
    assert isinstance(result, TokenError), result
    return result.status, result.message


# ---- 业务系统代员工发起 ----


def _for_member(**kw: Any) -> Act:
    async def act(session: AsyncSession) -> Any:
        client = await session.get(ApiClient, "intake")
        args = {"subject": "alice", "bot_key": "sales_bot", "prompt": "识别截图", **kw}
        return await service.create_for_client(
            session, client=client, **{"request_id": None, **args}
        )

    return act


async def test_two_identical_requests_at_once_make_one_task(db_engine, db_session):
    """业务系统超时重发又没带 request_id：静默任务的写操作不用人确认，建两条就会写两遍。"""
    await member_client._setup(db_session)
    (first, created), (again, created_again) = await _overlap(
        db_engine, _for_member(), _for_member()
    )
    assert created and not created_again and again.id == first.id
    assert await _count(db_session, ApiTask) == await _count(db_session, Task) == 1
    # 私聊里也只说一次「在某系统里发起」。
    assert await _count(db_session, OutboxItem) == 1


async def test_two_requests_at_once_cannot_exceed_the_members_limit(
    db_engine, db_session, monkeypatch
):
    _, _, client = await member_client._setup(db_session)
    monkeypatch.setattr(service, "MAX_OPEN_PER_CLIENT_USER", 2)
    await member_client._create(db_session, client, prompt="第一件")
    (_, created), refused = await _overlap(
        db_engine, _for_member(prompt="第二件"), _for_member(prompt="第三件")
    )
    assert created
    status, why = _refused(refused)
    assert status == 429 and "2 个任务未结束" in why
    assert await _count(db_session, ApiTask) == 2


async def test_a_request_id_reused_at_once_for_other_content_is_a_conflict(db_engine, db_session):
    await member_client._setup(db_session)
    (_, created), refused = await _overlap(
        db_engine,
        _for_member(request_id="form-1"),
        _for_member(request_id="form-1", prompt="别的事"),
    )
    assert created and _refused(refused) == (409, "request_id 已用于内容不同的任务")
    assert await _count(db_session, ApiTask) == 1


# ---- 业务系统在群里发起 ----


def _in_group(app_key: str = "monitor", **kw: Any) -> Act:
    async def act(session: AsyncSession) -> Any:
        client = await session.get(ApiClient, app_key)
        args = {"subject": None, "bot_key": "sales_bot", "prompt": "订单服务 5xx 升高", **kw}
        return await service.create_for_client(
            session, client=client, **{"request_id": None, **args}
        )

    return act


async def test_two_identical_alerts_at_once_make_one_group_task(db_engine, db_session):
    await group_client._setup(db_session)
    (first, created), (again, created_again) = await _overlap(db_engine, _in_group(), _in_group())
    assert created and not created_again and again.id == first.id
    assert await _count(db_session, ApiTask) == await _count(db_session, OutboxItem) == 1


async def test_two_systems_at_once_cannot_overfill_the_groups_queue(
    db_engine, db_session, monkeypatch
):
    """排队名额按群算，跨业务系统：各锁各的调用方不够。"""
    bot, svc, monitor = await group_client._setup(db_session)
    db_session.add(
        ApiClient(
            app_key="other",
            name="别的系统",
            scopes=["tasks"],
            bot_ids=[bot.id],
            secret_enc=monitor.secret_enc,
        )
    )
    await db_session.flush()
    db_session.add(
        ApiClientGroupRoute(
            client_key="other", bot_id=bot.id, chat_id=group_client.GROUP, service_user_id=svc.id
        )
    )
    await db_session.commit()
    monkeypatch.setattr(groups, "QUEUE_MAX", 1)
    (_, created), refused = await _overlap(db_engine, _in_group(), _in_group("other"))
    assert created and _refused(refused)[0] == 429 and refused.error == groups.QUEUE_FULL
    assert await _count(db_session, ApiTask) == 1


async def test_a_request_id_used_at_once_in_two_groups_is_a_conflict(db_engine, db_session):
    """两个群各排各的队，同一个 request_id 仍然只能指一件事。"""
    bot, svc, _ = await group_client._setup(db_session)
    db_session.add(
        ApiClientGroupRoute(
            client_key="monitor", bot_id=bot.id, chat_id="oc_orders", service_user_id=svc.id
        )
    )
    await db_session.commit()
    (first, created), refused = await _overlap(
        db_engine,
        _in_group(chat_id=group_client.GROUP, request_id="alert-1"),
        _in_group(chat_id="oc_orders", request_id="alert-1"),
    )
    assert created and _refused(refused) == (409, "request_id 已用于内容不同的任务")
    assert list(await db_session.scalars(select(ApiTask.chat_id))) == [first.chat_id]


# ---- 个人令牌 ----


def _by_token(**kw: Any) -> Act:
    async def act(session: AsyncSession) -> Any:
        token = await session.scalar(select(PersonalAccessToken))
        assert token is not None
        return await service.create(
            session,
            token=token,
            user=await session.get(User, token.user_id),
            bot_key="sales_bot",
            conversation={},
            cipher=Cipher(MASTER),
            **{"prompt": "整理今天的告警", "request_id": None, **kw},
        )

    return act


@pytest.mark.parametrize("waiting", [0, service.MAX_OPEN_PER_TOKEN - 1])
async def test_a_retry_at_once_gets_the_same_task_back(db_engine, db_session, waiting):
    """重试拿回原来那条；它刚好占掉最后一个名额时，也不能给重试回「名额已满」。"""
    _, owner, minted = await by_token._setup(db_session)
    for i in range(waiting):
        await by_token._create(db_session, minted, owner, prompt=f"第 {i} 件")
    (first, created), again = await _overlap(
        db_engine, _by_token(request_id="r-1"), _by_token(request_id="r-1")
    )
    assert not isinstance(again, Exception), again
    assert created and (again[0].id, again[1]) == (first.id, False)
    assert await _count(db_session, ApiTask) == waiting + 1
    assert await _count(db_session, Task) == await _count(db_session, OutboxItem) == waiting + 1


async def test_two_requests_at_once_cannot_exceed_the_tokens_limit(db_engine, db_session):
    _, owner, minted = await by_token._setup(db_session)
    for i in range(service.MAX_OPEN_PER_TOKEN - 1):
        await by_token._create(db_session, minted, owner, prompt=f"第 {i} 件")
    (_, created), refused = await _overlap(
        db_engine, _by_token(prompt="最后一个名额"), _by_token(prompt="多出来的")
    )
    assert created
    status, why = _refused(refused)
    assert status == 429 and "5 个任务未结束" in why
    assert await _count(db_session, ApiTask) == service.MAX_OPEN_PER_TOKEN


async def test_two_tokens_created_at_once_cannot_exceed_the_limit(
    db_engine, db_session, monkeypatch
):
    bot, owner, _ = await by_token._setup(db_session)
    monkeypatch.setattr(tokens, "MAX_PER_USER", 2)

    def mint(name: str) -> Act:
        async def act(session: AsyncSession) -> Any:
            user = await session.get(User, owner.id)
            assert user is not None
            return await tokens.mint(session, user, name=name, bot_ids=[bot.id], days=30)

        return act

    minted, refused = await _overlap(db_engine, mint("第二枚"), mint("第三枚"))
    assert minted.row.name == "第二枚"
    status, why = _refused(refused)
    assert status == 409 and "最多 2 枚" in why
    assert set(await db_session.scalars(select(PersonalAccessToken.name))) == {"脚本", "第二枚"}


# ---- 撞额度之后 ----


async def _hit_the_limit(db_engine, db_session, *, waiting_since=None, relay=None):  # type: ignore[no-untyped-def]
    """跑到一半撞上额度，返回 (任务行, 撞上的那一轮)。"""
    _, _, client = await member_client._setup(db_session)
    row, _ = await member_client._create(db_session, client)
    await _trigger_sent(db_session, row)
    stored = await db_session.get(ApiTask, row.id)
    stored.quota_waiting_since = waiting_since
    await db_session.commit()
    first = await _claim(db_session)
    await _run(db_engine, first, relay or FakeRelay("rate_limit"))
    return await db_session.get(ApiTask, row.id, populate_existing=True), first


async def test_unknown_reset_time_is_retried_half_an_hour_later(db_engine, db_session):
    before = utcnow()
    row, first = await _hit_the_limit(db_engine, db_session)
    after = utcnow()
    retry = await tasks.get(db_session, row.task_id)
    assert retry.id != first.id and retry.status == "queued"
    half_an_hour = timedelta(minutes=30)
    assert before + half_an_hour <= retry.run_after <= after + half_an_hour
    assert row.resume_at == retry.run_after
    # 从这时起算等了多久。
    assert before <= row.quota_waiting_since <= after


class ReportedMidTurn(FakeRelay):
    """这一轮还在跑的时候，节点定时上报了额度：哪些窗口已用完、什么时候恢复。"""

    def __init__(self, engine: AsyncEngine, **resets: datetime) -> None:
        super().__init__("rate_limit")
        self.factory = make_session_factory(engine)
        windows = {k: QuotaWindow(used_percentage=100, resets_at=at) for k, at in resets.items()}
        self.quota = Quota(source="probe", **windows)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        async with self.factory() as session:
            relay_id = await session.scalar(select(RelayServer.id))
            assert relay_id is not None
            assert await save_quota(session, relay_id, self.quota)
            await session.commit()
        return await super()._handle(request)


@pytest.mark.parametrize(
    "hours",
    [{"five_hour": 3}, {"seven_day": 50}, {"five_hour": 3, "seven_day": 50}],
    ids=["five_hour", "seven_day", "both"],
)
async def test_known_reset_time_is_waited_for(db_engine, db_session, hours):
    """平台知道什么时候恢复就按那个时间排，不去白试；两个窗口都用完就等晚的那个。"""
    now = utcnow().replace(microsecond=0)
    resets = {window: now + timedelta(hours=h) for window, h in hours.items()}
    relay = ReportedMidTurn(db_engine, **resets)
    row, _ = await _hit_the_limit(db_engine, db_session, relay=relay)
    retry = await tasks.get(db_session, row.task_id)
    assert retry.status == "queued"
    assert retry.run_after == row.resume_at == max(resets.values())


@pytest.mark.parametrize(("days", "given_up"), [(8, True), (6, False)])
async def test_hitting_the_limit_again_after_a_week_gives_up(db_engine, db_session, days, given_up):
    """拿不到重置时间时，开跑前判断不了等了多久：只有这里会放弃，否则每半小时白跑一次。"""
    since = utcnow() - timedelta(days=days)
    row, first = await _hit_the_limit(db_engine, db_session, waiting_since=since)
    # 一直从第一次等额度那刻算起，重排不重新计时。
    assert row.quota_waiting_since == since
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == first.id))
    view = await service.view(db_session, row)
    if given_up:
        assert row.task_id == first.id and await _count(db_session, Task) == 1
        assert view["status"] == "failed" and view["resume_at"] is None
        assert quota.EXPIRED_MESSAGE in log.response_content
        assert "已排队" not in log.response_content
    else:
        assert row.task_id != first.id and view["status"] == "waiting_quota"
        assert "已排队" in log.response_content and "没有执行" not in log.response_content


# ---- 群别名 ----


async def _say(db_engine, session, bot, said, *, chat_id, sender="zs"):  # type: ignore[no-untyped-def]
    task = await chat_task(session, bot, said, sender=sender, chat_type="group", chat_id=chat_id)
    await _run(db_engine, task)
    return await session.scalar(select(TaskStream.final_text).where(TaskStream.task_id == task.id))


async def _names(session: AsyncSession) -> list[tuple[str, str, Any]]:
    rows = await session.execute(
        select(
            BotConversationAlias.chat_id,
            BotConversationAlias.alias,
            BotConversationAlias.created_by,
        ).order_by(BotConversationAlias.chat_id)
    )
    return [(chat, alias, who) for chat, alias, who in rows]


async def test_binding_again_renames_the_group(db_engine, db_session):
    bot, owner, _ = await by_token._setup(db_session)
    colleague = User(login_name="ls", display_name="李四", email="ls@example.test")
    db_session.add(colleague)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=colleague.id, platform="feishu", platform_user_id="ls"))
    await db_session.commit()
    await _say(db_engine, db_session, bot, "/api 绑定 订单", chat_id="oc_g")
    assert await _names(db_session) == [("oc_g", "订单", owner.id)]
    renamed = await _say(
        db_engine, db_session, bot, "/api 绑定 订单异常", chat_id="oc_g", sender="ls"
    )
    assert "已绑定" in renamed and "「订单异常」" in renamed
    # 旧名字不再指向这个群，记的是最后改名的人。
    assert await _names(db_session) == [("oc_g", "订单异常", colleague.id)]
    # 原样再绑一次不算被占用。
    assert "已绑定" in await _say(
        db_engine, db_session, bot, "/api 绑定 订单异常", chat_id="oc_g", sender="ls"
    )
    # 旧名字空出来了，别的群可以用。
    assert "已绑定" in await _say(db_engine, db_session, bot, "/api 绑定 订单", chat_id="oc_h")
    # 改成别的群正在用的名字：拒绝，自己原来的名字还在。
    taken = await _say(db_engine, db_session, bot, "/api 绑定 订单异常", chat_id="oc_h")
    assert taken == "别名「订单异常」已被另一个群使用，请换一个"
    assert await _names(db_session) == [
        ("oc_g", "订单异常", colleague.id),
        ("oc_h", "订单", owner.id),
    ]


async def test_two_bots_in_one_group_keep_their_own_names(db_engine, db_session):
    """别名按 AI 员工各算各的：同群的另一个可以用同一个名字，它改名也不动别人的。"""
    row, owner, _ = await by_token._setup(db_session)
    first = await db_session.get(Bot, row.id)
    second = Bot(
        bot_key="stock_bot",
        platform="feishu",
        name="库存",
        created_by=first.created_by,
        relay_server_id=first.relay_server_id,
        model=first.model,
        working_dir="/data/skills/stock_bot",
        credentials_enc=first.credentials_enc,
        env_vars_enc=first.env_vars_enc,
        api_access=True,
    )
    db_session.add(second)
    await db_session.commit()

    for bot, chat_id in ((first, "oc_g"), (second, "oc_h")):
        said = await _say(db_engine, db_session, bot, "/api 绑定 订单", chat_id=chat_id)
        assert "已绑定" in said, said
    # 第二个在第一个的群里还没有名字：绑的是它自己的，不是把第一个的改掉。
    assert "已绑定" in await _say(db_engine, db_session, second, "/api 绑定 库存", chat_id="oc_g")
    bound = await db_session.execute(
        select(BotConversationAlias.bot_id, BotConversationAlias.alias).where(
            BotConversationAlias.chat_id == "oc_g"
        )
    )
    assert {tuple(r) for r in bound} == {(first.id, "订单"), (second.id, "库存")}


@pytest.mark.parametrize("had", [None, "旧名"])
async def test_two_groups_taking_one_name_at_once(db_engine, db_session, had):
    """同时绑同一个名字：后到的那个群得到「已被占用」，自己原来的名字不丢。"""
    bot, owner, _ = await by_token._setup(db_session)
    if had is not None:
        db_session.add(BotConversationAlias(bot_id=bot.id, alias=had, chat_id="oc_h"))
        await db_session.commit()

    def bind(chat_id: str) -> Act:
        return lambda session: aliases.bind(session, bot.id, chat_id, "值班", owner.id)

    first, second = await _overlap(db_engine, bind("oc_g"), bind("oc_h"))
    assert first is None and second == "别名「值班」已被另一个群使用，请换一个"
    kept = [("oc_h", had, None)] if had is not None else []
    assert await _names(db_session) == [("oc_g", "值班", owner.id), *kept]
