"""派活单提交不成、执行不了的几种情况：审批系统断线、待批已满、助理停用、密钥已销毁、

部署没配审批系统、别处已经给了结论，以及核销之后进程被杀的重跑。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import dispatch, keys
from coreman.core.assistants.approvals import dispatching, service
from coreman.core.assistants.kinds import APPROVAL_RESULT_KIND, BOT_HELP_KIND
from coreman.core.db.models import Bot
from coreman.core.db.session import make_session_factory
from tests.integration.approval_helpers import decided, install_tower
from tests.integration.dispatch_helpers import QUESTION, rows_in, target_bot
from tests.integration.test_assistant_dispatch_approval import (
    DISPATCH_CFG,
    approved,
    owner_scope,
    submitted,
)

pytestmark = pytest.mark.usefixtures("assistant_master")


async def tasks_named(session: AsyncSession, kind: str) -> int:
    found = await session.execute(
        text("SELECT count(*) FROM tasks WHERE kind = :kind"), {"kind": kind}
    )
    return int(found.scalar_one())


async def ending(session: AsyncSession, row: Any) -> tuple[str, str | None]:
    """库里这张单的状态与原因（不还原内容：密钥可能已经销毁）。"""
    found = await session.execute(
        text("SELECT status, error_code FROM assistant_approvals WHERE id = :id"), {"id": row.id}
    )
    status, code = found.one()
    return str(status), code


# 提交 --------------------------------------------------------------------------------------


async def test_an_outage_while_submitting_leaves_nothing_behind(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """审批系统没收下：不留一张所有者看不到的待批单，否则之后重试都会被说成「正在审批」。"""
    fake = install_tower(monkeypatch)
    _, _, scope = await owner_scope(db_session)
    target = await target_bot(db_session)
    fake.down = True
    out = await dispatching.submit(
        db_session, scope, target=target, question=QUESTION, cfg=DISPATCH_CFG
    )
    await db_session.commit()
    assert out["error"] == service.UNAVAILABLE and "没有提交" in out["hint"]
    assert await rows_in(db_session, "assistant_approvals") == 0
    assert await tasks_named(db_session, BOT_HELP_KIND) == 0
    # 恢复之后原样再提交：是一张新单，真的到了审批系统。
    fake.down = False
    row = await submitted(db_session, scope, target)
    assert row.status == "pending" and row.approval_id is not None
    assert [sent["external_id"] for sent in fake.submitted] == [row.external_id]


async def test_no_more_requests_once_too_many_are_waiting(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = install_tower(monkeypatch)
    _, _, scope = await owner_scope(db_session)
    target = await target_bot(db_session)
    # 到上限为止都收。
    for index in range(service.MAX_PENDING):
        await submitted(db_session, scope, target, f"第 {index} 件事")
    out = await dispatching.submit(
        db_session, scope, target=target, question=QUESTION, cfg=DISPATCH_CFG
    )
    await db_session.commit()
    assert out["error"] == "too_many_pending" and out["limit"] == service.MAX_PENDING
    assert len(fake.submitted) == service.MAX_PENDING
    assert await rows_in(db_session, "assistant_approvals") == service.MAX_PENDING


async def test_a_request_cannot_be_submitted_after_the_key_is_destroyed(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = install_tower(monkeypatch)
    _, owner, scope = await owner_scope(db_session)
    target = await target_bot(db_session)
    await keys.destroy_key(db_session, owner.id)
    await db_session.commit()
    out = await dispatching.submit(
        db_session, scope, target=target, question=QUESTION, cfg=DISPATCH_CFG
    )
    assert out == {"error": "content_locked"}
    assert fake.submitted == [] and await rows_in(db_session, "assistant_approvals") == 0


# 执行 --------------------------------------------------------------------------------------


@pytest.mark.parametrize("reason", ["assistant_inactive", "content_locked"])
async def test_an_approved_request_is_not_sent_once_the_assistant_is_gone(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """批准之后助理被停用，或数据密钥已销毁：不核销、不派出，也没有会话可以投回。"""
    fake = install_tower(monkeypatch)
    bot, owner, scope = await owner_scope(db_session)
    target = await target_bot(db_session)
    row = await submitted(db_session, scope, target)
    await decided(db_session, row)
    if reason == "assistant_inactive":
        found = await db_session.get(Bot, bot.id)
        assert found is not None
        found.enabled = False
    else:
        await keys.destroy_key(db_session, owner.id)
    await db_session.commit()
    status = await dispatching.run(make_session_factory(db_engine), row.id, DISPATCH_CFG)
    assert status == "failed" and await ending(db_session, row) == ("failed", reason)
    assert fake.redeemed == [] and fake.reported == [(row.approval_id, "failed", reason)]
    assert await tasks_named(db_session, BOT_HELP_KIND) == 0
    assert await tasks_named(db_session, APPROVAL_RESULT_KIND) == 0


async def test_an_approved_request_fails_closed_without_an_approval_service(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """批准之后部署去掉了这个目标系统：没法核销，不派出，并告诉助理。"""
    fake = install_tower(monkeypatch)
    _, _, scope = await owner_scope(db_session)
    target = await target_bot(db_session)
    row = await submitted(db_session, scope, target)
    await decided(db_session, row)
    assert await dispatching.run(make_session_factory(db_engine), row.id, None) == "failed"
    assert await ending(db_session, row) == ("failed", service.UNAVAILABLE)
    assert fake.redeemed == [] and await tasks_named(db_session, BOT_HELP_KIND) == 0
    assert await tasks_named(db_session, APPROVAL_RESULT_KIND) == 1


def before_second_session(engine: AsyncEngine, step: Callable[[], Awaitable[None]]) -> Any:
    """会话工厂：执行的第二段（派出）开始之前先做 `step`，那时第一段已经提交。"""
    real, opened = make_session_factory(engine), 0

    @asynccontextmanager
    async def factory() -> AsyncIterator[AsyncSession]:
        nonlocal opened
        opened += 1
        if opened == 2:
            await step()
        async with real() as session:
            yield session

    return factory


async def test_a_request_closed_elsewhere_meanwhile_is_not_sent(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """核销之后、派出之前，超时清理已经把它关了并告诉了助理：不再派出，也不再报一次。"""
    fake = install_tower(monkeypatch)
    _, _, scope = await owner_scope(db_session)
    target = await target_bot(db_session)
    row = await submitted(db_session, scope, target)
    await decided(db_session, row)

    async def closed() -> None:
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE assistant_approvals SET status = 'failed',"
                    " error_code = 'execution_interrupted' WHERE id = :id"
                ),
                {"id": row.id},
            )

    factory = before_second_session(db_engine, closed)
    assert await dispatching.run(factory, row.id, DISPATCH_CFG) == "failed"
    assert await ending(db_session, row) == ("failed", "execution_interrupted")
    assert await tasks_named(db_session, BOT_HELP_KIND) == 0
    assert await rows_in(db_session, "assistant_jobs") == 0
    assert fake.reported == [] and await tasks_named(db_session, APPROVAL_RESULT_KIND) == 0


class Killed(BaseException):
    """进程在这一刻没了：任何 `except Exception` 都接不住。"""


async def test_a_run_killed_after_redeeming_sends_once_when_it_runs_again(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一次性令牌已经用掉、还没派出时正好重启：重跑接着派出，不再核销，也不误报失败。"""
    fake = install_tower(monkeypatch)
    _, _, scope = await owner_scope(db_session)
    target = await target_bot(db_session)
    row = await submitted(db_session, scope, target)

    async def killed(*_args: Any, **_kw: Any) -> Any:
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(dispatch, "send", killed)
        with pytest.raises(Killed):
            await approved(db_engine, db_session, row)
    assert await ending(db_session, row) == ("approved", None)
    assert len(fake.redeemed) == 1 and await tasks_named(db_session, BOT_HELP_KIND) == 0
    # 审批系统不会再给出这张单的令牌。
    fake.refuse = "token_used"
    status = await dispatching.run(make_session_factory(db_engine), row.id, DISPATCH_CFG)
    assert status == "executed" and await ending(db_session, row) == ("executed", None)
    assert len(fake.redeemed) == 1 and await tasks_named(db_session, BOT_HELP_KIND) == 1
    assert fake.reported == [(row.approval_id, "executed", None)]
