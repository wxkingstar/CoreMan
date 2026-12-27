"""本机成员的写操作：审批通过到真正执行之间情况变了，就不执行，并让他的 Agent 知道没做、为什么。

从提交到批准最长可能隔几个小时，这期间授权、账号、操作定义和平台配置都可能变。
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.approvals import tower
from coreman.core.db.models import BusinessSystem
from coreman.core.oauth import server as oauth
from coreman.core.systems_catalog import member_tower, service
from coreman.core.timeutils import utcnow
from tests.api import test_systems_catalog_member as members
from tests.api import test_systems_catalog_member_tower as approvals
from tests.api.test_systems_catalog import bot_cipher
from tests.api.test_systems_catalog_member import fake, fresh_caches
from tests.api.test_systems_catalog_member_tower import towered

# 沿用这几个文件的夹具。
__all__ = ["fake", "fresh_caches", "towered"]


async def approved(app: Any, session: AsyncSession) -> tuple[Any, Any, str, str]:
    """成员的 Agent 提交了一项写操作，本人已在审批系统里批准，还没执行。"""
    _, member, grant, access = await members.setup(session)
    async with members.agent(app, access) as mine:
        staged = await members.call(mine, "systems_call", approvals.WRITE)
    assert staged["via"] == "tower", staged
    confirmation = staged["confirmation_id"]
    assert (await approvals.decide(session, confirmation, "approved")).resumed
    return member, grant, access, confirmation


async def refetch(session: AsyncSession, member: Any) -> None:
    """平台按业务系统现在的接口文档更新操作目录。"""
    system = await session.get(BusinessSystem, "stock")
    assert system is not None
    issuance = service.Issuance(bot_cipher(), "coreman", None, {})
    await service.refresh(session, issuance, system, service.Operator(member, "zhangsan"))


@pytest.mark.parametrize(
    ("change", "result", "reason"),
    [
        ("grant_revoked", "member_write_unavailable", "无法以你的身份调用"),
        ("grant_expired", "member_write_unavailable", "无法以你的身份调用"),
        ("member_disabled", "member_write_unavailable", "无法以你的身份调用"),
        ("operation_changed", "member_write_refused", "操作定义已经变化"),
        ("operation_removed", "member_write_refused", "确认时已不能执行"),
    ],
    ids=[
        "grant_revoked",
        "grant_expired",
        "member_disabled",
        "operation_changed",
        "operation_removed",
    ],
)
async def test_an_approved_write_that_no_longer_holds_is_not_run(
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    towered: Any,  # noqa: F811
    change: str,
    result: str,
    reason: str,
) -> None:
    member, grant, access, confirmation = await approved(app, db_session)
    documents = fake.spec["paths"]["/api/stock/documents"]
    if change == "grant_revoked":
        grant.revoked_at = utcnow()
    elif change == "grant_expired":
        grant.refresh_expires_at = utcnow() - timedelta(seconds=1)
    elif change == "member_disabled":
        member.status = "disabled"
    elif change == "operation_changed":
        schema = documents["post"]["requestBody"]["content"]["application/json"]["schema"]
        schema["properties"]["quantity"]["maximum"] = 100
        await refetch(db_session, member)
    else:
        del documents["post"]
        await refetch(db_session, member)
    await db_session.commit()

    done = await approvals.execute(db_session, db_engine)

    assert done.status == "succeeded" and done.result == {"member_write": result}
    assert approvals.posts(fake) == []
    state = await approvals.state_of(db_session, confirmation)
    # 审批系统那边记成没做成，不会一直停在「已批准，正在执行」。
    assert towered.reported == [(state.state["approval_id"], "failed", "refused")]
    if result == "member_write_unavailable":
        # 他的 Agent 已经连不上平台了，结论留在这条记录上；恢复以后查得到。
        grant.revoked_at, member.status = None, "active"
        grant.refresh_expires_at = utcnow() + timedelta(days=1)
        access = await oauth._mint_access(db_session, grant)
        await db_session.commit()
    async with members.agent(app, access) as mine:
        told = await members.call(mine, "systems_call_result", {"confirmation_id": confirmation})
    assert told["status"] == "refused" and reason in told["message"]
    assert "没有执行" in told["message"]


async def test_an_approved_write_is_not_run_once_approvals_are_no_longer_configured(
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    towered: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, access, confirmation = await approved(app, db_session)
    # 部署上把审批系统的配置撤掉了：没法核验批准，也没法回写结果。
    monkeypatch.setattr(member_tower, "config", lambda: None)

    done = await approvals.execute(db_session, db_engine)

    assert done.result == {"member_write": "member_write_unavailable"}
    assert approvals.posts(fake) == [] and towered.reported == []
    async with members.agent(app, access) as mine:
        told = await members.call(mine, "systems_call_result", {"confirmation_id": confirmation})
    assert told["status"] == "failed" and "审批配置已经移除" in told["message"]


async def test_an_approval_for_something_else_does_not_let_this_write_through(
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    towered: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """令牌核验通过，但审批系统说它属于另一张审批单：不能拿来放行这一项。"""
    _, _, access, confirmation = await approved(app, db_session)
    approval = (await approvals.state_of(db_session, confirmation)).state["approval_id"]
    redeem = towered.redeem

    async def another(*args: Any, **kwargs: Any) -> str:
        await redeem(*args, **kwargs)
        return f"apv-{uuid.uuid4().hex[:6]}"

    monkeypatch.setattr(tower, "redeem", another)

    done = await approvals.execute(db_session, db_engine)

    assert done.result == {"member_write": "member_write_refused"}
    assert approvals.posts(fake) == []
    assert towered.reported == [(approval, "failed", "failed")]
    async with members.agent(app, access) as mine:
        told = await members.call(mine, "systems_call_result", {"confirmation_id": confirmation})
    assert told["status"] == "failed" and "审批单对不上" in told["message"]
