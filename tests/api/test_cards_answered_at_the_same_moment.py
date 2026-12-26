"""整批写操作卡、飞书授权卡、技能安装：两边同时动手时以先到的为准，后到的不覆盖它。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
import respx
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import (
    Bot,
    BotSkill,
    InboundEvent,
    InteractionState,
    OutboxItem,
    Task,
    User,
    WorkTaskFeishuGrant,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import service as personal_service
from coreman.core.knowledge import installation
from coreman.core.relay.agent_client import AgentError
from coreman.core.systems_catalog import batch
from coreman.core.work_tasks import execute
from coreman.core.work_tasks import service as task_service
from coreman.runtime.worker import skill_install
from tests.api import test_bot_skills as skills
from tests.api import test_systems_batch_writes as batches
from tests.api import test_systems_write_confirm as writes
from tests.api import test_work_task_feishu_access as access
from tests.api.test_api_task_client_group_writes import group_members, group_turn
from tests.api.test_confirm_card_double_clicks import run_click
from tests.api.test_feishu_inflow import device
from tests.api.test_systems_batch_writes import fake as batch_system
from tests.api.test_systems_batch_writes import storage
from tests.api.test_systems_write_confirm import fake as system
from tests.integration.lockstep import TIMEOUT, at_once, waiting_on_locks

# 沿用这几个文件的夹具；storage 是自动生效的。
__all__ = ["batch_system", "group_members", "storage", "system"]


def row_values(row: Any) -> dict[str, Any]:
    return {c.key: getattr(row, c.key) for c in inspect(row).mapper.column_attrs if c.key != "id"}


async def card_updates(db_session: AsyncSession) -> list[str]:
    """改卡的内容；改的必须是被点的那张卡。"""
    items = (
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
        )
    ).all()
    assert {item.target["message_id"] for item in items} <= {"om_card"}
    return [str(item.payload["card"]) for item in items]


# ---- 整批写操作 ------------------------------------------------------------------------


async def press_batch(
    db_session: AsyncSession, bot: Bot, task: Task, state: InteractionState, verb: str
) -> Task:
    pressed = await writes.press(db_session, bot, task, state.id, verb)
    action = {**pressed.payload["card_action"], "event_key": batch.CARD_EVENT}
    pressed.payload = {**pressed.payload, "card_action": action}
    await db_session.commit()
    return pressed


async def batch_card(
    client: Any, app: Any, db_session: AsyncSession
) -> tuple[Bot, Task, InteractionState]:
    bot, user, task = await writes.turn(db_session, app)
    data = batches.lines(batches.row("SKU-1"), batches.row("SKU-2"))
    out = await batches.submit(client, app, task, user, data)
    assert out["status"] == "pending_confirmation", out
    assert await batches.release(app, task)
    return bot, task, await batches.state_of(db_session)


@pytest.mark.parametrize(
    ("verbs", "results", "sent"),
    [
        (("cancel", "confirm"), ["systems_batch_cancelled", "expired"], []),
        (("confirm", "cancel"), ["systems_batch_started", "expired"], ["SKU-1", "SKU-2"]),
        (("confirm", "confirm"), ["systems_batch_started", "expired"], ["SKU-1", "SKU-2"]),
    ],
)
async def test_the_first_click_on_a_batch_card_decides(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    batch_system: Any,
    verbs: tuple[str, str],
    results: list[str],
    sent: list[str],
) -> None:
    bot, task, state = await batch_card(client, app, db_session)
    clicks = [await press_batch(db_session, bot, task, state, verb) for verb in verbs]

    done = await at_once(
        db_engine,
        select(InteractionState.id).where(InteractionState.id == state.id),
        *(run_click(db_engine, c) for c in clicks),
    )

    assert done == results
    await batches.run_all(db_session, db_engine)
    assert [item["sku"] for item in batch_system.sent] == sent
    assert len(await batches.resumed(db_session)) == 1


async def test_a_stop_while_the_batch_is_being_checked_is_not_lost(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    batch_system: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认后复查权限时放开了卡片那一行：这时点的停止要算数，开跑时不能把它盖掉。"""
    bot, task, state = await batch_card(client, app, db_session)
    confirm = await press_batch(db_session, bot, task, state, "confirm")
    stop = await press_batch(db_session, bot, task, state, batch.STOP)
    checked, go = asyncio.Event(), asyncio.Event()
    check = batch.checked

    async def held(*args: Any) -> Any:
        out = await check(*args)
        checked.set()
        await go.wait()
        return out

    monkeypatch.setattr(batch, "checked", held)
    confirming = asyncio.create_task(run_click(db_engine, confirm))

    async def carry_on() -> str:
        go.set()
        return await confirming

    try:
        async with asyncio.timeout(TIMEOUT):
            await checked.wait()
            results = await at_once(
                db_engine,
                select(InteractionState.id).where(InteractionState.id == state.id),
                run_click(db_engine, stop),
                carry_on(),
            )
    finally:
        confirming.cancel()
        await asyncio.gather(confirming, return_exceptions=True)
    monkeypatch.setattr(batch, "checked", check)

    assert results == ["systems_batch_stopping", "systems_batch_started"]
    await batches.run_all(db_session, db_engine)
    assert batch_system.sent == []
    assert await batches.statuses(db_session) == ["skipped", "skipped"]


# ---- 逐条写操作的卡片更新 --------------------------------------------------------------


async def test_every_system_write_card_is_updated_once(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    system: Any,
) -> None:
    """同一次点击被重做一遍，卡片只改一次；另一张卡照样改自己的。"""
    bot, user, task = await writes.turn(db_session, app)
    # 同一个会话里的下一轮，另有一张自己的卡。
    asked = await db_session.get(InboundEvent, task.inbound_event_id)
    assert asked is not None
    again = InboundEvent(**{**row_values(asked), "platform_msg_id": "om_next"})
    db_session.add(again)
    await db_session.flush()
    later = Task(**{**row_values(task), "inbound_event_id": again.id, "dedupe_key": "next"})
    db_session.add(later)
    await db_session.commit()

    for turn in (task, later):
        (out,) = await writes.stage(client, app, turn, user, writes.draft("SKU-1"))
        assert out["status"] == "pending_confirmation", out
        assert await writes.release(app, turn)
        state = await db_session.scalar(
            select(InteractionState).where(InteractionState.status == "open")
        )
        assert state is not None
        pressed = await writes.press(db_session, bot, turn, state.id, "cancel")
        assert await run_click(db_engine, pressed) == "systems_write_cancelled"
        assert await run_click(db_engine, pressed) == "expired"

    shown = await card_updates(db_session)
    assert len(shown) == 2 and all("已取消，没有执行。" in text for text in shown)
    assert writes.posts(system) == []


@pytest.mark.usefixtures("group_members")
async def test_a_late_clicker_is_told_once_per_click(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    system: Any,
) -> None:
    """群里晚点的人：同一次点击被重做不说第二遍，他再点一次才再说一次。"""
    bot, svc, _, _, task, _ = await group_turn(db_session, app)
    await writes.stage(client, app, task, svc, writes.draft("SKU-1"))
    assert await writes.release(app, task)
    state = await writes.batch(db_session)

    async def press(name: str) -> Task:
        return await writes.press(
            db_session,
            bot,
            task,
            state.id,
            chat_type="group",
            user_id=name,
            open_id=f"ou_{name}",
        )

    assert await run_click(db_engine, await press("clicker")) == "systems_write_done"

    async def told() -> list[str]:
        sent = await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))
        return [
            item.payload["_mention_user_id"]
            for item in sent
            if "已经有人处理过了" in str(item.payload.get("markdown"))
        ]

    late = await press("late")
    for _ in range(2):
        assert await run_click(db_engine, late) == "ignored"
    assert await told() == ["late"]
    assert await run_click(db_engine, await press("late")) == "ignored"
    assert await told() == ["late", "late"]


# ---- 以本人身份操作飞书的授权卡 --------------------------------------------------------


async def asked(db_session: AsyncSession, app: Any, *, connect: bool) -> tuple[Any, ...]:
    bot, user, row, turn = await access.scene(db_session, app)
    if connect:
        await access.connected(db_session, app, bot, user)
    await access.ask(db_session, app, row, bot, turn)
    return bot, user, row, await access.only_grant(db_session)


@pytest.fixture
def grantable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scopes(*_: Any, **__: Any) -> list[str]:
        return [*access.DOCS, "offline_access"]

    monkeypatch.setattr(personal_service.permissions, "app_user_scopes", scopes)


@pytest.mark.parametrize(
    ("verbs", "first", "status", "says"),
    [
        (("approve", "decline"), "work_feishu_grant_active", "active", "已同意"),
        (("decline", "approve"), "work_feishu_grant_declined", "declined", "没有同意"),
    ],
)
async def test_the_first_answer_to_the_feishu_grant_card_stands(
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    verbs: tuple[str, str],
    first: str,
    status: str,
    says: str,
) -> None:
    bot, _, row, grant = await asked(db_session, app, connect=True)
    clicks = [await access.press(db_session, bot, grant, verb) for verb in verbs]

    results = await at_once(
        db_engine,
        select(WorkTaskFeishuGrant.id).where(WorkTaskFeishuGrant.id == grant.id),
        *(run_click(db_engine, c) for c in clicks),
    )

    assert results == [first, "expired"]
    assert (await access.only_grant(db_session)).status == status
    # 员工只被叫起来一次，卡片只写先到的那个答复。
    assert len(await access.queued(db_session, row)) == 1
    (shown,) = await card_updates(db_session)
    assert says in shown


@pytest.mark.usefixtures("grantable")
async def test_a_double_clicked_grant_card_starts_one_authorization(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, _, _, grant = await asked(db_session, app, connect=False)
    clicks = [await access.press(db_session, bot, grant, "approve") for _ in range(2)]
    with respx.mock as mock:
        started = device(mock)
        results = await at_once(
            db_engine,
            select(WorkTaskFeishuGrant.id).where(WorkTaskFeishuGrant.id == grant.id),
            *(run_click(db_engine, c) for c in clicks),
        )
    assert results == ["work_feishu_grant_authorizing", "expired"]
    assert started.call_count == 1
    # 等着的那次授权记的是先到的点击，完成后按它核对本人。
    assert (await access.only_grant(db_session)).click_task_id == clicks[0].id
    assert len(await card_updates(db_session)) == 1


@pytest.mark.usefixtures("grantable")
async def test_each_task_asking_for_feishu_access_sends_its_own_link(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """两件事先后请同一个人授权：每件各私信一条链接、各改自己的卡，重做同一次点击不多发。"""
    bot, user, _, grant = await asked(db_session, app, connect=False)
    other = await task_service.create(
        db_session, user, title="再出一张表", assignee=task_service.Assignee("bot", bot.id)
    )
    other.start_mode = "auto"
    await execute.start(db_session, other, bot=bot, trigger="chat", triggered_by={"name": "Reader"})
    await db_session.commit()
    turn = await db_session.scalar(select(Task).where(Task.session_key == f"work:{other.code}"))
    assert turn is not None
    turn.status, other.status, other.waiting_on = "running", "in_progress", None
    await db_session.commit()
    await access.ask(db_session, app, other, bot, turn)
    second = await db_session.scalar(
        select(WorkTaskFeishuGrant).where(WorkTaskFeishuGrant.id != grant.id)
    )
    assert second is not None

    with respx.mock as mock:
        device(mock)
        for one in (grant, second):
            pressed = await access.press(db_session, bot, one, "approve")
            assert await run_click(db_engine, pressed) == "work_feishu_grant_authorizing"
            assert await run_click(db_engine, pressed) == "expired"

    links = await db_session.scalars(
        select(OutboxItem).where(
            OutboxItem.kind == "send", OutboxItem.payload["_dm_fallback"].is_not(None)
        )
    )
    linked = [i for i in links if "accounts.feishu.cn" in str(i.payload["card"])]
    assert [i.target for i in linked] == [{"user_id": "human"}] * 2
    shown = await card_updates(db_session)
    assert len(shown) == 2 and all("一键授权" in text for text in shown)


# ---- 技能安装失败 ----------------------------------------------------------------------


async def test_a_failed_install_does_not_undo_an_uninstall_made_meanwhile(
    client: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """节点报失败的同时管理员卸载了它：以卸载为准，不能又变回「安装失败」。"""
    bot, skill, _ = await skills.prepare(client, db_session)
    bot_id, skill_id, owner = bot.id, skill.id, bot.created_by
    on_node, failed = asyncio.Event(), asyncio.Event()

    async def agent(*_: Any) -> None:
        on_node.set()
        await failed.wait()
        raise AgentError("synthetic", code="operation_failed", detail="synthetic")

    monkeypatch.setattr(skill_install, "call_agent", agent)
    queued = await client.post(
        f"/api/admin/bots/{bot_id}/skills/{skill_id}/install",
        json={"user_env_vars": {"API_KEY": "synthetic"}},
    )
    assert queued.status_code == 200, queued.text
    task_id = queued.json()["data"]["task_id"]
    installing = asyncio.create_task(skills.execute(db_session, db_engine, task_id))
    try:
        async with asyncio.timeout(TIMEOUT), make_session_factory(db_engine)() as admin:
            await on_node.wait()
            held = await admin.scalar(select(Bot).where(Bot.id == bot_id).with_for_update())
            row = await admin.get(BotSkill, (bot_id, skill_id))
            actor = await admin.get(User, owner)
            assert held is not None and row is not None and actor is not None
            await installation.uninstall(admin, held, row, actor)
            failed.set()
            await waiting_on_locks(db_engine, [installing])
            await admin.commit()
            finished = await installing
    finally:
        installing.cancel()
        await asyncio.gather(installing, return_exceptions=True)

    # 安装任务自己照常收尾，不会一直挂在「安装中」。
    assert finished.status == "failed"
    async with make_session_factory(db_engine)() as session:
        left = await session.get(BotSkill, (bot_id, skill_id))
        assert left is not None
        assert (left.status, left.error_message, left.install_failures) == ("uninstalled", None, 0)
