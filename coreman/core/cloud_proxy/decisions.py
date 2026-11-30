"""把 Tower 的决定落到本地挂起单：回调与对账共用这一份状态迁移，规则只能有一处。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.approvals import service as assistant_approvals
from coreman.core.cloud_proxy import resume
from coreman.core.db.models.cloud_proxy import CloudPendingApproval
from coreman.core.timeutils import utcnow

# Tower 的审批编号会进 Agent 提示，只收它实际使用的字符
APPROVAL_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
REJECT_KINDS = ("revise", "handled")


def reject_kind_of(value: object) -> str:
    """Tower 报文里的 `reject_kind`；缺省、认不出的值都按普通拒绝（空串）。"""
    return value if isinstance(value, str) and value in REJECT_KINDS else ""


@dataclass(frozen=True)
class Applied:
    """known=False：不是本代理发起的审批（或编号对不上）；resumed：排上了续接任务。"""

    known: bool
    resumed: bool = False


async def apply(
    session: AsyncSession,
    *,
    approval_id: str,
    external_id: str,
    status: str,
    reason: str | None,
    decided_at: datetime | None,
    reject_kind: str = "",
) -> Applied:
    """调用方须先校验 status 属于 RESUME_STATUSES、approval_id 合乎 APPROVAL_ID，并负责提交。

    `reject_kind` 只对 rejected 有意义：`revise` 退回修改、`handled` 已线下处理、空串是拒绝；
    目前只有成员本机 Agent 的写操作区分它们，其余照旧按拒绝处理。
    """
    from coreman.core.systems_catalog import member_tower  # 依赖面广，延迟导入

    if external_id.startswith(member_tower.EXTERNAL_PREFIX):
        # 成员本机 Agent 的写操作：审批单记在待确认记录上。
        known, queued = await member_tower.decide(
            session,
            approval_id=approval_id,
            external_id=external_id,
            status=status,
            reason=reason,
            decided_at=decided_at,
            reject_kind=reject_kind,
        )
        return Applied(known=known, resumed=queued)
    if external_id.startswith(assistant_approvals.EXTERNAL_PREFIX):
        # 个人助理的审批单：另一张表、另一套状态，回调与对账的入口共用。
        found = await assistant_approvals.decide(
            session,
            approval_id=approval_id,
            external_id=external_id,
            status=status,
            reason=reason,
            decided_at=decided_at,
        )
        return Applied(known=found.known, resumed=found.queued)
    row = await session.scalar(
        select(CloudPendingApproval)
        .where(CloudPendingApproval.external_id == external_id)
        .with_for_update()
    )
    if row is None or (row.approval_id is not None and row.approval_id != approval_id):
        # 别的发送端流程或非代理发起的审批：挂起单不归它管
        return Applied(known=False)
    if row.approval_id is None:
        row.approval_id = approval_id
    if row.decided_at is None:
        row.decided_at = decided_at or utcnow()
    # 只从 pending 往前走：Agent 先自己取令牌执行（executed）或已有决定的单不回退、不再续接
    if row.status != "pending":
        return Applied(known=True)
    row.status = status
    row.reason = resume.clean_reason(reason) if reason else None
    task = await resume.start(session, row)
    return Applied(known=True, resumed=task is not None)
