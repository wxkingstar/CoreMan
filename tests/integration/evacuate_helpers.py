"""迁出节点用例的公共件：一台在线节点上的几位员工、发起迁出的管理员、排着的切换作业与记录。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, RuntimeNode, Task, User
from coreman.core.db.session import make_session_factory
from coreman.core.relay.models import default_model, load_catalog
from tests.integration.auto_switch_helpers import backend, bring_online, seat
from tests.integration.worker_helpers import seed_bot


async def crew(session: AsyncSession, count: int = 1) -> tuple[list[Bot], RelayServer, RuntimeNode]:
    """node-1 / claude 上的 `count` 位员工「演示00」「演示01」……（按名字排序），节点在线，当前
    账号 a@example.com。

    员工用目录里 Claude 的默认模型：别的 Claude 实例也提供它，换过去模型不变。
    """
    first, relay, _ = await seed_bot(session)
    model = default_model("claude", await load_catalog(session))
    assert model is not None
    first.model = model
    # 名字只差末尾的数字：按名字排序的结果不随数据库的排序规则变。
    first.name = "演示00"
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    await bring_online(
        session,
        node,
        {"claude": backend(seat("default", "a@example.com", active=True)), "codex": backend()},
    )
    bots = [first]
    for index in range(1, count):
        bot = Bot(
            bot_key=f"demo_bot_{index:02d}",
            platform="wecom",
            name=f"演示{index:02d}",
            created_by=first.created_by,
            relay_server_id=relay.id,
            model=model,
            working_dir=f"/data/skills/demo_bot_{index:02d}",
            system_prompt="你是演示",
            merged_system_prompt="你是演示",
            credentials_enc=first.credentials_enc,
            env_vars_enc=first.env_vars_enc,
        )
        session.add(bot)
        bots.append(bot)
    await session.commit()
    return sorted(bots, key=lambda b: b.name), relay, node


async def manager(session: AsyncSession, role: str = "platform_admin") -> User:
    user = User(login_name="ops", display_name="运维", role=role)
    session.add(user)
    await session.commit()
    return user


async def switch_tasks(session: AsyncSession) -> list[Task]:
    rows = await session.execute(
        select(Task)
        .where(Task.kind == "relay_switch")
        .order_by(Task.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


async def events(session: AsyncSession) -> list[AutoSwitchEvent]:
    rows = await session.execute(
        select(AutoSwitchEvent)
        .order_by(AutoSwitchEvent.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


async def run(  # type: ignore[no-untyped-def]
    db_engine: AsyncEngine, node: RuntimeNode, actor: User, *, dry_run: bool = False, **kw
) -> Any:
    """发起一次迁出（`dry_run=True` 只预览）；`kw` 可以给 provider / cross_backend / ip / now。"""
    # 迁出的模块在用例里现导入：它还不存在时是用到它的用例失败，不是整个文件收集出错。
    from coreman.core.bots import evacuate

    values = {"provider": None, "ip": "192.0.2.10", "now": datetime.now(UTC), **kw}
    return await evacuate.evacuate(
        make_session_factory(db_engine),
        node_id=node.id,
        actor_id=actor.id,
        dry_run=dry_run,
        **values,
    )


async def parked(
    session: AsyncSession, bot: Bot, *, waiting: bool = True, status: str = "queued"
) -> Task:
    """三小时后才到时间的一条排队任务；`waiting` 表示它是等额度被放回去的。"""
    now = datetime.now(UTC)
    task = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="cron",
            payload={tasks.QUOTA_WAIT_KEY: now.isoformat()} if waiting else {"note": "later"},
            run_after=now + timedelta(hours=3),
        ),
    )
    assert task is not None
    task.status = status
    await session.commit()
    return task


async def due(session: AsyncSession, task: Task) -> bool:
    """这条任务现在是不是已经到时间、可以被认领了。"""
    await session.refresh(task)
    return task.run_after <= datetime.now(UTC) + timedelta(seconds=1)
