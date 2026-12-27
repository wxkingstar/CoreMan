"""确认卡被同时点两次（连点两下，或群里两个人一起点）：只执行一次，另一次如实落空。

点击任务走快车道，两个工作进程可以同时处理同一张卡，先后只靠卡片那一行的行锁分出来。
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import respx
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import (
    Bot,
    CronJob,
    InteractionState,
    OutboxItem,
    SystemCall,
    Task,
    WorkTask,
)
from coreman.core.db.session import make_session_factory
from coreman.core.work_tasks import chat_create, group_create, tools
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api import test_api_task_client_group_writes as group_writes
from tests.api import test_feishu_group_docs as feishu_docs
from tests.api import test_feishu_group_write as feishu_write
from tests.api import test_personal_schedule_api as schedule_api
from tests.api import test_personal_schedules as schedules
from tests.api import test_systems_catalog_member as member_writes
from tests.api import test_systems_write_confirm as system_writes
from tests.api import test_wecom_personal as wecom
from tests.api.test_api_task_client_group_writes import group_members
from tests.api.test_systems_catalog_member import fake as member_system
from tests.api.test_systems_catalog_member import fresh_caches
from tests.api.test_systems_write_confirm import fake as system
from tests.integration import test_work_task_chat_create as chat_tasks
from tests.integration import test_work_task_group_create as group_tasks
from tests.integration.lockstep import at_once
from tests.integration.worker_helpers import build_ctx

# 沿用这几个文件的夹具。
__all__ = ["fresh_caches", "group_members", "member_system", "system"]


def card(state_id: uuid.UUID) -> Select[Any]:
    return select(InteractionState.id).where(InteractionState.id == state_id)


async def staged(db_session: AsyncSession) -> InteractionState:
    state = await db_session.scalar(
        select(InteractionState).execution_options(populate_existing=True)
    )
    assert state is not None
    return state


async def run_click(db_engine: AsyncEngine, pressed: Task) -> str:
    """一个工作进程处理一次点击，返回记在任务上的结果。"""
    await CardActionHandler().run(build_ctx(db_engine, pressed))
    async with make_session_factory(db_engine)() as session:
        done = await session.get(Task, pressed.id)
        assert done is not None and done.result is not None
        return str(done.result["card"])


async def rows(db_session: AsyncSession, model: Any) -> int:
    return int(await db_session.scalar(select(func.count()).select_from(model)) or 0)


async def test_a_system_write_runs_once_when_the_asker_double_clicks(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine, system: Any
) -> None:
    bot, user, task = await system_writes.turn(db_session, app)
    await system_writes.stage(client, app, task, user, system_writes.draft("SKU-1"))
    assert await system_writes.release(app, task)
    state = await staged(db_session)
    clicks = [await system_writes.press(db_session, bot, task, state.id) for _ in range(2)]

    results = await at_once(db_engine, card(state.id), *(run_click(db_engine, c) for c in clicks))

    assert sorted(results) == ["expired", "systems_write_done"]
    assert system_writes.posts(system) == ["/api/stock/documents"]
    assert await system_writes.outcomes(db_session) == [
        ("createDraft", "proposed"),
        ("createDraft", "confirmed_ok"),
    ]
    assert (await staged(db_session)).status == "submitted"
    # 只续接一轮，对话里不会把同一件事说两遍。
    assert len(await system_writes.resumed(db_session)) == 1


@pytest.mark.usefixtures("group_members")
async def test_a_group_card_two_people_press_together_runs_as_the_first(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine, system: Any
) -> None:
    bot, svc, clicker, _, task, _ = await group_writes.group_turn(db_session, app)
    await system_writes.stage(client, app, task, svc, system_writes.draft("SKU-1"))
    assert await system_writes.release(app, task)
    state = await staged(db_session)
    clicks = [
        await system_writes.press(
            db_session,
            bot,
            task,
            state.id,
            chat_type="group",
            user_id=name,
            open_id=f"ou_{name}",
        )
        for name in ("clicker", "late")
    ]

    results = await at_once(db_engine, card(state.id), *(run_click(db_engine, c) for c in clicks))

    assert results == ["systems_write_done", "ignored"]
    assert system_writes.posts(system) == ["/api/stock/documents"]
    ran = await db_session.scalars(select(SystemCall).where(SystemCall.outcome != "proposed"))
    assert [(call.outcome, call.user_id) for call in ran] == [("confirmed_ok", clicker.id)]
    # 晚的那位在群里收到一句说明，不会以为自己确认成了。
    told = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("%:card_taken"))
    )
    assert [item.payload["_mention_user_id"] for item in told] == ["late"]


@pytest.mark.usefixtures("fresh_caches")
async def test_a_members_own_write_runs_once_when_double_clicked(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine, member_system: Any
) -> None:
    bot, _, _, access = await member_writes.setup(db_session)
    body = {"sku": "SKU-9", "quantity": 3}
    async with member_writes.agent(app, access) as mine:
        out = await member_writes.call(
            mine, "systems_call", {"system": "stock", "operation_id": "createDraft", "body": body}
        )
    confirmation = out["confirmation_id"]
    factory = make_session_factory(db_engine)
    async with factory() as one, factory() as two:
        results = await at_once(
            db_engine,
            card(uuid.UUID(confirmation)),
            *(member_writes.click(app, s, bot, confirmation, "confirm") for s in (one, two)),
        )

    assert sorted(results) == ["ignored", "member_write_ok"]
    assert [r.method for r in member_system.requests].count("POST") == 1
    outcomes = await db_session.scalars(select(SystemCall.outcome).order_by(SystemCall.id))
    assert list(outcomes) == ["proposed", "confirmed_ok"]


async def test_a_document_write_from_a_group_lands_once_when_double_clicked(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, user, task = await feishu_docs.group(db_session, app, "写到那篇文档")
    await feishu_write.connected(db_session, app, bot, user)
    with respx.mock as mock:
        route = feishu_write.append(mock)
        out = await feishu_write.call(
            client, app, task, "feishu_append_document", feishu_write.BLOCKS
        )
        assert out["status"] == "pending_confirmation"
        state = await staged(db_session)
        clicks = [await feishu_write.press(db_session, bot, task, state.id) for _ in range(2)]

        results = await at_once(
            db_engine, card(state.id), *(run_click(db_engine, c) for c in clicks)
        )

    # 追加两遍要人手动删，飞书那边必须只收到一次。
    assert route.call_count == 1
    assert sorted(results) == ["expired", "feishu_group_write_done"]
    assert await feishu_write.statuses(db_session) == ["pending_confirmation", "succeeded"]


async def test_a_feishu_schedule_card_creates_one_job_when_double_clicked(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, _, task, proposed = await schedules.propose(client, app, db_session)
    assert proposed["status"] == "awaiting_confirmation"
    state = await staged(db_session)
    clicks = [await schedules.click(db_session, bot, task, "confirm", state.id) for _ in range(2)]

    results = await at_once(db_engine, card(state.id), *(run_click(db_engine, c) for c in clicks))

    assert sorted(results) == ["expired", "personal_schedule_created"]
    assert await rows(db_session, CronJob) == 1
    assert (await staged(db_session)).status == "submitted"
    # 落空的那次不去改卡片，卡上留着「已创建」。
    updates = (
        await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    ).all()
    assert ["已创建定时任务" in str(item.payload["card"]) for item in updates] == [True]


async def test_a_wecom_schedule_card_creates_one_job_when_double_clicked(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, user, task = await wecom.setup(db_session, app)
    response = await client.post(
        schedule_api.URL + "/drafts",
        headers=await schedule_api.auth(app, task, user),
        json=schedule_api.body(run_at=None, cron_expression="0 9 * * 1"),
    )
    assert response.status_code == 200, response.text
    state = await staged(db_session)
    sent = (await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id))).all()[-1]
    card_id = sent.payload["card"]["task_id"]
    factory = make_session_factory(db_engine)
    async with factory() as one, factory() as two:
        results = await at_once(
            db_engine,
            card(state.id),
            *(
                schedule_api.wecom_click(s, db_engine, bot, card_id, "confirm", wecom.SENDER)
                for s in (one, two)
            ),
        )

    assert sorted(results) == ["expired", "personal_schedule_created"]
    assert await rows(db_session, CronJob) == 1


async def test_a_task_card_creates_one_task_when_double_clicked(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, alice, _, turn = await chat_tasks._setup(db_session)
    await chat_create.propose(
        db_session, bot=bot, chat_task=turn, user=alice, args=chat_tasks._args("bot", bot.id)
    )
    await db_session.commit()
    state = await staged(db_session)

    async def click() -> str:
        async with make_session_factory(db_engine)() as session:
            mine = await session.get(Bot, bot.id)
            return await chat_tasks._click(
                session, mine, turn, state.id, user="alice", verb="confirm"
            )

    results = await at_once(db_engine, card(state.id), click(), click())

    assert sorted(results) == ["expired", "work_task_created"]
    row = (await db_session.scalars(select(WorkTask))).one()
    # 也只开工一次：两份活不会同时改同一个仓库。
    runs = await db_session.scalars(select(Task).where(Task.session_key == f"work:{row.code}"))
    assert len(runs.all()) == 1


async def test_a_task_group_card_opens_one_group_when_double_clicked(
    db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead, cipher, alice, bob, staff, turn = await group_tasks._setup(db_session)
    feishu = group_tasks.FakeFeishu()
    monkeypatch.setattr(group_create, "make_client", feishu)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    made = await tools.invoke(
        db_session, cap, lead, "create_task_group", group_tasks._args(staff, [bob])
    )
    assert made["status"] == "pending_confirmation", made
    await db_session.commit()
    state = await staged(db_session)
    picked = {"bots": [str(b.id) for b in staff], "people": [str(bob.id)]}

    async def click() -> str:
        async with make_session_factory(db_engine)() as session:
            mine = await session.get(Bot, lead.id)
            return str(
                await group_tasks._click(
                    session,
                    mine,
                    cipher,
                    turn,
                    state.id,
                    user="alice",
                    verb="confirm",
                    selected=picked,
                )
            )

    results = await at_once(db_engine, card(state.id), click(), click())

    assert sorted(results) == ["expired", "work_task_group_created"]
    assert await rows(db_session, WorkTask) == 1
    opened = [c for c in feishu.calls if c["path"] == "/open-apis/im/v1/chats"]
    assert len(opened) == 1
