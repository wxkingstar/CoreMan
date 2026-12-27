"""整批写操作的确认卡：群里别人点、过期后点确认、过期后重新发起。"""

from __future__ import annotations

import copy
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    InboundEvent,
    InteractionState,
    OutboxItem,
    SystemCall,
    Task,
)
from coreman.core.systems_catalog import batch, confirm
from coreman.core.timeutils import utcnow
from tests.api.test_api_task_client_group_writes import group_members, group_turn  # noqa: F401
from tests.api.test_systems_batch_writes import (  # noqa: F401  fixture
    buttons,
    click,
    fake,
    lines,
    release,
    row,
    run_all,
    small_trial,
    state_of,
    statuses,
    storage,
    submit,
    updates,
)
from tests.api.test_systems_write_confirm import press, run_click, turn


async def group_click(
    db_session: AsyncSession, db_engine: Any, bot: Any, task: Task, verb: str, who: str
) -> str:
    """群成员 `who` 在群里的整批写操作卡上点一下，返回处理结果。"""
    state = await state_of(db_session)
    pressed = await press(
        db_session, bot, task, state.id, verb, chat_type="group", user_id=who, open_id=f"ou_{who}"
    )
    # `press` 点的是逐条写操作的卡：换成整批那种卡的事件名。
    action = {**pressed.payload["card_action"], "event_key": batch.CARD_EVENT}
    event = await db_session.get(InboundEvent, pressed.inbound_event_id)
    raw = copy.deepcopy(event.payload)
    raw["raw"]["event"]["action"]["value"] = action
    event.payload = raw
    pressed.payload = {**pressed.payload, "card_action": action}
    await db_session.commit()
    return await run_click(db_session, db_engine, pressed)


async def told_too_late(db_session: AsyncSession) -> list[str]:
    """收到「已经有人处理过」说明的人。"""
    items = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("%:card_taken")).order_by(OutboxItem.id)
    )
    found = list(items)
    assert all("已经有人处理过" in item.payload["markdown"] for item in found)
    return [item.payload["_mention_user_id"] for item in found]


async def cards(db_session: AsyncSession, state_id: uuid.UUID) -> list[OutboxItem]:
    """这一批发出过的确认卡，按先后。"""
    items = await db_session.scalars(
        select(OutboxItem)
        .where(OutboxItem.kind == "send", OutboxItem.dedupe_key.contains(str(state_id)))
        .order_by(OutboxItem.id)
    )
    return [item for item in items if ":notice:" not in item.dedupe_key]


async def test_only_whoever_confirmed_a_group_batch_can_carry_on_or_stop_it(
    client,
    app,
    db_session,
    db_engine,
    fake,  # noqa: F811
    small_trial,  # noqa: F811
    group_members,  # noqa: F811
) -> None:
    """业务系统代发到群的整批写操作：确认之后按确认人执行，继续、停止只认他；
    别人点了不算，并在群里告诉他已经有人处理过。"""
    bot, svc, clicker, _, task, _ = await group_turn(db_session, app)
    clicker_id = clicker.id
    skus = [f"S{i}" for i in range(12)]
    out = await submit(client, app, task, svc, lines(*(row(sku) for sku in skus)))
    assert out["status"] == "pending_confirmation", out
    assert await release(app, task)
    assert await group_click(db_session, db_engine, bot, task, "confirm", "clicker") == (
        "systems_batch_started"
    )
    await run_all(db_session, db_engine)  # 试跑几项之后停下，等人决定
    trial = [s["sku"] for s in fake.sent]  # type: ignore[attr-defined]
    assert trial == skus[: batch.TRIAL_ITEMS]

    for verb in (batch.GO, batch.STOP, "cancel"):
        assert await group_click(db_session, db_engine, bot, task, verb, "late") == "ignored"
    assert await told_too_late(db_session) == ["late"] * 3
    assert await run_all(db_session, db_engine) == 0
    assert [s["sku"] for s in fake.sent] == trial  # type: ignore[attr-defined]
    assert (await state_of(db_session)).state["paused"]

    assert await group_click(db_session, db_engine, bot, task, batch.GO, "clicker") == (
        "systems_batch_resumed"
    )
    await run_all(db_session, db_engine)
    assert await statuses(db_session) == ["ok"] * 12
    ran_as = await db_session.scalars(
        select(SystemCall.user_id).where(SystemCall.outcome == "confirmed_ok")
    )
    assert set(ran_as) == {clicker_id}
    assert len(await told_too_late(db_session)) == 3  # 确认人自己点的不提示


async def test_only_whoever_confirmed_a_group_batch_can_pick_it_up_after_it_ended(
    client,
    app,
    db_session,
    db_engine,
    fake,  # noqa: F811
    small_trial,  # noqa: F811
    group_members,  # noqa: F811
) -> None:
    """结束之后卡上的「继续剩余」「重试失败的」同样只认确认人。"""
    bot, svc, _, _, task, _ = await group_turn(db_session, app)
    skus = ["DOWN0", *(f"S{i}" for i in range(1, 12))]
    await submit(client, app, task, svc, lines(*(row(sku) for sku in skus)))
    assert await release(app, task)
    await group_click(db_session, db_engine, bot, task, "confirm", "clicker")
    await run_all(db_session, db_engine)
    assert await group_click(db_session, db_engine, bot, task, batch.STOP, "clicker") == (
        "systems_batch_stopped"
    )
    ended = ["http_error", *["ok"] * 4, *["skipped"] * 7]
    assert await statuses(db_session) == ended

    for verb in (batch.CONTINUE, batch.RETRY):
        assert await group_click(db_session, db_engine, bot, task, verb, "late") == "ignored"
    assert await told_too_late(db_session) == ["late"] * 2
    assert await run_all(db_session, db_engine) == 0 and await statuses(db_session) == ended

    for verb in (batch.CONTINUE, batch.RETRY):
        assert await group_click(db_session, db_engine, bot, task, verb, "clicker") == (
            "systems_batch_resumed"
        )
        await run_all(db_session, db_engine)
    assert [s["sku"] for s in fake.sent] == [*skus, "DOWN0"]  # type: ignore[attr-defined]


async def test_anyone_in_the_group_can_send_an_expired_batch_again(
    client,
    app,
    db_session,
    db_engine,
    fake,  # noqa: F811
    group_members,  # noqa: F811
) -> None:
    """群里的卡没人点、过期了：群里能用这位员工的人都能重新发起，之后谁确认就以谁的身份执行。"""
    bot, svc, _, late, task, _ = await group_turn(db_session, app)
    late_id = late.id
    await submit(client, app, task, svc, lines(row("A")))
    assert await release(app, task)
    state = await state_of(db_session)
    state.status = "expired"  # 清理任务已经来过
    await db_session.commit()
    assert await group_click(db_session, db_engine, bot, task, confirm.RESEND, "clicker") == (
        "systems_batch_resent"
    )
    assert await group_click(db_session, db_engine, bot, task, "confirm", "late") == (
        "systems_batch_started"
    )
    await run_all(db_session, db_engine)
    assert [s["sku"] for s in fake.sent] == ["A"]  # type: ignore[attr-defined]
    ran_as = await db_session.scalars(
        select(SystemCall.user_id).where(SystemCall.outcome == "confirmed_ok")
    )
    assert list(ran_as) == [late_id]


async def expired_card(  # type: ignore[no-untyped-def]
    client, app, db_session, *skus: str
) -> tuple[Any, Task, InteractionState]:
    """一批写操作的卡发出之后过了有效期，没有人点过，清理任务也还没来。"""
    bot, user, task = await turn(db_session, app)
    await submit(client, app, task, user, lines(*(row(sku) for sku in skus)))
    assert await release(app, task)
    state = await state_of(db_session)
    state.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    return bot, task, state


async def queued_runs(db_session: AsyncSession) -> list[int]:
    return list(await db_session.scalars(select(Task.id).where(Task.kind == batch.RUN_KIND)))


@pytest.mark.parametrize("verb", ["confirm", "cancel"])
async def test_an_expired_batch_card_runs_nothing_and_offers_to_send_it_again(
    client,
    app,
    db_session,
    db_engine,
    fake,  # noqa: F811
    verb: str,
) -> None:
    bot, task, state = await expired_card(client, app, db_session, "A", "B")
    assert await click(db_session, db_engine, bot, task, state.id, verb) == "expired"
    assert await queued_runs(db_session) == [] and fake.sent == []  # type: ignore[attr-defined]
    assert await statuses(db_session) == ["pending", "pending"]
    assert (await state_of(db_session)).status == "expired"
    [shown] = await updates(db_session)
    assert "已过期" in str(shown) and buttons(shown) == {"重新发起": confirm.RESEND}


async def test_an_expired_batch_is_sent_again_and_still_runs_only_once(
    client,
    app,
    db_session,
    db_engine,
    fake,  # noqa: F811
) -> None:
    """重新发起：同一份内容发一张新卡，确认后只执行一遍；旧卡写明已换新卡。"""
    bot, task, state = await expired_card(client, app, db_session, "A", "B", "C")
    state_id = state.id
    assert await click(db_session, db_engine, bot, task, state_id, confirm.RESEND) == (
        "systems_batch_resent"
    )
    old, new = await cards(db_session, state_id)
    assert new.dedupe_key != old.dedupe_key and new.target == old.target
    assert new.payload["card"]["header"]["title"]["content"] == "请确认 3 项操作"
    assert "已重新发起" in str((await updates(db_session))[-1])
    again = await state_of(db_session)
    assert again.status == "open" and again.expires_at > utcnow()
    assert fake.sent == []  # type: ignore[attr-defined]

    assert await click(db_session, db_engine, bot, task, state_id, "confirm") == (
        "systems_batch_started"
    )
    await run_all(db_session, db_engine)
    assert [s["sku"] for s in fake.sent] == ["A", "B", "C"]  # type: ignore[attr-defined]
    # 已经执行过的一批不能再发起一次。
    assert await click(db_session, db_engine, bot, task, state_id, confirm.RESEND) == "ignored"
    assert len(await cards(db_session, state_id)) == 2


async def test_a_batch_card_still_waiting_is_not_sent_twice(
    client,
    app,
    db_session,
    db_engine,
    fake,  # noqa: F811
) -> None:
    """没过期就点重新发起：不发第二张，免得同一批有两张能确认的卡。"""
    bot, user, task = await turn(db_session, app)
    await submit(client, app, task, user, lines(row("A")))
    assert await release(app, task)
    state = await state_of(db_session)
    assert await click(db_session, db_engine, bot, task, state.id, confirm.RESEND) == "ignored"
    assert len(await cards(db_session, state.id)) == 1 and await updates(db_session) == []


async def test_the_old_card_stays_when_the_new_one_cannot_be_built(
    client,
    app,
    db_session,
    db_engine,
    fake,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """明细文件存不上：不发只有抽样的新卡，旧卡不动；存储恢复后还能再点。"""
    bot, task, state = await expired_card(client, app, db_session, "A")
    state_id = state.id

    async def unavailable(*args: Any, **kwargs: Any) -> None:
        return None

    with monkeypatch.context() as broken:
        broken.setattr(batch, "_csv_link", unavailable)
        assert await click(db_session, db_engine, bot, task, state_id, confirm.RESEND) == (
            "systems_batch_unavailable"
        )
    assert len(await cards(db_session, state_id)) == 1 and await updates(db_session) == []
    assert await click(db_session, db_engine, bot, task, state_id, confirm.RESEND) == (
        "systems_batch_resent"
    )
    assert len(await cards(db_session, state_id)) == 2


async def test_a_batch_past_its_keeping_time_is_not_sent_again(
    client,
    app,
    db_session,
    db_engine,
    fake,  # noqa: F811
) -> None:
    """超过保留期限再点：不发新卡，卡片上也不再给「重新发起」。"""
    bot, task, state = await expired_card(client, app, db_session, "A")
    first = utcnow() - confirm.KEEP - timedelta(minutes=1)
    state.state = {**state.state, "first_sent_at": first.isoformat()}
    await db_session.commit()
    assert await click(db_session, db_engine, bot, task, state.id, confirm.RESEND) == "expired"
    assert len(await cards(db_session, state.id)) == 1
    [shown] = await updates(db_session)
    assert "超过重新发起的期限" in str(shown) and buttons(shown) == {}
    assert (await state_of(db_session)).status == "expired"
