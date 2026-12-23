"""两台节点上同一位员工的工作目录是不是同一份。

- 共享盘：换运行时在目标目录已有内容时会探测一次（`workspace_transfer.shared_directory`），结果
  记在 `runtime_node_links`；自动切换据此判断换到另一台要不要搬文件。没探测过的一对按不共享算。
- 重新安装：机器重装 Runtime 之后在平台上是一个新节点，目录还在原来的路径上。没有记录说它们是同一台
  机器，按注册时间和本机指纹猜（`_same_machine`）。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import PurePosixPath

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from coreman.core.db.models import RuntimeNode, RuntimeNodeLink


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


async def _same_machine(
    session: AsyncSession, node_id: uuid.UUID, *, sure: bool
) -> list[RuntimeNode]:
    """看起来与这台是同一台机器的别的节点，机器重新安装过 Runtime 就会这样：一个在另一个最后一次连上
    之后才注册，本机指纹一样。有一边没报过指纹的（macOS 不报）也算；`sure` 时这样的还要主机名和系统
    用户都一样。"""
    this = aliased(RuntimeNode)
    same = RuntimeNode.machine_fingerprint == this.machine_fingerprint
    unknown = or_(this.machine_fingerprint.is_(None), RuntimeNode.machine_fingerprint.is_(None))
    if sure:
        unknown = and_(
            unknown,
            RuntimeNode.hostname == this.hostname,
            RuntimeNode.username == this.username,
        )
    apart = or_(
        RuntimeNode.created_at > this.heartbeat_at, this.created_at > RuntimeNode.heartbeat_at
    )
    rows = await session.scalars(
        select(RuntimeNode).join(this, apart).where(this.id == node_id, or_(same, unknown))
    )
    return list(rows)


async def seen_at(
    session: AsyncSession, node: RuntimeNode, directory: str, *, sure: bool = False
) -> set[tuple[uuid.UUID, str]]:
    """`node` 上的这份目录从哪些节点看得到（含它自己）、在那边是哪个路径：（节点，路径）。

    挂着同一块共享盘的，隔着别的节点也算（几台不一定两两探测过）；盘在各台上可以挂在不同的路径，按在
    工作区里的位置对，不在工作区里的说不出在哪。重新安装过的机器，前后两个节点上路径一样；是不是同一台
    靠猜：护着一份目录时宁可多认，要认定就是这一份时传 `sure`。"""
    places = {(node.id, directory)}
    routes: list[tuple[tuple[RuntimeNode, ...], PurePosixPath]] = [
        ((node,), PurePosixPath(directory))
    ]
    for route, path in routes:
        here = route[-1]
        near = [(other, path) for other in await _same_machine(session, here.id, sure=sure)]
        if path.is_relative_to(here.workspace_root):
            inside = path.relative_to(here.workspace_root)
            beside = select(RuntimeNode).where(
                RuntimeNode.id.in_(await shared_with(session, here.id))
            )
            for other in await session.scalars(beside):
                near.append((other, PurePosixPath(other.workspace_root) / inside))
        for other, there in near:
            # 不绕回走过的节点：前后两个节点的工作区一深一浅时，来回换算会没完没了。
            if other not in route and (other.id, str(there)) not in places:
                places.add((other.id, str(there)))
                routes.append(((*route, other), there))
    return places
