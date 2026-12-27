"""换当前席位的领域逻辑：管理台手动切换与额度用完时的自动切换共用。

席位与登录状态以节点为准；这里只做三件事：让节点换席位、把节点带回的席位清单写进
capabilities、把实例上的额度换成新席位账号的。同一台节点同一种 AI 的换席位一次只做一个
（`guard`）：自动切换时第一个撞限的轮次动手，其余的等它做完再看还用不用换。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, StrictBool, field_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.bus import tasks
from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.relay import accounts

# 向节点下发一次席位操作：（操作名，参数）→ 结果。调用方决定怎么连节点、怎么报错。
AgentCall = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


class SeatState(BaseModel):
    """节点上一个席位（同一种 AI 的一个登录账号）的状态，只用于管理台展示与切换。"""

    id: str = Field(pattern=r"^(default|[a-f0-9]{12})$")
    label: str = Field(default="", max_length=60)
    account: str = Field(default="", max_length=255)
    login: Literal["ready", "required", "unknown"] = "unknown"
    active: StrictBool = False
    # Claude 的登录方式：oauth 浏览器登录；token 长期令牌（setup-token），读不到账号，
    # token_expires_at 是预计到期时间（Unix 秒）。旧节点不报，按 oauth。
    auth: Literal["oauth", "token"] = "oauth"
    token_expires_at: int | None = Field(default=None, ge=0)

    @field_validator("label", mode="before")
    @classmethod
    def printable(cls, value: object) -> str:
        return "".join(c for c in str(value or "") if c.isprintable()).strip()[:60]


class SeatSwitchBusy(Exception):
    """这台节点上这种 AI 正在换席位，等了一阵还没做完。"""


async def store_seats(
    session: AsyncSession, node_id: uuid.UUID, provider: str, seats: Any
) -> list[dict[str, Any]]:
    """节点在操作结果里带回的最新席位清单，先写进 capabilities，管理台不必等下一次心跳。"""
    states = [SeatState.model_validate(s).model_dump() for s in (seats or [])][:21]
    # 等节点应答期间可能来过心跳：锁住后重读，只改这种 AI 的席位，其余保留最新的。
    node = await session.get(RuntimeNode, node_id, with_for_update=True, populate_existing=True)
    if node is not None:
        caps = dict(node.capabilities or {})
        previous = accounts.active_seat(node, provider)
        entry = {**(caps.get(provider) or {}), "seats": states}
        active = next((s for s in states if s.get("active")), None)
        if active is not None:
            # 节点列表显示的账号取顶层这两项：跟着当前席位立刻换，不等下一次心跳。
            entry["account"], entry["login"] = active.get("account", ""), active.get("login")
            if active.get("id") != previous:
                # 套餐与验证状态是旧席位的：先去掉，下一次心跳带来新席位的。
                entry.pop("plan_type", None)
                entry.pop("account_verified", None)
        caps[provider] = entry
        node.capabilities = caps
    return states


async def activate(
    session: AsyncSession,
    node_id: uuid.UUID,
    relay: RelayServer,
    provider: str,
    seat_id: str,
    call: AgentCall,
) -> str:
    """让节点把当前席位换成 `seat_id`：新对话用新席位，节点上进行中的对话在原席位上跑完。

    节点确认后，席位清单与实例上的额度在同一个事务里换成新席位的。返回切换前的席位（与
    `seat_id` 相同表示本来就是它，什么都没变）。审计与提交由调用方做；节点报错由 `call` 抛出。
    """
    node = await session.get(RuntimeNode, node_id, populate_existing=True)
    previous = accounts.active_seat(node, provider)
    old_account = accounts.seat_ref(node, provider, None).account
    # 新席位的账号取切换前清单里它自己那一项（备用席位的账号是节点逐个查出来的）；未升级的节点
    # 在切换结果里给新当前席位的仍是旧账号，不能用。清单里没有时才用切换结果里的。
    new_account = accounts.seat_ref(node, provider, seat_id).account
    known = next(
        (
            s.get("account")
            for s in (((node.capabilities or {}) if node else {}).get(provider) or {}).get("seats")
            or []
            if isinstance(s, dict) and s.get("id") == seat_id
        ),
        None,
    )
    # 等节点期间不占着事务。
    await session.commit()
    result = await call("seat-activate", {"seat_id": seat_id})
    reported = result.get("seats")
    if known and previous != seat_id:
        # 同样的原因，存进 capabilities 的新当前席位也用切换前清单里的账号，下一次心跳会覆盖。
        reported = [
            {**s, "account": known} if isinstance(s, dict) and s.get("id") == seat_id else s
            for s in reported or []
        ]
    await store_seats(session, node_id, provider, reported)
    if previous != seat_id:
        if not new_account:
            fresh = await session.get(RuntimeNode, node_id)
            new_account = accounts.seat_ref(fresh, provider, None).account
        await accounts.switch_seat_quota(
            session,
            relay.id,
            provider,
            old_account=old_account,
            new_account=new_account,
            seat_id=seat_id,
        )
        # 这台节点上等额度而排着的消息、停着的任务不用等到原定时间了：换了账号，再认领时重新看额度。
        from coreman.core.work_tasks import wakeups

        await tasks.wake_quota_waiters(session, relay_id=relay.id)
        await wakeups.quota_restored(session, datetime.now(UTC), relay_id=relay.id)
    return previous


@asynccontextmanager
async def guard(
    factory: async_sessionmaker[AsyncSession],
    node_id: uuid.UUID,
    provider: str,
    *,
    wait_seconds: float = 180.0,
    poll_seconds: float = 2.0,
) -> AsyncIterator[None]:
    """同一台节点同一种 AI 的换席位一次只做一个。

    用事务级咨询锁，拿到的人占着一条连接直到做完（进程没了连接断开，锁自己释放）；等的人每隔
    几秒试一次，等待期间不占连接。等到之后调用方要重新看一眼状态：多半已经被前一个人换好了。
    等过了 `wait_seconds` 抛 SeatSwitchBusy。
    """
    deadline = time.monotonic() + wait_seconds
    key = f"seat-switch:{node_id}:{provider}"
    while True:
        holder = factory()
        try:
            got = await holder.scalar(
                text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}
            )
        except BaseException:
            await holder.close()
            raise
        if got:
            break
        await holder.close()
        if time.monotonic() >= deadline:
            raise SeatSwitchBusy
        await asyncio.sleep(poll_seconds)
    try:
        yield
    finally:
        # 关掉会话即回滚这个只持锁的事务，锁随之释放。
        await holder.close()
