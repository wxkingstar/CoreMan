"""写操作挡在发出去之前的几道关：待确认太多、内容一张卡放不下、点卡时身份已经不成立、
所有者不在场时带文件、以及确认卡换人代发时跳过发不到他的那位。"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    Bot,
    BusinessSystem,
    InboundEvent,
    InteractionState,
    OutboxItem,
    SystemCall,
    Task,
    User,
    UserReached,
    WorkTask,
)
from coreman.core.systems_catalog import batch as systems_batch
from coreman.core.systems_catalog import confirm, context, member_writes, proxy
from coreman.core.timeutils import utcnow
from tests.api import test_assistant_proxied_writes as unattended
from tests.api import test_systems_catalog_member as own_agent
from tests.api import test_systems_proxy_upload as uploading
from tests.api import test_systems_write_confirm as single
from tests.api.test_systems_batch_writes import lines, run_next, state_of, statuses, submit
from tests.api.test_systems_batch_writes import release as release_batch
from tests.api.test_systems_batch_writes import row as line
from tests.api.test_systems_catalog import bearer, call
from tests.api.test_systems_work_writes import (
    BLIND,
    _borrow,
    _card,
    _fail,
    _person,
    _said,
    _sweep,
    _text,
    _work,
)
from tests.api.test_systems_write_confirm import (
    batch,
    draft,
    posts,
    press,
    release,
    resumed,
    run_click,
    stage,
    turn,
)
from tests.fakes.business_system import FakeBusinessSystem

fake = single.fake
fake_tower = unattended.fake_tower


@pytest.fixture
def storage(app: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    app.state.settings = app.state.settings.model_copy(
        update={"object_storage_root": str(tmp_path)}
    )
    monkeypatch.setattr(proxy, "get_settings", lambda: app.state.settings)
    monkeypatch.setattr(systems_batch, "get_settings", lambda: app.state.settings)


def _card_bytes(card: dict[str, Any]) -> int:
    return len(json.dumps(card, ensure_ascii=False, separators=(",", ":")).encode())


# ---- 待确认太多、一张卡放不下 --------------------------------------------------------------


async def _cards(db_session: AsyncSession) -> list[OutboxItem]:
    found = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "send").order_by(OutboxItem.id)
    )
    return list(found)


@pytest.fixture
def local_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(context, "_own_tokens", {})
    monkeypatch.setattr(context, "_own_perms", {})


def _waiting(
    bot: Bot, user_id: uuid.UUID, *, minutes: int = 30, kind: str = member_writes.KIND
) -> InteractionState:
    return InteractionState(
        bot_id=bot.id,
        kind=kind,
        scope_key=uuid.uuid4().hex,
        status="open",
        state={"user_id": str(user_id)},
        expires_at=utcnow() + timedelta(minutes=minutes),
    )


async def test_a_member_has_at_most_twenty_writes_waiting(
    app, db_session, fake, local_agent
) -> None:
    """本机 Agent 陷入循环时不会给他连发几十张卡。"""
    bot, member, _, access = await own_agent.setup(db_session)
    other = await _person(db_session, "bob", "bob")
    db_session.add_all([_waiting(bot, member.id) for _ in range(19)])
    # 已经过期的、别人的、他在飞书里让 AI 员工做而等着确认的，都不占这个名额。
    db_session.add_all(
        [
            _waiting(bot, member.id, minutes=-1),
            _waiting(bot, other.id),
            _waiting(bot, member.id, kind=confirm.KIND),
        ]
    )
    await db_session.commit()
    async with own_agent.agent(app, access) as client:
        last = await own_agent.call(client, "systems_call", draft("SKU-20"))
        assert last["status"] == "pending_confirmation"
        over = await own_agent.call(client, "systems_call", draft("SKU-21"))
        assert over["error"] == "too_many_pending" and "20 个" in over["message"]
        (card,) = await _cards(db_session)
        assert "SKU-20" in str(card.payload)
        # 处理掉一张就能再提交。
        state = await db_session.get(InteractionState, uuid.UUID(last["confirmation_id"]))
        assert state is not None
        state.status = "cancelled"
        await db_session.commit()
        again = await own_agent.call(client, "systems_call", draft("SKU-21"))
        assert again["status"] == "pending_confirmation"
    assert len(await _cards(db_session)) == 2 and posts(fake) == []
    outcomes = await db_session.scalars(select(SystemCall.outcome).order_by(SystemCall.id))
    assert list(outcomes) == ["proposed", "denied", "proposed"]


async def test_a_members_write_too_long_for_any_card_is_refused(
    app, db_session, fake: FakeBusinessSystem, local_agent
) -> None:
    """路径参数在卡上必须写全：写不下的不发一张飞书会拒收的卡，当场说清楚。"""
    names = [f"part{n}" for n in range(32)]
    path = "/api/stock/bins/" + "/".join("{" + n + "}" for n in names)
    fake.spec["paths"][path] = {  # type: ignore[index]
        "post": {
            "operationId": "moveBin",
            "tags": ["documents"],
            "summary": "移动库位",
            "x-permission": "stock:doc:write",
            "parameters": [
                {"name": n, "in": "path", "required": True, "schema": {"type": "string"}}
                for n in names
            ],
            "responses": {"200": {"description": "OK"}},
        }
    }
    _, _, _, access = await own_agent.setup(db_session)

    def move(value: str) -> dict[str, Any]:
        return {
            "system": "stock",
            "operation_id": "moveBin",
            "path_params": dict.fromkeys(names, value),
            "note": {"title": "移动库位", "target": "一号仓"},
        }

    async with own_agent.agent(app, access) as client:
        # 引号在卡片里要转义两次，最占地方。
        refused = await own_agent.call(client, "systems_call", move('"' * 250))
        assert refused["error"] == "too_large_to_review" and "拆成更小" in refused["message"]
        assert await _cards(db_session) == []
        assert await db_session.scalar(select(InteractionState.id)) is None
        # 同一个操作内容短的照常发卡。
        short = await own_agent.call(client, "systems_call", move("A1"))
        assert short["status"] == "pending_confirmation"
    (card,) = await _cards(db_session)
    assert _card_bytes(card.payload["card"]) <= confirm.CARD_BYTES_MAX
    assert not any(r.method == "POST" for r in fake.requests)


async def test_the_item_that_no_longer_fits_the_card_is_left_out(
    client, app, db_session, db_engine, fake: FakeBusinessSystem
) -> None:
    """一轮里一项项攒，攒到一张卡放不下时：最后这一项不收，前面的照样能确认执行。"""
    bot, user, task = await turn(db_session, app)
    cancelled: list[str] = []

    def cancel(request: httpx.Request) -> httpx.Response:
        cancelled.append(request.url.path)
        return httpx.Response(200, json={"code": 0})

    kept = 0
    for n in range(confirm.MAX_ITEMS):
        number = f"{n:02d}" + "单" * 498
        path = f"/api/stock/documents/{number}/cancel"
        fake.routes[("POST", path)] = cancel
        (out,) = await stage(
            client,
            app,
            task,
            user,
            {
                "system": "stock",
                "operation_id": "cancelDocument",
                "path_params": {"id": number},
                "body": {"reason": "录入错误"},
                "note": {"title": "作废单据", "target": f"单据 {n}"},
            },
        )
        if "error" in out:
            break
        kept += 1
        assert out["pending"] == kept
    assert out["error"] == "confirmation_batch_full" and "放不进一张确认卡" in out["message"]
    assert 1 < kept < confirm.MAX_ITEMS
    assert (await batch(db_session)).state["count"] == kept
    # 放得下的短一点的还能接着加。
    (small,) = await stage(client, app, task, user, draft("SKU-1"))
    assert small["pending"] == kept + 1

    assert await release(app, task)
    card = await _card(db_session)
    assert _card_bytes(card.payload["card"]) <= confirm.CARD_BYTES_MAX
    state = await batch(db_session)
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"
    assert len(cancelled) == kept and posts(fake)[-1] == "/api/stock/documents"


# ---- 点卡时身份已经不成立 ------------------------------------------------------------------


async def _as_reviewer(
    db_session: AsyncSession, app: Any
) -> tuple[Bot, User, Task, WorkTask, WorkTask]:
    """bob 只是补了一句成为代表人，但他是验收人，本来就能推进这件事：这一轮以他的身份做。"""
    bot, _, _, task, root, row = await _work(db_session, app)
    bob = await _person(db_session, "bob", "bob")
    root.reviewer_user_id = bob.id
    db_session.add(UserReached(bot_id=bot.id, user_id=bob.id, platform_chat_id="oc_private"))
    await _borrow(db_session, row, task, bob)
    return bot, bob, task, root, row


async def _invalidate(db_session: AsyncSession, task: Task, root: WorkTask, change: str) -> None:
    if change == "no_longer_his":
        root.reviewer_user_id = None
    elif change == "discussion":
        # 这一轮重新交出去时改成了只汇总讨论，不以任何人的身份做事。
        task.payload = {**task.payload, "work_mode": "discussion"}
    else:
        task.payload = {**task.payload, "work_readonly": True}
    await db_session.commit()


async def _batch_press(
    db_session: AsyncSession, bot: Bot, task: Task, state_id: uuid.UUID, **who: str
) -> Task:
    pressed = await press(db_session, bot, task, state_id, **who)
    action = {**pressed.payload["card_action"], "event_key": systems_batch.CARD_EVENT}
    pressed.payload = {**pressed.payload, "card_action": action}
    event = await db_session.get(InboundEvent, pressed.inbound_event_id)
    assert event is not None
    raw = json.loads(json.dumps(event.payload))
    raw["raw"]["event"]["action"]["value"] = action
    event.payload = raw
    await db_session.commit()
    return pressed


@pytest.mark.parametrize("change", ["no_longer_his", "discussion", "readonly"])
async def test_a_card_answered_after_the_identity_lapsed_runs_nothing(
    client, app, db_session, db_engine, fake, change: str
) -> None:
    """卡能挂一小时：这期间他不再能推进这件事了，旧卡不能再替他把写操作做掉。"""
    bot, bob, task, root, _ = await _as_reviewer(db_session, app)
    (out,) = await stage(client, app, task, bob, draft("SKU-1"))
    assert out["status"] == "pending_confirmation"
    assert await release(app, task)
    state = await batch(db_session)
    payload = dict(task.payload)
    await _invalidate(db_session, task, root, change)
    late = await press(db_session, bot, task, state.id, user_id="bob", open_id="ou_bob")
    assert await run_click(db_session, db_engine, late) == "ignored"
    assert posts(fake) == [] and (await batch(db_session)).status == "open"
    # 身份恢复以后同样点一下就执行：前面拦下的确实是身份。
    root.reviewer_user_id, task.payload = bob.id, payload
    await db_session.commit()
    good = await press(db_session, bot, task, state.id, user_id="bob", open_id="ou_bob")
    assert await run_click(db_session, db_engine, good) == "systems_write_done"
    assert posts(fake) == ["/api/stock/documents"]


async def test_a_batch_card_answered_after_the_identity_lapsed_does_not_start(
    client, app, db_session, db_engine, fake, storage
) -> None:
    bot, bob, task, root, _ = await _as_reviewer(db_session, app)
    out = await submit(client, app, task, bob, lines(line("SKU-1"), line("SKU-2")))
    assert out["status"] == "pending_confirmation"
    assert await release_batch(app, task)
    state = await state_of(db_session)
    await _invalidate(db_session, task, root, "no_longer_his")
    late = await _batch_press(db_session, bot, task, state.id, user_id="bob", open_id="ou_bob")
    assert await run_click(db_session, db_engine, late) == "ignored"
    assert not await run_next(db_session, db_engine)
    assert await statuses(db_session) == ["pending", "pending"] and posts(fake) == []


async def test_nobody_answers_for_a_turn_that_acts_as_no_one(
    client, app, db_session, db_engine, fake
) -> None:
    """测试系统的卡技术负责人也能点，但前提是这一轮还以某个人的身份在做。"""
    _, lead, user, task, root, _ = await _work(db_session, app)
    system = await db_session.get(BusinessSystem, "stock")
    assert system is not None
    system.environment, system.test_write_confirm = "test", True
    carol = await _person(db_session, "carol", "carol")
    root.owners = {"tech": {"id": str(carol.id), "name": "carol"}}
    await db_session.commit()
    await stage(client, app, task, user, draft("SKU-1"))
    assert await release(app, task)
    state = await batch(db_session)
    task.user_id = None
    await db_session.commit()

    async def carol_clicks() -> str:
        pressed = await press(
            db_session, lead, task, state.id, chat_type="group", user_id="carol", open_id="ou_carol"
        )
        return await run_click(db_session, db_engine, pressed)

    assert await carol_clicks() == "ignored" and posts(fake) == []
    task.user_id = user.id
    await db_session.commit()
    assert await carol_clicks() == "systems_write_done"
    assert posts(fake) == ["/api/stock/documents"]


async def test_a_decider_cannot_confirm_for_an_identity_that_lapsed(
    client, app, db_session, db_engine, fake
) -> None:
    """技术负责人能替他点测试系统的卡，但看的是这一轮的身份还成不成立，不是点的人自己有没有权限。"""
    _, lead, _, task, root, row = await _work(db_session, app)
    system = await db_session.get(BusinessSystem, "stock")
    assert system is not None
    system.environment, system.test_write_confirm = "test", True
    bob = await _person(db_session, "bob", "bob")
    carol = await _person(db_session, "carol", "carol")
    root.reviewer_user_id = bob.id
    root.owners = {"tech": {"id": str(carol.id), "name": "carol"}}
    db_session.add(
        InboundEvent(
            bot_id=lead.id,
            platform="feishu",
            platform_msg_id=uuid.uuid4().hex,
            kind="message",
            chat_type="group",
            chat_id="oc_group",
            sender_platform_user_id="bob",
            sender_open_id="ou_bob",
            reply_context={},
            payload={},
        )
    )
    await _borrow(db_session, row, task, bob)
    await stage(client, app, task, bob, draft("SKU-1"))
    assert await release(app, task)
    state = await batch(db_session)

    async def carol_clicks() -> str:
        pressed = await press(
            db_session, lead, task, state.id, chat_type="group", user_id="carol", open_id="ou_carol"
        )
        return await run_click(db_session, db_engine, pressed)

    await _invalidate(db_session, task, root, "no_longer_his")
    assert await carol_clicks() == "ignored" and posts(fake) == []
    root.reviewer_user_id = bob.id
    await db_session.commit()
    assert await carol_clicks() == "systems_write_done"
    assert posts(fake) == ["/api/stock/documents"]


async def test_a_batch_running_without_a_card_stops_when_the_identity_lapses(
    client, app, db_session, db_engine, fake, storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """测试系统的整批没有人点过卡：做到一半他不再能推进这件事，剩下的不再以他的身份写。"""
    monkeypatch.setattr(systems_batch, "CHUNK_ITEMS", 1)
    _, bob, task, root, _ = await _as_reviewer(db_session, app)
    system = await db_session.get(BusinessSystem, "stock")
    assert system is not None
    system.environment = "test"
    await db_session.commit()
    out = await submit(client, app, task, bob, lines(line("SKU-1"), line("SKU-2"), line("SKU-3")))
    assert out["status"] == "queued"
    await release_batch(app, task)
    assert await run_next(db_session, db_engine)
    assert await statuses(db_session) == ["ok", "pending", "pending"]
    await _invalidate(db_session, task, root, "no_longer_his")
    while await run_next(db_session, db_engine):
        pass
    assert len(posts(fake)) == 1
    assert await statuses(db_session) == ["ok", "skipped", "skipped"]
    (follow,) = await resumed(db_session)
    told = follow.payload[confirm.RESULT_KEY]
    assert "要先由人确认" in told and "未执行 2" in told


# ---- 所有者不在场时带文件 ------------------------------------------------------------------


@pytest.mark.usefixtures("assistant_master")
@pytest.mark.parametrize("shape", ["form", "whole_file"])
async def test_an_unattended_write_with_files_waits_for_the_owner_instead_of_an_approval(
    client, app, db_session, fake: FakeBusinessSystem, fake_tower, storage, shape: str
) -> None:
    """审批可能隔几小时才批，上传的文件一小时就过期：不建一张批了也做不成的审批单。"""
    images = uploading.form_op("uploadImages", uploading.IMAGES, "write")
    fake.spec["paths"]["/api/stock/images"] = {"post": images}  # type: ignore[index]
    photo = uploading.photo_op(["image/png"])
    fake.spec["paths"]["/api/stock/documents/{id}/photos"] = {"post": photo}  # type: ignore[index]
    _, owner, task = await unattended.owner_turn(db_session, unattended.STAGEABLE[0])
    auth = bearer(app, task, owner)
    stored = await uploading.upload(client, auth, b"\x89PNG", "banner.png", "image/png")
    assert stored.status_code == 200, stored.text
    file = {"upload_id": stored.json()["upload_id"]}
    # 文件可以是表单里的一项，也可以整个就是请求体。
    args: dict[str, Any] = (
        {"operation_id": "uploadImages", "body": {"files": [file]}}
        if shape == "form"
        else {"operation_id": "uploadPhoto", "path_params": {"id": "D1"}, "body": file}
    )
    out = await call(client, auth, "systems_call", {"system": "stock", **args})
    assert out["error"] == "owner_turn_required" and "所有者不在场" in out["message"]
    assert await unattended.approvals(db_session) == [] and fake_tower.submitted == []
    assert posts(fake) == []
    assert await unattended.system_calls(db_session) == [(args["operation_id"], "denied")]
    # 不带文件的写照旧提交审批。
    plain = await call(client, auth, "systems_call", unattended.WRITE)
    assert plain["status"] == "pending_approval" and len(fake_tower.submitted) == 1


# ---- 换调度员代发时跳过发不到他的 ----------------------------------------------------------


async def _second_dispatcher(db_session: AsyncSession, lead: Bot) -> Bot:
    second = Bot(
        bot_key=f"e-{uuid.uuid4().hex[:6]}",
        platform="feishu",
        name="小度",
        group_role="dispatcher",
        created_by=lead.created_by,
        model="vllm/test",
        working_dir="/e",
        credentials_enc=lead.credentials_enc,
    )
    db_session.add(second)
    await db_session.commit()
    return second


async def test_a_dispatcher_that_cannot_reach_him_is_skipped(
    client, app, db_session, db_engine, fake
) -> None:
    _, lead, user, task, _, row = await _work(db_session, app)
    second = await _second_dispatcher(db_session, lead)
    # 牵头的调度员前不久私聊过他，因为他不在可用范围里没发出去。
    db_session.add(
        OutboxItem(
            bot_id=lead.id,
            platform="feishu",
            kind="send",
            dedupe_key="earlier-private-card",
            target={"user_id": "human"},
            payload={"text": "提醒"},
            status="failed",
            last_error=BLIND,
        )
    )
    await db_session.commit()
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    first = await _card(db_session)
    assert first.bot_id == lead.id and first.target == {"chat_id": "oc_group"}
    await _fail(db_session, first, "Feishu 230002: bot not in chat")
    assert await _sweep(app) == 1

    card = await _card(db_session)
    assert card.bot_id == second.id and card.target.get("user_id") == "human"
    assert "SKU-1" in _text(card)
    assert "改由调度员私聊他" in (await _said(db_session, row))[-1]
    state = await batch(db_session)
    pressed = await press(db_session, second, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"
    assert posts(fake) == ["/api/stock/documents"]


async def test_the_employee_whose_own_card_just_failed_is_not_asked_to_resend(
    client, app, db_session, fake
) -> None:
    """执行员工自己也是调度员：它的私聊刚没发出去，换人时不能又选回它自己。"""
    bot, lead, user, task, _, row = await _work(db_session, app, group=False)
    bot.group_role, row.dispatcher_bot_id = "dispatcher", bot.id
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    await db_session.commit()
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    first = await _card(db_session)
    assert first.bot_id == bot.id and first.target == {"chat_id": "oc_private"}
    await _fail(db_session, first, "Feishu 230002: bot not in chat")
    assert await _sweep(app) == 1
    card = await _card(db_session)
    assert card.id != first.id and card.bot_id == lead.id
    assert card.target.get("user_id") == "human"


async def test_a_dispatcher_doing_the_work_itself_can_still_write_to_him_first(
    client, app, db_session, fake
) -> None:
    """执行员工自己就是调度员、还没私聊过他：没有失败过就先由它自己发，不必绕给别的调度员。"""
    bot, _, user, task, _, row = await _work(db_session, app, group=False)
    bot.group_role, row.dispatcher_bot_id = "dispatcher", bot.id
    await db_session.commit()
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["status"] == "pending_confirmation"
    assert await release(app, task)
    card = await _card(db_session)
    assert card.bot_id == bot.id and card.target.get("user_id") == "human"
