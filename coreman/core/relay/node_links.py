"""两台节点上同一位员工的工作目录是不是同一份（共享盘）。

换运行时在目标目录已有内容时会探测一次（`workspace_transfer.shared_directory`），结果记在
`runtime_node_links`；自动切换据此判断换到另一台要不要搬文件。没探测过的一对按不共享算。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RuntimeNodeLink


def _pair(one: uuid.UUID, other: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    return (one, other) if str(one) < str(other) else (other, one)


async def record(
    session: AsyncSession, one: uuid.UUID, other: uuid.UUID, shared: bool, now: datetime
) -> None:
    """记下一次探测的结论，以最近一次为准。同一台节点不记。提交由调用方做。"""
    if one == other:
        return
    node_a, node_b = _pair(one, other)
    stmt = insert(RuntimeNodeLink).values(
        node_a=node_a, node_b=node_b, shared=shared, checked_at=now
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[RuntimeNodeLink.node_a, RuntimeNodeLink.node_b],
            set_={"shared": shared, "checked_at": now},
        )
    )


async def shared_with(session: AsyncSession, node_id: uuid.UUID) -> set[uuid.UUID]:
    """已知与这台节点共享工作目录的节点。"""
    rows = await session.execute(
        select(RuntimeNodeLink.node_a, RuntimeNodeLink.node_b).where(
            RuntimeNodeLink.shared.is_(True),
            or_(RuntimeNodeLink.node_a == node_id, RuntimeNodeLink.node_b == node_id),
        )
    )
    return {b if a == node_id else a for a, b in rows}


async def connected(session: AsyncSession, node_id: uuid.UUID) -> set[uuid.UUID]:
    """已知与这台节点共享工作目录的节点，隔着别的节点也算：同一块盘的几台不一定两两探测过。"""
    seen, queue = {node_id}, [node_id]
    while queue:
        more = await shared_with(session, queue.pop()) - seen
        seen |= more
        queue.extend(more)
    return seen - {node_id}
