"""不出声的任务回合暂存了写操作：收尾时确认卡照样发出；别的不出声的回合什么都不往外发。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import InteractionState, OutboxItem, Task, User, UserReached
from coreman.core.systems_catalog import confirm
from coreman.runtime.worker.chat import collaboration
from tests.integration import test_api_task_clients as api_tasks
from tests.integration.test_background_runs import (
    LiveRelay,
    feishu_bot,
    feishu_task,
    plain_turn,
    run_chat,
)
from tests.integration.test_work_background_handback import _owner, _start_turn, _subtask
from tests.integration.worker_helpers import build_ctx

ITEM = {
    "system": "stock",
    "system_name": "库存",
    "operation_id": "createDraft",
    "method": "POST",
    "path": "/api/stock/documents",
    "summary": "建草稿单",
    "risk": "write",
    "note": {"title": "建一张草稿单", "target": "草稿单"},
    "body": {"sku": "SKU-1"},
}


async def _staged(
    engine: AsyncEngine, session: AsyncSession, task: Task, user_id: Any
) -> uuid.UUID:
    """这一轮里提交过一个写操作：按 `propose` 的样子记一批。"""
    state = InteractionState(
        bot_id=task.bot_id,
        kind=confirm.KIND,
        scope_key=str(task.id),
        status="open",
        state={
            "origin_task_id": task.id,
            "user_id": str(user_id),
            "chat_id": "oc_dm",
            "chat_type": "single",
            "count": 1,
            "enc": confirm.seal(build_ctx(engine, task).cipher, task.id, [ITEM]),
        },
    )
    session.add(state)
    await session.commit()
    return state.id


async def _confirm_cards(session: AsyncSession) -> list[OutboxItem]:
    items = await session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))
    return [i for i in items if str(i.dedupe_key).startswith("systems-write:")]


async def test_a_silent_task_turn_still_sends_the_confirmation_card(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await feishu_bot(db_session)
    _, child = await _subtask(db_session, bot)
    owner = await _owner(db_session)
    db_session.add(UserReached(bot_id=bot.id, user_id=owner.id, platform_chat_id="oc_dm"))
    task = await _start_turn(db_session, child)
    state_id = await _staged(db_engine, db_session, task, owner.id)
    await run_chat(db_engine, task, LiveRelay(chats=[plain_turn("我先停在这里")]))

    (card,) = await _confirm_cards(db_session)
    assert card.bot_id == bot.id and card.target == {"chat_id": "oc_dm"}
    # 这一轮说的话照旧不发给谁，只交回牵头的任务。
    sends = await db_session.scalars(select(OutboxItem))
    assert not [i for i in sends if "我先停在这里" in str(i.payload)]
    state = await db_session.get(InteractionState, state_id, populate_existing=True)
    assert state is not None and state.state["sent"] is True
    await db_session.refresh(child)
    assert child.status == "waiting" and child.waiting_on["write_card"]
    assert "会私聊发给他" in child.waiting_on["human_text"]


async def test_a_silent_task_turn_that_failed_drops_its_writes(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await feishu_bot(db_session)
    _, child = await _subtask(db_session, bot)
    owner = await _owner(db_session)
    task = await _start_turn(db_session, child)
    state_id = await _staged(db_engine, db_session, task, owner.id)
    await run_chat(db_engine, task, LiveRelay(chats=[['data: {"error": {"message": "x"}}\n\n']]))
    assert await _confirm_cards(db_session) == []
    state = await db_session.get(InteractionState, state_id, populate_existing=True)
    assert state is not None and state.status == "cancelled"


@pytest.mark.parametrize("origin", ["observe", "dispatch", "helper"])
async def test_turns_that_must_not_speak_send_no_card(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    """旁听插话、调度判断、被别的员工求助的那一轮：本来就不往外发，暂存了也不发。"""
    bot, _ = await feishu_bot(db_session)
    owner = await _owner(db_session)
    task = await feishu_task(db_session, bot, "看一下", chat_type="group")
    if origin == "helper":

        async def silent(session: Any, ctx: Any, pre: Any, verdict: Any) -> Any:
            return verdict, True

        monkeypatch.setattr(collaboration, "final_transition", silent)
    else:
        task.payload = {**task.payload, "origin": origin}
        await db_session.commit()
    await _staged(db_engine, db_session, task, owner.id)
    await run_chat(db_engine, task, LiveRelay(chats=[plain_turn()]))
    assert await _confirm_cards(db_session) == []


async def test_a_silent_api_task_sends_no_card(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """业务系统接口发起的静默任务：结果只经查询接口返回，就算同时带着任务回合的记号也不发卡。"""
    _, member, client = await api_tasks._silent_setup(db_session)
    await api_tasks._create(
        db_session, client, silent=True, allowed_writes=["profile_admin.saveDraft"]
    )
    task = await api_tasks._claim(db_session)
    task.payload = {**task.payload, "work_silent": True}
    await db_session.commit()
    user = await db_session.scalar(select(User).where(User.id == member.id))
    assert user is not None
    await _staged(db_engine, db_session, task, user.id)
    await api_tasks._run(db_engine, task)
    assert list(await db_session.scalars(select(OutboxItem))) == []
