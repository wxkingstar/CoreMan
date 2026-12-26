"""助理的子任务、数据密钥、待跟进与卡片：别处先写下的结果不被改掉，同一次操作只留一份。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import (
    access_requests,
    followups,
    gaps,
    jobs,
    keys,
    message_range,
    request_cards,
    reset,
    sealed,
)
from coreman.core.assistants.kinds import JOB_RESULT_KIND
from coreman.core.bus import tasks
from coreman.core.crypto import Cipher, key_id_of
from coreman.core.db.models import (
    AssistantJob,
    AssistantKey,
    Bot,
    BusinessSystem,
    OutboxItem,
    SystemAccessRequest,
)
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.integration.assistant_helpers import MASTER_KEY
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.job_helpers import owner_with_key, reloaded, spawned, tasks_of
from tests.integration.lifecycle_helpers import member
from tests.integration.test_assistant_gap_tools import (
    CIPHER,
    _click,
    _requestable,
    _requests,
    _stage,
    _value,
)
from tests.integration.test_assistant_message_range import authorizing
from tests.integration.test_assistant_platform_turn_handler import assistant
from tests.integration.watch_helpers import Watched
from tests.integration.watch_helpers import assistant as watched

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


@pytest.fixture(autouse=True)
def _clean_cache() -> Iterator[None]:
    keys.forget()
    yield
    keys.forget()


async def _mine(session: AsyncSession, bot_id: uuid.UUID) -> Bot:
    found = await session.get(Bot, bot_id)
    assert found is not None
    return found


async def _done(session: AsyncSession, bot_id: uuid.UUID, row: AssistantJob) -> None:
    """在途的那一轮正常结束。"""
    ended = await jobs.complete(
        session,
        await _mine(session, bot_id),
        row.id,
        task_id=row.last_task_id or 0,
        ok=True,
        result="一千二",
    )
    assert ended is not None


# 子任务 -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("overdue", [True, False])
async def test_a_round_that_ends_while_being_written_off_keeps_its_conclusion(
    db_engine: AsyncEngine, db_session: AsyncSession, overdue: bool
) -> None:
    """对账正要记超时（或当成没有收尾）时，这一轮刚好收尾：以做完为准，结论只投回一次。"""
    bot, _ = await assistant(db_session)
    now = utcnow()
    if overdue:
        row = await spawned(db_session, bot, now=now - jobs.LIFETIME - timedelta(minutes=1))
    else:
        row = await spawned(db_session, bot)
        assert row.last_task_id is not None
        await tasks.finish(db_session, row.last_task_id, status="succeeded")
        await db_session.commit()
        now += jobs.LOST_GRACE + timedelta(minutes=1)
    async with uncommitted(db_engine) as first:
        await _done(first, bot.id, row)
        counts, waited = await meanwhile(db_engine, first, lambda s: jobs.reconcile(s, now))
    assert waited and set(counts.values()) == {0}
    after = await reloaded(db_session, row)
    assert (after.status, after.error_code, after.result_enc) == ("done", None, "一千二")
    assert len(await tasks_of(db_session, bot, JOB_RESULT_KIND)) == 1


async def test_a_job_started_while_starting_fresh_still_reports_back(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """「从现在开始」清到一半时新派出的子任务不在清理之列：做完照常投回主会话。"""
    bot, _ = await assistant(db_session)
    bot_id = bot.id
    ending = await spawned(db_session, bot)
    fresh: list[AssistantJob] = []

    async def spawn_another(_: AsyncSession) -> None:
        # 清理这时停在 `ending` 上，已经数过要取消哪些了。
        async with make_session_factory(db_engine)() as session:
            fresh.append(await spawned(session, await _mine(session, bot_id)))

    async with uncommitted(db_engine) as first:
        await _done(first, bot_id, ending)
        cleared, waited = await meanwhile(
            db_engine, first, lambda s: reset.start_fresh(s, bot_id, utcnow()), spawn_another
        )
    assert waited and cleared.jobs == 0
    row = await reloaded(db_session, fresh[0])
    assert (row.status, row.reported_at, row.report_code) == ("queued", None, None)
    await _done(db_session, bot_id, row)
    await db_session.commit()
    assert (await reloaded(db_session, row)).result_task_id is not None


async def test_starting_fresh_leaves_reports_on_their_way_or_settled(
    db_session: AsyncSession,
) -> None:
    """只有等着重投的结论不再投回：正在投的那一轮照样算数，投到的、投不出去的留着原来的记录。"""
    bot, _ = await assistant(db_session)
    now, before = utcnow(), utcnow() - timedelta(hours=2)
    rows = {}
    for state, outcome, rounds in (
        ("waiting", "cancelled", 1),
        ("sending", "", 0),
        ("delivered", "succeeded", 1),
        ("undeliverable", "failed", jobs.MAX_REPORT_FAILURES),
    ):
        row = rows[state] = await spawned(db_session, bot, title=state)
        await _done(db_session, bot.id, row)
        for nth in range(rounds):
            when = before + jobs.RETRY_AFTER_FAILURE * nth
            await jobs.report(db_session, bot, row, when)
            assert row.result_task_id is not None
            await jobs.settle_report(db_session, row.result_task_id, outcome, None, now=when)
    await db_session.commit()
    kept = {state: (row.reported_at, row.report_code) for state, row in rows.items()}
    assert [code for _, code in kept.values()] == [None, None, None, jobs.UNDELIVERABLE]
    await reset.start_fresh(db_session, bot.id, now)
    await db_session.commit()
    after = {state: await reloaded(db_session, row) for state, row in rows.items()}
    assert {state: (row.reported_at, row.report_code) for state, row in after.items()} == {
        **kept,
        "waiting": (now, "not_needed"),
    }


# 从现在开始 -------------------------------------------------------------------------------------


async def _busy(session: AsyncSession, who: Watched) -> uuid.UUID:
    """一位助理手上各有一件：待跟进、待批的系统权限申请、等着重投的结论。"""
    await followups.add(session, who.bot.id, category="remind", title="续约")
    await gaps.report(
        session, who.bot.id, kind="business_system", key="orders", need="查订单", followup_seqs=[]
    )
    await access_requests.open_request(
        session, who.bot, 1, write=False, reason="查客户订单状态", actor=who.owner
    )
    row = await spawned(session, who.bot)
    await _done(session, who.bot.id, row)
    assert row.result_task_id is not None
    await jobs.settle_report(session, row.result_task_id, "cancelled", None)
    await session.commit()
    return who.bot.id


async def test_starting_fresh_leaves_other_peoples_assistants_alone(
    db_session: AsyncSession,
) -> None:
    db_session.add(
        BusinessSystem(
            key="orders",
            name="订单系统",
            token_delivery="proxy",
            openapi_url="https://orders.example.com/openapi.json",
            allowed_bot_ids=[],
        )
    )
    mine, other = [await watched(db_session, tag) for tag in ("a", "b")]
    mine_id, other_id = [await _busy(db_session, who) for who in (mine, other)]
    await reset.start_fresh(db_session, mine_id, utcnow())
    await db_session.commit()
    db_session.expire_all()
    seen = {}
    for bot_id in (mine_id, other_id):
        request = await db_session.scalar(
            select(SystemAccessRequest.status).where(SystemAccessRequest.bot_id == bot_id)
        )
        followup = (await followups.get(db_session, bot_id, 1)).status
        report = await db_session.scalar(
            select(AssistantJob.report_code).where(AssistantJob.bot_id == bot_id)
        )
        seen[bot_id] = (followup, request, report)
    assert seen == {
        mine_id: ("dropped", "withdrawn", "not_needed"),
        other_id: ("open", "pending", None),
    }


async def test_starting_fresh_leaves_a_followup_just_marked_done(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await owner_with_key(db_session)
    bot_id = bot.id
    for title in ("续约", "等报价"):
        await followups.add(db_session, bot_id, category="remind", title=title)
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        await followups.close(first, bot_id, 1)
        cleared, waited = await meanwhile(
            db_engine, first, lambda s: reset.start_fresh(s, bot_id, utcnow())
        )
    assert waited and cleared.followups == 1
    db_session.expire_all()
    assert [(await followups.get(db_session, bot_id, seq)).status for seq in (1, 2)] == [
        "done",
        "dropped",
    ]


async def test_starting_fresh_does_not_rewrite_a_request_already_decided(
    db_session: AsyncSession,
) -> None:
    """管理员拒绝过的申请留着原来的结论与时刻；在途的那张才撤回。"""
    bot, _, scope = await _requestable(db_session)
    bot_id = bot.id
    admin = await member(db_session, login="lisi", pid="lisi")
    assert await _click(db_session, bot, _value(await _stage(db_session, scope), "提交申请")) == (
        "gap_request_submitted"
    )
    [asked] = await _requests(db_session)
    rejected = await access_requests.reject(db_session, asked.id, actor=admin, note="先用只读报表")
    await db_session.commit()
    rejected_id, decided_at = rejected.id, rejected.decided_at
    again = await _stage(db_session, scope, reason="补充了用途")
    assert await _click(db_session, bot, _value(again, "提交申请")) == "gap_request_submitted"
    await reset.start_fresh(db_session, bot_id, utcnow())
    await db_session.commit()
    db_session.expire_all()
    rows = {row.id: row for row in await _requests(db_session)}
    kept = rows.pop(rejected_id)
    assert (kept.status, kept.decided_at) == ("rejected", decided_at)
    assert [row.status for row in rows.values()] == ["withdrawn"]


# 数据密钥 ---------------------------------------------------------------------------------------


async def test_destroying_a_key_twice_keeps_the_first_time(db_session: AsyncSession) -> None:
    """重新开通的冷却期从真正销毁那一刻起算，重复停用不往后推。"""
    owner = await member(db_session)
    await keys.ensure_key(db_session, CIPHER, owner.id)
    await db_session.commit()
    stamps = []
    for _ in range(2):
        await keys.destroy_key(db_session, owner.id)
        await db_session.commit()
        stamps.append(await db_session.scalar(select(AssistantKey.destroyed_at)))
    assert stamps[0] is not None and stamps[1] == stamps[0]


async def test_rewrapping_does_not_bring_back_a_key_being_destroyed(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """轮换主密钥时有人正在停用助理：他的密钥已经销毁，不能被重新包裹写回库里。"""
    old = Cipher(MASTER_KEY, key_id="k1")
    leaving, staying = [
        (await member(db_session, login=name, pid=name)).id for name in ("zhangsan", "lisi")
    ]
    for owner_id in (leaving, staying):
        await keys.ensure_key(db_session, old, owner_id)
    await db_session.commit()
    rotated = Cipher(b"\x06" * 32, key_id="k2", previous={"k1": MASTER_KEY})
    async with uncommitted(db_engine) as first:
        await keys.destroy_key(first, leaving)
        done, waited = await meanwhile(db_engine, first, lambda s: keys.rewrap(s, rotated))
    assert waited and done == (0, 1)
    db_session.expire_all()
    gone = await db_session.get(AssistantKey, leaving)
    assert gone is not None and gone.dek_enc is None and gone.destroyed_at is not None
    kept = await db_session.get(AssistantKey, staying)
    assert kept is not None and kept.dek_enc and key_id_of(kept.dek_enc) == "k2"


# 发给所有者的卡片 -------------------------------------------------------------------------------


async def _cards(session: AsyncSession, bot_id: uuid.UUID, kind: str) -> list[str]:
    rows = list(
        await session.scalars(
            select(OutboxItem)
            .where(OutboxItem.bot_id == bot_id, OutboxItem.kind == kind)
            .order_by(OutboxItem.id)
        )
    )
    await sealed.open_rows(session, rows)
    return [str(row.payload["card"]) for row in rows]


async def test_every_change_of_the_message_range_sends_its_own_card(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """改一次范围旧链接就作废：再改（含改回原来的）必须另发一张，否则他手里只有打不开的那张。"""
    who = await watched(db_session)
    authorizing(monkeypatch, who)
    for choice in ("group", "p2p", "group"):
        await message_range.change(db_session, CIPHER, who.bot, choice)
        await db_session.commit()
    sent = await _cards(db_session, who.bot.id, "send")
    titles = ["按**只群聊**授权", "按**只单聊**授权", "按**只群聊**授权"]
    assert len(sent) == 3
    assert all(title in card for title, card in zip(titles, sent, strict=True))


async def test_one_click_on_the_request_card_answers_once(db_session: AsyncSession) -> None:
    """同一次点击处理了两遍：只回第一遍的结果，不会又说「已经用过」；再点一次另有回应。"""
    bot, _, scope = await _requestable(db_session)
    value = _value(await _stage(db_session, scope), "提交申请")

    async def click(inbound_id: uuid.UUID) -> str:
        inbound: Any = SimpleNamespace(
            id=inbound_id,
            chat_id="oc_assistant",
            sender_platform_user_id="zhangsan",
            reply_context={"message_id": "om_card"},
        )
        result = await request_cards.decide(db_session, CIPHER, bot, inbound, value)
        await db_session.commit()
        return result

    once = uuid.uuid4()
    assert [await click(once), await click(once)] == ["gap_request_submitted", "gap_request_stale"]
    [answer] = await _cards(db_session, bot.id, "card_update")
    assert "已提交" in answer
    assert await click(uuid.uuid4()) == "gap_request_stale"
    assert "已经用过" in (await _cards(db_session, bot.id, "card_update"))[1]
    assert len(await _requests(db_session)) == 1
