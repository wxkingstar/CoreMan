"""审批单同时被两处处理：先到的结论算数，附件只删一次，每个结局只投一轮，执行排着队就不收口。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import approvals, settings
from coreman.core.assistants.approvals import service, tower
from coreman.core.assistants.kinds import APPROVAL_EXECUTE_KIND, APPROVAL_RESULT_KIND
from coreman.core.db.models import AssistantApproval, Task
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.integration.approval_helpers import (
    CFG,
    STORE,
    assistant_turn,
    decided,
    install,
    install_files,
    pending,
    queued,
    reply,
)
from tests.integration.overlap import alongside, uncommitted
from tests.integration.test_assistant_approval_execute import reload, run

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")
OTHER = {**reply(), "text": "另一件事"}


async def approving(session: AsyncSession, row: AssistantApproval) -> None:
    """所有者的批准送达，已写下、还没提交。"""
    found = await service.decide(
        session,
        approval_id=str(row.approval_id),
        external_id=row.external_id,
        status="approved",
        reason=None,
        decided_at=None,
    )
    assert found.queued


async def test_stopping_the_assistant_leaves_what_was_just_approved(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """停用流程撤回待批的单时，其中一张正好批准了：批准的照常执行，只撤其余的。"""
    _, fake = install(monkeypatch)
    monkeypatch.setattr(tower, "config", lambda _settings: CFG)
    bot, _, scope = await assistant_turn(db_session)
    approved = await pending(db_session, scope)
    waiting = await pending(db_session, scope, OTHER)
    async with uncommitted(db_engine) as first:
        await approving(first, approved)
        count, _ = await alongside(
            db_engine, first, lambda s: approvals.withdraw_pending(s, bot.id, "disabled")
        )
    assert count == 1 and fake.withdrawn == [waiting.external_id]
    assert (await reload(db_session, approved)).status == "approved"
    assert (await reload(db_session, waiting)).status == "withdrawn"
    assert len(await queued(db_session, APPROVAL_EXECUTE_KIND)) == 1


async def test_stopping_the_assistant_also_withdraws_what_another_request_is_holding(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """另一处锁着其中一张、最后什么都没改：停用时要等它放开再撤，不能漏下一张还能批准的。"""
    _, fake = install(monkeypatch)
    monkeypatch.setattr(tower, "config", lambda _settings: CFG)
    bot, _, scope = await assistant_turn(db_session)
    rows = [await pending(db_session, scope), await pending(db_session, scope, OTHER)]
    async with uncommitted(db_engine) as first:
        assert await first.get(AssistantApproval, rows[0].id, with_for_update=True) is not None
        count, _ = await alongside(
            db_engine, first, lambda s: approvals.withdraw_pending(s, bot.id, "disabled")
        )
    assert count == 2
    assert sorted(fake.withdrawn) == sorted(row.external_id for row in rows)
    assert [(await reload(db_session, row)).status for row in rows] == ["withdrawn"] * 2


async def test_expiry_does_not_undo_an_approval_arriving_at_the_last_moment(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """到期检查碰上正在落库的批准：跳过这一张、不停下来等，别的照常过期。"""
    _, fake = install(monkeypatch)
    _, _, scope = await assistant_turn(db_session)
    approved = await pending(db_session, scope)
    forgotten = await pending(db_session, scope, OTHER)
    late = utcnow() + timedelta(hours=73)
    async with uncommitted(db_engine) as first:
        await approving(first, approved)
        count, waited = await alongside(db_engine, first, lambda s: service.expire(s, late, CFG))
    assert (count, waited) == (1, False)
    assert (await reload(db_session, approved)).status == "approved"
    assert (await reload(db_session, forgotten)).status == "expired"
    # 审批系统与助理都只被告知真正过期的那一张。
    assert fake.withdrawn == [forgotten.external_id]
    (turn,) = await queued(db_session, APPROVAL_RESULT_KIND)
    assert turn.payload["approval_id"] == str(forgotten.id)


async def test_two_sweeps_overlapping_delete_each_file_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    relay, bucket = install_files(monkeypatch)
    _, _, scope = await assistant_turn(db_session)
    rows = []
    for name in ("a.pdf", "b.pdf"):
        out = await approvals.submit(
            db_session,
            None,
            scope,
            "feishu_save_to_drive",
            {"upload_id": relay.add(name, name.encode()), "folder_token": "fld_1"},
            cfg=CFG,
            files=relay,  # type: ignore[arg-type]
        )
        row = await db_session.get(AssistantApproval, out["approval_id"])
        assert row is not None
        rows.append(row)
    await db_session.commit()
    await decided(db_session, rows[0], "rejected")
    async with uncommitted(db_engine) as first:
        assert await service.sweep_files(first, STORE) == 1
        # 第一轮还没提交，又有一张有了结论：第二轮只清它，不等第一轮。
        await decided(db_session, rows[1], "rejected")
        count, waited = await alongside(db_engine, first, lambda s: service.sweep_files(s, STORE))
    assert (count, waited) == (1, False)
    assert bucket.objects == {} and len(bucket.deleted) == len(set(bucket.deleted)) == 2
    assert not any([(await reload(db_session, row)).has_files for row in rows])


@pytest.mark.parametrize("inbound_kept", [True, False])
async def test_two_schedulers_deliver_each_missed_result_once(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    inbound_kept: bool,
) -> None:
    """两张单的结果回合都没轮到，两个循环同时重投：每张只多一轮，助理不会听到两遍。

    提交那一轮的入站消息还在与已被清理，走的是两条入队的路。
    """
    install(monkeypatch)
    _, _, scope = await assistant_turn(db_session)
    rows = [await pending(db_session, scope), await pending(db_session, scope, OTHER)]
    if not inbound_kept:
        # 没有入站消息可依，身份取自开通时记下的设置。
        await settings.record_identity(
            db_session,
            scope.bot.id,
            open_id=scope.open_id,
            tenant_key=scope.tenant_key,
            platform_user_id=scope.platform_user_id,
            chat_id=str(rows[0].session_key),
        )
        await db_session.execute(update(AssistantApproval).values(origin_event_id=None))
        await db_session.commit()
    for row in rows:
        await decided(db_session, await reload(db_session, row), "rejected")
    now = utcnow()
    await db_session.execute(
        update(Task)
        .where(Task.kind == APPROVAL_RESULT_KIND)
        .values(status="failed", error_code="session_busy", finished_at=now - timedelta(minutes=5))
    )
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        assert await service.redeliver(first, now) == 2
        count, _ = await alongside(db_engine, first, lambda s: service.redeliver(s, now))
    assert count == 0
    async with make_session_factory(db_engine)() as fresh:
        turns = [t for t in await queued(fresh, APPROVAL_RESULT_KIND) if t.status == "queued"]
    assert sorted(t.payload["approval_id"] for t in turns) == sorted(str(row.id) for row in rows)


async def test_an_approval_still_waiting_to_run_is_not_closed_as_never_started(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """队列堵了很久：执行任务还排着，就不能告诉助理「没能执行」，不然它重提一张、发出去两遍。"""
    feishu, _ = install(monkeypatch)
    _, _, scope = await assistant_turn(db_session)
    rows = [await pending(db_session, scope), await pending(db_session, scope, OTHER)]
    for row in rows:
        await decided(db_session, row)
    jobs = await queued(db_session, APPROVAL_EXECUTE_KIND)
    assert [job.payload["approval_id"] for job in jobs] == [str(row.id) for row in rows]
    later = utcnow() + timedelta(hours=1)
    async with make_session_factory(db_engine)() as session:
        counts = await service.tick(session, later)
        await session.commit()
    assert counts["assistant_approvals_recovered"] == 0
    assert await queued(db_session, APPROVAL_RESULT_KIND) == []
    assert await run(db_engine, await reload(db_session, rows[0]), jobs[0]) == "executed"
    assert len(feishu.writes) == 1
