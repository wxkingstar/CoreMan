"""换运行时的预检里两项「换过去会怎样」的说明：这次切换属于候选分层里的哪一层，各会话换过去
之后怎么接上。只看库里此刻的状态，不连节点，不读对话内容——是预计，真正换的时候以实际为准。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bots.workspace_transfer import SESSION_CAPABILITY
from coreman.core.chat import handoff, sessions
from coreman.core.chat.rate_limit import allowed_providers
from coreman.core.db.models import BackgroundRun, Bot, RelayServer
from coreman.core.relay.models import backend_of


def tier_of(source: RelayServer | None, target: RelayServer, *, same_directory: bool) -> int | None:
    """候选分层（见 `auto_switch.Candidate`）里的第 2～5 层：同一种底座还是另一种，同一份工作
    目录还是另一份存储。同一个实例（只换模型或只换目录）、员工还没绑运行时的为 None。"""
    if source is None or source.id == target.id:
        return None
    same_backend = target.model_provider in allowed_providers(source.model_provider)
    return (2 if same_directory else 3) if same_backend else (4 if same_directory else 5)


async def outlook(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    directory: str,
    *,
    shared: bool,
    source_online: bool,
    rebind_only: bool,
    summarizing: bool,
    ttl_hours: int,
    now: datetime,
) -> dict[str, Any]:
    """`tier`：属于哪一层。`sessions`：有效期内的各个会话换过去之后预计怎么接上，按结论计数——

    - `native`：原生续聊（同一个 relay 会话接着用）；
    - `summary`：换新会话，首轮带接续摘要（换了底座、部署配了摘要模型、最近聊过的会话）；
    - `text`：换新会话，首轮带最近的对话原文。

    `shared`、`source_online`、`rebind_only` 是预检已经得出的结论（目标是不是同一份目录、原运行时
    在不在线、这次预计是不是只改绑定），`summarizing` 是部署有没有配摘要模型。都是按规则估的，
    真正换的时候以实际为准：

    - 同底座的普通切换按「会话文件搬得过去」算（两端节点太旧、单个会话超过上限、搬的时候超时，
      实际会退回原文）；
    - 只改绑定时，这种 AI 的会话都留着，只有后台任务还在跑的那个换新（留着的里面，原实例之后
      连不上的实际会退回原文）；
    - 摘要是换过去之后各会话第一轮开轮前才写的，这里按「最近聊过」估（对话太少、含只给本人看的
      轮次或挂过本人个人工具、摘要接口没答上来时实际带原文）。

    个人助理的会话内容是封存的、换运行时不带目录内容：不估，`sessions` 为 None。
    """
    source = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    same_node = bool(source and source.runtime_node_id == target.runtime_node_id)
    tier = tier_of(
        source, target, same_directory=shared or (same_node and directory == bot.working_dir)
    )
    if is_assistant(bot):
        return {"tier": tier, "sessions": None}
    backend = backend_of(bot.model, target.model_provider)
    rows = [
        row
        for row in await sessions.list_for_bot(session, bot.id)
        if row.last_active_at >= now - timedelta(hours=ttl_hours)
    ]
    counts = {"native": 0, "summary": 0, "text": 0}
    if source is None or source.id == target.id:
        # 没换实例：会话都还在原处。
        counts["native"] = len(rows)
        return {"tier": tier, "sessions": counts}
    if source.model_provider != target.model_provider:
        # 同一种底座里换了 provider（如 claude 与 minimax）对会话也算换了底座：只改绑定要求两边
        # provider 相同，搬会话文件要求目标的 provider 就是原来的（见 workspace_transfer）。
        # 换了底座：原生会话带不过去。配了摘要模型时，最近聊过的会话首轮带摘要（与写摘要时的
        # 时限同一个，见 core/chat/handoff.py 的 ensure）。
        recent = now - min(handoff.ACTIVE_WITHIN, timedelta(hours=ttl_hours))
        for row in rows:
            counts["summary" if summarizing and row.last_active_at >= recent else "text"] += 1
        return {"tier": tier, "sessions": counts}
    if rebind_only:
        # 与只改绑定时处理会话的规则一致（rebind.carry_sessions）：后台任务还在跑的换新。
        running = set(
            await session.scalars(
                select(BackgroundRun.relay_session_id).where(
                    BackgroundRun.bot_id == bot.id, BackgroundRun.state == "running"
                )
            )
        )
        for row in rows:
            kept = row.backend == backend and row.relay_session_id not in running
            counts["native" if kept else "text"] += 1
        return {"tier": tier, "sessions": counts}
    # 会话文件搬得过去的前提：这种 AI 支持搬会话、原运行时在线。
    movable = source_online and target.model_provider in SESSION_CAPABILITY
    for row in rows:
        counts["native" if movable and row.backend == backend else "text"] += 1
    return {"tier": tier, "sessions": counts}
