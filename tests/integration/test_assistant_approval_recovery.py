"""批准之后出了岔子的单：授权失效、执行到一半进程没了、结果回合没跑成，都要如实收口并告诉助理。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.approvals import execute, service, tower
from coreman.core.assistants.kinds import APPROVAL_EXECUTE_KIND, APPROVAL_RESULT_KIND
from coreman.core.crypto import Cipher
from coreman.core.db.models import FeishuPersonalGrant, RelayServer
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import service as personal
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.assistant_approvals import AssistantApprovalResultHandler
from tests.integration.approval_helpers import (
    CFG,
    FakeFeishu,
    assistant_turn,
    decided,
    install,
    pending,
    queued,
)
from tests.integration.test_assistant_approval_execute import (
    approved,
    reload,
    run,
    set_task_status,
)
from tests.integration.test_assistant_approval_redeliver import end
from tests.integration.test_assistant_approval_result import _row
from tests.integration.test_assistant_platform_turn_handler import assistant
from tests.integration.test_assistant_platform_turn_handler import run as run_turn
from tests.integration.test_assistant_write_batches import submitted
from tests.integration.test_cron_handler import claim
from tests.integration.worker_helpers import MASTER, user_input

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


async def told(session: AsyncSession) -> list[str]:
    """投回助理会话的各轮带的结局。"""
    return [task.payload["status"] for task in await queued(session, APPROVAL_RESULT_KIND)]


# 授权失效 ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "grant",
    [
        # 撤销还没清掉令牌的那一刻，与令牌已经清掉的两种样子都不能再用。
        {"status": "revoked"},
        {"token_enc": None},
    ],
    ids=["revoked", "no_token"],
)
async def test_a_grant_withdrawn_after_approval_fails_the_write_and_says_why(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    grant: dict[str, Any],
) -> None:
    row, task, feishu, fake = await approved(db_session, monkeypatch)
    await db_session.execute(
        update(FeishuPersonalGrant).where(FeishuPersonalGrant.bot_id == row.bot_id).values(**grant)
    )
    await db_session.commit()
    assert await run(db_engine, row, task) == "failed"
    row = await reload(db_session, row)
    assert (row.status, row.error_code) == ("failed", "authorization_required")
    # 没有动飞书，这次批准的令牌也没有用掉。
    assert feishu.writes == [] and fake.redeemed == [] and row.execute_started_at is None
    assert fake.reported == [(row.approval_id, "failed", "authorization_required")]
    assert await told(db_session) == ["failed"]
    assert "执行失败（authorization_required）" in service.result_text(row)


@pytest.mark.parametrize("code", ["authorization_required", "outside_selected_authorization"])
async def test_a_grant_refused_during_the_recheck_fails_the_write(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """授权行还显示已连接，复查读会话时才发现失效或范围改小了：同样不执行、不用令牌。"""
    row, task, feishu, fake = await approved(db_session, monkeypatch)

    async def refused(*_args: Any, **_kw: Any) -> dict[str, Any]:
        raise personal.PersonalError(code)

    monkeypatch.setattr(personal, "api_request", refused)
    assert await run(db_engine, row, task) == "failed"
    row = await reload(db_session, row)
    assert (row.status, row.error_code) == ("failed", code)
    assert feishu.writes == [] and fake.redeemed == [] and row.execute_started_at is None
    assert fake.reported == [(row.approval_id, "failed", code)]
    assert await told(db_session) == ["failed"]


async def test_without_an_approval_service_an_approved_write_is_closed_as_unavailable(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """授权还在、是部署没配审批系统：原因要说对，不能让助理去找所有者重新授权。"""
    row, task, feishu, _ = await approved(db_session, monkeypatch)
    factory = make_session_factory(db_engine)
    assert await execute.run(factory, Cipher(MASTER), row.id, task, None) == "failed"
    row = await reload(db_session, row)
    assert (row.status, row.error_code) == ("failed", service.UNAVAILABLE)
    assert feishu.writes == [] and await told(db_session) == ["failed"]


# 执行到一半进程没了 ----------------------------------------------------------------------------


class Killed(BaseException):
    """worker 被强行结束：不是普通异常，平台没有机会记下结果。"""


@pytest.mark.parametrize("found_by", ["sweep", "rerun"])
async def test_a_write_cut_off_midway_is_reported_as_possibly_done_and_never_repeated(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    found_by: str,
) -> None:
    row, task, feishu, fake = await approved(db_session, monkeypatch)

    class Dying(FakeFeishu):
        """飞书收下了这次写，应答还没回来进程就没了。"""

        async def __call__(self, *args: Any, **kw: Any) -> dict[str, Any]:
            before = len(self.writes)
            out = await super().__call__(*args, **kw)
            if len(self.writes) > before:
                raise Killed
            return out

    dying = Dying()
    monkeypatch.setattr(personal, "api_request", dying)
    with pytest.raises(Killed):
        await run(db_engine, row, task)
    assert len(dying.writes) == 1
    # 调飞书之前就已经记下「开始执行」并提交：别的进程看得到。
    row = await reload(db_session, row)
    assert row.status == "approved" and row.execute_started_at is not None
    monkeypatch.setattr(personal, "api_request", feishu)

    if found_by == "sweep":
        await set_task_status(db_session, task, "failed")
        later = utcnow() + execute.STUCK_AFTER + timedelta(minutes=1)
        assert await execute.recover_stuck(db_session, later, CFG) == 1
        await db_session.commit()
    # 任务被重新认领，再跑一遍也不会再发一次。
    assert await run(db_engine, row, task) == "failed"
    assert feishu.writes == [] and len(fake.redeemed) == 1
    row = await reload(db_session, row)
    assert (row.status, row.error_code) == ("failed", "execution_interrupted")
    assert fake.reported == [(row.approval_id, "failed", "execution_interrupted")]
    assert await told(db_session) == ["failed"]
    assert "操作可能已经生效，先核对再决定" in service.result_text(row)


async def test_a_batch_cut_off_midway_never_calls_any_item_untouched(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合单做到第二项时进程没了：两项都可能已经生效，哪一项都不能说成「没有执行任何操作」。"""
    monkeypatch.setattr(tower, "config", lambda settings, target=tower.TARGET: CFG)
    rows, _, _, _ = await submitted(db_session, db_engine, monkeypatch)
    await decided(db_session, rows[0])
    (job,) = await queued(db_session, APPROVAL_EXECUTE_KIND)

    class Dying(FakeFeishu):
        async def __call__(self, *args: Any, **kw: Any) -> dict[str, Any]:
            out = await super().__call__(*args, **kw)
            if len(self.writes) == 2:
                raise Killed
            return out

    dying = Dying()
    monkeypatch.setattr(personal, "api_request", dying)
    with pytest.raises(Killed):
        await run(db_engine, rows[0], job)
    assert [body["uuid"] for _, _, body in dying.writes] == ["u1", "u2"]
    await set_task_status(db_session, job, "failed")
    later = utcnow() + execute.STUCK_AFTER + timedelta(minutes=1)
    assert await execute.recover_stuck(db_session, later, CFG) == 2
    await db_session.commit()
    closed = [await reload(db_session, row) for row in rows]
    assert [(row.status, row.error_code) for row in closed] == [
        ("failed", "execution_interrupted")
    ] * 2
    # 两项合起来只告诉助理一次。
    assert await told(db_session) == ["settled"]


# 结果回合没跑成 ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("failed", "session_busy"),
        ("cancelled", "platform_turn_yielded"),
        ("failed", "assistant_paused"),
        ("failed", "relay_unavailable"),
        ("cancelled", "superseded"),
    ],
)
async def test_a_result_that_only_missed_its_turn_is_sent_again(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, status: str, code: str
) -> None:
    install(monkeypatch)
    _, _, scope = await assistant_turn(db_session)
    row = await pending(db_session, scope)
    await decided(db_session, row, "rejected", "先别发")
    (first,) = await queued(db_session, APPROVAL_RESULT_KIND)
    await end(db_session, first, status, code, ago=90)
    assert await service.redeliver(db_session, utcnow()) == 1
    await db_session.commit()
    again = (await queued(db_session, APPROVAL_RESULT_KIND))[-1]
    assert again.id != first.id and again.status == "queued"
    assert (again.payload["approval_id"], again.payload["status"]) == (str(row.id), "rejected")


async def test_a_result_that_keeps_missing_its_turn_is_given_up_after_the_limit(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    _, _, scope = await assistant_turn(db_session)
    row = await pending(db_session, scope)
    await decided(db_session, row, "rejected", "先别发")
    for attempt in range(service.REDELIVER_MAX):
        latest = (await queued(db_session, APPROVAL_RESULT_KIND))[-1]
        # 每次都等过了加倍的退避时间。
        ago = int(service.REDELIVER_AFTER.total_seconds()) * 2**attempt + 30
        await end(db_session, latest, "failed", "session_busy", ago=ago)
        assert await service.redeliver(db_session, utcnow()) == 1, attempt
        await db_session.commit()
    last = (await queued(db_session, APPROVAL_RESULT_KIND))[-1]
    # 第 8 次重投也没轮到：等多久都不再投（一天，还在回看的三天之内）。
    await end(db_session, last, "failed", "session_busy", ago=24 * 3600)
    assert await service.redeliver(db_session, utcnow()) == 0
    await db_session.commit()
    rows = await queued(db_session, APPROVAL_RESULT_KIND)
    assert len(rows) == 1 + service.REDELIVER_MAX == 9


@pytest.mark.parametrize(
    ("column", "code"), [("assistant_pool", "assistant_paused"), ("is_active", "relay_unavailable")]
)
async def test_feedback_that_arrives_while_the_assistant_cannot_run_still_gets_through(
    db_engine: AsyncEngine, db_session: AsyncSession, column: str, code: str
) -> None:
    """运行时停着的时候所有者拒绝并写了意见：恢复之后助理要能看到那句意见。"""
    bot, _ = await assistant(db_session)
    row = _row(bot.id, "rejected", session_key="oc_private", reason_enc="语气太硬，改客气点")
    db_session.add(row)
    await db_session.flush()
    assert await service.deliver(db_session, row, bot)
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    assert relay is not None
    setattr(relay, column, False)
    await db_session.commit()
    missed, model = await run_turn(
        db_engine, db_session, await claim(db_session), AssistantApprovalResultHandler()
    )
    assert (missed.status, missed.error_code) == ("failed", code) and model.requests == []

    setattr(relay, column, True)
    await db_session.commit()
    assert await service.redeliver(db_session, utcnow() + timedelta(minutes=2)) == 1
    await db_session.commit()
    done, model = await run_turn(
        db_engine, db_session, await claim(db_session), AssistantApprovalResultHandler()
    )
    assert done.status == "succeeded"
    assert "语气太硬，改客气点" in user_input(model.requests[0])
