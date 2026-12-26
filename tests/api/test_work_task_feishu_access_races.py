"""以本人身份操作飞书的授权卡：他正在点、正在取消这件事时，请求、扫描、交回都以他为准。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, OutboxItem, Task, User, WorkTask, WorkTaskFeishuGrant
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools, service
from coreman.core.work_tasks import feishu_access as fa
from tests.api.test_work_task_feishu_access import (
    PURPOSE,
    ask,
    connected,
    fresh,
    only_grant,
    queued,
    scene,
)
from tests.integration.test_work_task_steps_beside_other_writers import beside


async def _another_task(db_session: AsyncSession, user: User, bot: Bot, root: int | None = None):
    """同一位员工手里的另一件事；`root`：和它同属一件大事。"""
    row = await service.create(
        db_session, user, title="另一张填写表", assignee=service.Assignee("bot", bot.id)
    )
    row.status, row.claimed_at = "in_progress", utcnow()
    if root is not None:
        row.parent_id = row.root_id = root
    await db_session.commit()
    return row


def _asks(app, row: WorkTask, bot: Bot, turn: Task) -> Callable[..., Awaitable[dict[str, Any]]]:
    """员工在 `row` 上请他同意，用另一个会话。"""

    async def step(session: AsyncSession) -> dict[str, Any]:
        return await agent_tools.invoke(
            session,
            await session.get(WorkTask, row.id),
            await session.get(Bot, bot.id),
            "request_feishu_access",
            {"purpose": PURPOSE},
            chat_task_id=turn.id,
            base_url="",
            cipher=app.state.cipher,
        )

    return step


async def test_a_card_he_is_declining_right_now_is_not_waited_for(app, db_session, db_engine):
    """另一件子任务也要请他同意时，他正在旧卡上点「不同意」：重新发一张，不去等那张答过的。"""
    bot, user, row, turn = await scene(db_session, app)
    await ask(db_session, app, row, bot, turn)
    old = await only_grant(db_session)
    sibling = await _another_task(db_session, user, bot, root=row.id)

    async with make_session_factory(db_engine)() as clicked:
        mine = await clicked.get(WorkTaskFeishuGrant, old.id, with_for_update=True)
        await fa.close(clicked, mine, "declined", "本人不同意", "他不同意：改用别的办法。")
        await clicked.flush()
        out, _ = await beside(db_engine, clicked, _asks(app, sibling, bot, turn))
    assert out["ok"], out
    sibling = await fresh(db_session, WorkTask, sibling.id)
    waiting = await db_session.get(
        WorkTaskFeishuGrant, sibling.waiting_on["grant_id"], populate_existing=True
    )
    assert (waiting.status, waiting.work_task_id) == ("asked", sibling.id)
    assert (await fresh(db_session, WorkTaskFeishuGrant, old.id)).status == "declined"
    cards = await db_session.scalars(
        select(OutboxItem.id).where(OutboxItem.dedupe_key.like("work-feishu-grant:%"))
    )
    assert len(list(cards)) == 2


async def test_a_yes_he_is_giving_right_now_needs_no_second_card(app, db_session, db_engine):
    """另一件子任务也要请他同意时，他正在旧卡上点「同意」：直接能用，不再停下来问一遍。"""
    bot, user, row, turn = await scene(db_session, app)
    await connected(db_session, app, bot, user)
    await ask(db_session, app, row, bot, turn)
    old = await only_grant(db_session)
    sibling = await _another_task(db_session, user, bot, root=row.id)

    async with make_session_factory(db_engine)() as clicked:
        mine = await clicked.get(WorkTaskFeishuGrant, old.id, with_for_update=True)
        mine.open_id, mine.platform_user_id = "ou_human", "human"
        mine.tenant_key = "tenant-test"
        await fa.activate(clicked, mine, await clicked.get(User, user.id))
        await clicked.flush()
        out, _ = await beside(db_engine, clicked, _asks(app, sibling, bot, turn))
    assert out["status"] == "already_granted", out
    assert (await only_grant(db_session)).status == "active"
    sibling = await fresh(db_session, WorkTask, sibling.id)
    assert (sibling.status, sibling.waiting_on) == ("in_progress", None)


async def test_asking_the_same_person_again_after_a_no_sends_a_new_card(app, db_session):
    """他不同意之后，同一件事又请他：新的一张要真的发出去，不能一直等一张没发的卡。"""
    bot, user, row, turn = await scene(db_session, app)
    for _ in range(2):
        assert (await ask(db_session, app, row, bot, turn))["ok"]
        grant = await db_session.get(WorkTaskFeishuGrant, row.waiting_on["grant_id"])
        await fa.close(db_session, grant, "declined", "本人不同意", "他不同意：改用别的办法。")
        row.status, row.waiting_on = "in_progress", None
        await db_session.commit()
    cards = await db_session.scalars(
        select(OutboxItem.target).where(OutboxItem.dedupe_key.like("work-feishu-grant:%"))
    )
    assert list(cards) == [{"user_id": "human"}] * 2


@pytest.mark.parametrize("cancelling", [True, False], ids=["cancelled", "renamed"])
async def test_an_answer_goes_by_what_is_being_saved_on_the_task(
    app, db_session, db_engine, cancelling: bool
):
    """他答复授权卡时，这件事正在被人改、还没写完：是取消就不再排一轮，只是改名的照样交回。"""
    bot, user, row, turn = await scene(db_session, app)
    await ask(db_session, app, row, bot, turn)
    grant_id = (await only_grant(db_session)).id
    turn.status = "succeeded"
    await db_session.commit()

    async def answers(session: AsyncSession) -> None:
        mine = await session.get(WorkTaskFeishuGrant, grant_id, with_for_update=True)
        await fa.close(session, mine, "declined", "本人不同意", "他不同意：改用别的办法。")

    async with make_session_factory(db_engine)() as person:
        mine = await person.get(WorkTask, row.id, with_for_update=True)
        if cancelling:
            await service.cancel(person, mine, await person.get(User, user.id), "不做了")
        else:
            mine.title = "改过的名字"
        await person.flush()
        await beside(db_engine, person, answers)
    row = await fresh(db_session, WorkTask, row.id)
    turns = await queued(db_session, row)
    if cancelling:
        assert (row.status, row.waiting_on, turns) == ("cancelled", None, [])
        return
    (woke,) = turns
    assert row.title == "改过的名字" and "改用别的办法" in woke.payload["work_note"]


async def test_a_card_he_is_approving_right_now_is_not_expired(app, db_session, db_engine):
    """到点扫描时他刚点了同意、还没写完：扫描让开，照常处理别的过期卡，不把同意改成过期。"""
    bot, user, row, turn = await scene(db_session, app)
    await connected(db_session, app, bot, user)
    await ask(db_session, app, row, bot, turn)
    approving = await only_grant(db_session)
    other = await _another_task(db_session, user, bot)
    await ask(db_session, app, other, bot, turn)
    lapsing = await db_session.scalar(
        select(WorkTaskFeishuGrant).where(WorkTaskFeishuGrant.work_task_id == other.id)
    )
    late = utcnow() + fa.ASK_TTL + timedelta(minutes=1)

    async def scans(session: AsyncSession) -> int:
        return await fa.tick(session, app.state.cipher, late)

    async with make_session_factory(db_engine)() as clicked:
        mine = await clicked.get(WorkTaskFeishuGrant, approving.id, with_for_update=True)
        await fa.activate(clicked, mine, await clicked.get(User, user.id))
        await clicked.flush()
        done, blocked = await beside(db_engine, clicked, scans)
    assert (done, blocked) == (1, False)
    assert (await fresh(db_session, WorkTaskFeishuGrant, approving.id)).status == "active"
    assert (await fresh(db_session, WorkTaskFeishuGrant, lapsing.id)).status == "expired"
    (woke,) = await queued(db_session, row)
    assert "已同意" in woke.payload["work_note"]
    (told,) = await queued(db_session, other)
    assert "没有点授权卡片" in told.payload["work_note"]
    # 同意过的不会再过期。
    assert await fa.tick(db_session, app.state.cipher, late) == 0
    assert (await fresh(db_session, WorkTaskFeishuGrant, approving.id)).status == "active"
