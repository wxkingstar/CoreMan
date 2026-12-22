"""开发环境预览：员工所在节点开着（节点心跳在各后端的能力里声明 dev_preview_v1）时给什么规则。"""

from __future__ import annotations

from textwrap import indent

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.prompting.defaults import DEV_PREVIEW_RULE, DEV_SETUP_GUIDE

RUNTIME_CAPABILITY = "dev_preview_v1"
# 节点的 `coreman-dev guide` 能打印 `dev/` 目录的搭建约定。
GUIDE_CAPABILITY = "dev_preview_guide_v1"


def rule_text(guide: bool) -> str:
    """预览规则全文。节点能打印搭建约定（`guide`）就只指过去，旧节点把约定写在规则里。"""
    if guide:
        setup = "Before\n   writing or changing `dev/`, run `coreman-dev guide` and follow it."
    else:
        setup = "Set it\n   up like this:\n\n" + indent(DEV_SETUP_GUIDE.rstrip(), "   ")
    return DEV_PREVIEW_RULE.replace("{setup}", setup)


async def rule(session: AsyncSession, relay: RelayServer | None, backend: str) -> str:
    """开发模式的提示词里要追加的预览规则；节点没开预览时是空串。"""
    if relay is None or relay.runtime_node_id is None:
        return ""
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    capability = ((node.capabilities if node else None) or {}).get(backend) or {}
    if not isinstance(capability, dict) or capability.get(RUNTIME_CAPABILITY) is not True:
        return ""
    return rule_text(capability.get(GUIDE_CAPABILITY) is True)
