"""成员本机工具提交的写操作，批准之后到真正执行之间：过期、权限或接口变了、审批系统连不上。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.approvals import tower
from coreman.core.db.models import BusinessSystem, OutboxItem, SystemCall, Task, User
from coreman.core.systems_catalog import context, member_tower, service
from coreman.core.timeutils import utcnow
from coreman.runtime.worker import member_write_tower
from tests.api.test_systems_catalog import bot_cipher
from tests.api.test_systems_catalog_member import (  # noqa: F401 （夹具）
    agent,
    call,
    click,
    fake,
    fresh_caches,
    setup,
)
from tests.api.test_systems_catalog_member_tower import (  # noqa: F401 （夹具）
    WRITE,
    FakeTower,
    decide,
    execute,
    posts,
    state_of,
    towered,
)
from tests.fakes.business_system import FakeBusinessSystem


async def result_of(client: Any, confirmation: str) -> dict[str, Any]:
    """本机工具查到的结果。"""
    return await call(client, "systems_call_result", {"confirmation_id": confirmation})


async def last_card(session: AsyncSession) -> str:
    row = await session.scalar(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id.desc())
    )
    assert row is not None
    return str(row.payload["card"])


# ---- 飞书确认卡 -------------------------------------------------------------


async def test_a_click_on_an_expired_card_runs_nothing(
    app: Any,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,  # noqa: F811
) -> None:
    """过期到看护巡检之间还有一小段：这时点确认也不执行，卡片和查询结果都说已过期。"""
    bot, _, _, access = await setup(db_session)
    async with agent(app, access) as client:
        confirmation = (await call(client, "systems_call", WRITE))["confirmation_id"]
        (await state_of(db_session, confirmation)).expires_at = utcnow() - timedelta(seconds=1)
        await db_session.commit()
        assert await click(app, db_session, bot, confirmation, "confirm") == "expired"
        assert posts(fake) == []
        assert (await state_of(db_session, confirmation)).status == "expired"
        assert "过期" in await last_card(db_session)
        done = await result_of(client, confirmation)
        assert done["status"] == "expired" and "没有执行" in done["message"]
        # 再点一次还是不执行。
        assert await click(app, db_session, bot, confirmation, "confirm") == "ignored"
        assert posts(fake) == []


async def redefine(session: AsyncSession, system: FakeBusinessSystem, member: User) -> None:
    """业务系统改了接口：数量变成按箱计，平台随后刷新了目录。"""
    operation = system.spec["paths"]["/api/stock/documents"]["post"]  # type: ignore[index]
    schema = operation["requestBody"]["content"]["application/json"]["schema"]
    schema["properties"]["unit"] = {"type": "string", "enum": ["box"], "description": "按箱计"}
    row = await session.get(BusinessSystem, "stock", populate_existing=True)
    assert row is not None
    refreshed = await service.refresh(
        session,
        service.Issuance(bot_cipher(), "coreman", None, {}),
        row,
        service.Operator(member, "zhangsan"),
    )
    assert refreshed.status == "ok"


@pytest.mark.parametrize("change", ["redefined", "permission_withdrawn"])
async def test_a_confirmed_write_is_checked_again_before_it_runs(
    app: Any,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """卡片发出后接口定义变了，或本人的权限被收回：点确认也不执行，并说清原因。"""
    bot, member, _, access = await setup(db_session)
    async with agent(app, access) as client:
        confirmation = (await call(client, "systems_call", WRITE))["confirmation_id"]
        if change == "redefined":
            await redefine(db_session, fake, member)
        else:
            fake.permissions = ["stock:doc:read"]
            # 点击由 worker 处理，它没有接口进程里那份权限缓存。
            monkeypatch.setattr(context, "_own_perms", {})
        assert await click(app, db_session, bot, confirmation, "confirm") == "member_write_refused"
        assert posts(fake) == []
        reason = "操作定义已经变化" if change == "redefined" else "权限"
        card = await last_card(db_session)
        assert reason in card and "没有执行" in card
        done = await result_of(client, confirmation)
        assert done["status"] == "refused" and reason in done["message"]
        # 作废了就是作废了：权限补回来再点也不执行。
        fake.permissions = ["*"]
        assert await click(app, db_session, bot, confirmation, "confirm") == "ignored"
    assert posts(fake) == []
    outcomes = list(await db_session.scalars(select(SystemCall.outcome)))
    assert "confirmed_ok" not in outcomes


# ---- 审批系统 ---------------------------------------------------------------


async def approved(app: Any, session: AsyncSession, access: str) -> str:
    """提交一个写操作并在审批系统里批准；返回它的编号。"""
    async with agent(app, access) as client:
        confirmation: str = (await call(client, "systems_call", WRITE))["confirmation_id"]
    assert (await decide(session, confirmation, "approved")).resumed
    return confirmation


@pytest.mark.parametrize("step", ["token", "redeem"])
async def test_an_approved_write_waits_out_a_network_blip(
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: FakeBusinessSystem,  # noqa: F811
    towered: FakeTower,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:
    """批准之后取令牌或兑换时连不上审批系统：批准不作废，过一会儿重试，只执行一次。"""
    _, _, _, access = await setup(db_session)
    confirmation = await approved(app, db_session, access)

    async def unreachable(*_args: Any) -> str:
        raise tower.TowerError("tower_unavailable", 503)

    real = getattr(tower, step)
    monkeypatch.setattr(tower, step, unreachable)
    waiting = await execute(db_session, db_engine)
    assert waiting.status == "queued" and waiting.claimed_by is None
    delay = waiting.run_after - utcnow()
    assert timedelta(seconds=30) < delay <= timedelta(seconds=member_write_tower.RETRY_SECONDS)
    assert posts(fake) == [] and towered.reported == []
    async with agent(app, access) as client:
        assert (await result_of(client, confirmation))["status"] == "pending"
        monkeypatch.setattr(tower, step, real)
        assert (await execute(db_session, db_engine)).result == {"member_write": "member_write_ok"}
        assert len(posts(fake)) == 1
        assert (await result_of(client, confirmation))["status"] == "ok"
        # 同一份批准不会再执行第二遍。
        assert (await execute(db_session, db_engine)).result == {"member_write": "ignored"}
    assert len(posts(fake)) == 1


async def test_an_unreachable_approval_system_ends_with_a_clear_answer(
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: FakeBusinessSystem,  # noqa: F811
    towered: FakeTower,  # noqa: F811
) -> None:
    """重试到头还连不上：什么都没执行，本机工具查得到「没有执行」，不会永远是处理中。"""
    _, _, _, access = await setup(db_session)
    confirmation = await approved(app, db_session, access)
    towered.down = True
    task = await db_session.scalar(select(Task).where(Task.kind == member_tower.EXECUTE_KIND))
    assert task is not None
    task.attempts = member_write_tower.MAX_ATTEMPTS - 1
    assert (await execute(db_session, db_engine)).status == "queued"
    task.attempts = member_write_tower.MAX_ATTEMPTS
    done = await execute(db_session, db_engine)
    assert done.status == "succeeded"
    assert done.result == {"member_write": "member_write_tower_unavailable"}
    state = await state_of(db_session, confirmation)
    assert towered.reported == [(state.state["approval_id"], "failed", "failed")]
    async with agent(app, access) as client:
        answer = await result_of(client, confirmation)
    assert answer["status"] == "failed" and "没有执行" in answer["message"]
    # 已经说过没执行：审批系统恢复后也不再补执行。
    towered.down = False
    assert (await execute(db_session, db_engine)).result == {"member_write": "ignored"}
    assert posts(fake) == []
