"""任务回合里的业务系统写操作：确认卡送得到人，只认本人，送不到时说真实原因。"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import (
    Bot,
    InboundEvent,
    InteractionState,
    OutboxItem,
    SystemCall,
    Task,
    User,
    UserIdentity,
    UserReached,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.systems_catalog import batch as systems_batch
from coreman.core.systems_catalog import confirm, proxy, work_writes
from coreman.core.timeutils import utcnow
from coreman.core.wecom.messages import InboundMessage, Sender
from coreman.runtime.gateway_feishu import reply_buttons
from coreman.runtime.gateway_feishu.channel import card_toast
from coreman.runtime.worker.chat import work
from coreman.runtime.worker.systems_write_cards import staged_by
from tests.api import test_systems_write_confirm as single
from tests.api.conftest import _attach_session
from tests.api.test_systems_batch_writes import lines, state_of, submit
from tests.api.test_systems_batch_writes import row as line
from tests.api.test_systems_write_confirm import (
    batch,
    draft,
    last_update,
    posts,
    press,
    release,
    resumed,
    run_click,
    stage,
    turn,
)

fake = single.fake
BLIND = "Feishu 230013: Bot has NO availability to this user."


async def _work(
    db_session: AsyncSession, app: Any, *, group: bool = True, here: bool = True
) -> tuple[Bot, Bot, User, Task, WorkTask, WorkTask]:
    """调度员牵头的一件事派给执行员工一个子任务，正在跑不出声的一轮，以 Reader 的身份做。
    `here`：他在任务群里说过话。"""
    bot, user, task = await turn(db_session, app)
    bot.name = "小工"
    lead = Bot(
        bot_key=f"d-{uuid.uuid4().hex[:6]}",
        platform="feishu",
        name="小调",
        group_role="dispatcher",
        created_by=bot.created_by,
        model="vllm/test",
        working_dir="/d",
        credentials_enc=app.state.cipher.encrypt(
            json.dumps({"app_id": "cli_test", "app_secret": "app-secret"}), CREDENTIALS_AAD
        ),
    )
    db_session.add(lead)
    await db_session.flush()
    common: dict[str, Any] = {
        "source": "dispatch",
        "requester_user_id": user.id,
        "requester_name": "Reader",
        "principal_user_id": user.id,
        "tracked": True,
    }
    root = WorkTask(
        title="整理库存",
        status="waiting",
        platform="feishu",
        chat_id="oc_group" if group else None,
        dispatcher_bot_id=lead.id,
        assignee_bot_id=lead.id,
        **common,
    )
    db_session.add(root)
    await db_session.flush()
    root.root_id = root.id
    row = WorkTask(
        title="补草稿单",
        status="in_progress",
        assignee_bot_id=bot.id,
        requester_bot_id=lead.id,
        parent_id=root.id,
        root_id=root.id,
        **common,
    )
    db_session.add(row)
    await db_session.flush()
    if group and here:
        db_session.add(
            InboundEvent(
                bot_id=lead.id,
                platform="feishu",
                platform_msg_id=uuid.uuid4().hex,
                kind="message",
                chat_type="group",
                chat_id="oc_group",
                sender_platform_user_id="human",
                sender_open_id="ou_human_at_lead",
                reply_context={},
                payload={},
            )
        )
    task.payload = {
        **(task.payload or {}),
        "work_task_id": row.id,
        "work_trigger": "subtask",
        "work_silent": True,
    }
    task.user_id, task.session_key = user.id, work_session_key(row.code)
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    assert event is not None
    event.chat_id = work_session_key(row.code)
    event.payload = {k: v for k, v in event.payload.items() if k != "raw"}
    await db_session.commit()
    return bot, lead, user, task, root, row


async def _card(db_session: AsyncSession) -> OutboxItem:
    item = await db_session.scalar(
        select(OutboxItem)
        .where(OutboxItem.kind == "send")
        .order_by(OutboxItem.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    assert item is not None
    return item


def _text(item: OutboxItem) -> str:
    return json.dumps(item.payload["card"], ensure_ascii=False)


async def _fail(db_session: AsyncSession, item: OutboxItem, error: str = BLIND) -> None:
    item.status, item.last_error = "failed", error
    await db_session.commit()


async def _sweep(app: Any) -> int:
    async with app.state.session_factory() as session:
        done = await confirm.undelivered(session, utcnow())
        await session.commit()
    return done


async def _said(db_session: AsyncSession, row: WorkTask) -> list[str]:
    found = await db_session.scalars(
        select(WorkTaskEvent.human_text)
        .where(WorkTaskEvent.work_task_id == row.id)
        .order_by(WorkTaskEvent.id)
    )
    return [str(one) for one in found]


async def _person(db_session: AsyncSession, name: str, pid: str) -> User:
    user = User(login_name=name, display_name=name, source="sync", email=f"{name}@example.test")
    db_session.add(user)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=pid))
    await db_session.commit()
    return user


# ---- 发到哪 ------------------------------------------------------------------------------


async def test_without_a_private_chat_the_card_mentions_him_in_the_task_group(
    client, app, db_session, db_engine, fake
) -> None:
    bot, lead, user, task, _, row = await _work(db_session, app)
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["status"] == "pending_confirmation" and "不要说「已发给他」" in out["hint"]
    async with app.state.session_factory() as session:
        assert await confirm.awaiting_where(session, task.id) == "mention"
    assert await release(app, task)

    card = await _card(db_session)
    assert card.bot_id == lead.id and card.target == {"chat_id": "oc_group"}
    text = _text(card)
    # 只写摘要：哪个系统、几项、为什么；具体改什么不在群里说。
    assert "<at id=ou_human_at_lead></at>" in text and "库存" in text and "1 项" in text
    assert "补草稿单" in text and f"/work-tasks/{row.code}" in text
    assert "SKU-1" not in text and '草稿单"' not in text and "/api/stock" not in text

    state = await batch(db_session)
    await _person(db_session, "bob", "other")
    stranger = await press(
        db_session, lead, task, state.id, chat_type="group", user_id="other", open_id="ou_other"
    )
    assert await run_click(db_session, db_engine, stranger) == "ignored"
    assert posts(fake) == []
    mine = await press(db_session, lead, task, state.id, chat_type="group")
    assert await run_click(db_session, db_engine, mine) == "systems_write_done"
    assert posts(fake) == ["/api/stock/documents"]
    # 用执行员工的授权执行，结果卡由调度员改、不露内容，结果交回执行员工。
    calls = (await db_session.scalars(select(SystemCall))).all()
    assert {c.bot_id for c in calls} == {bot.id}
    updates = (
        await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    ).all()
    assert updates and {u.bot_id for u in updates} == {lead.id}
    shown = "".join(json.dumps(u.payload, ensure_ascii=False) for u in updates)
    assert "SKU-1" not in shown and "建一张草稿单" not in shown and "✅ 1 项" in shown
    (follow,) = await resumed(db_session)
    assert follow.bot_id == bot.id and follow.payload["work_task_id"] == row.id
    assert "SKU-1" in follow.payload[confirm.RESULT_KEY]


async def test_only_the_dispatcher_that_sent_the_card_takes_its_click(
    client, app, db_session, db_engine, fake
) -> None:
    bot, lead, user, task, _, _ = await _work(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    state = await batch(db_session)
    assert await staged_by(db_session, bot, task, state.id, confirm.KIND) is None
    found = await staged_by(db_session, lead, task, state.id, confirm.KIND)
    assert found is not None and found[1].id == bot.id
    pressed = await press(db_session, bot, task, state.id, chat_type="group")
    assert await run_click(db_session, db_engine, pressed) == "ignored"
    assert posts(fake) == []


async def test_the_click_toast_knows_who_the_group_card_waits_for(
    client, app, db_session, fake
) -> None:
    bot, lead, user, task, _, _ = await _work(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    state = await batch(db_session)

    async def clicked(bot_id: uuid.UUID, pid: str) -> bool | None:
        message = InboundMessage(
            platform="feishu",
            bot_id=bot_id,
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
        return await reply_buttons._initiator_clicked(db_session, bot_id, message)

    assert await clicked(lead.id, "human") is True
    assert await clicked(lead.id, "other") is False
    # 没发过这张卡的员工不认。
    assert await clicked(uuid.uuid4(), "human") is None


async def test_a_click_that_no_longer_counts_is_not_answered_with_confirmed(
    client, app, db_session, db_engine, fake
) -> None:
    _, lead, _, task, root, row = await _work(db_session, app)
    bob = await _person(db_session, "bob", "bob")
    root.reviewer_user_id = bob.id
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

    async def toast(pid: str) -> str:
        message = InboundMessage(
            platform="feishu",
            bot_id=lead.id,
            kind="card_action",
            chat_type="group",
            chat_id="oc_group",
            sender=Sender(platform_user_id=pid),
            message_id=uuid.uuid4().hex,
            card_action={
                "task_id": f"personal:{task.id}",
                "event_key": confirm.CARD_EVENT,
                "level": f"confirm:{state.id}",
            },
        )
        outcome = await reply_buttons.admit(db_session, lead, message, lease_generation=1)
        await db_session.commit()
        return card_toast(outcome)["content"]

    assert await toast("bob") == "已确认，正在执行…"
    # 发卡之后验收人换成了别人：他只剩当初那句补充，不能再以他的身份写。
    root.reviewer_user_id = None
    await db_session.commit()
    assert "不由你确认" in await toast("bob") and "没有执行" in await toast("bob")
    assert await toast("someone") == "只有发起人可以确认"
    pressed = await press(
        db_session, lead, task, state.id, chat_type="group", user_id="bob", open_id="ou_bob"
    )
    assert await run_click(db_session, db_engine, pressed) == "ignored" and posts(fake) == []


async def test_a_batch_in_the_group_shows_no_detail_and_runs(
    client, app, db_session, db_engine, fake, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.state.settings = app.state.settings.model_copy(
        update={"object_storage_root": str(tmp_path)}
    )
    monkeypatch.setattr(proxy, "get_settings", lambda: app.state.settings)
    monkeypatch.setattr(systems_batch, "get_settings", lambda: app.state.settings)
    _, lead, user, task, _, row = await _work(db_session, app)
    out = await submit(client, app, task, user, lines(line("SKU-1"), line("SKU-2")))
    assert out["status"] == "pending_confirmation"
    async with app.state.session_factory() as session:
        assert await systems_batch.release(
            session, app.state.cipher, bot_id=task.bot_id, task_id=task.id, send=True
        )
        await session.commit()
    card = await _card(db_session)
    assert card.bot_id == lead.id and card.target == {"chat_id": "oc_group"}
    assert "2 项" in _text(card) and "SKU-1" not in _text(card) and "csv" not in _text(card)
    # 全文只有本人在任务页看得到。
    state = await state_of(db_session)
    fresh = await db_session.get(WorkTask, row.id, populate_existing=True)
    assert fresh is not None
    (full,) = await work_writes.full_text(db_session, app.state.cipher, fresh, user, utcnow())
    assert "SKU-1" in full["text"] and "SKU-2" in full["text"] and full["count"] == 2

    pressed = await press(db_session, lead, task, state.id, chat_type="group")
    action = {**pressed.payload["card_action"], "event_key": systems_batch.CARD_EVENT}
    pressed.payload = {**pressed.payload, "card_action": action}
    event = await db_session.get(InboundEvent, pressed.inbound_event_id)
    assert event is not None
    raw = json.loads(json.dumps(event.payload))
    raw["raw"]["event"]["action"]["value"] = action
    event.payload = raw
    await db_session.commit()
    assert await run_click(db_session, db_engine, pressed) == "systems_batch_started"
    update = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    assert update is not None and update.bot_id == lead.id
    assert "批量" not in json.dumps(update.payload["card"]["header"], ensure_ascii=False)
    # 中途停下的原因可能带着请求的内容：群里不写，只交回 AI 员工。
    state = await state_of(db_session)
    async with app.state.session_factory() as session:
        note = await systems_batch.finish(
            session, app.state.cipher, state, "SKU-1 不能改", chunk=int(state.state["chunk"])
        )
        await session.commit()
    assert note is not None and "SKU-1 不能改" in note
    shown = await last_update(db_session)
    assert "中途停下" in shown and "SKU-1" not in shown


# ---- 没送到 ------------------------------------------------------------------------------


async def test_a_refused_private_card_moves_to_the_group_and_says_why(
    client, app, db_session, db_engine, fake
) -> None:
    bot, lead, user, task, _, row = await _work(db_session, app)
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    await db_session.commit()
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    first = await _card(db_session)
    assert first.bot_id == bot.id and first.target == {"chat_id": "oc_private"}
    row.status = "waiting"
    row.waiting_on = {
        "kind": "human",
        "user_id": str(user.id),
        "write_card": True,
        "human_text": "等 Reader 确认",
    }
    await _fail(db_session, first)
    assert await _sweep(app) == 1

    second = await _card(db_session)
    assert second.id != first.id and second.bot_id == lead.id
    assert second.target == {"chat_id": "oc_group"} and "SKU-1" not in _text(second)
    said = (await _said(db_session, row))[-1]
    assert "没送到" in said and "可用范围" in said and "任务群" in said
    fresh = await db_session.get(WorkTask, row.id, populate_existing=True)
    assert fresh is not None and "任务群" in fresh.waiting_on["human_text"]
    state = await batch(db_session)
    pressed = await press(db_session, lead, task, state.id, chat_type="group")
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"


async def test_a_refused_group_card_becomes_the_dispatchers_private_card(
    client, app, db_session, db_engine, fake
) -> None:
    _, lead, user, task, _, _ = await _work(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    await _fail(db_session, await _card(db_session), "Feishu 230002: bot not in chat")
    assert await _sweep(app) == 1
    card = await _card(db_session)
    # 私聊里写全文，写明是谁在做什么；谁点都要核对是不是本人。
    assert card.bot_id == lead.id and card.target.get("user_id") == "human"
    assert "SKU-1" in _text(card) and "小工" in _text(card)
    state = await batch(db_session)
    pressed = await press(db_session, lead, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"
    assert posts(fake) == ["/api/stock/documents"] and "建一张草稿单" in await last_update(
        db_session
    )


async def test_nobody_can_reach_him_so_the_ai_is_told_the_real_reason(
    client, app, db_session, db_engine, fake
) -> None:
    _, _, user, task, _, row = await _work(db_session, app, group=False)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    # 没有任务群：调度员私聊发。
    card = await _card(db_session)
    assert card.target.get("user_id") == "human" and "SKU-1" in _text(card)
    await _fail(db_session, card)
    assert await _sweep(app) == 1

    state = await batch(db_session)
    assert state.status == "cancelled" and state.state["undelivered"]
    (follow,) = await resumed(db_session)
    told = follow.payload[confirm.RESULT_KEY]
    assert "没有送到Reader" in told and "可用范围" in told and "不要说已经发给他了" in told
    last = (await _said(db_session, row))[-1]
    assert last.startswith("Reader没收到写操作的确认卡：") and "没有执行" in last
    # 已经作废：不再处理第二遍。
    assert await _sweep(app) == 0


async def test_a_paused_task_is_not_woken_by_an_undelivered_card(
    client, app, db_session, fake
) -> None:
    _, _, user, task, root, row = await _work(db_session, app, group=False)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    root.waiting_on = {"kind": "paused", "human_text": "先停一停"}
    await _fail(db_session, await _card(db_session))
    row.status = "waiting"
    row.waiting_on = {"kind": "human", "write_card": True, "human_text": "等 Reader 确认"}
    await db_session.commit()
    assert await _sweep(app) == 1
    assert await resumed(db_session) == []
    assert "没收到写操作的确认卡" in (await _said(db_session, row))[-1]
    # 不再写着等一张不存在的卡；接着推的那一轮从经过里看得到。
    fresh = await db_session.get(WorkTask, row.id, populate_existing=True)
    assert fresh is not None and "没送到Reader" in fresh.waiting_on["human_text"]
    assert "没收到写操作的确认卡" in str(await work._history(db_session, fresh))


@pytest.mark.parametrize("ours", [True, False])
async def test_a_card_that_was_never_sent_does_not_leave_the_task_waiting(
    client, app, db_session, fake, ours: bool
) -> None:
    """那一轮收尾时进程没了：卡没发出，任务停在等它。到期清理时说清楚、交回 AI 员工重新提交。
    任务已经在等别的一轮的卡（`ours` 为假）时照旧只清掉。"""
    _, _, user, task, _, row = await _work(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    row.status = "waiting"
    row.waiting_on = {"kind": "human", "write_card": True, "human_text": "等 Reader 确认"}
    db_session.add(
        WorkTaskEvent(
            work_task_id=row.id,
            kind="need_confirm",
            actor_type="bot",
            actor_id=str(task.bot_id),
            chat_task_id=task.id if ours else None,
        )
    )
    state = await batch(db_session)
    state.expires_at = utcnow() - timedelta(minutes=1)
    await db_session.commit()
    async with app.state.session_factory() as session:
        await confirm.sweep(session, utcnow())
        await session.commit()
    found = await resumed(db_session)
    assert len(found) == int(ours)
    if ours:
        told = found[0].payload[confirm.RESULT_KEY]
        assert "卡没有发出" in told and "重新提交" in told and "可用范围" not in told
        assert "没收到写操作的确认卡" in (await _said(db_session, row))[-1]
    # 内容照旧清掉，不会再处理第二遍。
    async with app.state.session_factory() as session:
        await confirm.sweep(session, utcnow() + timedelta(minutes=1))
        await session.commit()
    assert await db_session.scalar(select(InteractionState.id)) is None
    assert len(await resumed(db_session)) == int(ours)


async def test_with_nowhere_to_send_the_write_is_refused_with_the_reason(
    client, app, db_session, fake
) -> None:
    _, lead, user, task, _, _ = await _work(db_session, app, here=False)
    lead.enabled = False
    await db_session.commit()
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["error"] == "confirmation_unavailable" and "没有地方可以发给Reader" in out["message"]
    assert await db_session.scalar(select(InteractionState)) is None


async def test_a_batch_staged_before_this_still_confirms(
    client, app, db_session, db_engine, fake
) -> None:
    """升级前暂存、已经发出去的卡没有新的键：照样能点、能执行。"""
    bot, _, user, task, _, _ = await _work(db_session, app)
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    await db_session.commit()
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    state = await batch(db_session)
    assert not {"via", "card_bot_id", "brief", "work_code"} & set(state.state)
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"


# ---- 以谁的身份 --------------------------------------------------------------------------


async def _borrow(db_session: AsyncSession, row: WorkTask, task: Task, user: User) -> None:
    """他只是在这件事上补了一句，成了代表人；这一轮以他的身份做。"""
    row.principal_user_id, task.user_id = user.id, user.id
    db_session.add(
        WorkTaskEvent(
            work_task_id=row.id,
            kind="comment",
            actor_type="human",
            actor_id=str(user.id),
            human_text="补充",
            agent_detail={"borrowed_by": str(user.id)},
        )
    )
    await db_session.commit()


async def test_a_bystanders_note_cannot_be_used_to_write(client, app, db_session, fake) -> None:
    bot, _, user, task, root, row = await _work(db_session, app)
    other = await _person(db_session, "bob", "bob")
    db_session.add(UserReached(bot_id=bot.id, user_id=other.id, platform_chat_id="oc_bob"))
    await _borrow(db_session, row, task, other)
    (out,) = await stage(client, app, task, other, draft("SKU-1"))
    assert out["error"] == "confirmation_unavailable" and "不能借这件事改业务系统" in out["message"]
    # 他之后派出去的子任务也一样。
    later = WorkTask(
        title="接着补",
        status="in_progress",
        source="dispatch",
        requester_user_id=user.id,
        principal_user_id=other.id,
        assignee_bot_id=bot.id,
        parent_id=row.id,
        root_id=root.id,
    )
    db_session.add(later)
    await db_session.flush()
    assert await work_writes.refused(db_session, later, other.id, {"work_trigger": "subtask"})
    # 平台问了他、他答了的那一轮，按答题时核对过的身份做。
    answered = {"work_trigger": "resume", "work_triggered_by": {"act_as": str(other.id)}}
    assert not await work_writes.refused(db_session, later, other.id, answered)
    # 技术负责人本来就能推进这件事。
    root.owners = {"tech": {"id": str(other.id), "name": "bob"}}
    await db_session.flush()
    assert not await work_writes.refused(db_session, later, other.id, {"work_trigger": "subtask"})


async def test_someone_who_may_push_the_task_writes_as_himself(
    client, app, db_session, db_engine, fake
) -> None:
    bot, _, _, task, root, row = await _work(db_session, app)
    other = await _person(db_session, "bob", "bob")
    root.reviewer_user_id = other.id
    db_session.add(UserReached(bot_id=bot.id, user_id=other.id, platform_chat_id="oc_bob"))
    await _borrow(db_session, row, task, other)
    (out,) = await stage(client, app, task, other, draft("SKU-1"))
    assert out["status"] == "pending_confirmation"
    assert (await batch(db_session)).state["user_id"] == str(other.id)


@pytest.mark.parametrize("extra", [{"work_mode": "discussion"}, {"work_readonly": True}])
async def test_rounds_that_act_as_nobody_stage_nothing(
    client, app, db_session, fake, extra
) -> None:
    _, _, user, task, _, _ = await _work(db_session, app)
    task.payload = {**task.payload, **extra}
    await db_session.commit()
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["error"] == "confirmation_unavailable" and out["message"] == confirm.UNAVAILABLE


# ---- 任务页看全文 ------------------------------------------------------------------------


async def test_only_he_reads_the_full_text(client, app, db_session, fake) -> None:
    _, _, user, task, _, row = await _work(db_session, app)
    path = f"/api/admin/work-tasks/{row.code}/writes"
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    cipher, now = app.state.cipher, utcnow()
    (item,) = await work_writes.full_text(db_session, cipher, row, user, now)
    assert item["status"] == "open" and item["systems"] == "库存" and "SKU-1" in item["text"]
    admin = await _person(db_session, "alice", "alice")
    admin.role = "platform_admin"
    await db_session.commit()
    assert await work_writes.full_text(db_session, cipher, row, admin, now) == []
    await _attach_session(client, db_session, admin)
    assert (await client.get(path)).json()["data"] == []
    await _attach_session(client, db_session, user)
    assert (await client.get(path)).json()["data"] == [item]


# ---- 过期与重新发起 ----------------------------------------------------------------------


async def test_an_expired_group_card_is_sent_again_by_the_same_dispatcher(
    client, app, db_session, db_engine, fake
) -> None:
    _, lead, user, task, _, _ = await _work(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    state = await batch(db_session)
    state.expires_at = utcnow() - timedelta(minutes=1)
    await db_session.commit()
    again = await press(db_session, lead, task, state.id, "resend", chat_type="group")
    assert await run_click(db_session, db_engine, again) == "systems_write_resent"
    card = await _card(db_session)
    assert card.bot_id == lead.id and card.target == {"chat_id": "oc_group"}
    assert "SKU-1" not in _text(card) and "<at id=ou_human_at_lead></at>" in _text(card)
    pressed = await press(db_session, lead, task, state.id, chat_type="group")
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"


@pytest.mark.parametrize("change", ["cancelled", "paused"])
async def test_a_stopped_task_sends_no_second_card(client, app, db_session, fake, change) -> None:
    """私聊那张没送到、事情又已经取消或暂停：不换到任务群再发，免得有人点了照样写。"""
    bot, _, user, task, root, row = await _work(db_session, app)
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    await db_session.commit()
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    first = await _card(db_session)
    if change == "cancelled":
        root.status = row.status = "cancelled"
    else:
        root.waiting_on = {"kind": "paused", "human_text": "先停一停"}
        row.status = "waiting"
        row.waiting_on = {"kind": "human", "write_card": True, "human_text": "等 Reader 确认"}
    await _fail(db_session, first)
    assert await _sweep(app) == 1
    assert (await _card(db_session)).id == first.id
    state = await batch(db_session)
    assert state.status == "cancelled" and state.state["undelivered"]
    last = (await _said(db_session, row))[-1]
    assert "没有再发" in last and "1 项都没有执行" in last
    assert await resumed(db_session) == [] and await _sweep(app) == 0


async def test_a_borrowed_identity_stays_marked_in_the_next_batch(
    client, app, db_session, fake
) -> None:
    """按批交付、接着开下一批：他仍是靠一句补充当上的代表人，不能借新一批写业务系统。"""
    from coreman.core.work_tasks import batches

    bot, _, _, task, root, row = await _work(db_session, app)
    other = await _person(db_session, "bob", "bob")
    await _borrow(db_session, row, task, other)
    # 补充的那件已经做完，留在上一批。
    root.principal_user_id, row.status = other.id, "done"
    following = await batches.open_next(db_session, root, "接着做第二批")
    child = WorkTask(
        title="接着补",
        status="in_progress",
        source="dispatch",
        principal_user_id=other.id,
        assignee_bot_id=bot.id,
        parent_id=following.id,
        root_id=following.id,
        tracked=True,
    )
    db_session.add(child)
    await db_session.flush()
    assert await work_writes.refused(db_session, child, other.id, {"work_trigger": "subtask"})
