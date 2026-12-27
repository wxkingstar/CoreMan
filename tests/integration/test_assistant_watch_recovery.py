"""盯消息在异常情形下的收场：身份失效就不读，飞书变慢留到下一轮，连续失败越等越久，
进度读不出来重新起步，数据库断开只推后这一位，改回托管全部不补中间那段。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from coreman.core.assistants import settings, watch
from coreman.core.db.models import FeishuPersonalGrant, User, UserIdentity
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.integration.assistant_helpers import raw
from tests.integration.test_assistant_undecryptable import _corrupt
from tests.integration.watch_helpers import (
    Hit,
    Watched,
    assistant,
    inbox_rows,
    install,
    ms,
    primed,
    tick,
    tokens,
    watch_row,
)

pytestmark = pytest.mark.usefixtures("assistant_master")
LI = {"chat_id": "oc_li", "chat_mode": "p2p"}
TEAM = {"chat_id": "oc_team", "name": "项目群", "chat_mode": "group"}


def base_time() -> datetime:
    return utcnow().replace(microsecond=0)


def after(base: datetime, seconds: float) -> datetime:
    return base + timedelta(seconds=seconds)


async def boxed(session: AsyncSession, who: Watched) -> list[str]:
    return [str(row.message_id) for row in await inbox_rows(session, who)]


async def _account_disabled(session: AsyncSession, who: Watched) -> None:
    await session.execute(update(User).where(User.id == who.owner.id).values(status="disabled"))


async def _bootstrap_account(session: AsyncSession, who: Watched) -> None:
    await session.execute(update(User).where(User.id == who.owner.id).values(source="bootstrap"))


async def _identity_unbound(session: AsyncSession, who: Watched) -> None:
    await session.execute(delete(UserIdentity).where(UserIdentity.user_id == who.owner.id))


async def _identity_rebound(session: AsyncSession, who: Watched) -> None:
    await session.execute(
        update(UserIdentity)
        .where(UserIdentity.user_id == who.owner.id)
        .values(platform_user_id="pid_someone_else")
    )


async def _identity_taken_over(session: AsyncSession, who: Watched) -> None:
    """同一个飞书账号改绑到了平台里的另一个人名下。"""
    other = User(login_name="watch-other", display_name="李四", source="sync")
    session.add(other)
    await session.flush()
    await session.execute(
        update(UserIdentity).where(UserIdentity.user_id == who.owner.id).values(user_id=other.id)
    )


async def _identity_on_another_platform(session: AsyncSession, who: Watched) -> None:
    """只剩别的平台上恰好同号的身份。"""
    await session.execute(
        update(UserIdentity).where(UserIdentity.user_id == who.owner.id).values(platform="wecom")
    )


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (_account_disabled, "personal_permission_revoked"),
        (_bootstrap_account, "personal_permission_revoked"),
        (_identity_unbound, "personal_grant_required"),
        (_identity_rebound, "personal_grant_required"),
        (_identity_taken_over, "personal_grant_required"),
        (_identity_on_another_platform, "personal_grant_required"),
    ],
)
async def test_nothing_is_read_once_the_owner_no_longer_stands_behind_the_grant(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: Any,
    code: str,
) -> None:
    """授权行还在、令牌也没过期，但账号停用了或飞书身份已不归他：不再以他的身份读。"""
    api = install(monkeypatch)
    who = await assistant(db_session)
    base = base_time()
    await primed(db_session, who, base)
    await change(db_session, who)
    await db_session.commit()
    api.chats = [LI]
    api.say("oc_li", "om_1", after(base, 10))
    counts = await tick(make_session_factory(db_engine), after(base, 30))
    assert api.hits == [] and api.refreshes == 0
    assert counts["assistant_watch_polled"] == 0
    row = await watch_row(db_session, who)
    assert (row.state, row.last_error, row.last_ok_at) == ("backoff", code, None)
    assert await inbox_rows(db_session, who) == []
    # 只是不读，令牌不动：身份恢复后不用重新授权。
    assert (await tokens(db_session, who))["access_token"] == who.token


async def test_a_slow_round_stops_after_thirty_seconds_and_the_rest_waits(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = install(monkeypatch)
    who = await assistant(db_session)
    base = base_time()
    await primed(db_session, who, base)
    ids = [f"oc_{n}" for n in range(1, 6)]
    api.chats = [{"chat_id": chat, "chat_mode": "p2p"} for chat in ids]
    for n, chat in enumerate(ids, 1):
        api.say(chat, f"om_{n}", after(base, n))
    # 飞书变慢：每次调用 11 秒（只拨盯消息自己看的那块表，不真的等）。
    clock = SimpleNamespace(now=time.monotonic(), step=11.0)
    monkeypatch.setattr(watch, "time", SimpleNamespace(monotonic=lambda: clock.now))

    async def before(hit: Hit) -> None:
        clock.now += clock.step

    api.before = before
    factory = make_session_factory(db_engine)
    counts = await tick(factory, after(base, 30))
    # 第三次读完已过 30 秒：后两个会话不读，也不再查撤回。
    assert counts["assistant_watch_polled"] == 1 and counts["assistant_watch_items"] == 3
    assert api.paths() == ["/im/v1/chats", *["/im/v1/messages"] * 3]
    assert await boxed(db_session, who) == ["om_1", "om_2", "om_3"]
    row = await watch_row(db_session, who)
    assert row.cursor_enc["todo"] == ["oc_4", "oc_5"]
    assert [row.cursor_enc["chats"][chat]["t"] for chat in ("oc_4", "oc_5")] == [ms(base)] * 2
    # 恢复正常后先补上没读的，撤回也照常查。
    api.hits.clear()
    clock.step = 0.0
    await tick(factory, row.next_poll_at)
    assert await boxed(db_session, who) == ["om_1", "om_2", "om_3", "om_4", "om_5"]
    assert api.paths()[-1] == "/im/v1/messages/mget"
    assert (await watch_row(db_session, who)).cursor_enc["todo"] == []


async def test_threads_left_when_the_reads_run_out_are_picked_up_next_round(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = install(monkeypatch)
    who = await assistant(db_session)
    base = base_time()
    await primed(db_session, who, base)
    api.chats = [TEAM]
    for n in (1, 2, 3):
        thread = f"omt_{n}"
        api.say("oc_team", f"om_{n}", after(base, n), thread_id=thread)
        # 前两条回复都早于主线最后一条：进度要按话题各记各的，不能跟着主线走。
        api.say(
            "oc_team", f"om_reply_{n}", after(base, n + 0.5), thread_id=thread, _thread_only=True
        )
    factory = make_session_factory(db_engine)
    with monkeypatch.context() as limit:
        limit.setattr(watch, "MAX_READS", 2)
        await tick(factory, after(base, 30))
    # 主线一次、最近的话题一次，次数就用完了：另外两个话题不读。
    read = [len(api.read(container)) for container in ("oc_team", "omt_3", "omt_2", "omt_1")]
    assert read == [1, 1, 0, 0]
    assert sorted(await boxed(db_session, who)) == ["om_1", "om_2", "om_3", "om_reply_3"]
    await tick(factory, (await watch_row(db_session, who)).next_poll_at)
    assert set(await boxed(db_session, who)) >= {"om_reply_1", "om_reply_2", "om_reply_3"}
    assert len(await boxed(db_session, who)) == 6


async def test_repeated_failures_wait_longer_each_time_up_to_a_quarter_hour(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = install(monkeypatch)
    who = await assistant(db_session)
    now = base_time()
    await primed(db_session, who, now)
    api.chats = [LI]
    factory = make_session_factory(db_engine)

    async def authorize(status: str) -> None:
        await db_session.execute(
            update(FeishuPersonalGrant)
            .where(FeishuPersonalGrant.bot_id == who.bot.id)
            .values(status=status)
        )
        await db_session.commit()

    async def wait_after(at: datetime) -> tuple[int, datetime]:
        await tick(factory, at)
        due = (await watch_row(db_session, who)).next_poll_at
        return int((due - at).total_seconds()), due

    await authorize("revoked")
    waits = []
    for _ in range(6):
        wait, now = await wait_after(now)
        waits.append(wait)
    assert waits == [120, 240, 480, 900, 900, 900]
    # 恢复一次就从头算（在上班的照常轮询，下班的只是歇着）：再错一次不会一下子等一刻钟。
    for shift, state in (("on", "polling"), ("off", "idle")):
        await authorize("connected")
        (await settings.get(db_session, who.bot.id)).shift_override = shift
        await db_session.commit()
        _, now = await wait_after(now)
        assert (await watch_row(db_session, who)).state == state
        await authorize("revoked")
        for expected in (120, 240):
            wait, now = await wait_after(now)
            assert wait == expected


async def test_an_unreadable_cursor_restarts_the_watch_from_now(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = install(monkeypatch)
    who = await assistant(db_session)
    base = base_time()
    await primed(db_session, who, base)
    api.chats = [LI]
    api.say("oc_li", "om_1", after(base, 10))
    factory = make_session_factory(db_engine)
    await tick(factory, after(base, 30))
    assert await boxed(db_session, who) == ["om_1"]
    now = (await watch_row(db_session, who)).next_poll_at
    stored = "SELECT cursor_enc->>'_sealed' FROM assistant_watch WHERE bot_id = :id"
    await db_session.execute(
        text(
            "UPDATE assistant_watch SET cursor_enc ="
            " jsonb_set(cursor_enc, '{_sealed}', to_jsonb(CAST(:t AS text))) WHERE bot_id = :id"
        ),
        {"t": _corrupt(str(await raw(db_session, stored, id=who.bot.id))), "id": who.bot.id},
    )
    await db_session.commit()
    counts = await tick(factory, now)
    # 不算失败、不退避：当成刚开始盯，从现在记起点。
    assert counts["assistant_watch_polled"] == 1
    row = await watch_row(db_session, who)
    assert (row.state, row.last_error, row.failures) == ("polling", None, 0)
    assert row.cursor_enc == {"since": ms(now), "chats": {}, "todo": []}
    api.say("oc_li", "om_2", after(now, 10))
    await tick(factory, after(now, 60))
    assert await boxed(db_session, who) == ["om_1", "om_2"]


async def _cut_the_open_round(factory: async_sessionmaker[AsyncSession]) -> None:
    """断开正在轮询的那一位的数据库连接；此刻库里只有它的事务开着。"""
    async with factory() as admin:
        (pid,) = await admin.scalars(
            text(
                "SELECT pid FROM pg_stat_activity WHERE datname = current_database()"
                " AND state = 'idle in transaction' AND pid <> pg_backend_pid()"
            )
        )
        await admin.execute(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid})


async def test_a_lost_database_connection_pushes_back_only_that_assistant(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一轮里数据库连接断了，连结果都提交不了：另开事务把他推后一刻钟，别人照常。"""
    api = install(monkeypatch)
    first, second = await assistant(db_session, "a"), await assistant(db_session, "b")
    base = base_time()
    await primed(db_session, first, base)
    await primed(db_session, second, after(base, 1))
    api.chats = [LI]
    api.say("oc_li", "om_1", after(base, 10))
    # 一位一位来：断开的那一刻库里只有第一位的事务开着。
    monkeypatch.setattr(watch, "CONCURRENCY", 1)
    factory = make_session_factory(db_engine)
    dropped: list[str] = []

    async def before(hit: Hit) -> None:
        if hit.token == first.token and hit.path == "/im/v1/messages" and not dropped:
            await _cut_the_open_round(factory)
            dropped.append(hit.path)

    api.before = before
    now = after(base, 30)
    counts = await tick(factory, now)
    assert len(dropped) == 1
    assert counts["assistant_watch_failed"] == 1 and counts["assistant_watch_polled"] == 1
    row = await watch_row(db_session, first)
    assert (row.state, row.failures) == ("backoff", 1) and row.last_error
    assert row.next_poll_at == now + timedelta(minutes=15)
    assert await boxed(db_session, first) == []
    assert await boxed(db_session, second) == ["om_1"]
    # 下一次循环（5 秒后）不再碰他；到点照常补上，失败清零。
    api.hits.clear()
    await tick(factory, after(now, 5))
    assert [hit for hit in api.hits if hit.token == first.token] == []
    await tick(factory, now + timedelta(minutes=15))
    assert await boxed(db_session, first) == ["om_1"]
    row = await watch_row(db_session, first)
    assert (row.state, row.failures) == ("polling", 0)


async def test_an_assistant_stopped_while_its_round_was_lost_stays_stopped(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连接断开时停用流程正等着这一行：它停下之后，兜底的推后不能把它又拉回来。"""
    api = install(monkeypatch)
    who = await assistant(db_session)
    base = base_time()
    await primed(db_session, who, base)
    api.chats = [LI]
    api.say("oc_li", "om_1", after(base, 10))
    factory = make_session_factory(db_engine)

    async def before(hit: Hit) -> None:
        if hit.path == "/im/v1/messages":
            await _cut_the_open_round(factory)
            async with factory() as session:
                await watch.stop(session, who.bot.id)
                await session.commit()

    api.before = before
    assert (await tick(factory, after(base, 30)))["assistant_watch_failed"] == 1
    row = await watch_row(db_session, who)
    assert (row.state, row.last_error, row.failures) == ("stopped", None, 0)
    api.hits.clear()
    await tick(factory, after(base, 3600))
    assert api.hits == []


async def test_chats_read_before_are_not_backfilled_when_everything_is_managed_again(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """中间只托管一个群：别的会话早就读过、游标停在那之前，改回全部时也从改回的那一刻起。"""
    api = install(monkeypatch)
    who = await assistant(db_session)
    base = base_time()

    def ago(**kw: float) -> datetime:
        return base - timedelta(**kw)

    start = ago(hours=3)
    await primed(db_session, who, start)
    api.chats = [LI, TEAM]
    api.say("oc_li", "om_li_before", ago(hours=2, minutes=59), thread_id="omt_li")
    api.say("oc_team", "om_team_before", ago(hours=2, minutes=59))
    factory = make_session_factory(db_engine)
    await tick(factory, ago(hours=2, minutes=50))
    assert sorted(await boxed(db_session, who)) == ["om_li_before", "om_team_before"]
    await settings.update(
        db_session,
        who.bot.id,
        now=ago(hours=2),
        chat_scope="listed",
        managed_chats=["oc_team"],
    )
    await db_session.commit()
    api.say("oc_li", "om_li_unmanaged", ago(hours=1))
    # 以前跟着的话题里，这段时间的回复同样不要。
    api.say("oc_li", "om_li_reply", ago(minutes=50), thread_id="omt_li", _thread_only=True)
    api.say("oc_team", "om_team_meanwhile", ago(hours=1))
    await settings.update(db_session, who.bot.id, now=ago(minutes=5), chat_scope="all")
    await db_session.commit()
    api.say("oc_li", "om_li_after", ago(minutes=1))
    await tick(factory, base)
    # 一直托管着的群不受影响：这段时间里的照常补上。
    assert set(await boxed(db_session, who)) == {
        "om_li_before",
        "om_team_before",
        "om_team_meanwhile",
        "om_li_after",
    }
