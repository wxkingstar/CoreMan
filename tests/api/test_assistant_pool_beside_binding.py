"""节点一边绑普通员工、一边入助理池：后到的等先到的提交，再按已有的结果拒绝。"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import runtime as assistant_runtime
from coreman.core.bots.switch_relay import SwitchError, validate_switch
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, User
from tests.api.test_assistant_pool_api import ASSISTANT_UID, MACHINE, assistant_node, enable
from tests.api.test_assistant_runtime_protocol import beat
from tests.api.test_bots import _bot_body
from tests.integration.assistant_helpers import seed_standard
from tests.integration.overlap import alongside, uncommitted


async def test_a_node_getting_a_standard_employee_right_now_cannot_join_the_pool(
    client, db_session, db_engine: AsyncEngine
) -> None:
    relay, headers = await assistant_node(client, db_session, sandbox=False)
    bot = await seed_standard(db_session)
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        target = await first.get(RelayServer, relay.id)
        bound = await first.get(Bot, bot.id)
        assert target is not None and bound is not None
        assert await assistant_runtime.standard_bind_error(first, target) is None
        bound.relay_server_id = target.id
        await first.flush()
        # 绑定的检查通过之后，节点才升级好、报上隔离能力：入池的其他条件这时都满足了。
        await beat(
            client,
            headers,
            identity={"machine": MACHINE, "uid": ASSISTANT_UID},
            assistant_sandbox_v1=True,
            assistant_extensions_v1=True,
        )
        (status, message), _ = await alongside(db_engine, first, lambda _: enable(client, relay))
    assert status == 422 and "该节点上还有普通员工" in message
    await db_session.refresh(relay)
    assert relay.assistant_pool is False


@pytest.mark.parametrize("way", ["create", "switch"])
async def test_a_node_joining_the_pool_right_now_takes_no_standard_employee(
    client, db_session, db_engine: AsyncEngine, way: str
) -> None:
    relay, headers = await assistant_node(client, db_session)
    bot = await seed_standard(db_session)
    admin = User(login_name=f"a{uuid.uuid4().hex[:6]}", display_name="张三", role="platform_admin")
    db_session.add(admin)
    await db_session.commit()

    async def bind(session: AsyncSession) -> str:
        if way == "create":
            made = await client.post(
                "/api/admin/bots", json=_bot_body(relay_server_id=str(relay.id))
            )
            return "" if made.status_code == 201 else made.json()["message"]
        target, moving = await session.get(RelayServer, relay.id), await session.get(Bot, bot.id)
        actor = await session.get(User, admin.id)
        assert moving is not None and actor is not None
        try:
            await validate_switch(
                session, bot=moving, target=target, model=None, actor=actor, member_ids=set()
            )
        except SwitchError as exc:
            return exc.message
        return ""

    async with uncommitted(db_engine) as first:
        joining = await first.get(RelayServer, relay.id)
        node = await first.get(RuntimeNode, relay.runtime_node_id)
        assert joining is not None and node is not None
        await assistant_runtime.lock_node(first, node.id)
        assert await assistant_runtime.pool_admission_error(first, joining, node) is None
        # 入池的检查通过之后，节点又报不出隔离能力：能挡住普通员工的只剩「在助理池里」。
        await beat(client, headers, identity={"machine": MACHINE, "uid": ASSISTANT_UID})
        joining.assistant_pool = True
        await first.flush()
        refused, _ = await alongside(db_engine, first, bind)
    assert refused == assistant_runtime.POOL_NODE_MESSAGE
    count = select(func.count(Bot.id)).where(Bot.relay_server_id == relay.id)
    assert await db_session.scalar(count) == 0
