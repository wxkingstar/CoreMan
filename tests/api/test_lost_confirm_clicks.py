"""点了确认卡之后执行进程被杀：看护收口，卡片、发给用户的话、给 AI 的话都说清做到了哪。

执行途中被杀的写明「可能已经生效，先核对」，不说「请重试」；还没发出任何请求的写明「没有执行」；
都不会再执行一遍，被误判失联、其实还活着的进程也不会接着往下发。
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import sealed
from coreman.core.cloud_proxy import confirm as cloud_confirm
from coreman.core.cloud_proxy import service as cloud_service
from coreman.core.db.models import Bot, InboundEvent, InteractionState, OutboxItem, Task
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_docs import confirm as group_confirm
from coreman.core.feishu_personal import browser_files
from coreman.core.i18n.messages import msg
from coreman.core.systems_catalog import batch as systems_batch
from coreman.core.systems_catalog import confirm, member_writes, proxy
from coreman.core.timeutils import utcnow
from coreman.runtime.scheduler import reaper
from coreman.runtime.worker import cloud_write_cards, group_write_cards, member_write_cards
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api import test_assistant_cloud_write_confirm as cloud
from tests.api import test_feishu_group_write as group
from tests.api import test_systems_batch_writes as batches
from tests.api import test_systems_catalog_member as members
from tests.api import test_systems_write_confirm as systems
from tests.api.test_assistant_cloud_write_confirm import aliyun_mock, settings  # noqa: F401
from tests.api.test_assistant_proxied_writes import LOW, slb_form, writes
from tests.integration.worker_helpers import build_ctx

RETRY = "请重试"


class WorkerDied(BaseException):
    """进程在执行途中消失：任何收尾代码都来不及跑。"""


@pytest.fixture(autouse=True)
def reaper_cipher(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        reaper, "get_settings", lambda: SimpleNamespace(build_cipher=lambda: app.state.cipher)
    )


@pytest.fixture
def system(monkeypatch: pytest.MonkeyPatch) -> Any:
    return systems.fake.__wrapped__(monkeypatch)


async def killed(engine: AsyncEngine, pressed: Task) -> None:
    with pytest.raises(WorkerDied):
        await CardActionHandler().run(build_ctx(engine, pressed))


async def reap(session: AsyncSession, pressed: Task) -> None:
    """心跳停了 61 秒，看护跑一轮。"""
    now = utcnow()
    row = await session.get(Task, pressed.id, populate_existing=True)
    assert row is not None and row.status == "running"
    row.heartbeat_at = now - timedelta(seconds=reaper.TASK_TIMEOUT_SECONDS + 1)
    await session.commit()
    assert session.bind is not None
    # 看护是另一个进程：用自己的会话，看到的只有已提交的内容。
    async with make_session_factory(session.bind)() as scheduler:  # type: ignore[arg-type]
        assert await reaper.reap_lost_tasks(scheduler, now) == 1
        await scheduler.commit()


async def said(session: AsyncSession, pressed: Task) -> str:
    """看护直接发给用户的那句话。"""
    item = await session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"{pressed.id}:send:lost")
    )
    assert item is not None
    return str(item.payload["markdown"])


async def card(session: AsyncSession) -> str:
    """卡片最后被改成的样子；一直没改过时为空。"""
    item = await session.scalar(
        select(OutboxItem)
        .where(OutboxItem.kind == "card_update")
        .order_by(OutboxItem.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    return "" if item is None else json.dumps(item.payload["card"], ensure_ascii=False)


async def told_ai(session: AsyncSession, key: str) -> str:
    """续接那一轮里给 AI 的结果；没有续接时为空。"""
    rows = list(
        await session.scalars(
            select(Task)
            .where(Task.dedupe_key.like("%:resume"))
            .execution_options(populate_existing=True)
        )
    )
    if not rows:
        return ""
    [row] = rows
    await sealed.open_row(session, row)
    return str(row.payload[key])


def dies(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, at: int = 1) -> None:
    """第 `at` 次调用时先真的执行，再让进程消失：请求已经到了对方，平台没记下结果。"""
    real, calls = getattr(owner, name), 0

    async def run(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        out = await real(*args, **kwargs)
        if calls == at:
            raise WorkerDied
        return out

    monkeypatch.setattr(owner, name, run)


async def dead(*args: Any, **kwargs: Any) -> Any:
    raise WorkerDied


# 云服务写操作 ----------------------------------------


@pytest.mark.usefixtures("assistant_master", "settings")
async def test_cloud_writes_cut_short_say_what_may_have_taken_effect(
    client: Any,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    aliyun_mock: respx.MockRouter,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bodies = (LOW, slb_form("8.8.4.4"), slb_form("1.1.1.1"))
    bot, _, task, state = await cloud.staged_and_sent(client, app, db_session, *bodies)
    pressed = await cloud.press(db_session, bot, task, state.id)
    dies(monkeypatch, cloud_service, "execute_confirmed", at=2)
    await killed(db_engine, pressed)
    monkeypatch.undo()
    monkeypatch.setattr(
        reaper, "get_settings", lambda: SimpleNamespace(build_cipher=lambda: app.state.cipher)
    )
    assert len(writes(aliyun_mock)) == 2
    await reap(db_session, pressed)

    shown = await card(db_session)
    assert "可能已经生效" in shown and "先核对" in shown and RETRY not in shown
    assert "✅ 1. " in shown and "❓ 2. " in shown and "⏸ 3. " in shown
    note = await told_ai(db_session, cloud_confirm.RESULT_KEY)
    assert "AddAccessControlListEntry：成功" in note and "：未执行" in note
    assert "可能已经生效" in note and "先用读操作核对" in note and RETRY not in note
    assert await said(db_session, pressed) == msg("card_click_lost_unknown")
    # 照旧卡片再点一次也不会执行第二遍。
    monkeypatch.setattr(cloud_write_cards, "get_settings", lambda: app.state.settings)
    again = await cloud.press(db_session, bot, task, state.id)
    assert await cloud.run_click(db_session, db_engine, again) == "expired"
    assert len(writes(aliyun_mock)) == 2


@pytest.mark.usefixtures("assistant_master", "settings")
async def test_cloud_writes_killed_before_the_first_one_are_reported_as_not_run(
    client: Any,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    aliyun_mock: respx.MockRouter,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, _, task, state = await cloud.staged_and_sent(client, app, db_session)
    pressed = await cloud.press(db_session, bot, task, state.id)
    monkeypatch.setattr(cloud_service, "check_confirmed", dead)
    await killed(db_engine, pressed)
    await reap(db_session, pressed)
    shown = await card(db_session)
    assert "没有执行" in shown and "可能已经生效" not in shown
    assert "：未执行" in await told_ai(db_session, cloud_confirm.RESULT_KEY)
    assert await said(db_session, pressed) == msg("card_click_lost_not_run")
    assert writes(aliyun_mock) == []


@pytest.mark.usefixtures("assistant_master", "settings")
async def test_a_worker_taken_for_lost_does_not_send_the_next_cloud_write(
    client: Any,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    aliyun_mock: respx.MockRouter,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, _, task, state = await cloud.staged_and_sent(
        client, app, db_session, LOW, slb_form("8.8.4.4")
    )
    pressed = await cloud.press(db_session, bot, task, state.id)
    real = cloud_service.execute_confirmed

    async def reaped_meanwhile(*args: Any, **kwargs: Any) -> Any:
        out = await real(*args, **kwargs)
        await reap(db_session, pressed)
        return out

    monkeypatch.setattr(cloud_service, "execute_confirmed", reaped_meanwhile)
    result = await cloud.run_click(db_session, db_engine, pressed)
    assert result == "cloud_write_interrupted" and len(writes(aliyun_mock)) == 1


# 群里以提问人身份的写操作 ----------------------------------------


async def test_a_group_write_cut_short_may_have_taken_effect(
    client: Any,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, _, task, state = await group.pending_delete(client, app, db_session)
    pressed = await group.press(db_session, bot, task, state.id)
    item = group_write_cards.TOOLS["feishu_calendar_delete_event"]
    tool = SimpleNamespace(args=item.args, endpoint=item.endpoint, run=item.run)
    monkeypatch.setitem(group_write_cards.TOOLS, "feishu_calendar_delete_event", tool)
    dies(monkeypatch, tool, "run")
    with respx.mock as mock:
        route = group.delete_route(mock)
        await killed(db_engine, pressed)
        await reap(db_session, pressed)
        shown = await card(db_session)
        assert "删除日程" in shown and "可能已经生效" in shown and "先核对" in shown
        assert RETRY not in shown
        note = await told_ai(db_session, group_confirm.RESULT_KEY)
        assert "可能已经生效" in note and "先用读操作核对" in note and RETRY not in note
        assert await said(db_session, pressed) == msg("card_click_lost_unknown")
        again = await group.press(db_session, bot, task, state.id)
        assert await group.run_click(db_session, db_engine, again) == "expired"
        assert route.call_count == 1


# 成员本机 AI 的写操作 ----------------------------------------


async def member_press(session: AsyncSession, bot: Any, confirmation: str) -> Task:
    sent = await session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert sent is not None
    sent.status = "sent"
    sent.payload = {**sent.payload, "_feishu_message_id": "om_card"}
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="single",
        chat_id="oc_dm_zs",
        sender_platform_user_id="ou_zs",
        payload={},
        reply_context={"chat_id": "oc_dm_zs", "message_id": "om_card"},
    )
    session.add(event)
    await session.flush()
    action = {
        "task_id": member_writes.card_ref(uuid.UUID(confirmation)),
        "event_key": member_writes.CARD_EVENT,
        "level": f"confirm:{confirmation}",
    }
    pressed = Task(
        bot_id=bot.id,
        kind="card_action",
        lane="fast",
        status="running",
        payload={"card_action": action, "platform_user_id": "ou_zs"},
        session_key="oc_dm_zs",
        inbound_event_id=event.id,
    )
    session.add(pressed)
    await session.commit()
    return pressed


@pytest.mark.parametrize("sent", [True, False])
async def test_a_member_write_cut_short(
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    system: Any,
    monkeypatch: pytest.MonkeyPatch,
    sent: bool,
) -> None:
    bot, _, _, access = await members.setup(db_session)
    write = {
        "system": "stock",
        "operation_id": "createDraft",
        "body": {"sku": "SKU-9", "quantity": 3},
    }
    async with members.agent(app, access) as client:
        staged = await members.call(client, "systems_call", write)
        ref = {"confirmation_id": staged["confirmation_id"]}
        pressed = await member_press(db_session, bot, staged["confirmation_id"])
        if sent:
            dies(monkeypatch, proxy, "send")
        else:
            monkeypatch.setattr(member_write_cards, "check", dead)
        await killed(db_engine, pressed)
        await reap(db_session, pressed)
        shown = await card(db_session)
        # 不用再等两分钟：看护收口后马上查得到结论。
        result = await members.call(client, "systems_call_result", ref)
    assert RETRY not in shown and RETRY not in result["message"]
    if sent:
        assert "可能已经生效" in shown and "先核对" in shown
        assert result["status"] == "unknown" and "可能已经生效" in result["message"]
        assert await said(db_session, pressed) == msg("card_click_lost_unknown")
        assert systems.posts(system) == ["/api/stock/documents"]
    else:
        assert "没有执行" in shown and "可能已经生效" not in shown
        assert result["status"] == "failed" and "没有执行" in result["message"]
        assert await said(db_session, pressed) == msg("card_click_lost_not_run")
        assert systems.posts(system) == []


async def test_a_member_write_reported_as_not_run_is_not_sent_afterwards(
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    system: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, _, _, access = await members.setup(db_session)
    write = {"system": "stock", "operation_id": "createDraft", "body": {"sku": "S", "quantity": 1}}
    async with members.agent(app, access) as client:
        staged = await members.call(client, "systems_call", write)
    pressed = await member_press(db_session, bot, staged["confirmation_id"])
    real = member_write_cards.check

    async def slow(*args: Any) -> Any:
        out = await real(*args)
        await args[0].commit()
        await reap(db_session, pressed)
        return out

    monkeypatch.setattr(member_write_cards, "check", slow)
    await CardActionHandler().run(build_ctx(db_engine, pressed))
    assert systems.posts(system) == [] and "没有执行" in await card(db_session)


# 业务系统的两种卡：确认之后、发出之前被杀 ----------------------------------------


async def test_a_system_write_killed_while_checking_again_is_not_run(
    client: Any,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    system: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, user, task = await systems.turn(db_session, app)
    await systems.stage(client, app, task, user, systems.draft("SKU-1"))
    await systems.release(app, task)
    state = await systems.batch(db_session)
    pressed = await systems.press(db_session, bot, task, state.id)
    monkeypatch.setattr(proxy, "prepare", dead)
    await killed(db_engine, pressed)
    await reap(db_session, pressed)
    shown = await card(db_session)
    assert "没有执行" in shown and RETRY not in shown
    assert "未执行" in await told_ai(db_session, confirm.RESULT_KEY)
    assert await said(db_session, pressed) == msg("card_click_lost_not_run")
    assert systems.posts(system) == []


async def test_a_system_write_cut_short_is_not_answered_with_try_again(
    client: Any,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    system: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, user, task = await systems.turn(db_session, app)
    await systems.stage(client, app, task, user, systems.draft("SKU-1"))
    await systems.release(app, task)
    state = await systems.batch(db_session)
    pressed = await systems.press(db_session, bot, task, state.id)
    dies(monkeypatch, proxy, "send")
    await killed(db_engine, pressed)
    await reap(db_session, pressed)
    assert "可能已经生效" in await card(db_session)
    assert await said(db_session, pressed) == msg("card_click_lost_unknown")
    assert systems.posts(system) == ["/api/stock/documents"]


@pytest.mark.parametrize("dispatched", [False, True], ids=["own-card", "dispatcher-card"])
async def test_a_batch_killed_before_it_starts_is_closed_as_not_run(
    client: Any,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    system: Any,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    dispatched: bool,
) -> None:
    app.state.settings = app.state.settings.model_copy(
        update={"object_storage_root": str(tmp_path)}
    )
    monkeypatch.setattr(proxy, "get_settings", lambda: app.state.settings)
    monkeypatch.setattr(systems_batch, "get_settings", lambda: app.state.settings)
    bot, user, task = await systems.turn(db_session, app)
    data = batches.lines(batches.row("SKU-1"), batches.row("SKU-2"))
    out = await batches.submit(client, app, task, user, data)
    assert out["status"] == "pending_confirmation"
    assert await batches.release(app, task)
    state = await batches.state_of(db_session)
    monkeypatch.setattr(systems_batch, "checked", dead)
    with pytest.raises(WorkerDied):
        await batches.click(db_session, db_engine, bot, task, state.id, "confirm")
    pressed = await db_session.scalar(select(Task).where(Task.kind == "card_action"))
    assert pressed is not None
    sender = bot.id
    if dispatched:
        # 调度员代发的卡：点击和改卡片都归调度员，暂存的内容仍归原来的员工。
        dispatcher = Bot(
            bot_key="dispatcher",
            platform="feishu",
            name="调度员",
            created_by=bot.created_by,
            credentials_enc=bot.credentials_enc,
            relay_server_id=bot.relay_server_id,
            model=bot.model,
            working_dir="/data/dispatcher",
        )
        db_session.add(dispatcher)
        await db_session.flush()
        sender = dispatcher.id
        state = await batches.state_of(db_session)
        state.state = {**state.state, "card_bot_id": str(sender)}
        pressed.bot_id = sender
        await db_session.commit()
    await reap(db_session, pressed)
    assert "没有执行" in await card(db_session)
    updated = select(OutboxItem.bot_id).where(OutboxItem.kind == "card_update")
    assert set(await db_session.scalars(updated)) == {sender}
    assert "没有执行" in await told_ai(db_session, confirm.RESULT_KEY)
    assert await said(db_session, pressed) == msg("card_click_lost_not_run")
    assert (await batches.state_of(db_session)).status == "cancelled"
    assert not await batches.run_next(db_session, db_engine)
    assert systems.posts(system) == []


# 个人空间文件授权 ----------------------------------------


@pytest.mark.parametrize("mine", [True, False])
async def test_a_file_card_only_the_task_that_answered_it_settles_it(
    app: Any, db_session: AsyncSession, mine: bool
) -> None:
    bot, _, task = await systems.turn(db_session, app)
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id="click",
        kind="card_action",
        chat_type="single",
        chat_id="oc_dm",
        reply_context={"message_id": "om_card"},
        payload={},
    )
    state = InteractionState(
        bot_id=bot.id,
        kind=browser_files.CARD_EVENT,
        scope_key="file",
        status="submitted",
        state={},
    )
    db_session.add_all([event, state])
    await db_session.flush()
    action = {
        "task_id": f"personal:{task.id}",
        "event_key": browser_files.CARD_EVENT,
        "level": f"{state.id.hex}:download:allow",
    }
    pressed = Task(
        bot_id=bot.id,
        kind="card_action",
        lane="fast",
        status="running",
        session_key="oc_dm",
        payload={"card_action": action},
        inbound_event_id=event.id,
    )
    db_session.add(pressed)
    await db_session.flush()
    state.state = {confirm.RUN_TASK: pressed.id if mine else pressed.id + 1}
    await db_session.commit()
    await reap(db_session, pressed)
    if mine:
        assert "授权结果未确认" in await card(db_session)
    else:
        assert await card(db_session) == ""


async def test_an_unanswered_click_can_still_be_pressed_again(
    client: Any, app: Any, db_session: AsyncSession, system: Any
) -> None:
    """还没记下「已确认」就没了：卡片原样有效，照旧请他再点一次。"""
    bot, user, task = await systems.turn(db_session, app)
    await systems.stage(client, app, task, user, systems.draft("SKU-1"))
    await systems.release(app, task)
    state = await systems.batch(db_session)
    pressed = await systems.press(db_session, bot, task, state.id)
    await reap(db_session, pressed)
    assert await said(db_session, pressed) == msg("worker_lost")
    assert await card(db_session) == ""
    assert (await systems.batch(db_session)).status == "open"
