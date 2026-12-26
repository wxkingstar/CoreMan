"""确认卡上不该算数的点击：后台已经取消的、发起的那一轮已经停下的、卡已经换新后又点旧卡的。

这几种都要当没点过：待确认的内容原样留着，业务系统、云接口、飞书一个请求都收不到。
"""

from __future__ import annotations

import copy
import json
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import sealed
from coreman.core.assistants.approvals import tower
from coreman.core.auth.token_providers import IssuedToken
from coreman.core.bus import instances, tasks
from coreman.core.db.models import (
    BusinessSystem,
    CronJob,
    FeishuPersonalGrant,
    InboundEvent,
    InteractionState,
    OutboxItem,
    SystemBatchItem,
    Task,
    WorkTask,
)
from coreman.core.feishu_personal import browser_files, service
from coreman.core.systems_catalog import confirm as systems_confirm
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import chat_create, group_manage
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api import test_assistant_cloud_write_confirm as cloud
from tests.api import test_feishu_group_write as group_writes
from tests.api import test_feishu_personal as personal
from tests.api import test_feishu_personal_cards as personal_cards
from tests.api import test_personal_schedules as schedules
from tests.api import test_systems_batch_writes as batches
from tests.api import test_systems_catalog_member as members
from tests.api import test_systems_write_confirm as system_writes
from tests.api import test_work_task_feishu_access as doc_access
from tests.api.test_assistant_cloud_write_confirm import aliyun_mock, settings
from tests.api.test_systems_catalog_member import fresh_caches
from tests.api.test_systems_write_confirm import fake as system
from tests.integration import test_assistant_write_batches as assistant_writes
from tests.integration import test_work_task_chat_create as chat_tasks
from tests.integration import test_work_task_group_manage as task_groups
from tests.integration.approval_helpers import CFG
from tests.integration.worker_helpers import build_ctx

# 沿用这几个文件的夹具。
__all__ = ["aliyun_mock", "fresh_caches", "settings", "system"]


async def current(session: AsyncSession, state_id: uuid.UUID) -> InteractionState:
    row = await session.get(InteractionState, state_id, populate_existing=True)
    assert row is not None
    return row


async def only_state(session: AsyncSession) -> InteractionState:
    query = select(InteractionState).execution_options(populate_existing=True)
    return (await session.scalars(query)).one()


async def card_updates(session: AsyncSession) -> list[OutboxItem]:
    return list(await session.scalars(select(OutboxItem).where(OutboxItem.kind == "card_update")))


def button(card: dict[str, Any], verb: str) -> dict[str, Any]:
    """卡片上那个按钮带的回调内容。"""

    def values(node: Any) -> Iterator[dict[str, Any]]:
        if isinstance(node, list):
            for item in node:
                yield from values(item)
        elif isinstance(node, dict):
            if "event_key" in node and verb in str(node.get("level")).split(":"):
                yield node
            for item in node.values():
                yield from values(item)

    return next(values(card))


async def press(
    session: AsyncSession,
    bot: Any,
    card: OutboxItem,
    verb: str = "confirm",
    *,
    chat: tuple[str, str] = ("single", "oc_private"),
    who: tuple[str, str] = ("human", "ou_human"),
    tenant: str = "tenant-test",
) -> Task:
    """在已经发出的 `card` 上点一下：回调按网关的样子落库，排成快车道上的任务。"""
    await sealed.open_row(session, card)
    card.status = "sent"
    card.payload = {**card.payload, "_feishu_message_id": "om_card"}
    action = button(card.payload["card"], verb)
    (chat_type, chat_id), (user_id, open_id) = chat, who
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=str(uuid.uuid4()),
        kind="card_action",
        chat_type=chat_type,
        chat_id=chat_id,
        sender_platform_user_id=user_id,
        sender_open_id=open_id,
        reply_context={"chat_id": chat_id, "message_id": "om_card"},
        payload={
            "raw": {
                "header": {
                    "event_type": "card.action.trigger",
                    "app_id": "cli_test",
                    "tenant_key": tenant,
                },
                "event": {
                    "operator": {"user_id": user_id, "open_id": open_id},
                    "context": {"open_chat_id": chat_id, "open_message_id": "om_card"},
                    "action": {"value": action},
                },
            }
        },
    )
    session.add(event)
    await session.flush()
    task = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="card_action",
            lane="fast",
            payload={"card_action": action, "platform_user_id": user_id},
            session_key=chat_id,
            inbound_event_id=event.id,
            dedupe_key=f"click:{event.id}",
        ),
    )
    assert task is not None
    task.status = "running"
    await session.commit()
    return task


async def handle(session: AsyncSession, engine: AsyncEngine, app: Any, pressed: Task) -> str:
    ctx = build_ctx(engine, pressed)
    ctx.cipher = app.state.cipher
    await CardActionHandler().run(ctx)
    done = await session.get(Task, pressed.id, populate_existing=True)
    assert done is not None and done.result is not None
    return str(done.result["card"])


async def handle_cancelled(
    session: AsyncSession, engine: AsyncEngine, app: Any, pressed: Task
) -> str:
    """点击还排着队时后台取消了它。认领不看取消时间，照样交给卡片处理，由它自己拦下。"""
    pressed.status = "queued"
    await session.commit()
    assert await tasks.request_cancel(session, pressed.id, "admin")
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    claimed = await tasks.claim(session, lane="fast", instance_id="worker-test")
    await session.commit()
    assert claimed is not None and claimed.id == pressed.id
    assert claimed.cancel_requested_at is not None
    return await handle(session, engine, app, claimed)


# ---- 点击已被取消 -----------------------------------------------------------------------------


async def test_a_cancelled_click_writes_nothing_to_the_business_system(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine, system: Any
) -> None:
    bot, user, task = await system_writes.turn(db_session, app)
    await system_writes.stage(client, app, task, user, system_writes.draft("SKU-1"))
    assert await system_writes.release(app, task)
    state = await system_writes.batch(db_session)
    pressed = await system_writes.press(db_session, bot, task, state.id)

    assert await handle_cancelled(db_session, db_engine, app, pressed) == "ignored"

    assert system_writes.posts(system) == []
    assert (await system_writes.batch(db_session)).status == "open"
    assert await card_updates(db_session) == []


async def test_a_cancelled_click_does_not_start_a_batch(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    system: Any,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 批量写的明细文件要有地方放。
    app.state.settings = app.state.settings.model_copy(
        update={"object_storage_root": str(tmp_path)}
    )
    for module in (batches.proxy, batches.batch):
        monkeypatch.setattr(module, "get_settings", lambda: app.state.settings)
    bot, user, task = await system_writes.turn(db_session, app)
    data = batches.lines(batches.row("SKU-1"), batches.row("SKU-2"))
    out = await batches.submit(client, app, task, user, data)
    assert out["status"] == "pending_confirmation", out
    assert await batches.release(app, task)
    state = await batches.state_of(db_session)
    card = (await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))).one()
    pressed = await press(db_session, bot, card)

    assert await handle_cancelled(db_session, db_engine, app, pressed) == "ignored"

    assert (await current(db_session, state.id)).status == "open"
    assert set(await db_session.scalars(select(SystemBatchItem.status))) == {"pending"}
    runs = await db_session.scalars(select(Task).where(Task.kind == batches.batch.RUN_KIND))
    assert runs.all() == [] and system_writes.posts(system) == []


@pytest.mark.usefixtures("assistant_master", "settings")
async def test_a_cancelled_click_sends_nothing_to_the_cloud(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    aliyun_mock: respx.MockRouter,  # noqa: F811
) -> None:
    bot, _, task, state = await cloud.staged_and_sent(client, app, db_session)
    pressed = await cloud.press(db_session, bot, task, state.id)

    assert await handle_cancelled(db_session, db_engine, app, pressed) == "ignored"

    assert cloud.writes(aliyun_mock) == []
    assert (await current(db_session, state.id)).status == "open"


@pytest.mark.usefixtures("assistant_master")
async def test_a_cancelled_click_sends_no_message_for_the_assistant_owner(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tower, "config", lambda settings, target=tower.TARGET: CFG)
    bot, scope, state, feishu, _ = await assistant_writes.staged_and_sent(
        db_session, db_engine, monkeypatch
    )
    pressed = await assistant_writes.press(db_session, bot, scope.task, state.id)

    assert await handle_cancelled(db_session, db_engine, app, pressed) == "ignored"

    assert feishu.writes == []
    assert (await assistant_writes.state_of(db_session)).status == "open"


@pytest.mark.usefixtures("fresh_caches")
async def test_a_cancelled_click_does_not_run_a_members_own_write(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine, system: Any
) -> None:
    bot, _, _, access = await members.setup(db_session)
    body = {"system": "stock", "operation_id": "createDraft", "body": {"sku": "A", "quantity": 1}}
    async with members.agent(app, access) as mine:
        staged = await members.call(mine, "systems_call", body)
    card = (await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))).one()
    pressed = await press(
        db_session, bot, card, chat=("single", "oc_dm_zs"), who=("ou_zs", "ou_zs_open")
    )

    assert await handle_cancelled(db_session, db_engine, app, pressed) == "ignored"

    assert system_writes.posts(system) == []
    assert (await current(db_session, uuid.UUID(staged["confirmation_id"]))).status == "open"


async def test_a_cancelled_click_does_not_touch_the_askers_calendar(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, _, task, state = await group_writes.pending_delete(client, app, db_session)
    pressed = await group_writes.press(db_session, bot, task, state.id)
    with respx.mock(assert_all_called=False) as mock:
        route = group_writes.delete_route(mock)
        assert await handle_cancelled(db_session, db_engine, app, pressed) == "ignored"

    assert route.call_count == 0
    assert (await current(db_session, state.id)).status == "open"


async def test_a_cancelled_click_starts_no_feishu_authorization(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, user, _, _, pressed, _ = await personal_cards.prepare(db_session, app, db_engine)
    feishu = AsyncMock(side_effect=AssertionError("不该去飞书取授权链接"))
    monkeypatch.setattr(service, "_http", feishu)

    assert await handle_cancelled(db_session, db_engine, app, pressed) == "ignored"

    row = await db_session.get(FeishuPersonalGrant, (bot.id, user.id), populate_existing=True)
    assert row is not None and row.status == "selecting"
    assert await card_updates(db_session) == []


async def test_a_cancelled_click_creates_no_schedule(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, _, task, _ = await schedules.propose(client, app, db_session)
    state = await only_state(db_session)
    pressed = await schedules.click(db_session, bot, task, "confirm", state.id)

    assert await handle_cancelled(db_session, db_engine, app, pressed) == "ignored"

    assert await db_session.scalar(select(CronJob)) is None
    assert (await current(db_session, state.id)).status == "open"


async def test_a_cancelled_click_grants_no_document_access(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, user, row, turn = await doc_access.scene(db_session, app)
    await doc_access.connected(db_session, app, bot, user)
    await doc_access.ask(db_session, app, row, bot, turn)
    grant = await doc_access.only_grant(db_session)
    pressed = await doc_access.press(db_session, bot, grant, "approve")

    assert await handle_cancelled(db_session, db_engine, app, pressed) == "ignored"

    assert (await doc_access.only_grant(db_session)).status == "asked"
    assert await doc_access.queued(db_session, row) == []


async def test_a_cancelled_click_creates_no_task(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, alice, bob, turn = await chat_tasks._setup(db_session)
    await chat_create.propose(
        db_session, bot=bot, chat_task=turn, user=alice, args=chat_tasks._args("human", bob.id)
    )
    await db_session.commit()
    state = await only_state(db_session)
    card = (await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))).one()
    pressed = await press(
        db_session, bot, card, chat=("single", chat_tasks.CHAT), who=("ou_alice", "ou_alice_open")
    )

    assert await handle_cancelled(db_session, db_engine, app, pressed) == "ignored"

    assert await db_session.scalar(select(WorkTask)) is None
    assert (await current(db_session, state.id)).status == "open"


async def test_a_cancelled_click_keeps_the_task_group(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead, cipher, _, _, _, turn, feishu, row = await task_groups._group(db_session, monkeypatch)
    asked = await task_groups._use(
        db_session, row, lead, cipher, turn, "dissolve_group", {"reason": "做完了"}
    )
    assert asked["ok"], asked
    state = await db_session.scalar(
        select(InteractionState).where(InteractionState.kind == group_manage.DISSOLVE_KIND)
    )
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("work-task-dissolve:%"))
    )
    pressed = await press(
        db_session, lead, card, chat=("group", "oc_task_group"), who=("ou_alice", "ou_alice_open")
    )

    assert await handle_cancelled(db_session, db_engine, app, pressed) == "ignored"

    assert not [c for c in feishu.calls if c["method"] == "DELETE"]
    await db_session.refresh(row)
    assert row.chat_id == "oc_task_group"
    assert (await current(db_session, state.id)).status == "open"


# ---- 浏览器文件：发起的那一轮已经停下 --------------------------------------------------------


@pytest.fixture
def file_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """文件接口的替身：第一次说要确认，之后每次都放行；记下被调用过的接口名。"""
    calls: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[1]
        calls.append(name)
        if name == "personal_file_decide":
            data: dict[str, Any] = {"state": "allowed", "kind": "upload", "job_id": "job"}
        elif len(calls) == 1:
            data = {
                "state": "awaiting_confirmation",
                "kind": "upload",
                "request_id": "req1",
                "expires_at_utc": (utcnow() + timedelta(minutes=5)).isoformat(),
                "job_id": "job",
                "device": "Mac",
                "file_name": "test.csv",
                "size": 9,
                "purpose": "预览",
                "origin": "https://merchant.example",
            }
        else:
            data = {"state": "completed", "job_id": "job"}
        return httpx.Response(200, json={"code": 0, "data": data})

    async def issue(*args: Any, **kwargs: Any) -> IssuedToken:
        return IssuedToken("test.payload.signature", 300, int(time.time()) + 300, "bearer")

    monkeypatch.setenv("PRIVATE_MCP_FILES_V2", "true")
    monkeypatch.setenv("PRIVATE_MCP_SYSTEM_KEY", "files")
    monkeypatch.setenv("PRIVATE_MCP_TURN_KEY", "k" * 32)
    monkeypatch.setattr(browser_files.service, "issue_short_token", issue)
    monkeypatch.setattr(
        browser_files.mcp_client,
        "make_http",
        lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    return calls


async def file_card(client: Any, app: Any, session: AsyncSession) -> tuple[Any, Task, OutboxItem]:
    """AI 要在网页上传一个文件，确认卡已经发到私聊里。"""
    bot, user, task = await personal.setup(session, app)
    user.email = "ana@example.org"
    session.add(
        BusinessSystem(
            key="files",
            name="BrowserFiles",
            environment="test",
            token_delivery="mcp",
            token_provider="sso",
            token_audience="mcp",
            mcp_url="https://example.org/mcp",
            default_for_all_bots=True,
        )
    )
    event = await session.get(InboundEvent, task.inbound_event_id)
    assert event is not None
    payload = copy.deepcopy(event.payload)
    payload["raw"]["header"]["event_type"] = "im.message.receive_v1"
    event.payload = payload
    await session.commit()
    params = {"tool": "browser_upload", "arguments": {}}
    reply = personal.value(
        await client.post(
            personal.URL,
            headers=await personal.headers(app, task, user),
            json=personal.rpc(browser_files.TOOL, params),
        )
    )
    assert reply["state"] == "awaiting_confirmation", json.dumps(reply)
    card = (await session.scalars(select(OutboxItem))).one()
    return bot, task, card


@pytest.mark.parametrize("ended", ["cancelled", "failed", "timed_out"])
async def test_allowing_a_file_after_its_turn_stopped_uploads_nothing(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    file_calls: list[str],
    ended: str,
) -> None:
    """卡片还留在聊天里，但等结果的那一轮已经被停掉、失败或超时：这时点「允许」不算。"""
    bot, task, card = await file_card(client, app, db_session)
    task.status = ended
    pressed = await press(db_session, bot, card, "allow", chat=("group", task.session_key))

    assert await handle(db_session, db_engine, app, pressed) == "ignored"

    assert file_calls == ["browser_upload"]
    assert (await only_state(db_session)).status == "open"


async def test_a_cancelled_click_uploads_no_file(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    file_calls: list[str],
) -> None:
    bot, task, card = await file_card(client, app, db_session)
    task.status = "succeeded"
    pressed = await press(db_session, bot, card, "allow", chat=("group", task.session_key))

    assert await handle_cancelled(db_session, db_engine, app, pressed) == "ignored"

    assert file_calls == ["browser_upload"]
    assert (await only_state(db_session)).status == "open"


# ---- 云服务写操作：旧卡上再点「重新发起」 ----------------------------------------------------


@pytest.mark.usefixtures("assistant_master", "settings")
async def test_resending_an_old_cloud_card_again_changes_nothing(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    aliyun_mock: respx.MockRouter,  # noqa: F811
) -> None:
    """连点两下「重新发起」，以及执行完以后又去点：都不算，新卡照样能确认，同一操作只执行一次。"""
    bot, _, task, state = await cloud.staged_and_sent(client, app, db_session)
    state.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()

    async def click(verb: str) -> str:
        pressed = await cloud.press(db_session, bot, task, state.id, verb)
        return await cloud.run_click(db_session, db_engine, pressed)

    async def resent() -> list[str]:
        rows = await db_session.scalars(
            select(OutboxItem.dedupe_key).where(OutboxItem.dedupe_key.like("%:resend:%"))
        )
        return list(rows)

    assert await click(systems_confirm.RESEND) == "cloud_write_resent"
    fresh = (await current(db_session, state.id)).expires_at
    assert await click(systems_confirm.RESEND) == "ignored"
    row = await current(db_session, state.id)
    assert (row.status, row.expires_at) == ("open", fresh)
    assert await resent() == [f"cloud-write:{state.id}:resend:1"]

    assert await click("confirm") == "cloud_write_done"
    assert len(cloud.writes(aliyun_mock)) == 1
    # 执行完马上点、隔了很久新卡也过了有效期再点，都不能把做过的事改回「过期，没有执行」。
    for expires_at in (fresh, utcnow() - timedelta(seconds=1)):
        (await current(db_session, state.id)).expires_at = expires_at
        await db_session.commit()
        assert await click(systems_confirm.RESEND) == "ignored"
    assert (await current(db_session, state.id)).status == "submitted"
    assert await resent() == [f"cloud-write:{state.id}:resend:1"]
    assert await click("confirm") == "expired"
    assert len(cloud.writes(aliyun_mock)) == 1
