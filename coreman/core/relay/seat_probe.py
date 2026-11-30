"""按席位读一次额度：让节点用指定席位去读（Codex 读额度接口，Claude 发一次最小请求），结果按
这个席位的账号写进 runtime_accounts。备用席位平时没有对话，靠它才知道还剩多少。

节点要声明 `seat_quota_probe_v1`；只有 Claude、Codex 能按席位读额度，其余 AI 没有这个能力。
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.crypto import Cipher
from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.relay.agent_client import call_agent
from coreman.core.relay.quota import parse_quota, save_quota

CAPABILITY = "seat_quota_probe_v1"


class SeatProbeUnsupported(Exception):
    """这台节点或这种 AI 读不了席位额度；`str()` 是给人看的原因。"""


def supported(node: RuntimeNode | None, provider: str) -> bool:
    cap = ((node.capabilities or {}).get(provider) or {}) if node is not None else {}
    return provider in ("claude", "codex") and cap.get(CAPABILITY) is True


async def probe_seat_quota(
    session: AsyncSession, relay: RelayServer, seat_id: str, cipher: Cipher | None
) -> bool:
    """读一次这个席位的额度并保存；返回是否读到了用量并存下了。

    备用席位的账号未知、或读数比已有的旧时存不下，返回 False。

    调用前不要持有数据库锁：要等节点（Claude 的一次请求可能要几十秒）。节点不可达或操作失败时
    抛 AgentError；节点不支持时抛 SeatProbeUnsupported。提交由调用方做。
    """
    node = (
        await session.get(RuntimeNode, relay.runtime_node_id, populate_existing=True)
        if relay.runtime_node_id
        else None
    )
    if relay.model_provider not in ("claude", "codex"):
        raise SeatProbeUnsupported("这种 AI 不支持按席位读取额度")
    if not supported(node, relay.model_provider):
        raise SeatProbeUnsupported("请先升级 Runtime，再读取席位额度")
    # 等节点期间不占着事务。
    await session.commit()
    result = await call_agent(relay, cipher, "seat-quota-probe", {"seat_id": seat_id})
    quota = parse_quota(result.get("rate_limits"))
    if quota is None:
        return False
    quota = quota.model_copy(update={"seat_id": seat_id, "source": "probe"})
    stored = await save_quota(session, relay.id, quota)
    return (
        stored
        and quota.read_status == "observed"
        and any(
            w is not None and w.used_percentage is not None
            for w in (quota.five_hour, quota.seven_day)
        )
    )
