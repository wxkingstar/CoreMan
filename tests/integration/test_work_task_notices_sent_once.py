"""任务平台发给人的话：同一件事重复处理只发一份，换了人、换了问题、换了时间的照样发。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from coreman.core.db.models import (
    Bot,
    InteractionState,
    OutboxItem,
    Setting,
    Task,
    User,
    UserReached,
    WorkTask,
    WorkTaskWatcher,
)
from coreman.core.work_tasks import cards, chat_create, due, execute, progress, service
from tests.integration.test_work_task_cards import BASE, _handed, _person, _sends
from tests.integration.test_work_task_chat_create import _args
from tests.integration.test_work_task_chat_create import _click as _press
from tests.integration.test_work_task_chat_create import _setup as _dm
from tests.integration.test_work_task_progress import (
    GROUP,
    _mark_sent,
    _progress_items,
    _tool,
)
from tests.integration.test_work_task_progress import _setup as _group_task
from tests.integration.worker_helpers import seed_bot


async def _all(db_session, *, kind: str = "send") -> list[OutboxItem]:
    return list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.kind == kind).order_by(OutboxItem.id)
        )
    )


async def _own_tasks(db_session, *titles: str, **fields) -> tuple[Bot, User, list[WorkTask]]:
    """alice 自己提的几件事，提醒由 `bot` 发。"""
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    alice = await _person(db_session, "alice")
    db_session.add(Setting(key=cards.NOTIFIER_SETTING, value=str(bot.id)))
    rows = [await service.create(db_session, alice, title=title, **fields) for title in titles]
    await db_session.commit()
    return bot, alice, rows


# ---- 问题答了、转了、做完了 ----


async def test_an_answered_card_is_closed_once(db_session):
    """两处都要收同一张卡：以先写的结果为准；同一张卡后来又有进展、别的卡，照样改。"""
    _, _, _, _, row = await _handed(db_session)
    first, second = row.ask["id"], uuid.uuid4().hex
    await cards._send_ask(db_session, row, BASE)
    row.ask = {**row.ask, "id": second}
    await cards._send_ask(db_session, row, BASE)
    for i, item in enumerate(await _all(db_session)):
        await _mark_sent(db_session, item, f"om_{i}")

    await cards.close_ask(db_session, row, first, "bob：我自己做", BASE)
    await cards.close_ask(db_session, row, first, "上级任务已取消", BASE)
    await cards.close_ask(db_session, row, first, "已合并", BASE, step="shipped")
    await cards.close_ask(db_session, row, second, "bob：不归我管", BASE)
    await db_session.commit()
    closed = await _all(db_session, kind="card_update")
    assert [item.target["message_id"] for item in closed] == ["om_0", "om_0", "om_1"]
    said = ["bob：我自己做", "已合并", "bob：不归我管"]
    assert all(line in str(item.payload["card"]) for line, item in zip(said, closed, strict=True))


async def test_everyone_concerned_hears_about_each_finish_once(db_session):
    """做完了发起人、关注的人各收一张，重复处理不再发；重开之后又做完，再告诉一次。"""
    _, alice, bob, carol, row = await _handed(db_session)
    db_session.add(WorkTaskWatcher(work_task_id=row.id, user_id=carol.id))
    for said in ("开好了", "重开后又开好了"):
        row.status, row.ask = "in_progress", None
        await db_session.commit()
        await service.complete(db_session, row, bob, said)
        await db_session.flush()
        await db_session.refresh(row)
        for _ in range(2):
            await cards.sync(
                db_session,
                row,
                before_ask=None,
                before_status="in_progress",
                actor_id=bob.id,
                base_url=BASE,
            )
        await db_session.commit()
        await db_session.refresh(row)
    for name in ("alice", "carol"):
        got = [str(item.payload["card"]) for item in await _sends(db_session, name)]
        assert len(got) == 2, name
        assert "已完成：开好了" in got[0] and "已完成：重开后又开好了" in got[1]


async def test_the_requester_hears_about_each_transfer_once(db_session):
    """bob 转给 carol、carol 又转给 dave：每转一次告诉提出人一次，同一次重复处理不再发。"""
    _, _, bob, carol, row = await _handed(db_session)
    dave = await _person(db_session, "dave")
    for giver, taker in ((bob, carol), (carol, dave)):
        before = row.ask
        await service.answer(
            db_session,
            row,
            giver,
            ask_id=before["id"],
            option="transfer",
            assignee=service.Assignee("human", taker.id),
        )
        await db_session.flush()
        for _ in range(2):
            await cards.sync(
                db_session,
                row,
                before_ask=before,
                before_status="todo",
                actor_id=giver.id,
                base_url=BASE,
            )
        await db_session.commit()
    told = [str(item.payload["card"]) for item in await _sends(db_session, "alice")]
    assert len(told) == 2 and "carol" in told[0] and "dave" in told[1]
    # 接手的人各收到一张问他的卡。
    assert [len(await _sends(db_session, who)) for who in ("carol", "dave")] == [1, 1]


async def test_two_different_proposals_in_one_turn_each_get_a_card(db_session):
    """同样的提议不出第二张；上一张取消之后又提，照样再出一张，人才有得点。"""
    bot, alice, bob, turn = await _dm(db_session)

    async def propose(title: str) -> None:
        args = {**_args("human", bob.id), "title": title}
        made = await chat_create.propose(db_session, bot=bot, chat_task=turn, user=alice, args=args)
        assert made["status"] == "pending_confirmation"
        await db_session.commit()

    for title in ("核对商城促销", "核对会员价", "核对商城促销"):
        await propose(title)
    sent = [str(item.payload["card"]) for item in await _all(db_session)]
    assert len(sent) == 2 and "核对商城促销" in sent[0] and "核对会员价" in sent[1]

    first = await db_session.scalar(
        select(InteractionState.id).where(
            InteractionState.state["draft"]["title"].astext == "核对商城促销"
        )
    )
    await _press(db_session, bot, turn, first, user="alice", verb="cancel")
    await propose("核对商城促销")
    sent = [str(item.payload["card"]) for item in await _all(db_session)]
    assert len(sent) == 3 and "核对商城促销" in sent[2]


# ---- 截止、没人答的提醒 ----


async def test_one_reminder_per_task_and_deadline(db_session):
    """截止改走又改回来，同一个时间不提醒第二次；改成新的时间、到了截止、别的任务，各提醒各的。"""
    # 固定在同一天里改几个小时：只按日期记的话，改过的时间就不提醒了。
    at = datetime(2099, 6, 1, 10, tzinfo=UTC)
    _, alice, (row, _) = await _own_tasks(db_session, "交季度预算", "交年度预算", due_at=at)
    later = at - timedelta(hours=20)

    async def reminded() -> list[str]:
        await due.tick(db_session, later, BASE)
        await db_session.commit()
        return [str(item.payload["card"]["header"]) for item in await _all(db_session)]

    assert sorted("季度" in card for card in await reminded()) == [False, True]
    for moment in (at + timedelta(days=9), at):
        await service.update(db_session, row, alice, fields={"due_at": moment})
    await db_session.commit()
    assert len(await reminded()) == 2

    at += timedelta(hours=2)
    await service.update(db_session, row, alice, fields={"due_at": at})
    await db_session.commit()
    cards_now = await reminded()
    assert len(cards_now) == 3 and "季度" in cards_now[2]
    later = at + timedelta(minutes=1)
    cards_now = await reminded()
    # 两件都过了截止：各再提醒一次「已超期」。
    assert len(cards_now) == 5 and all("已超期" in card for card in cards_now[3:])


async def _nudges(db_session) -> list[OutboxItem]:
    return [item for item in await _all(db_session) if "还在等你：" in str(item.payload)]


async def _asked_in_group(db_session) -> tuple[WorkTask, WorkTask, datetime]:
    """群里问了 alice 一个问题，卡已发出、过了该提醒的时候：整件事、那个问题、现在几点。"""
    lead, _, _, root = await _group_task(db_session)
    await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {"question": "作废还是放宽？", "options": ["作废", "放宽"], "must": "only_he"}
        | {"context": "背景"},
    )
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_card")
    question = await db_session.scalar(
        select(WorkTask).where(WorkTask.root_id == root.id, WorkTask.id != root.id)
    )
    return root, question, datetime.now(UTC) + due.ASK_REMIND_AFTER + timedelta(seconds=5)


async def test_a_question_asked_again_is_reminded_again(db_session):
    """同一件里换了一个问题：前一个提醒过，不顶掉这一个的提醒。"""
    _, question, later = await _asked_in_group(db_session)
    for text in ("作废还是放宽？", "放宽到几天？"):
        # 卡发出去有一阵了：新问题另发一张，不在旧卡上改。
        await db_session.execute(update(OutboxItem).values(sent_at=later - timedelta(hours=2)))
        question.ask = {**question.ask, "id": uuid.uuid4().hex, "question": text}
        await progress.refresh(db_session, question, base_url=BASE)
        await db_session.commit()
        for item in await _all(db_session):
            if item.status == "pending":
                await _mark_sent(db_session, item, f"om_{item.id}")
        assert await due.remind_asks(db_session, later) == 1
        assert await due.remind_asks(db_session, later) == 0
        await db_session.commit()
    nudges = await _nudges(db_session)
    assert ["放宽到几天" in item.payload["markdown"] for item in nudges] == [False, True]
    assert all(item.target["chat_id"] == GROUP for item in nudges)


@pytest.mark.parametrize("priority", ["normal", "urgent"])
async def test_an_urgent_question_is_reminded_sooner(db_session, priority):
    """平常的等一小时再提醒，紧急的十分钟；提醒里写明要他做什么。"""
    _, question, late = await _asked_in_group(db_session)
    question.priority = priority
    question.ask = {**question.ask, "todo": "选一种处理办法"}
    await db_session.commit()
    soon = late - due.ASK_REMIND_AFTER + due.ASK_REMIND_URGENT
    assert await due.remind_asks(db_session, soon) == (1 if priority == "urgent" else 0)
    assert await due.remind_asks(db_session, late) == (0 if priority == "urgent" else 1)
    (nudge,) = await _nudges(db_session)
    assert "要你做：选一种处理办法" in nudge.payload["markdown"]


# ---- 代表人的私聊 ----


async def _with_employee(db_session) -> tuple[Bot, User, WorkTask]:
    """alice 派给 AI 员工的一件事，她和它私聊过。"""
    bot, alice, (row,) = await _own_tasks(db_session, "查上周退货率")
    db_session.add(UserReached(bot_id=bot.id, user_id=alice.id, platform_chat_id="oc_dm"))
    row.assignee_bot_id, row.start_mode = bot.id, "manual"
    await db_session.commit()
    return bot, alice, row


async def test_each_start_is_announced_in_the_dm(db_session):
    """做完一轮又叫它开工：每次都在私聊里说一句，不会因为说过一次就不说了。"""
    bot, _, row = await _with_employee(db_session)
    for name in ("alice", "bob"):
        await execute.start(
            db_session, row, bot=bot, trigger="web", triggered_by={"name": name}, note=name
        )
        await db_session.execute(update(Task).values(status="succeeded"))
        # 又退回到等人叫它开工。
        row.status, row.claimed_at, row.waiting_on = "todo", None, None
        await db_session.commit()
    said = [item.payload["markdown"] for item in await _all(db_session)]
    assert len(said) == 2 and all(row.code in line for line in said)
    # 说了开工的，每次都真的排上了一轮。
    assert len(list(await db_session.scalars(select(Task.id)))) == 2
    assert "alice在任务页叫" in said[0] and "bob在任务页叫" in said[1]


async def test_the_result_of_a_recheck_is_told_once(db_session):
    """同一轮复查收尾处理了两遍只说一次；下一轮复查、同一轮里别的任务，照样说。"""
    bot, alice, row = await _with_employee(db_session)
    other = await service.create(db_session, alice, title="另一件")
    row.status = other.status = "in_progress"
    await db_session.commit()
    for task, turn, state in (
        (row, 41, "做完了"),
        # 第二遍收尾时状态可能已经变了，还是同一轮。
        (row, 41, "等你验收"),
        (row, 42, "又做完了"),
        (other, 41, "别的做完了"),
    ):
        await execute.speak_after_recheck(
            db_session, task, bot_id=bot.id, chat_task_id=turn, state=state, base_url=BASE
        )
    await db_session.commit()
    said = [item.payload["markdown"].splitlines()[1] for item in await _all(db_session)]
    assert said == ["做完了", "又做完了", "别的做完了"]
