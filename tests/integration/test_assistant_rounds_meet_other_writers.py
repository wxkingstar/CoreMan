"""个人助理的交回、提醒、摘要、停用：两处同时动手或同一件事再来一次，结果只有一份、不互相覆盖。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, time, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import (
    delivery,
    delivery_checks,
    deprovisioning,
    digest,
    dispatch,
    followups,
    jobs,
    settings,
    watch_inbox,
)
from coreman.core.bus import outbox, tasks
from coreman.core.db.models import (
    AssistantDelivery,
    AssistantInbox,
    AssistantLifecycle,
    AssistantReport,
    Bot,
    FeishuPersonalGrant,
    OutboxItem,
    Task,
)
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration import watch_helpers
from tests.integration.assistant_helpers import identified
from tests.integration.delivery_helpers import boxed, handovers, inbox_rows, ready, spend
from tests.integration.dispatch_helpers import asked, help_task, target_bot
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.job_helpers import reloaded
from tests.integration.lifecycle_helpers import (
    CIPHER,
    FakeMessenger,
    active_assistant,
    pool_relay,
    tick,
)
from tests.integration.lifecycle_helpers import install as install_lifecycle
from tests.integration.test_assistant_digest import AFTERNOON, due_now, sent, texts
from tests.integration.test_assistant_digest_compile_rounds import Held, overlap
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import build_ctx

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")

# 明天 02:00 UTC：洛杉矶还是前一天傍晚，上海已是当天上午，都不在免打扰时段里。
NOW = datetime.combine(utcnow().date() + timedelta(days=1), time(2), tzinfo=UTC)
WEST, EAST = "America/Los_Angeles", "Asia/Shanghai"


async def notices(session: AsyncSession, bot: Bot, kind: str) -> int:
    rows = await session.scalars(
        select(OutboxItem.id).where(
            OutboxItem.bot_id == bot.id, OutboxItem.dedupe_key.like(f"assistant-{kind}:%")
        )
    )
    return len(list(rows))


async def move_to(session: AsyncSession, bot: Bot, zone: str) -> None:
    prefs = await settings.get(session, bot.id)
    prefs.timezone = zone
    await session.commit()


# 交回 --------------------------------------------------------------------------------------------


async def test_an_assistant_another_process_is_working_on_is_passed_over(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """换班重叠：旧进程刚认领了这位助理，新进程不等它，也不替它排交回、读飞书。"""
    api = watch_helpers.install(monkeypatch)
    who = await watch_helpers.assistant(db_session)
    db_session.add(
        AssistantInbox(bot_id=who.bot.id, level="immediate", message_id="om_1", status="delivered")
    )
    await boxed(db_session, who.bot, "om_2")
    assert await delivery.state(db_session, who.bot.id) is not None
    await db_session.commit()
    factory, now = make_session_factory(db_engine), utcnow() + timedelta(minutes=1)

    async def rounds(_session: AsyncSession) -> None:
        await delivery.tick(factory, now)
        await delivery_checks.tick(factory, CIPHER, now)

    async with uncommitted(db_engine) as older:
        assert await delivery.state(older, who.bot.id, lock=True) is not None
        _, waited = await meanwhile(db_engine, older, rounds)
    assert not waited
    assert api.paths() == [] and await handovers(db_session, who.bot) == []
    # 旧进程放开之后照常。
    await rounds(db_session)
    assert api.paths() == ["/im/v1/messages/mget"]
    assert len(await handovers(db_session, who.bot)) == 1


async def test_a_check_reading_feishu_does_not_hold_up_handovers(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧进程的顺带检查停在读飞书那一步：新进程跳过这位助理，别人的交回、检查照常。"""
    api = watch_helpers.install(monkeypatch)
    who = await watch_helpers.assistant(db_session, "a")
    db_session.add(
        AssistantInbox(bot_id=who.bot.id, level="immediate", message_id="om_1", status="delivered")
    )
    await boxed(db_session, who.bot, "om_2")
    factory, now = make_session_factory(db_engine), utcnow() + timedelta(minutes=1)
    reached, go = asyncio.Event(), asyncio.Event()

    async def before(_hit: watch_helpers.Hit) -> None:
        reached.set()
        await go.wait()

    api.before = before
    checking = asyncio.create_task(delivery_checks.tick(factory, CIPHER, now))
    try:
        async with asyncio.timeout(10):
            await reached.wait()
            other = await watch_helpers.assistant(db_session, "b")
            await boxed(db_session, other.bot, "om_3")
            await delivery.tick(factory, now)
            await delivery_checks.tick(factory, CIPHER, now)
        assert await handovers(db_session, who.bot) == []
        assert len(await handovers(db_session, other.bot)) == 1
    finally:
        go.set()
        await checking


async def test_each_assistant_gets_its_own_handover(db_session: AsyncSession) -> None:
    first = await watch_helpers.assistant(db_session, "a")
    second = await watch_helpers.assistant(db_session, "b")
    for who in (first, second):
        await boxed(db_session, who.bot, f"om_{who.pid}")
        task = await delivery.dispatch(db_session, who.bot, utcnow())
        await db_session.commit()
        assert task is not None and await handovers(db_session, who.bot) == [task.id]


async def test_only_what_the_opened_turn_carries_counts_as_handed_over(
    db_session: AsyncSession,
) -> None:
    bot, _ = await ready(db_session)
    await boxed(db_session, bot, "om_1")
    task = await delivery.dispatch(db_session, bot, utcnow())
    assert task is not None
    await boxed(db_session, bot, "om_later")
    assert await delivery.opened(db_session, task) == 1
    await db_session.commit()
    rows = await inbox_rows(db_session, bot)
    assert [(row.message_id, row.handovers) for row in rows] == [("om_1", 1), ("om_later", 0)]


async def test_a_message_recalled_while_its_turn_is_being_queued_is_not_handed_over(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await ready(db_session)
    await boxed(db_session, bot, "om_1")
    await boxed(db_session, bot, "om_2")

    async def queue(session: AsyncSession) -> Task | None:
        mine = await session.get(Bot, bot.id)
        assert mine is not None
        return await delivery.dispatch(session, mine, utcnow())

    async with uncommitted(db_engine) as watching:
        assert await watch_inbox.void_message(watching, bot.id, "om_1", "recalled") == 1
        task, waited = await meanwhile(db_engine, watching, queue)
    assert waited and task is not None
    assert [row.message_id for row in await delivery.bound(db_session, task)] == ["om_2"]


async def test_a_turn_settled_from_both_sides_at_once_counts_as_one_miss(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """worker 收尾还没提交，scheduler 的对账也看到了这一轮：下一轮只等一分钟，不是两分钟。"""
    bot, _ = await ready(db_session)
    await boxed(db_session, bot, "om_1")
    task = await delivery.dispatch(db_session, bot, utcnow())
    assert task is not None
    await boxed(db_session, bot, "om_later")
    await tasks.finish(db_session, task.id, status="failed", error_code="relay_error")
    await db_session.commit()
    async with uncommitted(db_engine) as worker:
        mine = await worker.get(Task, task.id)
        assert mine is not None and await delivery.settle(worker, mine, False) == 1
        counted, waited = await meanwhile(db_engine, worker, delivery.reconcile)
    assert waited and counted == 0
    pace = await db_session.get(AssistantDelivery, bot.id, populate_existing=True)
    assert pace is not None and pace.handover_misses == 1
    rows = await inbox_rows(db_session, bot)
    assert [(row.status, row.delivered_task_id) for row in rows] == [("pending", None)] * 2
    # 只有这一轮带的那条记了失败、往后推；后到的那条不受牵连。
    assert [(row.failures, row.hold_until is None) for row in rows] == [(1, False), (0, True)]


# 每天至多一次的私信 ------------------------------------------------------------------------------


async def test_the_budget_notice_goes_out_once_per_local_day(db_session: AsyncSession) -> None:
    first = await watch_helpers.assistant(db_session, "a")
    second = await watch_helpers.assistant(db_session, "b")

    async def out_of_budget(bot: Bot) -> int:
        assert await delivery.dispatch(db_session, bot, NOW) is None
        await db_session.commit()
        return await notices(db_session, bot, "budget")

    for who in (first, second):
        await move_to(db_session, who.bot, WEST)
        await boxed(db_session, who.bot, f"om_{who.pid}", level="batch")
        await spend(db_session, who.bot, delivery.DEFAULT_BUDGET, NOW)
        assert await out_of_budget(who.bot) == 1
    # 所有者换到已经是第二天的时区：新的一天照常告知；换回来还是告知过的那一天，不再发。
    await move_to(db_session, first.bot, EAST)
    assert await out_of_budget(first.bot) == 2
    await move_to(db_session, first.bot, WEST)
    assert await out_of_budget(first.bot) == 2


async def test_the_reauthorization_reminder_goes_out_once_per_local_day(
    db_session: AsyncSession,
) -> None:
    first = await watch_helpers.assistant(db_session, "a")
    second = await watch_helpers.assistant(db_session, "b")
    await db_session.execute(
        update(FeishuPersonalGrant).values(authorized_at=NOW - timedelta(days=360))
    )

    async def reminded(bot: Bot) -> int:
        prefs = await settings.get(db_session, bot.id)
        row = await delivery.state(db_session, bot.id)
        assert row is not None
        await delivery_checks.remind_reauth(db_session, bot, prefs, row, NOW)
        await db_session.commit()
        return await notices(db_session, bot, "reauth")

    for who in (first, second):
        await move_to(db_session, who.bot, WEST)
        assert await reminded(who.bot) == 1
    await move_to(db_session, first.bot, EAST)
    assert await reminded(first.bot) == 2
    await move_to(db_session, first.bot, WEST)
    assert await reminded(first.bot) == 2


# 停用 --------------------------------------------------------------------------------------------


async def test_deprovisioning_cleans_up_where_a_finishing_switch_left_the_assistant(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """换运行时正要提交时轮到停用的最后一步：要删的是新位置的目录，不是换走之前的那个。"""
    node, auth = install_lifecycle(monkeypatch)
    bot, owner, _ = await active_assistant(db_session)
    relay = await pool_relay(db_session)
    flow = await deprovisioning.request(db_session, bot, trigger="owner", actor_id=owner.id)
    assert flow is not None
    flow.step = "destroy"
    await db_session.commit()
    messenger, factory = FakeMessenger(), make_session_factory(db_engine)
    async with uncommitted(db_engine) as switch:
        moving = await switch.get(Bot, bot.id)
        assert moving is not None
        moving.relay_server_id, moving.working_dir = relay.id, "/srv/pa/moved"
        await switch.flush()
        _, waited = await meanwhile(db_engine, switch, lambda _s: tick(factory, messenger))
    assert waited
    # 一次做完：没有因为撞上改动而失败退避，飞书那边的授权也只撤一次。
    done = await db_session.get(AssistantLifecycle, flow.id, populate_existing=True)
    assert done is not None and (done.outcome, done.attempts) == ("done", 0)
    assert len(auth.revoked) == 1
    await tick(factory, messenger, later=60)
    removed = [body["working_dir"] for op, body in node.calls if op == "workspace-remove"]
    assert removed == ["/srv/pa/moved"]


# 摘要、看板与紧急提醒 ----------------------------------------------------------------------------


async def urgent(session: AsyncSession, bot: Bot, words: str, seq: int | None = None) -> None:
    session.add(AssistantReport(bot_id=bot.id, text_enc=words, urgent=True, followup_seq=seq))
    await session.commit()


async def test_an_urgent_report_being_sent_is_not_repeated_with_the_next_one(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧进程正在发第一条，这时又来一条：新进程不等，只发新来的。"""
    bot, _ = await ready(db_session)
    await due_now(db_session, bot, AFTERNOON + timedelta(days=1))
    await urgent(db_session, bot, "第一件急事")
    factory = make_session_factory(db_engine)
    held = Held(digest.send_urgent)
    monkeypatch.setattr(digest, "send_urgent", held)

    async def later() -> dict[str, int]:
        await urgent(db_session, bot, "第二件急事")
        return await digest.tick(factory, AFTERNOON)

    _, _, waited = await overlap(factory, held, digest.tick(factory, AFTERNOON), later())
    cards = [texts(item.payload["card"]) for item in await sent(db_session, bot)]
    assert len(cards) == 2 and not waited
    for words in ("第一件急事", "第二件急事"):
        assert sum(words in card for card in cards) == 1


async def test_digests_due_at_the_same_moment_reach_every_owner(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    people = [await watch_helpers.assistant(db_session, tag) for tag in ("a", "b")]
    for who in people:
        await followups.add(db_session, who.bot.id, category="decide", title="选供应商")
        await due_now(db_session, who.bot, AFTERNOON)
    await digest.tick(make_session_factory(db_engine), AFTERNOON)
    for who in people:
        (item,) = await sent(db_session, who.bot)
        assert item.target == {"chat_id": who.chat_id}


async def test_every_digest_of_the_same_day_goes_out_at_its_own_time(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """发过一份之后，新的汇报等到下一个时点；同一天的后一份也不会被当成前一份的重复而丢掉。"""
    bot, _ = await ready(db_session)
    prefs = await settings.get(db_session, bot.id)
    prefs.digest_times = ["13:30", "18:00"]
    db_session.add(AssistantReport(bot_id=bot.id, text_enc="下午的进展"))
    await due_now(db_session, bot, AFTERNOON)
    factory = make_session_factory(db_engine)
    await digest.tick(factory, AFTERNOON)
    db_session.add(AssistantReport(bot_id=bot.id, text_enc="傍晚的进展"))
    await db_session.commit()
    evening = AFTERNOON + timedelta(hours=4, minutes=30)
    for now, expected in ((evening - timedelta(minutes=1), 1), (evening, 2)):
        await digest.tick(factory, now)
        cards = [texts(item.payload["card"]) for item in await sent(db_session, bot)]
        assert len(cards) == expected
    assert "下午的进展" in cards[0] and "傍晚的进展" in cards[1]


async def test_each_board_command_gets_exactly_one_board(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_lifecycle(monkeypatch)
    bot, _, _ = await active_assistant(db_session)
    await identified(db_session, bot)
    await db_session.commit()
    for asked_for in (1, 2):
        task = await chat_task(
            db_session, bot, "看板", sender="owner_pid", chat_type="single", chat_id="oc_private"
        )
        for _ in range(2):  # 上一个进程处理完、还没来得及报完成就没了
            row = await db_session.get(Task, task.id, populate_existing=True)
            assert row is not None
            row.status, row.finished_at = "running", None
            await db_session.commit()
            relay = FakeRelay("normal")
            await ChatTaskHandler().run(
                build_ctx(db_engine, row, relay_client_factory=lambda _r, r=relay: r.client())
            )
        assert await notices(db_session, bot, "digest") == asked_for


async def test_a_card_already_on_its_way_out_is_not_recorded_as_skipped(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """网关刚领走提醒、所有者同时关了这一条：卡片确实发出去了，记录也得是已发送。"""
    bot, _ = await ready(db_session)
    row = await followups.add(db_session, bot.id, category="decide", title="选供应商")
    await urgent(db_session, bot, "同事正在等回复", row.seq)
    prefs = await settings.get(db_session, bot.id)
    assert await digest.send_urgent(db_session, bot, prefs, AFTERNOON)
    await db_session.commit()
    async with uncommitted(db_engine) as gateway:
        item = await outbox.claim_next(gateway, bot_id=bot.id)
        assert item is not None
        _, waited = await meanwhile(
            db_engine, gateway, lambda s: followups.close(s, bot.id, row.seq)
        )
    assert waited
    await outbox.mark_sent(db_session, item.id)
    await db_session.commit()
    assert {found.id: found.status for found in await sent(db_session, bot)}[item.id] == "sent"


async def test_an_urgent_card_closed_while_it_is_being_sent_ends_up_marked_as_done(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """网关从领走到记下消息编号是一个事务：关闭等它提交，再把刚发出的卡片改成已处理。"""
    bot, _ = await ready(db_session)
    row = await followups.add(db_session, bot.id, category="decide", title="选供应商")
    await urgent(db_session, bot, "同事正在等回复", row.seq)
    prefs = await settings.get(db_session, bot.id)
    assert await digest.send_urgent(db_session, bot, prefs, AFTERNOON)
    await db_session.commit()

    async def delivered(gateway: AsyncSession) -> None:
        assert item is not None
        item.payload = {**item.payload, "_feishu_message_id": "om_card"}
        await gateway.flush()
        await outbox.mark_sent(gateway, item.id)

    async with uncommitted(db_engine) as gateway:
        item = await outbox.claim_next(gateway, bot_id=bot.id)
        _, waited = await meanwhile(
            db_engine, gateway, lambda s: followups.close(s, bot.id, row.seq), delivered
        )
    assert waited
    card, closed = await sent(db_session, bot)
    assert (card.status, closed.kind) == ("sent", "card_update")
    assert closed.target["message_id"] == "om_card"


async def test_an_item_the_owner_is_closing_keeps_his_reason_when_its_message_is_recalled(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await ready(db_session)
    await followups.add(
        db_session, bot.id, category="decide", title="选供应商", origin_message_id="om_x"
    )
    await db_session.commit()
    async with uncommitted(db_engine) as page:
        await followups.close(page, bot.id, 1, code="others_done")
        closed, waited = await meanwhile(
            db_engine, page, lambda s: followups.close_for_message(s, bot.id, "om_x")
        )
    assert waited and closed == []
    row = await followups.get(db_session, bot.id, 1)
    assert (row.status, row.close_code) == ("done", "others_done")


async def shown(session: AsyncSession, bot: Bot, message_id: str, key: str) -> None:
    """发一张看板并记下飞书的消息编号。"""
    prefs = await settings.get(session, bot.id)
    await digest.send_board(session, bot, prefs, AFTERNOON, key_suffix=key)
    await session.flush()
    item = (await sent(session, bot))[-1]
    item.status = "sent"
    item.payload = {**item.payload, "_feishu_message_id": message_id}
    await session.commit()


async def greyed(session: AsyncSession, bot: Bot) -> list[tuple[str, str]]:
    return sorted(
        (item.target["message_id"], item.payload["_reply_used"]["row"])
        for item in await sent(session, bot)
        if item.kind == "card_update"
    )


async def test_every_button_of_a_closed_item_is_greyed_out_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await ready(db_session)
    for title in ("选供应商", "定交货日"):
        await followups.add(
            db_session, bot.id, category="decide", title=title, origin_message_id=f"om_{title}"
        )
    await shown(db_session, bot, "om_board_1", "1")
    await shown(db_session, bot, "om_board_2", "2")
    # 所有者正在关第一条，盯消息同时发现它的起因消息被撤回：两边都要置灰，每张卡只排一次。
    async with uncommitted(db_engine) as page:
        await followups.close(page, bot.id, 1)
        _, waited = await meanwhile(
            db_engine, page, lambda s: followups.close_for_message(s, bot.id, "om_选供应商")
        )
    assert waited
    assert await greyed(db_session, bot) == [("om_board_1", "fu1"), ("om_board_2", "fu1")]
    await followups.close(db_session, bot.id, 2)
    await db_session.commit()
    assert await greyed(db_session, bot) == [
        ("om_board_1", "fu1"),
        ("om_board_1", "fu2"),
        ("om_board_2", "fu1"),
        ("om_board_2", "fu2"),
    ]


# 向别的员工求助 ----------------------------------------------------------------------------------


@pytest.mark.parametrize("step", ["opening", "blocked"])
async def test_a_request_being_cancelled_is_not_revived_by_the_other_side(
    db_engine: AsyncEngine, db_session: AsyncSession, step: str
) -> None:
    """所有者正在取消，目标员工那一轮同时开流或交回「还缺东西」：以取消为准，什么都不写。"""
    bot, _ = await ready(db_session)
    row = await asked(db_session, bot, await target_bot(db_session))
    task = await help_task(db_session, row)

    async def other_side(session: AsyncSession) -> object:
        if step == "opening":
            return await dispatch.mark_running(session, task)
        answer = dispatch.Answer("blocked", "查到一半", ("需要所有者授权",))
        return await dispatch.finish(session, task, ok=True, answer=answer)

    async with uncommitted(db_engine) as page:
        await jobs.cancel(page, bot.id, row.id)
        await page.flush()
        result, waited = await meanwhile(db_engine, page, other_side)
    assert waited and not result
    found = await reloaded(db_session, row)
    assert (found.status, found.started_at) == ("cancelled", None)
    assert (found.blocked_enc, found.result_enc) == (None, None)
