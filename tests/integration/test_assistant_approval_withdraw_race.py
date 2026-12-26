"""撤回、改稿与所有者的决定撞在一起：先到的算数，撤回的不会发出，合单里其余的项不受连累。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.approvals import service, tower
from coreman.core.assistants.kinds import APPROVAL_EXECUTE_KIND
from coreman.core.db.models import AssistantApproval
from coreman.core.db.session import make_session_factory
from tests.integration.approval_helpers import (
    CFG,
    TEXT,
    FakeTower,
    assistant_turn,
    decided,
    install,
    pending,
    queued,
)
from tests.integration.test_assistant_approval_execute import reload, run
from tests.integration.test_assistant_approval_manage import REVISED, call
from tests.integration.test_assistant_write_batches import submitted

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


@pytest.fixture(autouse=True)
def tower_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """部署配好了审批系统：合并提交读的是部署配置。"""
    monkeypatch.setattr(tower, "config", lambda settings, target=tower.TARGET: CFG)


async def until_waiting(engine: AsyncEngine, pid: int, waiting: asyncio.Task[Any]) -> None:
    """等到 `pid` 那个连接真的卡在别人的行锁上；它没等就跑完了说明锁没起作用。"""
    async with asyncio.timeout(10), make_session_factory(engine)() as probe:
        while not await probe.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": pid}):
            assert not waiting.done(), "没有等锁"
            await probe.rollback()


async def backend(session: AsyncSession) -> int:
    return int(await session.scalar(text("SELECT pg_backend_pid()")) or 0)


# 同时到达 --------------------------------------------------------------------------------------


async def test_an_approval_arriving_during_a_withdrawal_does_not_bring_the_write_back(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """助理撤回时要去通知审批系统；这期间所有者点了批准，回调要等撤回落定，看到的是已撤回。"""
    feishu, fake = install(monkeypatch)
    _, _, scope = await assistant_turn(db_session)
    row = await pending(db_session, scope)
    async with make_session_factory(db_engine)() as callback:
        pid = await backend(callback)
        out = await service.withdraw(db_session, scope, str(row.id), "本人已回", cfg=CFG)
        assert out["status"] == "withdrawn"
        approving = asyncio.create_task(decided(callback, row))
        await until_waiting(db_engine, pid, approving)
        await db_session.commit()
        found = await approving
    assert found.known and not found.queued
    row = await reload(db_session, row)
    assert row.status == "withdrawn" and row.reason_enc == "本人已回"
    assert await queued(db_session, APPROVAL_EXECUTE_KIND) == []
    assert feishu.writes == [] and fake.withdrawn == [row.external_id]


async def test_withdrawing_one_item_during_the_approval_keeps_that_item_out(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合单：撤的是第二项，回调先锁到的是第一项，仍要等到第二项的撤回落定再决定执行哪些。"""
    (head, other), feishu, _, scope = await submitted(db_session, db_engine, monkeypatch)
    async with make_session_factory(db_engine)() as callback:
        pid = await backend(callback)
        out = await service.withdraw(db_session, scope, str(other.id), "", cfg=CFG)
        assert out["status"] == "withdrawn"
        approving = asyncio.create_task(decided(callback, head))
        await until_waiting(db_engine, pid, approving)
        await db_session.commit()
        assert (await approving).queued
    assert [(await reload(db_session, row)).status for row in (head, other)] == [
        "approved",
        "withdrawn",
    ]
    (job,) = await queued(db_session, APPROVAL_EXECUTE_KIND)
    assert await run(db_engine, head, job) == "settled"
    assert [body["uuid"] for _, _, body in feishu.writes] == ["u1"]


async def test_a_withdrawal_arriving_after_the_approval_is_told_it_is_too_late(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """反过来，批准先到：撤回要等批准落定，如实说已经批准，不能回「已撤回」却照样发出去。"""
    feishu, fake = install(monkeypatch)
    _, _, scope = await assistant_turn(db_session)
    row = await pending(db_session, scope)
    async with make_session_factory(db_engine)() as callback:
        pid = await backend(db_session)
        found = await service.decide(
            callback,
            approval_id=str(row.approval_id),
            external_id=row.external_id,
            status="approved",
            reason=None,
            decided_at=None,
        )
        assert found.queued
        withdrawing = asyncio.create_task(
            service.withdraw(db_session, scope, str(row.id), "", cfg=CFG)
        )
        await until_waiting(db_engine, pid, withdrawing)
        await callback.commit()
        assert await withdrawing == {"error": "not_pending", "status": "approved"}
    await db_session.commit()
    assert fake.withdrawn == []
    (job,) = await queued(db_session, APPROVAL_EXECUTE_KIND)
    assert await run(db_engine, row, job) == "executed" and len(feishu.writes) == 1


# 平台自动撤回合单里的一项 -----------------------------------------------------------------------


async def auto_withdraw(session: AsyncSession, row: AssistantApproval) -> None:
    done = await service.auto_withdraw(session, row.id, "owner_replied", cfg=CFG)
    assert done is not None and done.status == "withdrawn"
    await session.commit()


@pytest.mark.parametrize("gone", [0, 1])
async def test_an_item_the_platform_withdraws_leaves_the_others_approvable(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, gone: int
) -> None:
    rows, feishu, fake, _ = await submitted(db_session, db_engine, monkeypatch)
    head = rows[0]
    await auto_withdraw(db_session, rows[gone])
    # 审批系统里那张单还在，另一项照旧待批。
    assert fake.withdrawn == []
    statuses = ["pending", "pending"]
    statuses[gone] = "withdrawn"
    assert [(await reload(db_session, row)).status for row in rows] == statuses
    assert (await reload(db_session, rows[gone])).error_code == "owner_replied"
    # 所有者批准后只执行还在的那一项。
    assert (await decided(db_session, head)).queued
    (job,) = await queued(db_session, APPROVAL_EXECUTE_KIND)
    assert await run(db_engine, head, job) == "settled"
    assert [body["uuid"] for _, _, body in feishu.writes] == [["u2"], ["u1"]][gone]
    assert len(fake.redeemed) == 1


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
async def test_the_whole_approval_is_withdrawn_once_nothing_is_left_on_it(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    order: tuple[int, int],
) -> None:
    rows, feishu, fake, _ = await submitted(db_session, db_engine, monkeypatch)
    await auto_withdraw(db_session, rows[order[0]])
    assert fake.withdrawn == []
    await auto_withdraw(db_session, rows[order[1]])
    # 审批系统只认提交时用的那个外部编号（第一项的），不论最后撤的是哪一项。
    assert fake.withdrawn == [rows[0].external_id]
    assert feishu.writes == []


# 改稿时审批系统已有结论 --------------------------------------------------------------------------


class Decided(FakeTower):
    """改稿送到时，这张单在审批系统里已经批过了。"""

    async def submit(self, cfg: tower.Config, **kw: Any) -> tower.Submitted:
        raise tower.TowerError("already_final", 409)


async def test_revising_a_decided_approval_says_so_and_keeps_the_approved_draft(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu, _ = install(monkeypatch)
    _, _, scope = await assistant_turn(db_session)
    row = await pending(db_session, scope)
    row_id = row.id
    before = (row.args_hash, row.request_hash, row.revised_at)
    monkeypatch.setattr(tower, "submit", Decided().submit)
    out = await call(
        db_session, scope, "approval_revise", {"approval_id": str(row_id), "arguments": REVISED}
    )
    # 不能说成「审批系统拒绝了这张单」：助理会照着另起一张内容差不多的。
    assert out["error"] == "not_pending" and "已有结论，不能再改" in out["hint"]
    found = await db_session.get(AssistantApproval, row_id, populate_existing=True)
    assert found is not None
    row = found
    assert row.status == "pending" and (row.args_hash, row.request_hash, row.revised_at) == before
    assert row.args_enc is not None and row.args_enc["calls"][0]["arguments"]["text"] == TEXT
    # 批准随后送达，执行的是所有者看过的原稿。
    assert (await decided(db_session, row)).queued
    (job,) = await queued(db_session, APPROVAL_EXECUTE_KIND)
    assert await run(db_engine, row, job) == "executed"
    assert TEXT.split("。")[0] in feishu.writes[0][2]["content"]
