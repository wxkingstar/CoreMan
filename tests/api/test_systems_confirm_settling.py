"""How a confirmation card and what waits behind it end: closed to more writes once sent, a run
cut short in a task's group, a personal file card nobody answered, and what a member's own agent
is told about a write that expired, was cut short or never reached him."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.approvals import tower
from coreman.core.db.models import InteractionState, OutboxItem, Task
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import confirm, member_tower, member_writes, proxy
from coreman.core.timeutils import aware_utc, utcnow
from coreman.runtime.scheduler import reaper
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api import test_systems_catalog_member as members
from tests.api import test_systems_catalog_member_tower as tower_route
from tests.api import test_systems_write_confirm as single
from tests.api.test_systems_work_writes import _work
from tests.api.test_systems_write_confirm import (
    WorkerDied,
    batch,
    draft,
    posts,
    press,
    release,
    resumed,
    run_click,
    stage,
    turn,
)
from tests.integration.worker_helpers import build_ctx, seed_bot

fake = single.fake
fresh_caches = members.fresh_caches


def flat(card: Any) -> str:
    return json.dumps(card, ensure_ascii=False)


# ---- 发出去的确认卡不再接受新的写操作 --------------------------------------------------------


async def test_a_sent_card_takes_no_more_writes(client, app, db_session, db_engine, fake) -> None:
    bot, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    assert await release(app, task)
    # 收尾时已经在途的调用：卡上没有的那一项不能跟着一起执行。
    (late,) = await stage(client, app, task, user, draft("SKU-2"))
    assert late["error"] == "confirmation_closed" and "另发一条消息" in late["message"]
    state = await batch(db_session)
    assert state.state["count"] == 1 and state.state["sent"] is True

    assert (
        await run_click(db_session, db_engine, await press(db_session, bot, task, state.id))
        == "systems_write_done"
    )
    assert [d["sku"] for d in fake.documents.values() if "sku" in d] == ["SKU-1"]
    # 已经执行过的一批同样不再收。
    (after,) = await stage(client, app, task, user, draft("SKU-3"))
    assert after["error"] == "confirmation_closed"
    assert len(posts(fake)) == 1 and (await batch(db_session)).status == "submitted"


async def test_a_dropped_batch_takes_no_more_writes(client, app, db_session, fake) -> None:
    _, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    # 这一轮没正常结束：暂存的作废，没有发卡。
    assert not await release(app, task, send=False)
    (late,) = await stage(client, app, task, user, draft("SKU-2"))
    assert late["error"] == "confirmation_closed"
    state = await batch(db_session)
    assert state.status == "cancelled" and state.state["count"] == 1
    assert not await db_session.scalar(select(OutboxItem.id).where(OutboxItem.kind == "send"))


# ---- 任务群里的摘要卡：执行到一半进程没了 ----------------------------------------------------


async def test_a_run_cut_short_in_a_task_group_shows_counts_only(
    client, app, db_session, db_engine, fake, monkeypatch
) -> None:
    bot, lead, user, task, _, _ = await _work(db_session, app)
    drafts = [
        {**draft(f"SKU-{n}"), "note": {"title": f"建第 {n} 张草稿", "target": f"对象-{n}"}}
        for n in (1, 2, 3)
    ]
    await stage(client, app, task, user, *drafts)
    assert await release(app, task)
    state = await batch(db_session)
    send = proxy.send
    calls = 0

    async def dies_on_the_second(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise WorkerDied
        return await send(*args, **kwargs)

    monkeypatch.setattr(proxy, "send", dies_on_the_second)
    pressed = await press(db_session, lead, task, state.id, chat_type="group")
    with pytest.raises(WorkerDied):
        await CardActionHandler().run(build_ctx(db_engine, pressed))

    # 巡检发现执行任务的进程没了，替它收尾。
    now = utcnow()
    await db_session.execute(
        update(Task)
        .where(Task.id == pressed.id)
        .values(claimed_at=now - timedelta(hours=1), heartbeat_at=now - timedelta(hours=1))
    )
    await db_session.commit()
    factory = make_session_factory(db_engine)
    async with factory() as session:
        assert await reaper.reap_lost_tasks(session, now, chat_logs_factory=factory) == 1
        await session.commit()

    shown = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id.desc())
    )
    assert shown is not None and shown.bot_id == lead.id
    text = flat(shown.payload["card"])
    assert "✅ 1 项" in text and "❓ 1 项" in text and "⏸ 1 项" in text
    assert "执行中途被打断" in text
    # 群里谁都看得到：不写做的是什么、改的是哪个。
    assert not any(word in text for word in ("SKU-", "对象-", "草稿", "createDraft"))
    (follow,) = await resumed(db_session)
    note = follow.payload[confirm.RESULT_KEY]
    assert follow.bot_id == bot.id
    assert "1. stock.createDraft：成功" in note and "3. stock.createDraft：未执行" in note
    assert posts(fake) == ["/api/stock/documents"]


# ---- 个人空间的文件确认卡到期 ----------------------------------------------------------------


async def file_card(
    db_session: AsyncSession, bot_id: uuid.UUID, now: datetime, *, status: str, **data: Any
) -> InteractionState:
    """A delivered file confirmation card whose deadline is `now`."""
    ref = uuid.uuid4()
    state = InteractionState(
        id=ref,
        kind="browser_file",
        scope_key=f"scope:{ref}",
        bot_id=bot_id,
        status="open",
        state={"chat_id": "oc_private", "kind": "upload", **data},
    )
    db_session.add(state)
    await confirm.send_card(
        db_session, state, confirm.notice_card("个人空间", "等待确认"), now=now, ttl=timedelta(0)
    )
    state.status = status
    await db_session.flush()
    await db_session.execute(
        update(OutboxItem)
        .where(OutboxItem.dedupe_key == state.state["card_key"])
        .values(status="sent", payload={"card": {}, "_feishu_message_id": f"om_{ref.hex}"})
    )
    await db_session.commit()
    return state


async def test_file_cards_nobody_answered_are_shown_as_expired(
    db_session: AsyncSession, db_engine: Any
) -> None:
    bot, _, _ = await seed_bot(db_session)
    now = utcnow()
    waiting = await file_card(db_session, bot.id, now, status="open")
    lapsed = await file_card(db_session, bot.id, now, status="expired")
    consent = await file_card(db_session, bot.id, now, status="open", kind="consent")
    done = await file_card(db_session, bot.id, now, status="submitted")
    declined = await file_card(db_session, bot.id, now, status="cancelled")
    closed = await file_card(db_session, bot.id, now, status="expired", receipt_closed=True)
    unanswered = {f"om_{one.id.hex}": one.id for one in (waiting, lapsed, consent)}
    ids = {*unanswered.values(), done.id, declined.id, closed.id}

    async def sweep(at: datetime) -> set[uuid.UUID]:
        async with make_session_factory(db_engine)() as session:
            await confirm.sweep(session, at)
            await session.commit()
        left = await db_session.scalars(
            select(InteractionState.id).where(InteractionState.id.in_(ids))
        )
        return set(left)

    async def shown() -> dict[str, str]:
        rows = list(
            await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "card_update"))
        )
        assert all(row.target["chat_id"] == "oc_private" for row in rows)
        return {row.target["message_id"]: flat(row.payload["card"]) for row in rows}

    # 刚到期的还要留一会儿核对网页那边的结果；已经答复过的直接清掉，卡片不动。
    just_after = now + confirm.FILE_RECEIPT_GRACE - timedelta(seconds=1)
    assert await sweep(just_after) == {*unanswered.values(), closed.id}
    assert await shown() == {}

    assert await sweep(now + confirm.FILE_RECEIPT_GRACE) == set()
    cards = await shown()
    assert set(cards) == set(unanswered)
    for one in (waiting, lapsed):
        assert "这张确认卡已到期" in cards[f"om_{one.id.hex}"]
    assert "授权卡已过期" in cards[f"om_{consent.id.hex}"]


# ---- 成员本机的 Agent 查写操作结果 -----------------------------------------------------------

WRITE = {"system": "stock", "operation_id": "createDraft", "body": {"sku": "SKU-9", "quantity": 3}}


@pytest.fixture
def member_fake(monkeypatch: pytest.MonkeyPatch) -> Any:
    system = members.FakeBusinessSystem(permissions=["stock:doc:read", "stock:doc:write"])
    members.install(monkeypatch, system)
    return system


async def outcome(client: Any, confirmation: str) -> dict[str, Any]:
    return await members.call(client, "systems_call_result", {"confirmation_id": confirmation})


async def test_the_agent_is_told_when_the_card_ran_out(
    app: Any, db_session: AsyncSession, member_fake: Any
) -> None:
    _, _, _, access = await members.setup(db_session)
    async with members.agent(app, access) as client:
        confirmation = (await members.call(client, "systems_call", WRITE))["confirmation_id"]
        assert (await outcome(client, confirmation))["status"] == "pending"
        await db_session.execute(
            update(InteractionState).values(expires_at=utcnow() - timedelta(seconds=1))
        )
        await db_session.commit()
        ran_out = await outcome(client, confirmation)
        assert ran_out["status"] == "expired" and "确认卡已过期，没有执行" in ran_out["message"]
        # 清理任务把卡片改成过期之后，说法不变。
        async with app.state.session_factory() as session:
            assert await confirm.sweep(session, utcnow()) == 1
            await session.commit()
        assert await outcome(client, confirmation) == ran_out
    assert not any(r.method == "POST" for r in member_fake.requests)


async def test_the_agent_is_told_when_the_tower_request_ran_out(
    app: Any, db_session: AsyncSession, member_fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    towered = tower_route.FakeTower()
    monkeypatch.setattr(member_tower, "config", lambda: tower_route.CFG)
    for name in ("last_active", "submit"):
        monkeypatch.setattr(tower, name, getattr(towered, name))
    _, _, _, access = await members.setup(db_session)
    async with members.agent(app, access) as client:
        confirmation = (await members.call(client, "systems_call", WRITE))["confirmation_id"]
        # 审批平台那边的到期通知没有送到。
        await db_session.execute(
            update(InteractionState).values(expires_at=utcnow() - timedelta(seconds=1))
        )
        await db_session.commit()
        ran_out = await outcome(client, confirmation)
    # 没有发过卡：让他去 Tower 看，不要去翻飞书。
    assert ran_out["status"] == "expired" and "Tower 审批单已过期" in ran_out["message"]
    assert not any(r.method == "POST" for r in member_fake.requests)


async def test_the_agent_is_told_not_to_redo_a_write_cut_short(
    app: Any, db_session: AsyncSession, member_fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, access = await members.setup(db_session)
    async with members.agent(app, access) as client:
        confirmation = (await members.call(client, "systems_call", WRITE))["confirmation_id"]

        async def dies(*args: Any, **kwargs: Any) -> Any:
            raise WorkerDied

        monkeypatch.setattr(proxy, "send", dies)
        with pytest.raises(WorkerDied):
            await members.click(app, db_session, bot, confirmation, "confirm")
        await db_session.rollback()
        # 刚点完：可能还在执行。
        running = await outcome(client, confirmation)
        assert running["status"] == "pending" and "正在执行" in running["message"]

        state = await db_session.get(
            InteractionState, uuid.UUID(confirmation), populate_existing=True
        )
        assert state is not None
        started = aware_utc(datetime.fromisoformat(state.state["sending_at"]))
        later = started + member_writes.RUN_LOST + timedelta(seconds=1)
        monkeypatch.setattr(member_writes, "utcnow", lambda: later)
        cut = await outcome(client, confirmation)
    assert cut["status"] == "unknown"
    assert "可能已经生效" in cut["message"] and "不要直接重做" in cut["message"]


async def test_the_agent_is_told_when_the_card_never_arrived(
    app: Any, db_session: AsyncSession, member_fake: Any
) -> None:
    _, _, _, access = await members.setup(db_session)
    async with members.agent(app, access) as client:
        confirmation = (await members.call(client, "systems_call", WRITE))["confirmation_id"]
        await db_session.execute(
            update(OutboxItem)
            .where(OutboxItem.kind == "send")
            .values(status="failed", last_error="Feishu 230013: Bot has NO availability")
        )
        await db_session.commit()
        async with app.state.session_factory() as session:
            assert await confirm.undelivered(session, utcnow()) == 1
            await session.commit()
        lost = await outcome(client, confirmation)
    assert lost["status"] == "cancelled" and "没能发到飞书" in lost["message"]
    # 不是本人取消的，别让 Agent 这样转告。
    assert "用户" not in lost["message"]
