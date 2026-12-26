"""群里的一句话、一次点击、一件任务撞上另一个人或又走了一遍：只判断一次、只交一次、只标一次。"""

from collections import Counter
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat import card_replies, dispatch, group_observe
from coreman.core.db.models import Bot, InboundEvent, OutboxItem, Task, User, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.wecom.messages import InboundMessage
from tests.integration.lockstep import at_once
from tests.integration.test_group_dispatch import (
    _asked_task,
    _person,
    _web_task,
    another_bot,
    dispatcher_bot,
)
from tests.integration.test_group_observe import CHAT, observing_bot, say, tasks_of
from tests.integration.test_help_requests_happen_once import overlapping


async def decide(
    session: AsyncSession, bot_id: Any, user_id: Any, event_id: int | None = None, **plan: Any
) -> str | None:
    """调度员照 `user_id` 在群里说的话做了一个决定，返回它回在群里的那一行。"""
    bot, user = await session.get(Bot, bot_id), await session.get(User, user_id)
    assert bot is not None and user is not None
    _, line = await dispatch.record(
        session,
        plan=dispatch.Plan(**plan),
        dispatcher=bot,
        chat_id=CHAT,
        event_id=event_id,
        requester_id=user.id,
        requester_name=user.display_name,
        staff=[],
        decision_id=None,
        chat_task_id=1,
        live=True,
        requester_pid="u1",
    )
    return line


async def heard(session: AsyncSession, bot: Bot, *mids: str) -> list[InboundEvent]:
    """群里依次说的几句话，各是一条入站。"""
    for mid in mids:
        await say(session, bot, mid, "这件事开始做吧")
    rows = await session.scalars(
        select(InboundEvent).where(InboundEvent.platform_msg_id.in_(mids)).order_by(InboundEvent.id)
    )
    return list(rows)


async def turns(session: AsyncSession, row: WorkTask) -> list[Task]:
    return list(
        await session.scalars(
            select(Task)
            .where(Task.session_key == dispatch.work_session_key(row.code))
            .order_by(Task.id)
        )
    )


async def test_two_people_starting_the_same_task_start_it_once(db_session, db_engine):
    bot = await dispatcher_bot(db_session, mode="on")
    row = await _web_task(db_session, bot.id)
    first, second = await _person(db_session, "u1", "张三"), await _person(db_session, "u2", "李四")
    events = await heard(db_session, bot, "om1", "om2")
    await db_session.commit()
    factory = make_session_factory(db_engine)

    async def start(user_id: Any, event_id: int) -> str | None:
        async with factory() as session:
            line = await decide(
                session, bot.id, user_id, event_id, action="adopt", task_code=row.code
            )
            await session.commit()
            return line

    lines = await at_once(
        db_engine,
        select(WorkTask.id).where(WorkTask.id == row.id),
        start(first.id, events[0].id),
        start(second.id, events[1].id),
    )
    assert lines[0].startswith("这件事我来牵头")
    assert lines[1] == f"{row.code} 已经开工或已结束，不用再叫开工"
    assert [t.inbound_event_id for t in await turns(db_session, row)] == [events[0].id]
    await db_session.refresh(row)
    assert row.principal_user_id == first.id


async def test_terminating_leaves_a_subtask_the_platform_just_finished(db_session, db_engine):
    """叫停的同一刻平台刚把一件子任务做完：那件算做完，不改成已取消。"""
    bot = await dispatcher_bot(db_session, mode="on")
    helper = await another_bot(db_session, bot, "data_bot", "数据助手")
    owner = await _person(db_session, "u1", "张三")
    row, child = await _asked_task(db_session, bot, owner, helper)
    await db_session.commit()

    async def finish(session: AsyncSession) -> None:
        (await session.get(WorkTask, child.id, with_for_update=True)).status = "done"
        await session.flush()

    _, line = await overlapping(
        db_engine,
        finish,
        lambda s: decide(s, bot.id, owner.id, action="stop", task_code=row.code, mode="cancel"),
    )
    assert "已终止" in line
    for each in (row, child):
        await db_session.refresh(each)
    assert (row.status, child.status) == ("cancelled", "done")


async def test_one_message_hands_each_task_over_once(db_session):
    bot = await dispatcher_bot(db_session, mode="on")
    one, two = await _web_task(db_session, bot.id), await _web_task(db_session, bot.id)
    events = await heard(db_session, bot, "om1", "om2")

    async def hand(row: WorkTask, event: InboundEvent, **extra: Any) -> None:
        await dispatch.hand_off(db_session, row, event_id=event.id, requester_pid="u1", **extra)
        await db_session.commit()

    for row in (one, two):
        await hand(row, events[0])
        await hand(row, events[0])
    # 同一件事后面又说了一句，或者那句话被改过：各再交一次，也只各一次。
    for _ in range(2):
        await hand(one, events[1])
        for event in events:
            await hand(one, event, dedupe="edited")
    assert [t.inbound_event_id for t in await turns(db_session, two)] == [events[0].id]
    assert Counter(t.inbound_event_id for t in await turns(db_session, one)) == {
        events[0].id: 2,
        events[1].id: 2,
    }


async def test_each_group_message_is_judged_once(db_session):
    """同一条群消息又记了一遍账，只判断一次；群里另一位旁听的员工收到同一条，各判断各的。"""
    bot = await observing_bot(db_session)
    peer = await another_bot(db_session, bot, "data_bot", "数据助手")
    peer.group_observe, peer.group_observe_scope = "on", "负责查询库存"
    await db_session.commit()
    for each in (bot, peer):
        events = [e for e in await heard(db_session, each, "om1", "om2") if e.bot_id == each.id]
        assert len(events) == 2
        for event in events:
            message = InboundMessage.model_validate({**event.payload, "bot_id": each.id})
            await group_observe.note(db_session, each.id, message, event.id)
            await db_session.commit()
        judged = [t.inbound_event_id for t in await tasks_of(db_session, each, "group_observe")]
        assert judged == [e.id for e in events]


async def test_a_clicked_row_is_marked_once(db_session):
    """同一行按钮被两个人先后点到是两条入站：卡片只置灰一次；别的行、别的卡片各标各的。"""
    bot = await observing_bot(db_session)
    clicks = [
        ("om_card", "cols_1", "继续分析"),
        ("om_card", "cols_1", "换个角度"),
        ("om_card", "cols_2", "导出"),
        ("om_other", "cols_1", "继续分析"),
    ]
    for n, (card, row, label) in enumerate(clicks):
        event = InboundEvent(
            bot_id=bot.id,
            platform="feishu",
            platform_msg_id=f"action:{n}",
            kind="message",
            chat_type="group",
            chat_id=CHAT,
            sender_platform_user_id=f"u{n}",
            payload={"raw": {"header": {"event_type": card_replies.CLICK_EVENT}}},
            reply_context={
                card_replies.REPLY_BUTTON: {
                    "message_id": card,
                    "row": row,
                    "label": label,
                    "buttons": ["btn_1", "btn_2"],
                }
            },
        )
        db_session.add(event)
        await db_session.flush()
        await card_replies.enqueue_used(db_session, bot.id, event)
        await db_session.commit()
    marks = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    assert [
        (m.target["message_id"], m.payload["_reply_used"]["row"], m.payload["_reply_used"]["label"])
        for m in marks
    ] == [clicks[0], clicks[2], clicks[3]]
