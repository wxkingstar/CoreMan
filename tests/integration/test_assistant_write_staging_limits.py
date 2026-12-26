"""个人助理暂存飞书写时的边界：交出去之后不再追加、数量与待批上限、附件的去留、停用后不交出、

同一句已经批过或在审时不再放进确认卡。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.approvals import batch, execute, service, tower
from coreman.core.assistants.kinds import APPROVAL_EXECUTE_KIND
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AssistantApproval,
    AssistantReport,
    Bot,
    InteractionState,
    Task,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal.policy import Scope
from tests.integration.approval_helpers import (
    CFG,
    FakeBucket,
    FakeRelay,
    decided,
    install,
    install_files,
    pending,
    queued,
    reply,
)
from tests.integration.test_assistant_write_batches import (
    away,
    body_text,
    cards,
    click,
    present,
    press,
    release,
    second_reply,
    stage,
    state_of,
)
from tests.integration.worker_helpers import MASTER

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


@pytest.fixture(autouse=True)
def tower_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """部署配好了审批系统：本轮结束时合并提交读的是部署配置。"""
    monkeypatch.setattr(tower, "config", lambda settings, target=tower.TARGET: CFG)


def numbered(index: int) -> dict[str, Any]:
    """同一轮里内容各不相同的第几句回复。"""
    return {**reply(), "text": f"第 {index} 句", "uuid": f"n{index}"}


async def count(session: AsyncSession, model: Any) -> int:
    return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def save_file(
    session: AsyncSession, scope: Scope, relay: FakeRelay, upload_id: str
) -> dict[str, Any]:
    out = await batch.propose(
        session,
        None,  # type: ignore[arg-type]
        scope,
        "feishu_save_to_drive",
        {"upload_id": upload_id, "folder_token": "fld_1"},
        cfg=CFG,
        files=relay,  # type: ignore[arg-type]
    )
    assert out is not None
    await session.commit()
    return out


# 交出去之后 --------------------------------------------------------------------------------


@pytest.mark.parametrize("rerun", [False, True])
async def test_a_write_after_the_card_went_out_is_refused_and_the_card_still_works(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, rerun: bool
) -> None:
    """发卡之后又来一次写（同一轮晚到的调用，或任务重跑）：拒绝，卡上那一批原样可确认。"""
    feishu, _ = install(monkeypatch)
    bot, _, scope = await present(db_session)
    await stage(db_session, scope, reply())
    assert await release(db_engine, scope) == batch.CARD
    if rerun:
        task = await db_session.get(Task, scope.task.id)
        assert task is not None
        task.attempts += 1
        await db_session.commit()
        scope = replace(scope, task=task)
    (late,) = await stage(db_session, scope, second_reply())
    assert late["error"] == "confirmation_closed" and "另发一条消息" in late["message"]
    # 所有者手里的卡：点确认只执行原来那一项。
    state = await state_of(db_session)
    pressed = await press(db_session, bot, scope.task, state.id)
    assert await click(db_session, db_engine, pressed) == "assistant_write_done"
    assert [body["uuid"] for _, _, body in feishu.writes] == ["u1"]


async def test_a_write_after_the_batch_was_dropped_is_refused(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没正常结束、已经作废的一批：晚到的调用不能再加进去，否则助理以为等确认，其实永远不发卡。"""
    install(monkeypatch)
    _, _, scope = await present(db_session)
    await stage(db_session, scope, reply())
    assert await release(db_engine, scope, send=False) is None
    (late,) = await stage(db_session, scope, second_reply())
    assert late["error"] == "confirmation_closed"
    state = await state_of(db_session)
    assert state.status == "cancelled" and len(state.state["items"]) == 1


async def test_a_rerun_after_the_batch_was_dropped_collects_its_own_batch(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上一次作废不连累重跑：重跑里的写照常暂存、发卡，卡上只有这一次的内容。"""
    install(monkeypatch)
    _, _, scope = await present(db_session)
    await stage(db_session, scope, reply())
    assert await release(db_engine, scope, send=False) is None
    task = await db_session.get(Task, scope.task.id)
    assert task is not None
    task.attempts += 1
    await db_session.commit()
    (out,) = await stage(db_session, replace(scope, task=task), second_reply())
    assert out["status"] == "pending_confirmation" and out["pending"] == 1
    assert await release(db_engine, scope) == batch.CARD
    card = body_text((await cards(db_session))[-1].payload["card"])
    assert second_reply()["text"] in card and reply()["text"] not in card


# 上限 --------------------------------------------------------------------------------------


async def test_one_turn_stages_at_most_the_limit(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    _, _, scope = await present(db_session)
    outs = await stage(db_session, scope, *(numbered(n) for n in range(1, batch.MAX_ITEMS + 2)))
    accepted, extra = outs[:-1], outs[-1]
    assert [out["pending"] for out in accepted] == list(range(1, 21))
    assert extra["error"] == "confirmation_batch_full" and "没有加入" in extra["message"]
    assert len((await state_of(db_session)).state["items"]) == 20


async def test_an_unattended_turn_is_told_at_once_when_too_many_approvals_wait(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """待批已满时第一次调用就拒绝，不等到轮次结束才让助理知道没提交。"""
    install(monkeypatch)
    _, _, scope = await away(db_session)
    for index in range(1, service.MAX_PENDING):
        await pending(db_session, scope, numbered(index))
    # 差一张满：照常暂存。
    (first,) = await stage(db_session, scope, reply())
    assert first["status"] == "pending_approval" and first["staged"] is True
    # 满了之后，已经开了头的这一批还能往里加：它们合成同一张单。
    await pending(db_session, scope, numbered(service.MAX_PENDING))
    (second,) = await stage(db_session, scope, second_reply())
    assert second["status"] == "pending_approval" and second["pending"] == 2


async def test_a_full_queue_refuses_unattended_writes_but_not_a_card(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    _, _, scope = await present(db_session)
    for index in range(1, service.MAX_PENDING + 1):
        await pending(db_session, scope, numbered(index))
    (refused,) = await stage(db_session, replace(scope, platform=True), reply())
    assert refused["error"] == "too_many_pending" and refused["limit"] == service.MAX_PENDING
    assert await count(db_session, InteractionState) == 0
    # 所有者就在私聊里：确认卡不占审批名额，照常暂存。
    (staged,) = await stage(db_session, scope, reply())
    assert staged["status"] == "pending_confirmation"


# 附件 --------------------------------------------------------------------------------------


class HalfBucket(FakeBucket):
    """第一个对象写得进去，之后的都写不进去；删除照常。"""

    def put_object(self, **kw: Any) -> None:
        self.down = bool(self.objects)
        try:
            super().put_object(**kw)
        finally:
            self.down = False


async def test_an_unreachable_bucket_is_explained_and_leaves_the_batch_as_it_was(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    relay, bucket = install_files(monkeypatch)
    _, _, scope = await present(db_session)
    await stage(db_session, scope, reply())
    bucket.down = True
    out = await save_file(db_session, scope, relay, relay.add("报价单.pdf", b"%PDF quote"))
    assert out["error"] == "attachment_store_unavailable" and "没有执行" in out["hint"]
    items = (await state_of(db_session)).state["items"]
    assert [item["tool"] for item in items] == ["feishu_reply_message"]


async def test_a_half_copied_set_of_attachments_is_cleaned_up(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    relay, _ = install_files(monkeypatch)
    bucket = HalfBucket()
    monkeypatch.setattr("coreman.core.assistants.approvals.attachments.client", bucket)
    _, _, scope = await present(db_session)
    mail = {
        "to": ["a@example.com"],
        "subject": "报价",
        "body": "见附件",
        "uuid": "m1",
        "attachment_ids": [relay.add("a.pdf", b"%PDF a"), relay.add("b.pdf", b"%PDF b")],
    }
    out = await batch.propose(
        db_session,
        None,  # type: ignore[arg-type]
        scope,
        "feishu_mail_send",
        mail,
        cfg=CFG,
        files=relay,  # type: ignore[arg-type]
    )
    await db_session.commit()
    assert out is not None and out["error"] == "attachment_store_unavailable"
    # 已经复制进去的第一个文件不留在桶里，也没有留下批次。
    assert bucket.deleted and bucket.objects == {}
    assert await count(db_session, InteractionState) == 0


@pytest.mark.parametrize("ending", ["dropped", "rerun"])
async def test_attachments_of_a_dropped_batch_are_deleted(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """一批作废（没正常结束，或同一任务重跑）：它留在临时桶里的文件随之删掉。"""
    install(monkeypatch)
    relay, bucket = install_files(monkeypatch)
    _, _, scope = await present(db_session)
    for name in ("报价单.pdf", "合同.pdf"):
        out = await save_file(db_session, scope, relay, relay.add(name, name.encode()))
        assert out["status"] == "pending_confirmation"
    kept = set(bucket.objects)
    assert len(kept) == 2
    if ending == "dropped":
        assert await release(db_engine, scope, send=False) is None
    else:
        task = await db_session.get(Task, scope.task.id)
        assert task is not None
        task.attempts += 1
        await db_session.commit()
        await stage(db_session, replace(scope, task=task), reply())
    assert set(bucket.deleted) == kept and bucket.objects == {}


# 停用之后 ----------------------------------------------------------------------------------


@pytest.mark.parametrize("change", [{"assistant_state": "deprovisioning"}, {"enabled": False}])
@pytest.mark.parametrize("turn", [present, away])
async def test_a_turn_that_ends_after_the_assistant_stopped_hands_nothing_over(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    turn: Any,
    change: dict[str, Any],
) -> None:
    """轮次进行中停用了助理：正常结束也不发卡、不提交审批，也不再发「没有执行」的说明。"""
    feishu, fake = install(monkeypatch)
    relay, bucket = install_files(monkeypatch)
    bot, _, scope = await turn(db_session)
    await stage(db_session, scope, reply())
    await save_file(db_session, scope, relay, relay.add("报价单.pdf", b"%PDF quote"))
    assert len(bucket.objects) == 1
    row = await db_session.get(Bot, bot.id)
    assert row is not None
    for name, value in change.items():
        setattr(row, name, value)
    await db_session.commit()
    assert await release(db_engine, scope) is None
    assert (await state_of(db_session)).status == "cancelled"
    assert await cards(db_session) == [] and await count(db_session, AssistantReport) == 0
    assert fake.submitted == [] and await count(db_session, AssistantApproval) == 0
    # 暂存的附件也不留在临时桶里。
    assert feishu.writes == [] and bucket.objects == {}


# 查重 --------------------------------------------------------------------------------------


async def test_a_reply_already_sent_through_an_approval_is_not_put_on_a_card(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """夜里批准并发出的那一句，早上在私聊里又起草一遍：说已经执行过，不给所有者再点一次。"""
    feishu, _ = install(monkeypatch)
    _, _, scope = await present(db_session)
    row = await pending(db_session, scope)
    await decided(db_session, row)
    (job,) = await queued(db_session, APPROVAL_EXECUTE_KIND)
    factory = make_session_factory(db_engine)
    assert await execute.run(factory, Cipher(MASTER), row.id, job, CFG) == "executed"
    await db_session.refresh(row)
    (out,) = await stage(db_session, scope, {**reply(), "uuid": "u9"})
    assert out == {"status": "already_executed", "approval_id": str(row.id), "duplicate": True}
    # 没有暂存任何东西，本轮结束也就没有卡片。
    assert await count(db_session, InteractionState) == 0
    assert await release(db_engine, scope) is None and await cards(db_session) == []
    assert len(feishu.writes) == 1


@pytest.mark.parametrize("approved", [False, True])
async def test_a_reply_still_in_approval_is_not_put_on_a_card(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    approved: bool,
) -> None:
    install(monkeypatch)
    _, _, scope = await present(db_session)
    row = await pending(db_session, scope)
    if approved:
        # 已批准、执行任务还没跑完：同样是「正在处理」，不是「已经执行过」。
        await decided(db_session, row)
    (out,) = await stage(db_session, scope, reply())
    assert out == {"status": "pending_approval", "approval_id": str(row.id), "duplicate": True}
    assert await count(db_session, InteractionState) == 0
    assert await release(db_engine, scope) is None and await cards(db_session) == []
