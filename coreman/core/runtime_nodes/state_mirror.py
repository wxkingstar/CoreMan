"""会话状态镜像（平台一侧的开关与判断）。

节点每轮结束把会话的原生文件留一份在员工工作目录的 `.coreman-state/` 里，换到看得见同一份目录的
实例、或目录随换机搬走之后原生续聊（节点一侧见 runtime_daemon/state_mirror.py）。真机验证做完
之前默认关：设置项 `session_state_mirror` 为 `on` 才会向节点要镜像。
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core import session_states
from coreman.core.api_tasks.service import CLIENT_SESSION_PREFIX
from coreman.core.assistants.records import is_assistant
from coreman.core.db.models import Bot, ChatSession, RelayServer, RuntimeNode, Setting
from coreman.core.settings_store import SettingsStore
from coreman.core.timeutils import utcnow

SETTING_KEY = "session_state_mirror"
RUNTIME_CAPABILITY = "state_mirror_v1"


async def enabled(session: AsyncSession) -> bool:
    """全平台开关，直接读库：换运行时这类低频流程用，改了立刻生效。"""
    row = await session.get(Setting, SETTING_KEY, populate_existing=True)
    return row is not None and row.value == "on"


async def request_field(
    session: AsyncSession,
    store: SettingsStore,
    bot: Bot,
    relay: RelayServer | None,
    backend: str,
    relay_session_id: uuid.UUID,
    store_ready: bool = False,
) -> dict[str, Any] | None:
    """这一轮要不要请节点镜像会话状态：要就返回随请求带的参数，否则返回 None。

    三个条件都满足才要：开关开着；不是个人助理（它的目录在沙箱里，守护进程不能往里写会话记录）；
    员工所在节点声明了能力。参数里带会话有效期，节点按它清理闲置的镜像。

    配了 S3 存储（store_ready）、节点也会存时，再带 `store`：会话状态存进对象存储，不镜像在
    工作目录里（见 core/session_states.py）。这一步写库，随开轮的事务提交。
    """
    if await store.get(SETTING_KEY, default="off") != "on" or is_assistant(bot):
        return None
    if relay is None or relay.runtime_node_id is None:
        return None
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    capability = ((node.capabilities if node else None) or {}).get(backend) or {}
    if not isinstance(capability, dict) or capability.get(RUNTIME_CAPABILITY) is not True:
        return None
    ttl_hours = int(await store.get("session_ttl_hours", default=72))
    field: dict[str, Any] = {"ttl_hours": ttl_hours}
    if store_ready and session_states.node_capable(node, backend):
        field["store"] = await session_states.open_turn(
            session,
            bot_id=bot.id,
            backend=backend,
            relay_session_id=relay_session_id,
            relay_id=relay.id,
            ttl_hours=ttl_hours,
            now=utcnow(),
        )
    return field


async def mirrored_sessions(
    session: AsyncSession, bot_id: uuid.UUID, backend: str
) -> set[uuid.UUID]:
    """这位员工在这种后端上，哪些 relay 会话的最近一轮由节点确认做了状态镜像。

    只看平台自己记的（ChatSession.mirrored_session_id），不问节点：节点确认的是「这一轮结束后会
    镜像」，镜像没做成时节点恢复前自己认得出来、退回文本续接。结果只是提示：不检查会话是否已过期，
    `sessions.switch_to` 切回历史 relay 会话时更早的确认会重新算数；以节点恢复时的判断为准。
    """
    rows = await session.scalars(
        select(ChatSession.relay_session_id).where(
            ChatSession.bot_id == bot_id,
            ChatSession.backend == backend,
            ChatSession.mirrored_session_id == ChatSession.relay_session_id,
            ~ChatSession.session_key.startswith(CLIENT_SESSION_PREFIX),
        )
    )
    return set(rows)


def node_capable(node: RuntimeNode | None, backend: str) -> bool:
    """这台节点上的这种后端有没有声明能镜像会话状态（心跳里的 `state_mirror_v1`）。"""
    capability = ((node.capabilities if node else None) or {}).get(backend) or {}
    return isinstance(capability, dict) and capability.get(RUNTIME_CAPABILITY) is True
