"""选择题的答案同时来两份，或答完同时提交两次：每样只发一份；换一个人、换一题照样各发各的。"""

from __future__ import annotations

from collections import Counter

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import outbox
from coreman.core.chat import interactions
from coreman.core.db.models import Bot, InteractionState, OutboxItem, Task
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.core.wecom.cards import question_task_id
from coreman.runtime.worker.card_actions import CardActionHandler
from coreman.runtime.worker.choice_flow import advance_choice
from tests.fakes.fake_relay import FakeRelay
from tests.integration.lockstep import at_once
from tests.integration.test_card_actions import Q1, Q2, _card_task, _outbox, _state
from tests.integration.test_chat_handler import chat_task
from tests.integration.test_choice_submit import _run as run_submit
from tests.integration.test_choice_submit import _submit_task, _submitted_state
from tests.integration.worker_helpers import build_ctx, seed_bot

Q3 = {**Q2, "question": "第三题"}


async def asked(
    session: AsyncSession, bot: Bot, user: str, questions: list[dict]
) -> InteractionState:
    """发给这个人的一份新问卷；他上一份从此作废。"""
    st = await _state(session, bot, questions=questions, user=user)
    st.task_id_prefix = f"choice@sales_bot@{user}@{st.id.hex}"
    await session.commit()
    return st


async def pressed(session: AsyncSession, bot: Bot, st: InteractionState, index: int) -> Task:
    user = st.state["context"]["platform_user_id"]
    task, _ = await _card_task(
        session,
        bot,
        task_id=question_task_id(st.task_id_prefix or "", index),
        selected={"choice_answer": ["opt_0"]},
        user=user,
    )
    return task


async def sent_to(session: AsyncSession, user: str) -> list[str]:
    """推给这个人的消息：题目说明取第一行，卡片取编号。"""
    return [
        item.payload["markdown"].splitlines()[0]
        if "markdown" in item.payload
        else item.payload["card"]["task_id"]
        for item in await _outbox(session)
        if item.kind == "send" and item.target["chat_id"] == user
    ]


async def submits(session: AsyncSession) -> list[str]:
    found = await session.scalars(select(Task).where(Task.kind == "choice_submit"))
    return sorted(task.payload["state_id"] for task in found)


@pytest.mark.parametrize("last", [False, True])
async def test_two_clicks_on_one_question_move_on_once(
    db_engine: AsyncEngine, db_session: AsyncSession, last: bool
) -> None:
    """两个工作进程同时处理同一题的两次点击，都读到「还没答」：下一题、提交都只有一份。"""
    bot, _, _ = await seed_bot(db_session)
    st = await asked(db_session, bot, "zs", [Q1] if last else [Q1, Q2])
    clicks = [await pressed(db_session, bot, st, 0) for _ in range(2)]

    await at_once(
        db_engine,
        select(InteractionState.id).where(InteractionState.id == st.id),
        *(CardActionHandler().run(build_ctx(db_engine, click)) for click in clicks),
    )

    pushed = await sent_to(db_session, "zs")
    if last:
        assert pushed == [msg("choice_generating")]
        assert await submits(db_session) == [str(st.id)]
    else:
        assert len(pushed) == 2 and pushed[1] == f"{st.task_id_prefix}@1"
        assert await submits(db_session) == []


async def test_every_person_gets_every_question(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """两个人先后各答两份三道题的问卷：谁的哪一份、哪一题都不少，每份提交一次。"""
    bot, _, _ = await seed_bot(db_session)
    expected = []
    for done in range(2):
        states = [await asked(db_session, bot, user, [Q1, Q2, Q3]) for user in ("zs", "ls")]
        expected += [str(st.id) for st in states]
        for index in range(3):
            for st in states:
                click = await pressed(db_session, bot, st, index)
                await CardActionHandler().run(build_ctx(db_engine, click))

        for user, st in zip(("zs", "ls"), states, strict=True):
            pushed = (await sent_to(db_session, user))[done * 5 :]
            assert len(pushed) == 5 and pushed[4] == msg("choice_generating"), pushed
            assert pushed[1::2] == [f"{st.task_id_prefix}@{n}" for n in (1, 2)]
            assert pushed[0] != pushed[2]
    assert await submits(db_session) == sorted(expected)


async def typed(engine: AsyncEngine, bot_id, task: Task, state_id, index: int) -> None:  # type: ignore[no-untyped-def]
    """工作进程把一条文字当作第 `index` 题的答案。"""
    async with make_session_factory(engine)() as session:
        bot = await session.get(Bot, bot_id)
        st = await session.get(InteractionState, state_id)
        assert bot is not None and st is not None
        user = st.state["context"]["platform_user_id"]
        await advance_choice(
            session,
            ctx=build_ctx(engine, task),
            bot=bot,
            st=st,
            questions=st.state["questions"],
            answers=["甲", "乙"][: index + 1],
            index=index,
            chat_id=user,
            chat_type="single",
            platform_user_id=user,
            icon_url="",
        )
        await session.commit()


async def test_typed_answers_update_each_card_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """飞书里打字作答，原来的卡片要换成「已回答」：同一题只换一次，每个人每一份的每一题都换。"""
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    said = [await chat_task(db_session, bot, "甲") for _ in range(2)]
    expected = []
    for user in ("zs", "ls", "zs"):
        st = await asked(db_session, bot, user, [Q1, Q2])
        for index in range(2):
            card_id = question_task_id(st.task_id_prefix or "", index)
            sent = await db_session.scalar(
                select(OutboxItem).where(OutboxItem.payload["card"]["task_id"].astext == card_id)
            ) or await outbox.add(
                db_session,
                bot_id=bot.id,
                platform="feishu",
                kind="send",
                dedupe_key=f"asked:{st.id}",
                target={"chat_id": user},
                payload={"card": {"task_id": card_id}},
            )
            assert sent is not None
            sent.status = "sent"
            sent.payload = {**sent.payload, "_feishu_message_id": f"om_{len(expected)}"}
            expected.append(f"om_{len(expected)}")
            await interactions.patch_state(db_session, st.id, {"waiting_for_text": True})
            await db_session.commit()
            await at_once(
                db_engine,
                select(InteractionState.id).where(InteractionState.id == st.id),
                *(typed(db_engine, bot.id, task, st.id, index) for task in said),
            )
    updated = [i.target["message_id"] for i in await _outbox(db_session) if i.kind == "card_update"]
    assert updated == expected


async def test_a_repeated_submit_is_told_once_per_submit(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """已经提交过的问卷又来一轮提交：这一轮被两个工作进程各处理一遍也只说一句；别人的、他自己下一份的照说。"""
    bot, relay, _ = await seed_bot(db_session)
    fake = FakeRelay("submit_round")
    for user in ("zs", "ls", "zs"):
        st, _ = await _submitted_state(db_session, bot, relay, user=user)
        await interactions.set_status(db_session, st.id, "submitted")
        task = await _submit_task(db_session, bot, st, user=user)
        for _ in range(2):
            await run_submit(db_engine, task, fake)
    told = [(i.target["chat_id"], i.payload["markdown"]) for i in await _outbox(db_session)]
    assert Counter(told) == {
        ("zs", msg("choice_duplicate")): 2,
        ("ls", msg("choice_duplicate")): 1,
    }
    assert fake.requests == []
