"""任务里写测试系统：直接执行、记进任务经过；仍要确认的，需求负责人和技术负责人也能点。"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    Bot,
    BotSystemGrant,
    BusinessSystem,
    InboundEvent,
    InteractionState,
    OutboxItem,
    SystemCall,
    User,
    UserReached,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.systems_catalog import batch as systems_batch
from coreman.core.systems_catalog import confirm, proxy, work_writes
from coreman.core.timeutils import utcnow
from coreman.core.wecom.messages import InboundMessage, Sender
from coreman.core.work_tasks import progress, service, trial_env
from coreman.runtime.gateway_feishu import reply_buttons
from coreman.runtime.worker.chat import work
from tests.api import test_systems_write_confirm as single
from tests.api.test_systems_batch_writes import lines, run_all, state_of, submit
from tests.api.test_systems_batch_writes import release as release_batch
from tests.api.test_systems_batch_writes import row as line
from tests.api.test_systems_catalog import bearer, call
from tests.api.test_systems_work_writes import _card, _person, _text, _work
from tests.api.test_systems_write_confirm import (
    NOTE,
    batch,
    draft,
    outcomes,
    posts,
    press,
    release,
    resumed,
    run_click,
    stage,
    turn,
)

fake = single.fake
CANCEL = {
    "system": "stock",
    "operation_id": "cancelDocument",
    "path_params": {"id": "D1"},
    "body": {"reason": "测试完了"},
    "note": {"title": "作废测试单据", "target": "单据 D1"},
}
REFUND = {"system": "stock", "operation_id": "refundSupplier", "note": NOTE}


@pytest.fixture(autouse=True)
def storage(app: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    app.state.settings = app.state.settings.model_copy(
        update={"object_storage_root": str(tmp_path)}
    )
    monkeypatch.setattr(proxy, "get_settings", lambda: app.state.settings)
    monkeypatch.setattr(systems_batch, "get_settings", lambda: app.state.settings)


async def _env(db_session: AsyncSession, environment: str = "test", **extra: Any) -> None:
    system = await db_session.get(BusinessSystem, "stock")
    assert system is not None
    system.environment = environment
    for key, value in extra.items():
        setattr(system, key, value)
    await db_session.commit()


async def _notes(db_session: AsyncSession, row: WorkTask) -> list[WorkTaskEvent]:
    found = await db_session.scalars(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == work_writes.TEST_WRITE)
        .order_by(WorkTaskEvent.id)
        .execution_options(populate_existing=True)
    )
    return list(found)


async def _states(db_session: AsyncSession) -> int:
    return len((await db_session.scalars(select(InteractionState))).all())


# ---- 直接执行 ----------------------------------------------------------------------------


async def test_a_work_task_writes_a_test_system_at_once_and_notes_it(
    client, app, db_session, fake
) -> None:
    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    first, second, gone = await stage(
        client, app, task, user, draft("SKU-1"), draft("SKU-2"), CANCEL
    )
    assert first["ok"] and second["ok"] and gone["ok"]
    assert "不用人确认" in first["note"] and "待确认" not in json.dumps(first, ensure_ascii=False)
    assert len(posts(fake)) == 3 and await _states(db_session) == 0
    assert [outcome for _, outcome in await outcomes(db_session)] == ["work_test_ok"] * 3
    calls = (await db_session.scalars(select(SystemCall))).all()
    assert {c.user_id for c in calls} == {user.id}
    # 一轮一个系统一条，写清做了什么、返回的编号。
    (event,) = await _notes(db_session, row)
    assert "库存" in event.human_text and "3 项" in event.human_text
    assert "建一张草稿单" in event.human_text
    detail = event.agent_detail
    assert detail["count"] == 3 and detail["failed"] == 0 and event.chat_task_id == task.id
    assert "单据 D1" in detail["text"] and "id=D1" in detail["text"]
    # 没有东西要等：这一轮收尾不发卡。
    assert not await release(app, task)
    assert await confirm.awaiting(db_session, task.id) is None


async def test_the_member_still_needs_his_own_permission(client, app, db_session, fake) -> None:
    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    fake.permissions = ["stock:doc:read"]
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["error"] == "permission_denied"
    assert posts(fake) == [] and await _notes(db_session, row) == []


async def test_a_bot_without_the_write_grant_is_still_refused(
    client, app, db_session, fake
) -> None:
    bot, _, user, task, _, _ = await _work(db_session, app)
    await _env(db_session)
    grant = await db_session.get(BotSystemGrant, (bot.id, "stock"))
    assert grant is not None
    grant.allow_write = False
    await db_session.commit()
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["error"] == "write_not_allowed" and posts(fake) == []


@pytest.mark.parametrize(
    ("environment", "extra", "write"),
    [
        ("sand", {}, draft("SKU-1")),
        ("production", {}, draft("SKU-1")),
        ("test", {"test_write_confirm": True}, draft("SKU-1")),
        ("test", {"test_write_confirm": True}, CANCEL),
        ("test", {}, REFUND),
    ],
)
async def test_the_rest_still_waits_for_a_card(
    client, app, db_session, fake, environment, extra, write
) -> None:
    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session, environment, **extra)
    (out,) = await stage(client, app, task, user, write)
    assert out["status"] == "pending_confirmation"
    assert posts(fake) == [] and await _notes(db_session, row) == []


@pytest.mark.parametrize("chat_type", ["single", "group"])
async def test_outside_a_task_a_test_system_still_asks(
    client, app, db_session, fake, chat_type
) -> None:
    _, user, task = await turn(db_session, app, chat_type)
    await _env(db_session)
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["status"] == "pending_confirmation" and posts(fake) == []


@pytest.mark.parametrize("change", ["untracked", "closed", "borrowed"])
async def test_a_turn_that_is_not_really_doing_the_task_still_asks(
    client, app, db_session, fake, change
) -> None:
    """群里顺口一问的小事、已经结束的任务、靠一句补充当上代表人的：都不直接写。"""
    bot, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    who = user
    if change == "untracked":
        row.tracked = False
    elif change == "closed":
        row.status = "done"
    else:
        who = await _person(db_session, "bob", "bob")
        row.principal_user_id, task.user_id = who.id, who.id
        db_session.add(
            WorkTaskEvent(
                work_task_id=row.id,
                kind="comment",
                actor_type="human",
                actor_id=str(who.id),
                agent_detail={"borrowed_by": str(who.id)},
            )
        )
    await db_session.commit()
    (out,) = await stage(client, app, task, who, draft("SKU-1"))
    assert posts(fake) == []
    assert out.get("status") == "pending_confirmation" or out["error"] == "confirmation_unavailable"


async def test_a_failed_write_is_noted_as_failed(client, app, db_session, fake) -> None:
    import httpx

    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    fake.routes[("POST", "/api/stock/documents")] = lambda request: httpx.Response(
        422, json={"message": "sku rejected"}
    )
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["status"] == 422
    (event,) = await _notes(db_session, row)
    assert "1 项没有成功" in event.human_text and "没有成功" in event.agent_detail["text"]


async def test_a_gateway_error_is_noted_as_unknown(client, app, db_session, fake) -> None:
    import httpx

    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    fake.routes[("POST", "/api/stock/documents")] = lambda request: httpx.Response(
        504, html="<h1>gateway</h1>"
    )
    await stage(client, app, task, user, draft("SKU-1"))
    (event,) = await _notes(db_session, row)
    assert "结果未知，可能已经生效" in event.agent_detail["text"]


async def test_the_catalog_says_which_writes_run_at_once(client, app, db_session, fake) -> None:
    _, _, user, task, _, _ = await _work(db_session, app)
    await _env(db_session)
    auth = bearer(app, task, user)
    listed = await call(client, auth, "systems_browse", {"system": "stock"})
    assert "不发确认卡" in listed["call_rules"] and "financial 仍要" in listed["call_rules"]
    found = await call(client, auth, "systems_browse", {"system": "stock", "module": "documents"})
    ops = {str(o).split()[0]: str(o) for o in found["operations"]}
    assert "测试系统，直接执行" in ops["createDraft"] and "需确认" not in ops["createDraft"]
    money = await call(client, auth, "systems_browse", {"system": "stock", "module": "reports"})
    assert "需确认" in next(str(o) for o in money["operations"] if "refundSupplier" in str(o))
    shown = await call(
        client, auth, "systems_describe", {"system": "stock", "operation_id": "createDraft"}
    )
    assert "不发确认卡" in shown["call"]["message"]
    await _env(db_session, test_write_confirm=True)
    listed = await call(client, auth, "systems_browse", {"system": "stock"})
    assert "提问人在确认卡上确认" in listed["call_rules"]


async def test_a_paused_task_does_not_write_at_once(client, app, db_session, fake) -> None:
    """有人暂停了：手上这一轮还在跑，但没人确认的写操作不再直接做，照旧发卡问他。"""
    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    row.status, row.waiting_on = "waiting", {"kind": "paused", "human_text": "alice暂停了"}
    await db_session.commit()
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out.get("status") == "pending_confirmation", out
    assert posts(fake) == [] and await _notes(db_session, row) == []


async def _items(db_session: AsyncSession, row: WorkTask) -> list[dict[str, Any]]:
    return [one for event in await _notes(db_session, row) for one in event.agent_detail["items"]]


async def test_only_what_it_created_counts_as_its_own(client, app, db_session, fake) -> None:
    """只有新建、而且返回了新编号的才算自己建的：改别人的、作废别人的、没成功的都不算。"""
    import httpx

    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    replies = iter(
        [
            httpx.Response(200, json={"code": 0, "data": {"id": "D7", "code": "SO-1"}}),
            httpx.Response(422, json={"id": "D8"}),
            # 按已有的编号改了一条：返回的编号是请求里带去的。
            httpx.Response(200, json={"code": 0, "data": {"id": 5, "code": "SKU-3"}}),
            httpx.Response(200, json={"code": 0, "message": "ok"}),
        ]
    )
    fake.routes[("POST", "/api/stock/documents")] = lambda request: next(replies)
    sent = [draft(f"SKU-{n}") for n in range(1, 5)]
    made, *_ = await stage(client, app, task, user, *sent, CANCEL)
    assert "created" in made["note"]
    first, failed, changed, bare, cancelled = await _items(db_session, row)
    assert first["ids"] == ["D7", "SO-1"] and "id=D7，code=SO-1" in work_writes.line_of(first)
    for one in (failed, changed, bare, cancelled):
        assert not one.get("ids"), one
    # 外层的状态码不是编号。
    assert bare["made"] == ""
    own = await trial_env.made(db_session, row)
    assert "id=D7" in own and own.count("\n") == 1 and "D1" not in own


# ---- 整批 --------------------------------------------------------------------------------


async def test_a_batch_on_a_test_system_runs_without_a_card(
    client, app, db_session, db_engine, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(systems_batch, "TRIAL_OVER", 2)
    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    out = await submit(client, app, task, user, lines(line("SKU-1"), line("SKU-2"), line("SKU-3")))
    assert out["status"] == "queued" and out["count"] == 3 and "不用人确认" in out["hint"]
    again = await submit(client, app, task, user, lines(line("SKU-9")))
    assert again["error"] == "batch_exists" and "交回你" in again["message"]
    # 这一轮收尾：任务停在等平台执行，不算在等人。
    async with app.state.session_factory() as session:
        fresh = await session.get(WorkTask, row.id)
        who = await confirm.awaiting(session, task.id)
        assert who == user.id
        said = await work._wait_for_write_card(session, fresh, who, task.bot_id, "", task.id)
        assert "确认" not in said and fresh.waiting_on["kind"] == service.WRITING
        assert "user_id" not in fresh.waiting_on
        assert "平台在测试系统里执行" in str(await work.state_line(session, fresh))
        await session.commit()
    assert not await release_batch(app, task)
    assert await db_session.scalar(select(OutboxItem)) is None
    assert await run_all(db_session, db_engine) == 1
    assert len(posts(fake)) == 3
    assert {o for _, o in await outcomes(db_session)} == {"batch_proposed", "work_test_ok"}
    (follow,) = await resumed(db_session)
    told = follow.payload[confirm.RESULT_KEY]
    assert "没有请人确认" in told and "用户已确认" not in told and "成功 3" in told
    assert follow.payload["work_task_id"] == row.id and follow.user_id == user.id
    (event,) = await _notes(db_session, row)
    assert event.agent_detail["count"] == 3 and "批量建草稿单" in event.human_text
    assert await db_session.scalar(select(OutboxItem)) is None


async def test_a_batch_that_keeps_failing_stops_and_comes_back(
    client, app, db_session, db_engine, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    monkeypatch.setattr(systems_batch, "FAIL_STREAK", 2)
    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    fake.routes[("POST", "/api/stock/documents")] = lambda request: httpx.Response(
        422, json={"message": "sku rejected"}
    )
    rows = lines(*(line(f"SKU-{n}") for n in range(4)))
    assert (await submit(client, app, task, user, rows))["status"] == "queued"
    await release_batch(app, task)
    await run_all(db_session, db_engine)
    assert len(posts(fake)) == 2
    (follow,) = await resumed(db_session)
    told = follow.payload[confirm.RESULT_KEY]
    assert "连续 2 项没有成功" in told and "未执行 2" in told and "先告诉用户" not in told
    assert (await _notes(db_session, row))[0].agent_detail["failed"] == 2


async def test_a_batch_of_new_documents_asks_for_their_numbers(
    client, app, db_session, db_engine, fake
) -> None:
    """整批的经过只记几项、没有编号：不算创建记录，请它自己用 created 记下来。"""
    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    await submit(client, app, task, user, lines(line("SKU-1"), line("SKU-2")))
    await release_batch(app, task)
    await run_all(db_session, db_engine)
    (follow,) = await resumed(db_session)
    assert "created" in follow.payload[confirm.RESULT_KEY]
    assert await trial_env.made(db_session, row) == ""


@pytest.mark.parametrize("change", ["environment", "closed", "paused", "marked"])
async def test_a_batch_checks_again_before_it_runs(
    client, app, db_session, db_engine, fake, change
) -> None:
    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    await submit(client, app, task, user, lines(line("SKU-1")))
    await release_batch(app, task)
    if change == "environment":
        await _env(db_session, "production")
    elif change == "marked":
        await _env(db_session, test_write_confirm=True)
    elif change == "paused":
        row.status, row.waiting_on = "waiting", {"kind": "paused", "human_text": "alice暂停了"}
        await db_session.commit()
    else:
        row.status = "cancelled"
        await db_session.commit()
    await run_all(db_session, db_engine)
    assert posts(fake) == [] and await _notes(db_session, row) == []


async def test_a_failed_turn_runs_no_batch(client, app, db_session, db_engine, fake) -> None:
    _, _, user, task, _, _ = await _work(db_session, app)
    await _env(db_session)
    await submit(client, app, task, user, lines(line("SKU-1")))
    assert not await release_batch(app, task, send=False)
    assert await run_all(db_session, db_engine) == 0 and posts(fake) == []


async def test_a_batch_that_never_started_is_handed_back(client, app, db_session, fake) -> None:
    from datetime import timedelta

    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    await submit(client, app, task, user, lines(line("SKU-1")))
    row.status = "waiting"
    row.waiting_on = {"kind": service.WRITING, "human_text": "执行中", "write_card": True}
    state = await state_of(db_session)
    state.expires_at = utcnow() - timedelta(minutes=1)
    await db_session.commit()
    async with app.state.session_factory() as session:
        await confirm.sweep(session, utcnow())
        await session.commit()
    (follow,) = await resumed(db_session)
    told = follow.payload[confirm.RESULT_KEY]
    assert "没有执行" in told and "重新提交" in told and "确认卡" not in told
    assert "没收到" not in str([e.human_text for e in await _all(db_session, row)])


async def test_a_dropped_batch_does_not_end_the_wait_for_someone_elses_card(
    client, app, db_session, fake
) -> None:
    """任务现在等的是另一轮发给人的确认卡：没开跑的那一批作废就行，不能把等他确认改没了。"""
    from datetime import timedelta

    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    await submit(client, app, task, user, lines(line("SKU-1")))
    waiting = {"kind": "human", "human_text": "等Reader在确认卡上确认", "write_card": True}
    row.status, row.waiting_on = "waiting", waiting
    (await state_of(db_session)).expires_at = utcnow() - timedelta(minutes=1)
    await db_session.commit()
    async with app.state.session_factory() as session:
        await confirm.sweep(session, utcnow())
        await session.commit()
    await db_session.refresh(row)
    assert row.waiting_on == waiting and await resumed(db_session) == []


async def _all(db_session: AsyncSession, row: WorkTask) -> list[WorkTaskEvent]:
    found = await db_session.scalars(
        select(WorkTaskEvent).where(WorkTaskEvent.work_task_id == row.id).order_by(WorkTaskEvent.id)
    )
    return list(found)


# ---- 需求负责人、技术负责人替他点 ----------------------------------------------------------


async def _owned(db_session: AsyncSession, app: Any, **kwargs: Any) -> tuple[Any, ...]:
    """需求负责人 alice、技术负责人 carol，都不是这一轮以其身份做事的 Reader；都在群里。"""
    found = await _work(db_session, app, **kwargs)
    _, lead, _, _, root, _ = found
    alice = await _person(db_session, "alice", "alice")
    carol = await _person(db_session, "carol", "carol")
    root.owners = {
        "requirement": {"id": str(alice.id), "name": "alice"},
        "tech": {"id": str(carol.id), "name": "carol"},
    }
    for name in ("alice", "carol"):
        db_session.add(
            InboundEvent(
                bot_id=lead.id,
                platform="feishu",
                platform_msg_id=f"m-{name}",
                kind="message",
                chat_type="group",
                chat_id="oc_group",
                sender_platform_user_id=name,
                sender_open_id=f"ou_{name}",
                reply_context={},
                payload={},
            )
        )
    await db_session.commit()
    return (*found, alice, carol)


@pytest.mark.parametrize("who", ["alice", "carol"])
async def test_a_decider_confirms_a_test_write_that_still_runs_as_him(
    client, app, db_session, db_engine, fake, who
) -> None:
    bot, lead, user, task, _, row, _, _ = await _owned(db_session, app)
    await _env(db_session)
    # 他和执行员工私聊过：本来会私聊发给他一个人，别人看不到。
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    await db_session.commit()
    (out,) = await stage(client, app, task, user, REFUND)
    assert out["status"] == "pending_confirmation"
    await release(app, task)
    card = await _card(db_session)
    assert card.bot_id == lead.id and card.target == {"chat_id": "oc_group"}
    text = _text(card)
    assert "技术负责人都能确认" in text and "以Reader的身份执行" in text
    assert "只有本人能确认" not in text
    for one in ("ou_human_at_lead", "ou_alice", "ou_carol"):
        assert f"<at id={one}></at>" in text
    state = await batch(db_session)
    helper = await db_session.scalar(select(User).where(User.login_name == who))
    assert helper is not None
    (full,) = await work_writes.full_text(db_session, app.state.cipher, row, helper, utcnow())
    assert "/api/stock/refunds" in full["text"]

    pressed = await press(
        db_session, lead, task, state.id, chat_type="group", user_id=who, open_id=f"ou_{who}"
    )
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"
    calls = (await db_session.scalars(select(SystemCall))).all()
    assert {(c.user_id, c.bot_id) for c in calls} == {(user.id, bot.id)}
    (follow,) = await resumed(db_session)
    assert follow.user_id == user.id
    assert f"{who}替Reader确认的" in follow.payload[confirm.RESULT_KEY]
    assert (await _all(db_session, row))[-1].human_text.startswith(f"{who}替Reader确认了")


async def test_the_toast_counts_the_deciders(client, app, db_session, fake) -> None:
    _, lead, user, task, _, _, _, _ = await _owned(db_session, app)
    await _person(db_session, "dave", "dave")
    await _env(db_session)
    await stage(client, app, task, user, REFUND)
    await release(app, task)
    state = await batch(db_session)

    async def clicked(pid: str) -> bool | None:
        message = InboundMessage(
            platform="feishu",
            bot_id=lead.id,
            kind="card_action",
            chat_type="group",
            chat_id="oc_group",
            sender=Sender(platform_user_id=pid),
            message_id="c",
            card_action={
                "task_id": f"personal:{task.id}",
                "event_key": confirm.CARD_EVENT,
                "level": f"confirm:{state.id}",
            },
        )
        return await reply_buttons._initiator_clicked(db_session, lead.id, message)

    assert [await clicked(p) for p in ("human", "alice", "carol", "dave")] == [
        True,
        True,
        True,
        False,
    ]


@pytest.mark.parametrize("environment", ["sand", "production"])
async def test_only_he_confirms_writes_outside_the_test_environment(
    client, app, db_session, db_engine, fake, environment
) -> None:
    _, lead, user, task, _, row, alice, _ = await _owned(db_session, app)
    await _env(db_session, environment)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    text = _text(await _card(db_session))
    assert "只有本人能确认" in text and "ou_alice" not in text
    assert await work_writes.full_text(db_session, app.state.cipher, row, alice, utcnow()) == []
    state = await batch(db_session)
    pressed = await press(
        db_session, lead, task, state.id, chat_type="group", user_id="alice", open_id="ou_alice"
    )
    assert await run_click(db_session, db_engine, pressed) == "ignored" and posts(fake) == []


async def test_a_system_that_left_the_test_environment_is_his_alone(
    client, app, db_session, db_engine, fake
) -> None:
    _, lead, user, task, _, _, _, _ = await _owned(db_session, app)
    await _env(db_session, test_write_confirm=True)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    state = await batch(db_session)
    await _env(db_session, "production")
    pressed = await press(
        db_session, lead, task, state.id, chat_type="group", user_id="alice", open_id="ou_alice"
    )
    assert await run_click(db_session, db_engine, pressed) == "ignored" and posts(fake) == []


async def test_a_bystander_confirms_nothing(client, app, db_session, db_engine, fake) -> None:
    _, lead, user, task, _, _, _, _ = await _owned(db_session, app)
    await _person(db_session, "dave", "dave")
    await _env(db_session)
    await stage(client, app, task, user, REFUND)
    await release(app, task)
    state = await batch(db_session)
    pressed = await press(
        db_session, lead, task, state.id, chat_type="group", user_id="dave", open_id="ou_dave"
    )
    assert await run_click(db_session, db_engine, pressed) == "ignored" and posts(fake) == []


async def test_a_decider_confirms_a_batch_that_still_runs_as_him(
    client, app, db_session, db_engine, fake
) -> None:
    _, lead, user, task, _, _, _, _ = await _owned(db_session, app)
    await _env(db_session, test_write_confirm=True)
    out = await submit(client, app, task, user, lines(line("SKU-1"), line("SKU-2")))
    assert out["status"] == "pending_confirmation"
    await release_batch(app, task)
    assert "技术负责人都能确认" in _text(await _card(db_session))
    state = await state_of(db_session)
    pressed = await press(
        db_session, lead, task, state.id, chat_type="group", user_id="carol", open_id="ou_carol"
    )
    action = {**pressed.payload["card_action"], "event_key": systems_batch.CARD_EVENT}
    pressed.payload = {**pressed.payload, "card_action": action}
    event = await db_session.get(InboundEvent, pressed.inbound_event_id)
    assert event is not None
    raw = json.loads(json.dumps(event.payload))
    raw["raw"]["event"]["action"]["value"] = action
    event.payload = raw
    await db_session.commit()
    assert await run_click(db_session, db_engine, pressed) == "systems_batch_started"
    assert (await state_of(db_session)).state["user_id"] == str(user.id)
    await run_all(db_session, db_engine)
    calls = await db_session.scalars(select(SystemCall).where(SystemCall.outcome == "confirmed_ok"))
    assert {c.user_id for c in calls} == {user.id}
    (follow,) = await resumed(db_session)
    assert "carol替Reader确认的" in follow.payload[confirm.RESULT_KEY]


# ---- 没有授权时说清找谁 ----------------------------------------------------------------------


async def test_a_missing_grant_says_who_opens_it(client, app, db_session, fake) -> None:
    bot, _, user, task, _, _ = await _work(db_session, app)
    await _env(db_session)
    grant = await db_session.get(BotSystemGrant, (bot.id, "stock"))
    assert grant is not None
    grant.allow_write = False
    await db_session.commit()
    (write, unknown) = await stage(
        client, app, task, user, draft("SKU-1"), {**draft("SKU-1"), "system": "billing"}
    )
    assert write["error"] == "write_not_allowed" and "允许写入" in write["message"]
    assert unknown["error"] == "system_not_available"
    for out in (write, unknown):
        text = out["message"]
        assert "管理员" in text and "系统权限" in text and "report_stuck" in text
        assert "不要" in text and "造数据" in text


def test_the_public_catalog_does_not_send_callers_to_the_task_tools() -> None:
    from types import SimpleNamespace

    from coreman.core.systems_catalog import context

    outside = SimpleNamespace(anonymous=True, own_agent=False)
    assert "report_stuck" not in context.no_system(outside, "billing")["message"]  # type: ignore[arg-type]


# ---- 换人、暂停、借用身份 --------------------------------------------------------------------


async def _texts(db_session: AsyncSession, row: WorkTask) -> str:
    return "\n".join(str(event.human_text) for event in await _all(db_session, row))


async def _new_hands(db_session: AsyncSession, row: WorkTask, who: str) -> None:
    """这件事换了人负责：另一位 AI 员工，或一位同事。"""
    bot = await db_session.get(Bot, row.assignee_bot_id)
    assert bot is not None
    if who == "bot":
        other = Bot(
            bot_key="other",
            platform="feishu",
            name="小王",
            created_by=bot.created_by,
            model="vllm/test",
            working_dir="/o",
            credentials_enc=bot.credentials_enc,
        )
        db_session.add(other)
        await db_session.flush()
        row.assignee_bot_id = other.id
    else:
        carol = await _person(db_session, "carol", "carol")
        row.assignee_bot_id, row.assignee_user_id = None, carol.id
    row.status, row.waiting_on = "todo", None
    await db_session.commit()


@pytest.mark.parametrize("who", ["bot", "human"])
async def test_a_batch_stops_once_someone_else_has_the_task(
    client, app, db_session, db_engine, fake, who
) -> None:
    """换了人负责：没跑完的不再以原来那个人的身份写，接手的人看得到停在哪。"""
    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    await submit(client, app, task, user, lines(line("SKU-1"), line("SKU-2")))
    await release_batch(app, task)
    await _new_hands(db_session, row, who)
    await run_all(db_session, db_engine)
    assert posts(fake) == []
    said = await _texts(db_session, row)
    assert "换人负责" in said and "批量建草稿单" in said and "2 项没有执行" in said
    # 原来那位员工已经不管这件事：不再叫它。
    assert await resumed(db_session) == []
    told = [
        str(item.payload)
        for item in await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))
        if item.target.get("user_id") == "carol"
    ]
    assert len(told) == (who == "human") and all("换人负责" in one for one in told)


async def test_a_batch_stops_halfway_when_the_task_changes_hands(
    client, app, db_session, db_engine, fake
) -> None:
    """正在一项项写的时候换了人：写完手上这一项就停，不等这一段跑完。"""
    import httpx
    from sqlalchemy import update

    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    carol = await _person(db_session, "carol", "carol")
    code, carol_id = row.id, carol.id

    async def created(request: httpx.Request) -> httpx.Response:
        async with app.state.session_factory() as session:
            await session.execute(
                update(WorkTask)
                .where(WorkTask.id == code)
                .values(assignee_bot_id=None, assignee_user_id=carol_id, status="todo")
            )
            await session.commit()
        return httpx.Response(200, json={"id": "D9"})

    fake.routes[("POST", "/api/stock/documents")] = created
    await submit(client, app, task, user, lines(*(line(f"SKU-{n}") for n in range(3))))
    await release_batch(app, task)
    await run_all(db_session, db_engine)
    assert len(posts(fake)) == 1 and await resumed(db_session) == []
    said = await _texts(db_session, row)
    assert "做完 1 项" in said and "2 项没有执行" in said
    # 做了的那一项照样记着。
    assert (await _notes(db_session, row))[0].agent_detail["count"] == 1


async def test_a_turn_that_lost_the_task_no_longer_writes_at_once(
    client, app, db_session, fake
) -> None:
    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    await _new_hands(db_session, row, "bot")
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert "ok" not in out and posts(fake) == []


async def test_a_batch_stops_when_the_whole_thing_is_paused(
    client, app, db_session, db_engine, fake
) -> None:
    """暂停记在牵头的那件上：子任务的一批写也停下，写明停在哪，不接着排下一轮。"""
    _, _, user, task, root, row = await _work(db_session, app)
    await _env(db_session)
    await submit(client, app, task, user, lines(line("SKU-1"), line("SKU-2")))
    row.status = "waiting"
    row.waiting_on = {"kind": service.WRITING, "human_text": "正在执行", "write_card": True}
    await release_batch(app, task)
    root.status, root.waiting_on = "waiting", {"kind": "paused", "human_text": "alice暂停了"}
    await db_session.commit()
    assert "测试系统" in await progress.pause_note(db_session, root)
    await run_all(db_session, db_engine)
    assert posts(fake) == [] and await resumed(db_session) == []
    assert "暂停" in await _texts(db_session, row)
    await db_session.refresh(row)
    # 继续以后牵头的看得到它停在哪、怎么接着做。
    assert "2 项没有执行" in row.waiting_on["human_text"]


async def test_pausing_after_the_last_item_starts_no_new_round(
    client, app, db_session, db_engine, fake
) -> None:
    import httpx
    from sqlalchemy import update

    _, _, user, task, root, row = await _work(db_session, app)
    await _env(db_session)
    root_id = root.id

    async def created(request: httpx.Request) -> httpx.Response:
        async with app.state.session_factory() as session:
            await session.execute(
                update(WorkTask)
                .where(WorkTask.id == root_id)
                .values(waiting_on={"kind": "paused", "human_text": "alice暂停了"})
            )
            await session.commit()
        return httpx.Response(200, json={"id": "D9"})

    fake.routes[("POST", "/api/stock/documents")] = created
    await submit(client, app, task, user, lines(line("SKU-1")))
    await release_batch(app, task)
    await run_all(db_session, db_engine)
    assert len(posts(fake)) == 1 and await resumed(db_session) == []
    assert (await _notes(db_session, row))[0].agent_detail["count"] == 1


async def test_a_card_that_waits_for_him_wins_over_a_running_batch(
    client, app, db_session, fake
) -> None:
    """同一轮既有直接执行的一批、又有要人确认的：任务上写在等谁点卡。"""
    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    assert (await submit(client, app, task, user, lines(line("SKU-1"))))["status"] == "queued"
    (out,) = await stage(client, app, task, user, REFUND)
    assert out["status"] == "pending_confirmation"
    async with app.state.session_factory() as session:
        assert await confirm.awaiting_where(session, task.id) != "direct"
        fresh = await session.get(WorkTask, row.id)
        who = await confirm.awaiting(session, task.id)
        said = await work._wait_for_write_card(session, fresh, who, task.bot_id, "", task.id)
    assert said.startswith("等Reader在确认卡上确认")


async def test_a_decider_hint_for_test_systems(client, app, db_session, fake) -> None:
    """整批都是测试系统的，负责人也能点：不能跟员工说只有他能点。"""
    _, _, user, task, _, _ = await _work(db_session, app)
    await _env(db_session, test_write_confirm=True)
    (one,) = await stage(client, app, task, user, draft("SKU-1"))
    many = await submit(client, app, task, user, lines(line("SKU-2")))
    for out in (one, many):
        assert "技术负责人都能点" in out["hint"] and "只有他能点" not in out["hint"]
    await _env(db_session, "production")
    task2 = await _another_turn(db_session, task)
    (one,) = await stage(client, app, task2, user, draft("SKU-1"))
    many = await submit(client, app, task2, user, lines(line("SKU-2")))
    for out in (one, many):
        assert "只有他能点" in out["hint"] and "技术负责人都能点" not in out["hint"]


async def _another_turn(db_session: AsyncSession, task: Any) -> Any:
    from coreman.core.db.models import Task

    fields = ("bot_id", "kind", "user_id", "session_key", "inbound_event_id", "status")
    new = Task(**{key: getattr(task, key) for key in fields}, payload=dict(task.payload))
    task.status = "succeeded"
    await db_session.flush()
    db_session.add(new)
    await db_session.commit()
    return new


async def _lent(db_session: AsyncSession, row: WorkTask, task: Any, name: str = "carol") -> User:
    """调度员拿她的身份派的活（on_behalf_of）：她只答过一个问题。"""
    carol = await _person(db_session, name, name)
    row.principal_user_id, task.user_id = carol.id, carol.id
    db_session.add(
        WorkTaskEvent(
            work_task_id=row.id,
            kind="created",
            actor_type="bot",
            agent_detail={work_writes.LENT: str(carol.id)},
        )
    )
    await db_session.commit()
    return carol


async def test_someone_who_only_answered_a_question_still_confirms(
    client, app, db_session, fake
) -> None:
    _, _, _, task, root, row = await _work(db_session, app)
    await _env(db_session)
    carol = await _lent(db_session, row, task)
    (out,) = await stage(client, app, task, carol, draft("SKU-1"))
    assert out["status"] == "pending_confirmation", out
    assert posts(fake) == []
    # 她本来就能拍板的，照旧直接写。
    root.owners = {"tech": {"id": str(carol.id), "name": "carol"}}
    await db_session.commit()
    (out,) = await stage(client, app, task, carol, draft("SKU-2"))
    assert out["ok"], out


async def test_work_split_from_a_lent_task_still_confirms(client, app, db_session, fake) -> None:
    """再往下拆的子任务跟着用她的身份，一样要她确认。"""
    _, _, _, task, root, row = await _work(db_session, app)
    await _env(db_session)
    carol = await _lent(db_session, row, task)
    child = WorkTask(
        title="建单据",
        status="in_progress",
        source="dispatch",
        assignee_bot_id=row.assignee_bot_id,
        principal_user_id=carol.id,
        parent_id=row.id,
        root_id=root.id,
        tracked=True,
    )
    db_session.add(child)
    await db_session.flush()
    task.payload = {**task.payload, "work_task_id": child.id}
    await db_session.commit()
    (out,) = await stage(client, app, task, carol, draft("SKU-1"))
    assert out["status"] == "pending_confirmation" and posts(fake) == []


async def test_a_batch_that_never_ran_is_told_even_while_waiting_for_approval(
    client, app, db_session, fake
) -> None:
    """在等人批准时提交的一批没开跑进程就没了：照样交回说没有执行，批准卡还在。"""
    from datetime import timedelta

    _, _, user, task, _, row = await _work(db_session, app)
    await _env(db_session)
    await submit(client, app, task, user, lines(line("SKU-1")))
    row.ask = {
        "id": "a1",
        "kind": "approve",
        "holds": True,
        "question": "把旧接口删掉？",
        "action": "把旧接口删掉",
        "to_user_id": str(user.id),
        "options": [],
    }
    service.wait_on_ask(row)
    await db_session.commit()
    before = dict(row.waiting_on)
    state = await state_of(db_session)
    state.expires_at = utcnow() - timedelta(minutes=1)
    await db_session.commit()
    async with app.state.session_factory() as session:
        await confirm.sweep(session, utcnow())
        await session.commit()
    (told,) = await resumed(db_session)
    assert "没有执行" in told.payload[confirm.RESULT_KEY]
    await db_session.refresh(row)
    assert row.ask["id"] == "a1" and row.waiting_on["human_text"] == before["human_text"]
