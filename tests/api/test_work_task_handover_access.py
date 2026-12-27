"""任务页上转交、换人点卡：只有能管这件事的人能做。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import service
from tests.api.conftest import login_as
from tests.api.test_work_tasks import _feishu_bot, _member


async def _led_task(
    client: httpx.AsyncClient, db_session: AsyncSession, bob: User
) -> tuple[WorkTask, WorkTask]:
    """alice 建了一件 AI 员工牵头的事，下面有一张问 bob 的卡。"""
    bot = await _feishu_bot(db_session)
    alice = await login_as(client, db_session, display_name="alice")
    body = {"title": "上线新页面", "assignee": {"type": "bot", "id": str(bot.id)}}
    code = (await client.post("/api/admin/work-tasks", json=body)).json()["data"]["code"]
    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == code))
    question = WorkTask(
        title="问：用哪个名字？",
        brief="[问题]\n名字",
        status="todo",
        parent_id=row.id,
        root_id=row.id,
        requester_bot_id=bot.id,
        assignee_user_id=bob.id,
        principal_user_id=alice.id,
        ask=service.make_ask(
            kind="question",
            to_user_id=bob.id,
            question="用哪个名字？",
            options=[{"key": "a", "label": "A"}],
        ),
    )
    db_session.add(question)
    await db_session.commit()
    return row, question


async def _card(db_session: AsyncSession, question: WorkTask) -> tuple[str, Any]:
    await db_session.refresh(question)
    return question.ask["id"], question.ask["to_user_id"]


@pytest.mark.parametrize(
    "how",
    [{}, {"mode": "card"}, {"mode": "whole", "children": "stop"}],
    ids=["auto", "card", "all"],
)
async def test_an_outsider_can_neither_hand_over_nor_redirect_a_card(
    client: httpx.AsyncClient, db_session: AsyncSession, how: dict[str, str]
) -> None:
    """换成问自己再自己点，等于替别人拿主意：和这件事无关的成员一律不行。"""
    bob = await _member(db_session, "bob")
    row, question = await _led_task(client, db_session, bob)
    before = await _card(db_session, question)
    bot_id = row.assignee_bot_id

    client.cookies.clear()
    carol = await login_as(client, db_session, display_name="carol")
    body = {"assignee": {"type": "human", "id": str(carol.id)}, **how}
    # 从整件事上换，和从那个问题自己的页面上换，都一样。
    for code in (row.code, question.code):
        refused = await client.post(f"/api/admin/work-tasks/{code}/assign", json=body)
        assert refused.status_code == 403, refused.text
    assert await _card(db_session, question) == before
    await db_session.refresh(row)
    assert (row.assignee_bot_id, row.assignee_user_id, question.status) == (bot_id, None, "todo")
    moved = select(WorkTaskEvent.id).where(WorkTaskEvent.kind.in_(("card_passed", "handoff")))
    assert await db_session.scalar(moved.where(WorkTaskEvent.actor_id == str(carol.id))) is None


async def test_a_finished_task_is_not_handed_over(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bob = await _member(db_session, "bob")
    row, question = await _led_task(client, db_session, bob)
    before = await _card(db_session, question)
    row.status = "done"
    await db_session.commit()
    carol = await _member(db_session, "carol")
    await db_session.commit()
    refused = await client.post(
        f"/api/admin/work-tasks/{row.code}/assign",
        json={"assignee": {"type": "human", "id": str(carol.id)}},
    )
    assert refused.status_code == 409 and "已结束" in refused.text, refused.text
    assert await _card(db_session, question) == before
