"""话题卡、流式卡的停止、任务的提问卡和结果卡：同时点以先到的为准，同一次点击重做不多出一份。"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.chat import stream_stop, topics
from coreman.core.db.models import Bot, InboundEvent, OutboxItem, Task, User, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.core.wecom.messages import InboundMessage
from coreman.core.work_tasks import aftercare, cards, execute, service
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from coreman.runtime.worker import work_task_cards
from coreman.runtime.worker.card_actions import CardActionHandler
from coreman.runtime.worker.stream_stop import handle as handle_stop
from tests.integration import test_background_runs as background
from tests.integration import test_feishu_topics as topic_cards
from tests.integration import test_work_task_cards as task_cards
from tests.integration import test_work_task_follow_up as follow_up
from tests.integration import test_work_task_progress as group_cards
from tests.integration.lockstep import TIMEOUT, at_once, waiting_on_locks
from tests.integration.worker_helpers import build_ctx


async def updates(db_session: AsyncSession, clicked: str = "om_card") -> list[str]:
    """改卡的内容；改的必须是被点的那张卡。"""
    items = (
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
        )
    ).all()
    assert {item.target["message_id"] for item in items} <= {clicked}
    return [str(item.payload["card"]) for item in items]


# ---- 话题要不要继承群主会话 -------------------------------------------------------------


@pytest.mark.parametrize(
    ("keys", "results", "title"),
    [
        ((topics.NEW, topics.FORK), ["new", "late"], "topic_new_title"),
        ((topics.FORK, topics.NEW), ["fork", "late"], "topic_fork_title"),
    ],
)
async def test_the_first_topic_choice_wins_when_both_are_clicked(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    keys: tuple[str, str],
    results: list[str],
    title: str,
) -> None:
    bot = await topic_cards._feishu_bot(db_session)
    main = await topic_cards._main_session(db_session, bot)
    held = await topic_cards._say(db_session, bot, "话题里的问题")
    assert held is not None
    offer = await topic_cards._card(db_session)
    offer.status = "sent"
    offer.payload = {**offer.payload, "_feishu_message_id": "om-card"}
    clicks = []
    for key in keys:
        message = InboundMessage(
            platform="feishu",
            bot_id=bot.id,
            kind="card_action",
            chat_type="group",
            chat_id=topic_cards.CHAT,
            sender={"platform_user_id": "zs"},
            message_id=f"action:{uuid.uuid4()}",
            card_action={
                "task_id": topics.card_task_id(held.id),
                "card_type": "form",
                "event_key": key,
            },
            reply_context={"chat_id": topic_cards.CHAT, "message_id": "om-card"},
        )
        snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
        pressed = await enqueue_inbound(db_session, snapshot, message, lease_generation=1)
        assert pressed is not None
        pressed.status = "running"
        clicks.append(pressed)
    await db_session.commit()

    async def run(pressed: Task) -> str:
        await CardActionHandler().run(build_ctx(db_engine, pressed))
        async with make_session_factory(db_engine)() as session:
            done = await session.get(Task, pressed.id)
            assert done is not None and done.result is not None
            return str(done.result["card"])

    done = await at_once(
        db_engine, select(Task.id).where(Task.id == held.id), *(run(c) for c in clicks)
    )

    assert done == results
    chosen = await topic_cards._topic_session(db_session, bot)
    assert chosen is not None
    expected = main.relay_session_id if keys[0] == topics.FORK else None
    assert chosen.forked_from == expected
    first, second = await updates(db_session, "om-card")
    assert msg(title) in first and msg("topic_late_title") in second


# ---- 流式卡片的「停止」 -----------------------------------------------------------------


async def test_each_press_of_stop_asks_for_confirmation_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """同一次点击被重做只发一张确认卡；没理那张、又点了一次停止，再发一张。"""
    bot, relay = await background.feishu_bot(db_session)
    run = await background.make_run(db_session, bot, relay)
    target = await background.feishu_task(db_session, bot, "进展如何", chat_type="group")
    target.payload = {**target.payload, "live_join": run.id}
    await db_session.commit()
    await background.with_delivery(db_session, target, "om_turn")
    inbound = InboundEvent(chat_id="oc_chat", reply_context={"message_id": "om_turn"})
    action = {"task_id": stream_stop.card_task_id(target.id), "level": ""}

    async def asked(pressed: Task) -> int:
        ctx = build_ctx(db_engine, pressed)
        async with ctx.session_factory() as session:
            assert await handle_stop(session, ctx, bot, inbound, action) == "confirm"
            await session.commit()
        items = await background.outbox_items(db_session)
        return len([i for i in items if i.payload.get("_live_stop_confirm") == target.id])

    counts = []
    for repeat in (2, 1):
        pressed = await background.system_task(
            db_session, bot, "card_action", {"platform_user_id": background.OWNER}
        )
        counts += [await asked(pressed) for _ in range(repeat)]
        await background.tasks.finish(db_session, pressed.id, status="succeeded")
        await db_session.commit()
    assert counts == [1, 1, 2]


# ---- 任务的提问卡 -----------------------------------------------------------------------


async def pressed_by(db_session: AsyncSession, bot: Bot, user: str, chat: str) -> InboundEvent:
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="group",
        chat_id=chat,
        sender_platform_user_id=f"ou_{user}",
        payload={},
        reply_context={"chat_id": chat, "message_id": "om_card"},
    )
    db_session.add(event)
    await db_session.commit()
    return event


async def process(
    db_engine: AsyncEngine, bot: Bot, event: InboundEvent, action: dict[str, Any]
) -> str:
    """一个工作进程处理一次点击；同一个 event 传两次就是同一次点击被重做。"""
    async with make_session_factory(db_engine)() as session:
        ctx: Any = SimpleNamespace(public_base_url=task_cards.BASE)
        mine = await session.get(Bot, bot.id)
        clicked = await session.get(InboundEvent, event.id)
        assert mine is not None and clicked is not None
        result = await work_task_cards.handle(session, ctx, mine, clicked, action)
        await session.commit()
        return result


def answer(row: WorkTask, option: str, text: str = "") -> dict[str, Any]:
    assert row.ask is not None
    return {
        "task_id": cards.card_task_id(row),
        "event_key": cards.EVENT_KEY,
        "level": f"{row.ask['id']}:{option}",
        "selected": {cards.TEXT_FIELD: [text]} if text else {},
    }


@pytest.mark.parametrize("first", ["accept", "decline"])
async def test_the_first_answer_to_a_task_card_stands(
    db_engine: AsyncEngine, db_session: AsyncSession, first: str
) -> None:
    """被问的人几乎同时点了两个按钮：先到的算数，后到的卡片改成现状。"""
    bot, alice, bob, _, row = await task_cards._handed(db_session)
    second = "decline" if first == "accept" else "accept"
    calls = []
    for option in (first, second):
        event = await pressed_by(db_session, bot, "bob", "oc_dm_bob")
        text = "不归我管" if option == "decline" else ""
        calls.append(process(db_engine, bot, event, answer(row, option, text)))

    results = await at_once(db_engine, select(WorkTask.id).where(WorkTask.id == row.id), *calls)

    assert results == ["answered", "stale"]
    await db_session.refresh(row)
    if first == "accept":
        assert (row.status, row.assignee_user_id) == ("in_progress", bob.id)
    else:
        assert row.assignee_user_id is None and row.ask is not None
        assert row.ask["to_user_id"] == str(alice.id)


async def test_a_group_card_click_gives_way_to_an_answer_being_saved(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """群里进展卡上的问题：别处刚答完还没存完，这一下要等它存完，不能把答案改掉。"""
    lead, _, alice, root = await group_cards._setup(db_session)
    asked = await group_cards._tool(
        db_session,
        root,
        lead,
        "ask_human",
        {
            "question": "作废还是放宽？",
            "options": ["作废", "放宽"],
            "context": "背景",
            "must": "only_he",
        },
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    assert child is not None and child.ask is not None
    ask_id = child.ask["id"]
    keep, change = (option["key"] for option in child.ask["options"][:2])
    event = await pressed_by(db_session, lead, "alice", group_cards.GROUP)
    action = {
        **answer(child, change),
        "task_id": cards.card_task_id(root),
        "event_key": cards.PROGRESS_EVENT,
    }
    async with asyncio.timeout(TIMEOUT), make_session_factory(db_engine)() as elsewhere:
        row = await elsewhere.get(WorkTask, child.id, with_for_update=True)
        user = await elsewhere.get(User, alice.id)
        assert row is not None and user is not None
        await execute.answer(
            elsewhere, row, user, ask_id=ask_id, option=keep, text="", channel="web"
        )
        await elsewhere.flush()
        saved = row.summary
        click = asyncio.create_task(process(db_engine, lead, event, action))
        try:
            await waiting_on_locks(db_engine, [click])
            await elsewhere.commit()
            assert await click == "stale"
        finally:
            click.cancel()
            await asyncio.gather(click, return_exceptions=True)
    await db_session.refresh(child)
    assert child.status == "done" and child.summary == saved


async def test_each_click_on_an_answered_card_updates_it_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """已经答过的卡再点：同一次点击重做只改一次卡，再点一次照样告诉他现状。"""
    bot, _, bob, _, row = await task_cards._handed(db_session)
    late = answer(row, "decline", "不归我管")
    await service.answer(db_session, row, bob, ask_id=row.ask["id"], option="accept")
    await db_session.commit()
    first = await pressed_by(db_session, bot, "bob", "oc_dm_bob")
    second = await pressed_by(db_session, bot, "bob", "oc_dm_bob")
    counts = []
    for event in (first, first, second):
        assert await process(db_engine, bot, event, late) == "stale"
        counts.append(len(await updates(db_session)))
    assert counts == [1, 1, 2]


# ---- 交付结果卡的「全部开工」 -----------------------------------------------------------


async def test_start_all_shows_what_it_started_once_per_click(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    lead, helper, _, root = await follow_up._setup(db_session, source="web")
    helper.enabled = True
    root.platform = root.chat_id = None
    await db_session.commit()
    await follow_up._deliver(db_session, root, lead, follow_up._items(helper, "补重试测试"))
    (planned,) = await follow_up._planned(db_session, root)
    action = {
        "task_id": cards.card_task_id(root),
        "event_key": aftercare.START_EVENT,
        "level": "start",
    }
    event = await pressed_by(db_session, lead, "alice", "oc_dm")
    assert await process(db_engine, lead, event, action) == "started"
    assert await process(db_engine, lead, event, action) == "expired"
    (shown,) = await updates(db_session)
    assert f"后续一起开工：{planned.code}" in shown
    # 又点一次：没有可开的了，卡片照样刷新成现状；那件事只开工过一次。
    again = await pressed_by(db_session, lead, "alice", "oc_dm")
    assert await process(db_engine, lead, again, action) == "expired"
    assert len(await updates(db_session)) == 2
    assert len(await follow_up._queued(db_session, planned)) == 1
