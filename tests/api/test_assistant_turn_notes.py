"""个人助理的一轮里平台告诉模型的事：确认过的写操作执行成什么样、没授权消息的每日整理没有飞书工具。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.approvals import tower
from coreman.core.assistants.kinds import SUBTASK_KIND
from coreman.core.db.models import BusinessSystem, FeishuPersonalGrant, Task
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.api import test_assistant_cloud_write_confirm as cloud
from tests.fakes.fake_relay import FakeRelay
from tests.integration import test_assistant_write_batches as batches
from tests.integration.approval_helpers import CFG
from tests.integration.approval_helpers import OWNER as OWNER_OPEN_ID
from tests.integration.assistant_helpers import identified
from tests.integration.job_helpers import round_task, spawned, take
from tests.integration.lifecycle_helpers import pool_relay
from tests.integration.test_assistant_platform_turn_handler import assistant
from tests.integration.test_assistant_subtask_handler import run_as
from tests.integration.worker_helpers import build_ctx, turn_block

pytestmark = pytest.mark.usefixtures("assistant_master")

aliyun_mock, settings = cloud.aliyun_mock, cloud.settings


# ---- 确认过的写操作 --------------------------------------------------------------


async def _follow_up(engine: AsyncEngine, session: AsyncSession, origin: Task, key: str) -> str:
    """发起写操作的那一轮已经结束：把确认后的续接轮真正跑完，返回发给模型的本轮块。"""
    row = await session.get(Task, origin.id, populate_existing=True)
    assert row is not None
    row.status = "succeeded"
    await session.commit()
    queued = await session.scalar(select(Task.id).where(Task.dedupe_key == key))
    task = await take(session, queued)
    relay = FakeRelay("normal")
    ctx = build_ctx(engine, task, relay_client_factory=lambda _r: relay.client())
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    [body] = relay.requests
    return turn_block(body)


@pytest.mark.usefixtures("settings")
async def test_the_assistant_is_told_how_a_confirmed_cloud_write_went(
    client: httpx.AsyncClient,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    aliyun_mock: respx.MockRouter,
) -> None:
    """不知道结果的话，它可能再提交一遍，或者跟所有者说没做。"""
    bot, _, task, state = await cloud.staged_and_sent(client, app, db_session)
    pressed = await cloud.press(db_session, bot, task, state.id)
    assert await cloud.run_click(db_session, db_engine, pressed) == "cloud_write_done"
    block = await _follow_up(db_engine, db_session, task, f"cloud-write:{state.id}:resume")
    # 云产品的应答（请求编号）原样到了模型手里。
    assert "- 云服务写操作：" in block and "r-ok" in block


@pytest.mark.usefixtures("api_settings")
async def test_the_assistant_is_told_how_confirmed_feishu_writes_went(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tower, "config", lambda settings, target=tower.TARGET: CFG)
    bot, scope, state, feishu, _ = await batches.staged_and_sent(db_session, db_engine, monkeypatch)
    pressed = await batches.press(db_session, bot, scope.task, state.id)
    assert await batches.click(db_session, db_engine, pressed) == "assistant_write_done"
    assert len(feishu.writes) == 2
    # 续接轮要真的派到节点上：给这位助理绑上助理池里的实例。
    bot.relay_server_id = (await pool_relay(db_session)).id
    await identified(
        db_session,
        bot,
        open_id=OWNER_OPEN_ID,
        tenant_key=batches.TENANT,
        platform_user_id="zhangsan",
        chat_id=batches.CHAT,
    )
    block = await _follow_up(
        db_engine, db_session, scope.task, f"assistant-write:{state.id}:resume"
    )
    # 两条都发出去了，各自的消息编号都告诉模型。
    assert "- 飞书写操作：" in block and "om_sent_1" in block and "om_sent_2" in block


# ---- 每日整理 --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("origin", "messages", "offline"),
    [
        ("system", "none", True),
        # 授权了消息的人，每日整理照旧带读类工具。
        ("system", "all", False),
        # 助理自己派的子任务源自所有者交代的事，照常带。
        ("assistant", "none", False),
    ],
)
async def test_the_daily_tidy_up_without_messages_is_told_it_has_no_feishu_tools(
    db_engine: AsyncEngine, db_session: AsyncSession, origin: str, messages: str, offline: bool
) -> None:
    bot, owner = await assistant(db_session)
    grant = await db_session.get(FeishuPersonalGrant, (bot.id, owner.id))
    assert grant is not None
    grant.message_range = messages
    # 平时每轮都挂得上的一个业务系统 MCP。
    db_session.add(
        BusinessSystem(
            key="stock", name="库存", token_delivery="mcp", mcp_url="https://stock.example.com/mcp"
        )
    )
    await db_session.commit()
    job = await spawned(db_session, bot, origin=origin, report=False)
    task = await round_task(db_session, job)
    assert task.kind == SUBTASK_KIND
    done, relay = await run_as(db_engine, db_session, task)
    assert done.status == "succeeded"
    block = turn_block(relay.requests[0])
    assert ("没有飞书工具；只用知识库与待跟进的工具" in block) is offline
    assert ("用 assistant_mcp_list 查看工具" in block) is not offline
