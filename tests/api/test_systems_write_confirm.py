"""Proxied writes wait for the asker's confirmation card, then run exactly as staged."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox, tasks
from coreman.core.db.models import (
    BotSystemGrant,
    BusinessSystem,
    InboundEvent,
    InteractionState,
    OutboxItem,
    SystemCall,
    Task,
    UserReached,
)
from coreman.core.systems_catalog import confirm
from coreman.core.systems_catalog.context import BUDGET_KEY
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api.test_feishu_personal import setup
from tests.api.test_systems_catalog import bearer, call
from tests.fakes.business_system import BASE_URL, SPEC_URL, FakeBusinessSystem, install
from tests.integration.worker_helpers import build_ctx

CHATS = {"single": "oc_private", "group": "oc_group"}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeBusinessSystem:
    system = FakeBusinessSystem()
    seen: list[str | None] = []

    def adjust(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("idempotency-key"))
        return httpx.Response(200, json={"code": 0, "data": {"adjusted": True}})

    system.spec["paths"]["/api/stock/adjust"] = {  # type: ignore[index]
        "post": {
            "operationId": "adjustStock",
            "tags": ["documents"],
            "summary": "调整库存",
            "x-permission": "stock:doc:write",
            "parameters": [
                {"name": "Idempotency-Key", "in": "header", "required": True, "schema": {}}
            ],
            "responses": {"200": {"description": "OK"}},
        }
    }
    system.routes[("POST", "/api/stock/adjust")] = adjust
    matched: list[str | None] = []

    def set_price(request: httpx.Request) -> httpx.Response:
        matched.append(request.headers.get("if-match"))
        return httpx.Response(200, json={"code": 0, "data": {"version": 13}})

    system.spec["paths"]["/api/stock/price"] = {  # type: ignore[index]
        "put": {
            "operationId": "setPrice",
            "tags": ["documents"],
            "summary": "修改价格",
            "x-permission": "stock:doc:write",
            "parameters": [
                {"name": "If-Match", "in": "header", "required": True, "schema": {"type": "string"}}
            ],
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": {"type": "object"}}},
            },
            "responses": {"200": {"description": "OK"}},
        }
    }
    system.routes[("PUT", "/api/stock/price")] = set_price
    system.matched = matched  # type: ignore[attr-defined]
    system.routes[("POST", "/api/stock/refunds")] = lambda request: httpx.Response(
        200, json={"code": 0, "data": {"refunded": True}}
    )
    system.routes[("POST", "/api/stock/documents/D1/cancel")] = lambda request: httpx.Response(
        200, json={"code": 0, "data": {"id": "D1", "status": "cancelled"}}
    )
    system.seen_keys = seen  # type: ignore[attr-defined]
    install(monkeypatch, system)
    return system


async def turn(
    db_session: AsyncSession, app: Any, chat_type: str = "single", *, write: bool = True
) -> tuple[Any, Any, Task]:
    bot, user, task = await setup(db_session, app, chat_type=chat_type)
    user.email = "reader@example.test"
    db_session.add(
        BusinessSystem(
            key="stock",
            name="库存",
            base_url=BASE_URL,
            openapi_url=SPEC_URL,
            token_delivery="proxy",
            allowed_bot_ids=None,
        )
    )
    await db_session.flush()
    db_session.add(BotSystemGrant(bot_id=bot.id, system_key="stock", allow_write=write))
    await db_session.commit()
    return bot, user, task


NOTE = {"title": "建一张草稿单", "target": "草稿单"}


def card_parts(card: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The card's text above its request details, and the folded details panel."""
    elements = card["body"]["elements"]
    panel = next(e for e in elements if e["tag"] == "collapsible_panel")
    above = elements[: elements.index(panel)]
    return "\n".join(e["text"]["content"] for e in above if e["tag"] == "div"), panel


def draft(sku: str) -> dict[str, Any]:
    return {
        "system": "stock",
        "operation_id": "createDraft",
        "body": {"sku": sku, "quantity": 1},
        "note": NOTE,
    }


async def stage(client: Any, app: Any, task: Task, user: Any, *calls: dict[str, Any]) -> list[Any]:
    auth = bearer(app, task, user)
    return [await call(client, auth, "systems_call", args) for args in calls]


async def release(app: Any, task: Task, *, send: bool = True) -> bool:
    async with app.state.session_factory() as session:
        sent = await confirm.release(
            session, app.state.cipher, bot_id=task.bot_id, task_id=task.id, send=send
        )
        await session.commit()
    return sent


async def batch(db_session: AsyncSession) -> InteractionState:
    state = await db_session.scalar(
        select(InteractionState)
        .where(InteractionState.kind == confirm.KIND)
        .execution_options(populate_existing=True)
    )
    assert state is not None
    return state


async def press(
    session: AsyncSession,
    bot: Any,
    original: Task,
    state_id: uuid.UUID,
    verb: str = "confirm",
    *,
    chat_type: str = "single",
    user_id: str = "human",
    open_id: str = "ou_human",
) -> Task:
    chat_id = CHATS[chat_type]
    card = await session.scalar(
        select(OutboxItem).where(OutboxItem.kind == "send").order_by(OutboxItem.id.desc())
    )
    assert card is not None
    card.status = "sent"
    card.payload = {**card.payload, "_feishu_message_id": "om_card"}
    action = {
        "task_id": f"personal:{original.id}",
        "event_key": confirm.CARD_EVENT,
        "level": f"{verb}:{state_id}",
    }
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
                    "tenant_key": "tenant-test",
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


async def run_click(db_session: AsyncSession, db_engine: Any, pressed: Task) -> str:
    await CardActionHandler().run(build_ctx(db_engine, pressed))
    done = await db_session.get(Task, pressed.id, populate_existing=True)
    assert done is not None and done.result is not None
    return str(done.result["card"])


async def outcomes(db_session: AsyncSession) -> list[tuple[str, str]]:
    rows = await db_session.scalars(select(SystemCall).order_by(SystemCall.id))
    return [(row.operation_id, row.outcome) for row in rows]


async def last_update(db_session: AsyncSession) -> str:
    item = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id.desc())
    )
    assert item is not None
    return str(item.payload["card"]["body"]["elements"][0]["text"]["content"])


async def resumed(db_session: AsyncSession) -> list[Task]:
    rows = await db_session.scalars(select(Task).where(Task.dedupe_key.like("systems-write:%")))
    return list(rows)


def posts(fake: FakeBusinessSystem) -> list[str]:
    return [r.url.path for r in fake.requests if r.method == "POST"]


async def test_writes_wait_for_one_card_and_run_once_confirmed(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task = await turn(db_session, app)
    first, second, again = await stage(
        client, app, task, user, draft("SKU-1"), draft("SKU-2"), draft("SKU-1")
    )
    assert [first["pending"], second["pending"], again["pending"]] == [1, 2, 2]
    assert first["status"] == "pending_confirmation" and "不要说已经完成" in first["hint"]
    assert posts(fake) == []
    state = await batch(db_session)
    # The staged requests are encrypted; only who, where and how many are readable.
    assert "SKU-1" not in str(state.state) and state.state["count"] == 2

    assert await release(app, task)
    card = (await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))).one()
    elements = card.payload["card"]["body"]["elements"]
    text = elements[1]["elements"][0]["text"]["content"]
    assert card.payload["card"]["header"]["title"]["content"] == "请确认 2 项操作"
    assert elements[0]["text"]["content"].startswith("1. ")
    assert '"SKU-1"' in text and '"SKU-2"' in text and "POST /api/stock/documents" in text
    assert card.target == {"chat_id": "oc_private"}

    result = await run_click(db_session, db_engine, await press(db_session, bot, task, state.id))
    assert result == "systems_write_done"
    assert posts(fake) == ["/api/stock/documents", "/api/stock/documents"]
    assert {d.get("sku") for d in fake.documents.values()} >= {"SKU-1", "SKU-2"}
    assert await outcomes(db_session) == [
        ("createDraft", "proposed"),
        ("createDraft", "proposed"),
        ("createDraft", "confirmed_ok"),
        ("createDraft", "confirmed_ok"),
    ]
    assert (await batch(db_session)).status == "submitted"
    assert "✅" in await last_update(db_session)
    (follow,) = await resumed(db_session)
    assert follow.inbound_event_id == task.inbound_event_id
    assert "成功" in follow.payload[confirm.RESULT_KEY]
    # 续接是新的一轮：上一轮的调用计数和按任务封存的代理令牌不能带过去。
    origin = await db_session.get(Task, task.id, populate_existing=True)
    assert origin is not None and BUDGET_KEY in origin.payload
    assert BUDGET_KEY not in follow.payload

    # The same card cannot run twice.
    again_click = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, again_click) == "expired"
    assert len(posts(fake)) == 2


async def test_idempotency_key_is_fixed_when_staged(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task = await turn(db_session, app)
    (staged,) = await stage(
        client, app, task, user, {"system": "stock", "operation_id": "adjustStock", "note": NOTE}
    )
    assert staged["status"] == "pending_confirmation"
    await release(app, task)
    state = await batch(db_session)
    (item,) = confirm.unseal(app.state.cipher, task.id, state.state)
    result = await run_click(db_session, db_engine, await press(db_session, bot, task, state.id))
    assert result == "systems_write_done"
    assert fake.seen_keys == [item["key"]]  # type: ignore[attr-defined]


async def test_destructive_runs_after_confirmation_with_a_red_card(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task = await turn(db_session, app, "group")
    args = {
        "system": "stock",
        "operation_id": "cancelDocument",
        "path_params": {"id": "D1"},
        "body": {"reason": "录入错误"},
        "note": {
            "title": "作废单据 D1",
            "target": "单据 D1",
            "changes": [{"field": "status", "before": "confirmed"}],
        },
    }
    (staged,) = await stage(client, app, task, user, args)
    assert staged["status"] == "pending_confirmation", staged
    await release(app, task)
    card = (await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))).one()
    assert card.payload["card"]["header"]["template"] == "red"
    summary, panel = card_parts(card.payload["card"])
    detail = panel["elements"][0]["text"]["content"]
    assert "无法恢复" in summary and "对象：单据 D1［id=D1］" in summary
    assert "改动（AI 说明）：status：原为 confirmed" in summary
    assert panel["expanded"] is False
    assert "/documents/" in detail and "录入错误" in detail and "/documents/" not in summary
    assert card.target["chat_id"] == "oc_group"
    state = await batch(db_session)
    pressed = await press(db_session, bot, task, state.id, chat_type="group")
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"
    assert posts(fake) == ["/api/stock/documents/D1/cancel"]


async def test_cancel_and_other_clickers_run_nothing(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task = await turn(db_session, app, "group")
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    state = await batch(db_session)
    stranger = await press(
        db_session, bot, task, state.id, chat_type="group", user_id="other", open_id="ou_other"
    )
    assert await run_click(db_session, db_engine, stranger) == "ignored"
    cancel = await press(db_session, bot, task, state.id, "cancel", chat_type="group")
    assert await run_click(db_session, db_engine, cancel) == "systems_write_cancelled"
    assert posts(fake) == [] and (await batch(db_session)).status == "cancelled"
    (follow,) = await resumed(db_session)
    assert "取消" in follow.payload[confirm.RESULT_KEY]


async def test_expired_card_runs_nothing(client, app, db_session, db_engine, fake) -> None:
    bot, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    state = await batch(db_session)
    state.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    assert await run_click(db_session, db_engine, await press(db_session, bot, task, state.id)) == (
        "expired"
    )
    assert posts(fake) == []


async def test_an_expired_card_is_resent_with_the_same_content_and_confirmed_again(
    client, app, db_session, db_engine, fake
) -> None:
    """过期的卡改成「已过期」并带「重新发起」：同一份暂存内容发一张新卡（新的 60 分钟），
    确认时照样整批复查；已确认的不能再重发。"""
    assert confirm.TTL == timedelta(minutes=60)
    bot, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    state = await batch(db_session)
    state.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    late = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, late) == "expired"
    assert "重新发起" in await last_update(db_session) and posts(fake) == []
    resend = await press(db_session, bot, task, state.id, confirm.RESEND)
    assert await run_click(db_session, db_engine, resend) == "systems_write_resent"
    first, again = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.kind == "send").order_by(OutboxItem.id)
        )
    )
    assert again.dedupe_key == f"systems-write:{state.id}:resend:1"
    assert again.payload["card"]["body"] == first.payload["card"]["body"]
    assert (await batch(db_session)).expires_at > utcnow() + timedelta(minutes=59)
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"
    assert posts(fake) == ["/api/stock/documents"]
    no_more = await press(db_session, bot, task, state.id, confirm.RESEND)
    assert await run_click(db_session, db_engine, no_more) == "ignored"


async def test_revoked_write_permission_voids_the_whole_batch(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"), draft("SKU-2"))
    await release(app, task)
    grant = await db_session.get(BotSystemGrant, (bot.id, "stock"))
    assert grant is not None
    grant.allow_write = False
    await db_session.commit()
    state = await batch(db_session)
    result = await run_click(db_session, db_engine, await press(db_session, bot, task, state.id))
    assert result == "systems_write_refused" and posts(fake) == []
    assert "第 1 项" in await last_update(db_session)


async def test_a_write_allowed_by_one_of_several_codes_still_waits_for_the_card(
    client, app, db_session, fake
) -> None:
    create = fake.spec["paths"]["/api/stock/documents"]["post"]
    create["x-permission-any"] = ["stock:doc:write", "stock:campaign:write"]
    fake.permissions = ["stock:campaign:write"]
    _, user, task = await turn(db_session, app)
    (result,) = await stage(client, app, task, user, draft("SKU-1"))
    assert result["status"] == "pending_confirmation"
    assert not [r for r in fake.requests if r.method == "POST"]


async def test_changed_operation_voids_the_batch(client, app, db_session, db_engine, fake) -> None:
    bot, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    state = await batch(db_session)
    items = confirm.unseal(app.state.cipher, task.id, state.state)
    items[0]["op_digest"] = "something-else"
    state.state = {**state.state, "enc": confirm.seal(app.state.cipher, task.id, items)}
    await db_session.commit()
    result = await run_click(db_session, db_engine, await press(db_session, bot, task, state.id))
    assert result == "systems_write_refused" and posts(fake) == []


async def test_first_failure_stops_the_rest(client, app, db_session, db_engine, fake) -> None:
    bot, user, task = await turn(db_session, app)
    fake.routes[("POST", "/api/stock/documents")] = lambda request: httpx.Response(
        500, json={"code": 500}
    )
    await stage(client, app, task, user, draft("SKU-1"), draft("SKU-2"))
    await release(app, task)
    state = await batch(db_session)
    result = await run_click(db_session, db_engine, await press(db_session, bot, task, state.id))
    assert result == "systems_write_failed"
    assert posts(fake) == ["/api/stock/documents"]
    update = await last_update(db_session)
    assert "❌" in update and "没有成功" in update and "没有执行" in update
    (follow,) = await resumed(db_session)
    assert "未执行" in follow.payload[confirm.RESULT_KEY]


@pytest.mark.parametrize("code", [502, 504])
async def test_a_gateway_error_may_have_taken_effect(
    client, app, db_session, db_engine, fake, code
) -> None:
    """网关代报的没等到响应：后端可能已经处理完，卡片和 AI 员工都不能说成没有成功。"""
    bot, user, task = await turn(db_session, app)
    fake.routes[("POST", "/api/stock/documents")] = lambda request: httpx.Response(
        code, html="<h1>gateway</h1>"
    )
    await stage(client, app, task, user, draft("SKU-1"), draft("SKU-2"))
    await release(app, task)
    state = await batch(db_session)
    await run_click(db_session, db_engine, await press(db_session, bot, task, state.id))
    assert posts(fake) == ["/api/stock/documents"]
    update = await last_update(db_session)
    assert "结果未知，可能已经生效" in update and "请先到业务系统核对" in update
    assert "没有成功" not in update
    (follow,) = await resumed(db_session)
    note = follow.payload[confirm.RESULT_KEY]
    assert "先用读操作核对实际状态，不要直接重做" in note


async def test_a_gateway_error_on_a_read_stays_an_ordinary_error(
    client, app, db_session, fake
) -> None:
    _, user, task = await turn(db_session, app)
    fake.routes[("GET", "/api/stock/documents")] = lambda request: httpx.Response(
        504, json={"code": 504}
    )
    read = {"system": "stock", "operation_id": "listDocuments", "query": {"status": "draft"}}
    (out,) = await stage(client, app, task, user, read)
    assert out["status"] == 504 and out["ok"] is False
    assert "maybe_sent" not in out and "message" not in out


async def test_batch_is_capped(client, app, db_session, fake, monkeypatch) -> None:
    monkeypatch.setattr(confirm, "MAX_ITEMS", 2)
    _, user, task = await turn(db_session, app)
    *_, third = await stage(client, app, task, user, draft("A"), draft("B"), draft("C"))
    assert third["error"] == "confirmation_batch_full"
    assert (await batch(db_session)).state["count"] == 2


async def test_unfinished_turn_drops_its_batch(client, app, db_session, fake) -> None:
    _, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    assert not await release(app, task, send=False)
    assert (await batch(db_session)).status == "cancelled"
    assert not await db_session.scalar(select(OutboxItem.id).where(OutboxItem.kind == "send"))


async def test_turns_nobody_can_confirm_stage_nothing(client, app, db_session, fake) -> None:
    _, user, task = await turn(db_session, app, "group")
    task.payload = {**task.payload, "origin": "observe"}
    await db_session.commit()
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["error"] == "confirmation_unavailable"
    assert not await db_session.scalar(select(InteractionState.id))


async def test_write_needs_the_grant_before_staging(client, app, db_session, fake) -> None:
    _, user, task = await turn(db_session, app, write=False)
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["error"] == "write_not_allowed"
    assert not await db_session.scalar(select(InteractionState.id))


async def test_a_refused_card_tells_the_asker_and_voids_the_batch(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"), draft("SKU-2"))
    assert await release(app, task)
    card = (await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))).one()
    await outbox.fail(db_session, card.id, "Feishu -2: message too large")
    assert await confirm.undelivered(db_session, utcnow()) == 1
    await db_session.commit()
    state = await batch(db_session)
    assert state.status == "cancelled" and state.state["undelivered"] is True
    notice = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"{card.dedupe_key}:undelivered")
    )
    assert notice is not None and notice.target == {"chat_id": "oc_private"}
    text = notice.payload["card"]["body"]["elements"][0]["text"]["content"]
    assert "2 个写操作没有执行" in text and "大小上限" in text
    # Handled once; the voided batch cannot run.
    assert await confirm.undelivered(db_session, utcnow()) == 0
    result = await run_click(db_session, db_engine, await press(db_session, bot, task, state.id))
    assert result in ("expired", "ignored") and posts(fake) == []


class WorkerDied(BaseException):
    """Stands in for the worker process disappearing in the middle of a run."""


def click_action(original: Task, state_id: uuid.UUID) -> dict[str, Any]:
    return {
        "task_id": f"personal:{original.id}",
        "event_key": confirm.CARD_EVENT,
        "level": f"confirm:{state_id}",
    }


async def test_a_run_cut_short_reports_each_item_and_runs_nothing_again(
    client, app, db_session, db_engine, fake, monkeypatch
) -> None:
    from coreman.core.systems_catalog import proxy

    bot, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"), draft("SKU-2"), draft("SKU-3"))
    await release(app, task)
    state = await batch(db_session)
    send = proxy.send
    calls = 0

    async def dies_on_the_second(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise WorkerDied
        return await send(*args, **kwargs)

    monkeypatch.setattr(proxy, "send", dies_on_the_second)
    pressed = await press(db_session, bot, task, state.id)
    with pytest.raises(WorkerDied):
        await CardActionHandler().run(build_ctx(db_engine, pressed))
    assert posts(fake) == ["/api/stock/documents"]
    cut = await batch(db_session)
    assert cut.state[confirm.RUN] == {"progress": ["ok", "sending", "pending"]}

    # 巡检发现执行任务丢了：按每一项的状态收尾，不重新执行。
    async with app.state.session_factory() as session:
        assert await confirm.lost_click(session, app.state.cipher, click_action(task, state.id))
        await session.commit()
    update = await last_update(db_session)
    assert update.count("✅") == 1 and "❓" in update and "⏸" in update
    assert "执行中途被打断" in update
    (follow,) = await resumed(db_session)
    note = follow.payload[confirm.RESULT_KEY]
    assert "1. stock.createDraft：成功" in note and "2. stock.createDraft：结果未知" in note
    assert "3. stock.createDraft：未执行" in note and "先用读操作核对" in note
    assert posts(fake) == ["/api/stock/documents"]
    # 只收尾一次；别的卡片事件不受影响。
    async with app.state.session_factory() as session:
        assert not await confirm.lost_click(session, app.state.cipher, click_action(task, state.id))
        assert not await confirm.lost_click(session, app.state.cipher, {"event_key": "other"})


async def test_a_task_taken_for_lost_stops_before_the_next_item(
    client, app, db_session, db_engine, fake, monkeypatch
) -> None:
    from coreman.core.systems_catalog import proxy

    bot, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"), draft("SKU-2"))
    await release(app, task)
    state = await batch(db_session)
    send = proxy.send

    async def settled_meanwhile(*args: Any, **kwargs: Any) -> Any:
        out = await send(*args, **kwargs)
        async with app.state.session_factory() as session:
            assert await confirm.lost_click(session, app.state.cipher, click_action(task, state.id))
            await session.commit()
        return out

    monkeypatch.setattr(proxy, "send", settled_meanwhile)
    result = await run_click(db_session, db_engine, await press(db_session, bot, task, state.id))
    assert result == "systems_write_interrupted"
    assert posts(fake) == ["/api/stock/documents"]
    assert len(await resumed(db_session)) == 1


async def test_no_response_is_an_unknown_outcome_not_a_failure(
    client, app, db_session, db_engine, fake
) -> None:
    def no_answer(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no response", request=request)

    fake.routes[("POST", "/api/stock/documents")] = no_answer
    bot, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"), draft("SKU-2"))
    await release(app, task)
    state = await batch(db_session)
    result = await run_click(db_session, db_engine, await press(db_session, bot, task, state.id))
    assert result == "systems_write_failed"
    update = await last_update(db_session)
    assert "❓" in update and "结果未知，可能已经生效" in update and "⏸" in update
    (follow,) = await resumed(db_session)
    assert "不要直接重做" in follow.payload[confirm.RESULT_KEY]
    assert (await batch(db_session)).state[confirm.RUN]["finished"] is True


REFUND = {"system": "stock", "operation_id": "refundSupplier", "note": NOTE}


async def test_financial_runs_alone_after_confirmation_with_a_red_card(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task = await turn(db_session, app)
    staged, other = await stage(client, app, task, user, REFUND, draft("SKU-1"))
    assert staged["status"] == "pending_confirmation", staged
    # A financial operation is confirmed on a card of its own.
    assert other["error"] == "confirmation_single_only"
    await release(app, task)
    card = (await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))).one()
    assert card.payload["card"]["header"]["template"] == "red"
    assert "涉及资金" in card.payload["card"]["body"]["elements"][0]["text"]["content"]
    state = await batch(db_session)
    assert state.state["count"] == 1
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"
    assert posts(fake) == ["/api/stock/refunds"]
    assert await outcomes(db_session) == [
        ("refundSupplier", "proposed"),
        ("refundSupplier", "confirmed_ok"),
    ]


async def test_a_write_without_its_sentence_and_object_is_not_staged(
    client, app, db_session, fake
) -> None:
    _, user, task = await turn(db_session, app)
    bare = {k: v for k, v in draft("SKU-1").items() if k != "note"}
    (out,) = await stage(client, app, task, user, {**bare, "note": {"impact": "新建"}})
    assert out["error"] == "note_required"
    assert out["missing"] == ["note.title", "note.target"]
    assert (
        await db_session.scalar(
            select(InteractionState).where(InteractionState.kind == confirm.KIND)
        )
        is None
    )


async def test_financial_is_not_added_to_other_writes(client, app, db_session, fake) -> None:
    _, user, task = await turn(db_session, app)
    first, refund = await stage(client, app, task, user, draft("SKU-1"), REFUND)
    assert first["status"] == "pending_confirmation"
    assert refund["error"] == "confirmation_single_only"
    assert (await batch(db_session)).state["count"] == 1


async def test_declared_headers_are_staged_and_sent_as_confirmed(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task = await turn(db_session, app)
    price = {"system": "stock", "operation_id": "setPrice", "body": {"price": 10}, "note": NOTE}
    missing, unknown, staged = await stage(
        client,
        app,
        task,
        user,
        price,
        {**price, "headers": {"If-Match": "12", "X-Debug": "1"}},
        {**price, "headers": {"if-match": "12"}},
    )
    assert "headers.If-Match: required" in missing["invalid"]
    assert "headers.X-Debug: unknown parameter" in unknown["invalid"]
    assert staged["status"] == "pending_confirmation", staged
    await release(app, task)
    card = (await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))).one()
    detail = card_parts(card.payload["card"])[1]["elements"][0]["text"]["content"]
    assert 'If-Match = "12"' in detail
    state = await batch(db_session)
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"
    assert fake.matched == ["12"]  # type: ignore[attr-defined]


def _as_click(event: InboundEvent, *, requester: str = "human", form: bool = False) -> None:
    """把这一轮的入站改成回复按钮点出来的消息（或表单提交），点击人是 human。"""
    value: dict[str, Any] = (
        {"action": "form", "requester": requester, "title": "补全", "labels": {"a": "金额"}}
        if form
        else {"action": "reply", "text": "提交收款", "requester": requester}
    )
    event.payload = {
        **event.payload,
        "raw": {
            "header": {
                "event_type": "card.action.trigger",
                "app_id": "cli_test",
                "tenant_key": "tenant-test",
            },
            "event": {
                "operator": {"user_id": "human", "open_id": "ou_human"},
                "context": {"open_chat_id": event.chat_id, "open_message_id": "om_prev"},
                "action": {"value": value, "form_value": {"a": "100"} if form else None},
            },
        },
    }


@pytest.mark.parametrize("form", [False, True])
async def test_asker_click_in_group_can_stage_writes(client, app, db_session, fake, form) -> None:
    _, user, task = await turn(db_session, app, "group")
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    assert event is not None
    _as_click(event, form=form)
    await db_session.commit()
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["status"] == "pending_confirmation"


async def test_click_for_someone_else_stages_nothing(client, app, db_session, fake) -> None:
    _, user, task = await turn(db_session, app, "group")
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    assert event is not None
    _as_click(event, requester="someone-else")
    await db_session.commit()
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["error"] == "confirmation_unavailable"


async def _scheduled_run(db_session: AsyncSession, bot: Any, user: Any) -> Task:
    run = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="cron_run",
            user_id=user.id,
            payload={"config": {}},
            dedupe_key=f"cron:{uuid.uuid4()}",
        ),
    )
    assert run is not None
    run.status = "running"
    await db_session.commit()
    return run


async def test_scheduled_run_writes_wait_for_the_runner_on_a_card(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, _ = await turn(db_session, app)
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    run = await _scheduled_run(db_session, bot, user)
    (out,) = await stage(client, app, run, user, draft("SKU-1"))
    assert out["status"] == "pending_confirmation" and out["hint"] == confirm.SCHEDULED_HINT
    assert posts(fake) == []
    async with app.state.session_factory() as session:
        assert await confirm.release(
            session,
            app.state.cipher,
            bot_id=bot.id,
            task_id=run.id,
            send=True,
            ttl=confirm.scheduled_ttl(utcnow() + timedelta(hours=6), utcnow()),
        )
        await session.commit()
    state = await batch(db_session)
    assert state.expires_at is not None
    assert timedelta(hours=5) < state.expires_at - utcnow() <= timedelta(hours=6)
    card = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert card is not None and card.target == {"chat_id": "oc_private"}
    run.status = "succeeded"
    await db_session.commit()
    pressed = await press(db_session, bot, run, state.id)
    await run_click(db_session, db_engine, pressed)
    assert await outcomes(db_session) == [
        ("createDraft", "proposed"),
        ("createDraft", "confirmed_ok"),
    ]
    assert "已完成" in str(
        (
            await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
        ).payload
    )
    assert await resumed(db_session) == []


async def test_scheduled_run_without_a_private_chat_stages_nothing(
    client, app, db_session, fake
) -> None:
    bot, user, _ = await turn(db_session, app)
    run = await _scheduled_run(db_session, bot, user)
    (out,) = await stage(client, app, run, user, draft("SKU-1"))
    assert out["error"] == "confirmation_unavailable"


def test_scheduled_card_lasts_until_the_next_run_within_bounds() -> None:
    now = utcnow()
    assert confirm.scheduled_ttl(now + timedelta(minutes=5), now) == confirm.TTL
    assert confirm.scheduled_ttl(now + timedelta(days=7), now) == confirm.SCHEDULED_TTL_MAX
    assert confirm.scheduled_ttl(None, now) == confirm.SCHEDULED_TTL_MAX


async def _work_turn(db_session: AsyncSession, task: Task, user: Any) -> Task:
    """把这一轮改成平台交接的任务回合：消息是平台合成的，以 `user` 的身份做。"""
    task.payload = {**(task.payload or {}), "work_task_id": 1, "work_trigger": "comment"}
    task.user_id = user.id
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    assert event is not None
    event.payload = {k: v for k, v in event.payload.items() if k != "raw"}
    await db_session.commit()
    return task


async def test_work_turn_in_a_task_group_sends_the_card_there_for_its_person(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task = await turn(db_session, app, "group")
    task = await _work_turn(db_session, task, user)
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["status"] == "pending_confirmation" and out["hint"] == confirm.WORK_HINT
    async with app.state.session_factory() as session:
        assert await confirm.awaiting(session, task.id) == user.id
    assert await release(app, task)
    card = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert card is not None and card.target == {"chat_id": "oc_group"}
    async with app.state.session_factory() as session:
        assert await confirm.awaiting(session, task.id) is None
    state = await batch(db_session)
    stranger = await press(
        db_session, bot, task, state.id, chat_type="group", user_id="other", open_id="ou_other"
    )
    assert await run_click(db_session, db_engine, stranger) == "ignored"
    assert posts(fake) == []
    mine = await press(db_session, bot, task, state.id, chat_type="group")
    assert await run_click(db_session, db_engine, mine) == "systems_write_done"
    assert posts(fake) == ["/api/stock/documents"]
    (follow,) = await resumed(db_session)
    assert follow.payload["work_task_id"] == 1 and follow.user_id == user.id


async def test_work_turn_without_a_group_sends_the_card_to_its_persons_private_chat(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task = await turn(db_session, app)
    task = await _work_turn(db_session, task, user)
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    # 没和这位员工私聊过：卡片没处可发，不暂存。
    assert out["error"] == "confirmation_unavailable"
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    await db_session.commit()
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["status"] == "pending_confirmation"
    assert await release(app, task)
    card = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert card is not None and card.target == {"chat_id": "oc_private"}
    state = await batch(db_session)
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"


async def test_work_turn_run_as_someone_else_or_discussing_stages_nothing(
    client, app, db_session, fake
) -> None:
    _, user, task = await turn(db_session, app, "group")
    task = await _work_turn(db_session, task, user)
    task.payload = {**task.payload, "work_mode": "discussion"}
    await db_session.commit()
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["error"] == "confirmation_unavailable"
    async with app.state.session_factory() as session:
        origin = await session.get(Task, task.id)
        assert origin is not None
        origin.payload = {k: v for k, v in origin.payload.items() if k != "work_mode"}
        assert await confirm.work_origin(session, origin, uuid.uuid4()) is None


def approving(fake: FakeBusinessSystem, *, risk: str = "write") -> None:
    """createDraft declares that the business system has it approved itself and answers 202."""
    fake.spec["paths"]["/api/stock/documents"]["post"]["x-agent"] = {  # type: ignore[index]
        "risk": risk,
        "approval": "system",
    }
    fake.routes[("POST", "/api/stock/documents")] = lambda request: httpx.Response(
        202, json={"code": 0, "data": {"changeNo": "C1", "status": "pending"}}
    )


async def trust(db_session: AsyncSession) -> None:
    system = await db_session.get(BusinessSystem, "stock")
    assert system is not None
    system.own_approval = True
    await db_session.commit()


async def test_a_write_the_system_approves_itself_is_sent_without_a_card(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, fake: FakeBusinessSystem
) -> None:
    approving(fake)
    _, user, task = await turn(db_session, app)
    await trust(db_session)
    auth = bearer(app, task, user)
    detail = await call(
        client, auth, "systems_describe", {"system": "stock", "operation_id": "createDraft"}
    )
    assert "业务系统自己审批" in detail["call"]["message"] and "batch" not in detail["call"]
    found = await call(client, auth, "systems_search", {"query": "createDraft"})
    assert "由业务系统审批" in found["items"][0]["operation"]
    [sent] = await stage(client, app, task, user, draft("SKU-9"))
    assert sent["status"] == 202 and sent["data"]["data"]["changeNo"] == "C1"
    assert "还没有执行" in sent["message"]
    assert not await db_session.scalar(select(InteractionState.id))
    row = await db_session.scalar(select(SystemCall).order_by(SystemCall.id.desc()))
    assert row is not None and row.outcome == "system_approval_ok" and row.status_code == 202


async def test_the_declaration_alone_does_not_skip_the_card(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, fake: FakeBusinessSystem
) -> None:
    approving(fake)
    _, user, task = await turn(db_session, app)
    [staged] = await stage(client, app, task, user, draft("SKU-9"))
    assert staged["status"] == "pending_confirmation"
    assert not [r for r in fake.requests if r.method == "POST"]


@pytest.mark.parametrize("risk", ["destructive", "financial"])
async def test_riskier_writes_keep_the_card_even_if_the_system_approves(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,
    risk: str,
) -> None:
    approving(fake, risk=risk)
    _, user, task = await turn(db_session, app)
    await trust(db_session)
    [staged] = await stage(client, app, task, user, draft("SKU-9"))
    assert staged["status"] == "pending_confirmation"
    assert not [r for r in fake.requests if r.method == "POST"]


async def test_system_approval_keeps_the_write_grant_and_the_asker(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, fake: FakeBusinessSystem
) -> None:
    approving(fake)
    bot, user, task = await turn(db_session, app, write=False)
    await trust(db_session)
    [denied] = await stage(client, app, task, user, draft("SKU-9"))
    assert denied["error"] == "write_not_allowed"
    grant = await db_session.get(BotSystemGrant, (bot.id, "stock"))
    assert grant is not None
    grant.allow_write = True
    # A collaboration turn has no asker: no card there, so no write without one either.
    task.payload = {**task.payload, "collaboration_id": "c1"}
    await db_session.commit()
    [refused] = await stage(client, app, task, user, draft("SKU-9"))
    assert refused["error"] == "confirmation_unavailable"
    assert not [r for r in fake.requests if r.method == "POST"]
