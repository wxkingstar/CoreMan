"""员工工作目录的占用：节点每 6 小时量一次报上来（runtime_daemon/usage.py），这里存最近一次、
给出换机会遇到的问题。

提醒（`warnings`）在读的时候现算，按整包换机要带走的量（`transfer_files`、`transfer_bytes`）
对照两条上限：经平台中转的整包复制、同一网络区两台节点的直连。增量同步只传有变化的文件，不受
这两条上限约束，但第一次换到一台没有副本的节点仍是整包。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots.workspace_env import DIRECT_MAX_TOTAL
from coreman.core.bots.workspace_transfer import DIRECT_MAX_FILES, MAX_FILES, MAX_TOTAL
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, WorkspaceUsage
from coreman.core.relay.labels import relay_label

# 目录所在的盘剩余低于这个比例就告警。
DISK_FREE_RATIO = 0.1
# 离上限还有这么多就先提醒。
NEAR = 0.8
LIMITS = {
    "relay": {"files": MAX_FILES, "bytes": MAX_TOTAL},
    "direct": {"files": DIRECT_MAX_FILES, "bytes": DIRECT_MAX_TOTAL},
}


async def store(
    session: AsyncSession, relay: RelayServer, items: list[dict[str, Any]], now: datetime
) -> int:
    """存下节点报的占用；只认目录唯一分配给本实例的标准员工。返回存下的条数。调用方提交。"""
    stored = 0
    for item in items:
        directory = item["working_dir"]
        bots = list(
            await session.scalars(
                select(Bot.id)
                .where(
                    Bot.relay_server_id == relay.id,
                    Bot.working_dir == directory,
                    Bot.kind == "standard",
                )
                .limit(2)
            )
        )
        if len(bots) != 1:
            continue
        values = {
            "relay_server_id": relay.id,
            "working_dir": directory,
            "usage": {key: value for key, value in item.items() if key != "working_dir"},
            "measured_at": now,
        }
        await session.execute(
            insert(WorkspaceUsage)
            .values(bot_id=bots[0], **values)
            .on_conflict_do_update(index_elements=[WorkspaceUsage.bot_id], set_=values)
        )
        stored += 1
    return stored


def warnings(usage: dict[str, Any]) -> list[str]:
    """换机会遇到的问题，按严重程度从高到低：

    - `over_direct`：超过直连上限，整包换机换不动（只能靠增量同步或先清理）；
    - `over_relay`：超过经平台中转的上限，只有同一网络区的节点之间换得动；
    - `near_relay`：快到经平台中转的上限；
    - `stale_worktrees`：有闲置两周以上、仍留着改动的会话 worktree，要人看一眼；
    - `partial`：目录太大没量完，数字偏小。
    """
    found: list[str] = []
    files, size = usage.get("transfer_files") or 0, usage.get("transfer_bytes") or 0

    def ratio(route: str) -> float:
        limit = LIMITS[route]
        return max(files / limit["files"], size / limit["bytes"])

    if ratio("direct") > 1:
        found.append("over_direct")
    elif ratio("relay") > 1:
        found.append("over_relay")
    elif ratio("relay") >= NEAR:
        found.append("near_relay")
    if (usage.get("worktrees") or {}).get("stale"):
        found.append("stale_worktrees")
    if usage.get("partial"):
        found.append("partial")
    return found


async def alarms(session: AsyncSession) -> dict[str, bool]:
    """给平台告警用：有没有员工的当前目录超过了换机上限、有没有节点的盘快满了。"""
    oversize = low_disk = False
    rows = await session.scalars(
        select(WorkspaceUsage.usage)
        .join(Bot, Bot.id == WorkspaceUsage.bot_id)
        .where(
            Bot.enabled,
            Bot.working_dir == WorkspaceUsage.working_dir,
            Bot.relay_server_id == WorkspaceUsage.relay_server_id,
        )
    )
    for usage in rows:
        found = warnings(usage)
        oversize = oversize or "over_relay" in found or "over_direct" in found
        disk = usage.get("disk") or {}
        total, free = disk.get("total"), disk.get("free")
        if total and free is not None and free / total < DISK_FREE_RATIO:
            low_disk = True
    return {"oversize": oversize, "low_disk": low_disk}


def view(row: WorkspaceUsage) -> dict[str, Any]:
    return {
        "working_dir": row.working_dir,
        "measured_at": row.measured_at,
        "usage": row.usage,
        "warnings": warnings(row.usage),
    }


async def of_bot(session: AsyncSession, bot: Bot) -> dict[str, Any] | None:
    """员工当前目录的占用；量的是别的目录（换走之前的）就不算。"""
    row = await session.get(WorkspaceUsage, bot.id)
    if (
        row is None
        or row.working_dir != bot.working_dir
        or row.relay_server_id != (bot.relay_server_id)
    ):
        return None
    return view(row)


async def fleet(session: AsyncSession) -> list[dict[str, Any]]:
    """全部员工当前目录的占用，从大到小。"""
    rows = await session.execute(
        select(WorkspaceUsage, Bot.id, Bot.bot_key, Bot.name, RelayServer, RuntimeNode)
        .join(Bot, Bot.id == WorkspaceUsage.bot_id)
        .join(RelayServer, RelayServer.id == WorkspaceUsage.relay_server_id)
        .outerjoin(RuntimeNode, RuntimeNode.id == RelayServer.runtime_node_id)
        .where(
            Bot.working_dir == WorkspaceUsage.working_dir,
            Bot.relay_server_id == WorkspaceUsage.relay_server_id,
        )
    )
    items = [
        {
            "bot_id": str(bot_id),
            "bot_key": key,
            "bot_name": name,
            "relay_name": relay_label(relay, node),
            **view(row),
        }
        for row, bot_id, key, name, relay, node in rows
    ]
    items.sort(key=lambda item: item["usage"].get("bytes") or 0, reverse=True)
    return items
