"""业务系统写操作撞上别处的改动：审批结论、改发卡片、中断收尾、任务经过都只按最新的状态做一次。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update

from coreman.core.db.models import (
    BusinessSystem,
    InteractionState,
    OutboxItem,
    SystemCatalog,
    Task,
    UserReached,
    WorkTask,
)
from coreman.core.systems_catalog import confirm, member_tower, service, work_writes
from coreman.core.systems_catalog import proxy as confirm_proxy
from coreman.core.timeutils import utcnow
from coreman.runtime.worker import systems_write_cards
from tests.api import test_systems_catalog_member as member
from tests.api import test_systems_catalog_member_tower as approvals
from tests.api import test_systems_test_env_writes as env
from tests.api import test_systems_work_writes as work
from tests.api import test_systems_write_confirm as single
from tests.integration.overlap import alongside, uncommitted

fake = single.fake
member_system = member.fake
fresh_caches = member.fresh_caches
towered = approvals.towered
storage = env.storage
LATER = approvals.WAIT + timedelta(minutes=1)


# ---- 确认后执行到一半 ----------------------------------------------------------------------


async def _started(client, app, db_session, task, user, *skus: str) -> uuid.UUID:
    """一批已经确认、第一项正在发送；卡片已送到。返回批次编号。"""
    await single.stage(client, app, task, user, *(single.draft(sku) for sku in skus))
    assert await single.release(app, task)
    state = await db_session.scalar(
        select(InteractionState).where(
            InteractionState.kind == confirm.KIND,
            InteractionState.state["origin_task_id"].astext == str(task.id),
        )
    )
    state.status = "submitted"
    state.state = {
        **state.state,
        confirm.RUN: {"progress": ["sending", *["pending"] * (len(skus) - 1)]},
    }
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == state.state["card_key"])
    )
    card.status = "sent"
    card.payload = {**card.payload, "_feishu_message_id": f"om_{task.id}"}
    await db_session.commit()
    return state.id


async def _rewritten(db_session) -> list[tuple[str, str]]:
    """改写过的卡片：哪一条消息、标题。"""
    rows = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    return [(r.target["message_id"], r.payload["card"]["header"]["title"]["content"]) for r in rows]


async def test_a_batch_finishing_right_now_is_not_called_interrupted(
    client, app, db_session, db_engine, fake
) -> None:
    _, user, task = await single.turn(db_session, app)
    state_id = await _started(client, app, db_session, task, user, "SKU-1")
    async with uncommitted(db_engine) as first:
        # 执行任务没有丢，正在写下「全部做完」。
        state = await first.get(InteractionState, state_id, with_for_update=True)
        state.state = {**state.state, confirm.RUN: {"progress": ["ok"], "finished": True}}
        await first.flush()
        settled, waited = await alongside(
            db_engine,
            first,
            lambda session: confirm.lost_click(
                session, app.state.cipher, single.click_action(task, state_id)
            ),
        )
    assert waited and settled is None
    assert await _rewritten(db_session) == [] and await single.resumed(db_session) == []
    done = await single.batch(db_session)
    assert done.state[confirm.RUN] == {"progress": ["ok"], "finished": True}


async def test_a_batch_taken_for_lost_after_its_last_item_is_told_once(
    client, app, db_session, db_engine, fake, monkeypatch
) -> None:
    """最后一项已经记下、正要改卡片时被判失联收尾：对话只续接一次，不把同一批说两遍。"""
    bot, user, task = await single.turn(db_session, app)
    await single.stage(client, app, task, user, single.draft("SKU-1"))
    await single.release(app, task)
    state = await single.batch(db_session)
    real = systems_write_cards._update

    async def settled_first(*args: Any, **kwargs: Any) -> None:
        async with app.state.session_factory() as session:
            action = single.click_action(task, state.id)
            assert await confirm.lost_click(session, app.state.cipher, action)
            await session.commit()
        await real(*args, **kwargs)

    monkeypatch.setattr(systems_write_cards, "_update", settled_first)
    pressed = await single.press(db_session, bot, task, state.id)
    async with asyncio.timeout(15):
        assert await single.run_click(db_session, db_engine, pressed) == "systems_write_done"
    assert single.posts(fake) == ["/api/stock/documents"]
    (follow,) = await single.resumed(db_session)
    assert "1. stock.createDraft：成功" in follow.payload[confirm.RESULT_KEY]


async def test_two_interrupted_batches_are_each_reported_once(
    client, app, db_session, fake
) -> None:
    _, user, task = await single.turn(db_session, app)
    batches = {task.id: await _started(client, app, db_session, task, user, "SKU-1")}
    other = await env._another_turn(db_session, task)
    batches[other.id] = await _started(client, app, db_session, other, user, "SKU-2", "SKU-3")
    # 巡检第二遍再看到同样两个丢了的任务，什么都不再发。
    for expected in (True, False):
        for origin in (task, other):
            async with app.state.session_factory() as session:
                action = single.click_action(origin, batches[origin.id])
                assert (
                    await confirm.lost_click(session, app.state.cipher, action) is not None
                ) is expected
                await session.commit()
    assert await _rewritten(db_session) == [
        (f"om_{task.id}", "没有全部完成"),
        (f"om_{other.id}", "没有全部完成"),
    ]
    notes = [t.payload[confirm.RESULT_KEY] for t in await single.resumed(db_session)]
    assert sorted(note.count("stock.createDraft") for note in notes) == [1, 2]


# ---- 本机成员写操作：审批系统与飞书卡 --------------------------------------------------------


async def _asked(client, sku: str) -> str:
    body = {**approvals.WRITE, "body": {"sku": sku, "quantity": 1}}
    staged = await member.call(client, "systems_call", body)
    assert staged["via"] == "tower"
    return staged["confirmation_id"]


def _verdict(confirmation: str, status: str) -> Any:
    state_id = uuid.UUID(confirmation)

    async def decide(session) -> tuple[bool, bool]:
        return await member_tower.decide(
            session,
            approval_id="apv-" + member_tower.external_id(state_id)[-6:],
            external_id=member_tower.external_id(state_id),
            status=status,
            reason=None,
            decided_at=None,
        )

    return decide


async def _executions(db_session) -> list[str]:
    rows = await db_session.scalars(select(Task).where(Task.kind == member_tower.EXECUTE_KIND))
    return sorted(row.payload["state_id"] for row in rows)


@pytest.mark.parametrize("earlier", ["moved", "rejected", "approved"])
async def test_an_approval_arriving_second_does_not_run_the_write(
    app, db_session, db_engine, member_system, towered, earlier
) -> None:
    """改发飞书卡、或另一个结论正在保存：后到的批准等它落定，不再排执行。"""
    bot, _, _, access = await approvals.setup(db_session)
    async with member.agent(app, access) as client:
        confirmation = await _asked(client, "TW-1")
    async with uncommitted(db_engine) as first:
        if earlier == "moved":
            moved = await member_tower.fall_back(
                first, utcnow() + LATER, app.state.cipher, approvals.WAIT
            )
            assert moved == 1
        else:
            assert (await _verdict(confirmation, earlier)(first))[0]
        await first.flush()
        applied, waited = await alongside(db_engine, first, _verdict(confirmation, "approved"))
    assert waited and applied == (True, False)
    assert await _executions(db_session) == ([confirmation] if earlier == "approved" else [])
    state = await approvals.state_of(db_session, confirmation)
    assert (state.status, state.state["route"]) == {
        "moved": ("open", "feishu"),
        "rejected": ("cancelled", "tower"),
        "approved": ("submitted", "tower"),
    }[earlier]
    assert len(await approvals.cards(db_session, bot.id)) == (earlier == "moved")


@pytest.mark.parametrize("earlier", ["moved", "approved"])
async def test_a_request_being_settled_gets_no_second_card(
    app, db_session, db_engine, member_system, towered, earlier
) -> None:
    """另一个进程正在改发、或批准正在保存：这一轮跳过它、也不停下来等，别的照样改发。"""
    bot, _, _, access = await approvals.setup(db_session)
    now = utcnow() + LATER

    async def move(session) -> int:
        return await member_tower.fall_back(session, now, app.state.cipher, approvals.WAIT)

    async with member.agent(app, access) as client:
        taken = await _asked(client, "TW-1")
        async with uncommitted(db_engine) as first:
            if earlier == "moved":
                assert await move(first) == 1
            else:
                assert await _verdict(taken, "approved")(first) == (True, True)
            await first.flush()
            other = await _asked(client, "TW-2")
            moved, waited = await alongside(db_engine, first, move)
    assert (moved, waited) == (1, False)
    async with app.state.session_factory() as session:
        assert await move(session) == 0  # 都落定以后，下一轮没有可改发的
    ids = [taken, other] if earlier == "moved" else [other]
    assert towered.withdrawn == [member_tower.external_id(uuid.UUID(one)) for one in ids]
    sent = [str(card.payload["card"]) for card in await approvals.cards(db_session, bot.id)]
    assert [sum(sku in card for card in sent) for sku in ("TW-1", "TW-2")] == [
        int(earlier == "moved"),
        1,
    ]
    assert await _executions(db_session) == ([] if earlier == "moved" else [taken])


async def test_two_approved_writes_are_each_queued_once(
    app, db_session, member_system, towered
) -> None:
    _, _, _, access = await approvals.setup(db_session)
    async with member.agent(app, access) as client:
        asked = [await _asked(client, sku) for sku in ("TW-1", "TW-2")]
    # 回调和对账各说一遍。
    for queued in (True, False):
        for confirmation in asked:
            assert await _verdict(confirmation, "approved")(db_session) == (True, queued)
            await db_session.commit()
    assert await _executions(db_session) == sorted(asked)


# ---- 任务里的写操作 ------------------------------------------------------------------------


def _wrote(task_id: int, system: BusinessSystem, number: int) -> Any:
    return lambda session: work_writes.noted(
        session,
        task_id,
        system,
        title=f"第 {number} 张草稿单",
        target="",
        method="POST",
        url=httpx.URL("https://stock.example.com/api/stock/documents"),
        result={"ok": True, "data": {"id": f"D{number}"}},
    )


async def test_writes_noted_at_the_same_time_share_one_entry(
    client, app, db_session, db_engine, fake
) -> None:
    """同一轮的两个调用同时回来：并进同一条经过，一项都不少。"""
    _, _, _, task, _, row = await work._work(db_session, app)
    system = await db_session.get(BusinessSystem, "stock")

    def wrote(number: int) -> Any:
        return _wrote(task.id, system, number)

    for number in (1, 3):  # 第一次还没有这一条，第二次往已有的那条里并
        async with uncommitted(db_engine) as first:
            assert await wrote(number)(first)
            await first.flush()
            made, waited = await alongside(db_engine, first, wrote(number + 1))
        assert made and waited
    (event,) = await env._notes(db_session, row)
    assert event.agent_detail["count"] == 4 and "4 项" in event.human_text
    assert [one["ids"] for one in event.agent_detail["items"]] == [["D1"], ["D2"], ["D3"], ["D4"]]


async def test_another_turn_or_system_gets_its_own_entry(client, app, db_session, fake) -> None:
    _, _, _, task, _, row = await work._work(db_session, app)
    stock = await db_session.get(BusinessSystem, "stock")
    orders = BusinessSystem(key="orders", name="订单", base_url="https://orders.example.com")
    db_session.add(orders)
    await db_session.commit()
    later = await env._another_turn(db_session, task)
    for number, (turn, system) in enumerate(((task, stock), (task, orders), (later, stock)), 1):
        assert await _wrote(turn.id, system, number)(db_session)
        await db_session.commit()
    entries = [
        (event.chat_task_id, event.agent_detail["system"], event.agent_detail["count"])
        for event in await env._notes(db_session, row)
    ]
    assert entries == [(task.id, "stock", 1), (task.id, "orders", 1), (later.id, "stock", 1)]


async def test_a_task_being_cancelled_gets_no_second_card(
    client, app, db_session, db_engine, fake
) -> None:
    """确认卡没送到、要换地方再发时，任务正被取消：等它落定，不再发一张能点的卡。"""
    bot, _, user, task, _, row = await work._work(db_session, app)
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    await db_session.commit()
    await single.stage(client, app, task, user, single.draft("SKU-1"))
    await single.release(app, task)
    card = await work._card(db_session)
    await work._fail(db_session, card)
    async with uncommitted(db_engine) as first:
        await first.execute(
            update(WorkTask).where(WorkTask.id == row.id).values(status="cancelled")
        )
        handled, waited = await alongside(
            db_engine, first, lambda session: confirm.undelivered(session, utcnow())
        )
    assert waited and handled == 1
    assert (await work._card(db_session)).id == card.id
    state = await single.batch(db_session)
    assert state.status == "cancelled" and state.state["undelivered"]
    assert "没有再发" in (await work._said(db_session, row))[-1]


async def test_where_a_batch_stopped_does_not_replace_a_newer_wait(
    client, app, db_session, db_engine, fake
) -> None:
    """一批写停下、正要写明停在哪时，任务刚改成在等别的：保留新的那句。"""
    from tests.api.test_systems_batch_writes import lines, state_of, submit
    from tests.api.test_systems_batch_writes import row as line

    _, _, user, task, _, row = await work._work(db_session, app)
    await env._env(db_session)
    await submit(client, app, task, user, lines(line("SKU-1")))
    row.waiting_on = {"kind": "writes", "human_text": "正在执行"}
    await env._new_hands(db_session, row, "bot")
    row.status, row.waiting_on = "waiting", {"kind": "writes", "human_text": "正在执行"}
    await db_session.commit()
    state = await state_of(db_session)
    newer = {"kind": "human", "human_text": "等 alice 定数量"}
    async with uncommitted(db_engine) as first:
        await first.execute(update(WorkTask).where(WorkTask.id == row.id).values(waiting_on=newer))
        left, waited = await alongside(
            db_engine,
            first,
            lambda session: work_writes.left_off(session, state, "批量建草稿单", done=0, rest=1),
        )
    assert left and waited
    await db_session.refresh(row)
    assert row.waiting_on == newer
    assert "1 项没有执行" in await env._texts(db_session, row)


# ---- 接口目录复查 --------------------------------------------------------------------------

SPEC = "https://stock.example.com/openapi.yaml"


async def _catalog(db_session, **values: Any) -> BusinessSystem:
    system = BusinessSystem(
        key="stock", name="库存", base_url="https://stock.example.com", openapi_url=SPEC
    )
    db_session.add(system)
    await db_session.flush()
    if values:
        minutes = values.pop("minutes")
        db_session.add(
            SystemCatalog(
                system_key="stock",
                status="ok",
                checked_at=minutes and datetime.now(UTC) - timedelta(minutes=minutes),
                **{"spec_url": SPEC, "compiler_version": service.COMPILER_VERSION, **values},
            )
        )
    await db_session.commit()
    return system


@pytest.mark.parametrize(
    ("values", "due"),
    [
        ({"minutes": 9}, False),
        ({"minutes": 11}, True),
        ({"minutes": None}, True),
        ({"minutes": 0.1, "spec_url": "https://stock.example.com/old.yaml"}, True),
        ({"minutes": 2, "compiler_version": service.COMPILER_VERSION - 1}, True),
        ({"minutes": 0.1, "compiler_version": service.COMPILER_VERSION - 1}, False),
        ({}, True),
    ],
)
async def test_a_catalog_is_rechecked_only_when_due(db_session, db_engine, values, due) -> None:
    system = await _catalog(db_session, **values)
    assert await service.claim_recheck(db_session, system) is due
    if "spec_url" not in values:  # 地址变了的，取回来写下新地址以后才不再到点
        # 认领完、还在取的时候，别的进程马上就能看到，不用等它取完。
        again, waited = await alongside(
            db_engine, db_session, lambda session: service.claim_recheck(session, system)
        )
        assert (again, waited) == (False, False)


@pytest.mark.parametrize("known", [True, False])
async def test_one_of_two_processes_rechecks_a_catalog(db_session, db_engine, known) -> None:
    """另一个进程刚认领、还没提交（目录已有或头一次）：等它落定后不再去取一遍。"""
    system = await _catalog(db_session, **({"minutes": 11} if known else {}))
    async with uncommitted(db_engine) as first:
        if known:
            await first.execute(update(SystemCatalog).values(checked_at=func.now()))
        else:
            first.add(
                SystemCatalog(
                    system_key="stock", spec_url=SPEC, status="error", checked_at=func.now()
                )
            )
            await first.flush()
        claimed, waited = await alongside(
            db_engine, first, lambda session: service.claim_recheck(session, system)
        )
    assert waited and claimed is False


async def test_a_batch_being_settled_as_interrupted_sends_nothing_more(
    client, app, db_session, db_engine, fake, monkeypatch
) -> None:
    """巡检判它失联、正在收尾（写明第二项没有执行）：还活着的执行任务看到后停下，不再发第二项。"""
    bot, user, task = await single.turn(db_session, app)
    await single.stage(client, app, task, user, single.draft("SKU-1"), single.draft("SKU-2"))
    await single.release(app, task)
    state = await single.batch(db_session)
    pressed = await single.press(db_session, bot, task, state.id)
    send = confirm_proxy.send
    sent, settle = asyncio.Event(), asyncio.Event()

    async def sending(*args: Any, **kwargs: Any) -> Any:
        result = await send(*args, **kwargs)
        sent.set()
        await settle.wait()
        return result

    monkeypatch.setattr(confirm_proxy, "send", sending)
    running = asyncio.create_task(single.run_click(db_session, db_engine, pressed))
    try:
        async with uncommitted(db_engine) as first:
            await sent.wait()
            action = single.click_action(task, state.id)
            assert await confirm.lost_click(first, app.state.cipher, action)
            await first.flush()
            settle.set()
            result, _ = await alongside(db_engine, first, lambda _: running)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert result == "systems_write_interrupted"
    assert single.posts(fake) == ["/api/stock/documents"]
    await db_session.refresh(state)
    assert state.state[confirm.RUN]["finished"] is True
