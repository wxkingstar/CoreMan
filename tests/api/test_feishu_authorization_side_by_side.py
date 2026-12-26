"""飞书授权、文档放行、代发邮件：几处撞在同一刻，各只算一次、谁也不覆盖谁。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import respx
from sqlalchemy import select

from coreman.core.db.models import (
    AuditLog,
    Bot,
    FeishuAuthWait,
    FeishuDocConsent,
    InboundEvent,
    OutboxItem,
    Task,
    User,
)
from coreman.core.feishu_docs import consent, resume
from coreman.core.feishu_docs.policy import DocsScope
from coreman.core.feishu_personal import inflow, policy, sends
from coreman.core.timeutils import utcnow
from tests.api.test_feishu_group_docs import DOC, group, pending_card
from tests.api.test_feishu_group_docs import click as press_consent
from tests.api.test_feishu_inflow import _stub_scopes, device
from tests.api.test_feishu_personal import grant, setup
from tests.integration.overlap import alongside, uncommitted
from tests.integration.test_chat_handler import chat_task

SCOPES = ["docx:document", "offline_access"]


async def fresh(session: Any, model: Any) -> list[Any]:
    query = select(model).order_by(model.created_at)
    return list(await session.scalars(query.execution_options(populate_existing=True)))


async def resumed_tasks(session: Any) -> list[Task]:
    query = select(Task).where(Task.payload.has_key(resume.PAYLOAD_KEY)).order_by(Task.id)
    return list(await session.scalars(query))


async def cards(session: Any, kind: str) -> list[OutboxItem]:
    query = select(OutboxItem).where(OutboxItem.kind == kind).order_by(OutboxItem.id)
    return list(await session.scalars(query))


async def waiting(session: Any, task: Task, user: User, **values: Any) -> FeishuAuthWait:
    """那一轮因为缺授权停下了，等本人授权完再续接。"""
    wait = FeishuAuthWait(
        **{
            "bot_id": task.bot_id,
            "user_id": user.id,
            "chat_id": "oc_private",
            "origin_task_id": task.id,
            "need": "general",
            "status": "waiting",
            "expires_at": utcnow() + inflow.WAIT_TTL,
            "created_at": utcnow(),
            **values,
        }
    )
    session.add(wait)
    await session.commit()
    return wait


async def connected(session: Any, app: Any, bot: Any, user: User, **values: Any) -> None:
    level = {"authorization_level": "all_except_send", "scopes": SCOPES, "requested_scopes": SCOPES}
    await grant(session, app, bot, user, **{**level, **values})


async def another_bot(session: Any, app: Any, bot: Bot, user: User) -> Task:
    """同一个人在另一位员工那里的私聊，授权已经够了。"""
    other = Bot(
        bot_key="another_bot",
        platform="feishu",
        name="另一位",
        created_by=bot.created_by,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir="/data/another",
        credentials_enc=bot.credentials_enc,
    )
    session.add(other)
    await session.flush()
    task = await chat_task(session, other, "查日程", sender="human", chat_id="oc_private")
    await connected(session, app, other, user)
    return task


# ---------------------------------------------------------------- 文档放行卡片


async def test_two_buttons_pressed_together_on_one_consent_card_count_once(
    app, db_session, db_engine
):
    bot, user, task = await group(db_session, app)
    await pending_card(db_session, app, bot, user, task)
    refused = await press_consent(db_session, bot, task, consent.DECLINE)
    allowed = await press_consent(db_session, bot, refused, consent.ONCE)

    def pressed(turn: Task) -> Any:
        async def apply(session: Any) -> Any:
            scope = DocsScope(
                task=await session.get(Task, turn.id),
                bot=await session.get(Bot, bot.id),
                event=await session.get(InboundEvent, turn.inbound_event_id),
                chat_id="oc_group",
                speaker_user_id=user.id,
            )
            return await consent.apply_click(session, app.state.cipher, scope, scope.event)

        return apply

    async with uncommitted(db_engine) as first:
        decision = await pressed(refused)(first)
        assert decision is not None and decision.label == consent.DECLINE
        later, _ = await alongside(db_engine, first, pressed(allowed))
    # 先点的「不同意」算数，后到的「同意」不能翻案，也不告诉员工可以读。
    assert later is None
    [row] = await fresh(db_session, FeishuDocConsent)
    assert row.status == "declined"
    actions = await db_session.scalars(
        select(AuditLog.action).where(AuditLog.action.startswith("feishu_doc_consent."))
    )
    assert list(actions) == ["feishu_doc_consent.declined"]


async def test_only_live_consents_expire_and_each_is_counted_once(app, db_session):
    bot, user, task = await group(db_session, app)
    now = utcnow()
    rows = {}
    for name, status, left in (
        ("pending", "pending", -1),
        ("approved", "approved", -1),
        ("declined", "declined", -1),
        ("not_due", "pending", 1),
    ):
        rows[name] = FeishuDocConsent(
            bot_id=bot.id,
            user_id=user.id,
            chat_id="oc_group",
            tokens=["DocToken1234"],
            urls=[DOC],
            status=status,
            origin_task_id=task.id,
            expires_at=now + timedelta(minutes=left),
        )
    db_session.add_all(rows.values())
    await db_session.commit()
    assert await consent.expire_due(db_session, now) == 2
    await db_session.commit()
    for row in rows.values():
        await db_session.refresh(row)
    # 本人拒绝过的照旧是拒绝，不改写成「没人理」；没到期的还能点。
    assert {name: row.status for name, row in rows.items()} == {
        "pending": "expired",
        "approved": "expired",
        "declined": "declined",
        "not_due": "pending",
    }
    assert await consent.expire_due(db_session, now) == 0


async def test_a_refusal_landing_as_the_card_expires_stays_a_refusal(app, db_session, db_engine):
    bot, user, task = await group(db_session, app)
    row = await pending_card(db_session, app, bot, user, task)
    late = row.expires_at + timedelta(seconds=1)
    async with uncommitted(db_engine) as first:
        held = await first.get(FeishuDocConsent, row.id, with_for_update=True)
        held.status = "declined"
        await first.flush()
        expired, _ = await alongside(db_engine, first, lambda s: consent.expire_due(s, late))
    assert expired == 0
    await db_session.refresh(row)
    assert row.status == "declined"


# ---------------------------------------------------------------- 授权完成后的续接


async def test_two_sweeps_continue_different_waits_at_the_same_time(
    app, db_session, db_engine, monkeypatch
):
    """一个进程正在处理一条（可能正等着飞书答复），另一个进程越过它去续接下一条，不排队。"""
    monkeypatch.setattr(resume, "BATCH", 1)
    bot, user, task = await setup(db_session, app)
    await connected(db_session, app, bot, user)
    other_task = await another_bot(db_session, app, bot, user)
    now = utcnow()
    await waiting(db_session, task, user, created_at=now - timedelta(minutes=2))
    await waiting(db_session, other_task, user)

    async with uncommitted(db_engine) as first:
        assert await resume.tick(first, now, app.state.cipher) == 1
        done, waited = await alongside(
            db_engine, first, lambda s: resume.tick(s, now, app.state.cipher)
        )
    assert (done, waited) == (1, False)
    assert [w.status for w in await fresh(db_session, FeishuAuthWait)] == ["resumed", "resumed"]
    # 各自续接的是原来那一轮。
    assert [t.inbound_event_id for t in await resumed_tasks(db_session)] == [
        task.inbound_event_id,
        other_task.inbound_event_id,
    ]


async def test_two_sweeps_expire_different_waits_at_the_same_time(
    app, db_session, db_engine, monkeypatch
):
    monkeypatch.setattr(resume, "BATCH", 1)
    _, user, task = await setup(db_session, app)
    past = utcnow() - timedelta(minutes=1)
    for chat in ("oc_private", "oc_elsewhere"):
        await waiting(db_session, task, user, chat_id=chat, status="offered", expires_at=past)

    async with uncommitted(db_engine) as first:
        await resume.tick(first, utcnow(), app.state.cipher)
        await first.flush()
        _, waited = await alongside(
            db_engine, first, lambda s: resume.tick(s, utcnow(), app.state.cipher)
        )
    assert waited is False
    assert [w.status for w in await fresh(db_session, FeishuAuthWait)] == ["expired", "expired"]


async def test_one_wait_seen_by_two_sweeps_is_continued_once(app, db_session, db_engine):
    bot, user, task = await setup(db_session, app)
    await connected(db_session, app, bot, user)
    await waiting(db_session, task, user)
    async with uncommitted(db_engine) as first:
        assert await resume.tick(first, utcnow(), app.state.cipher) == 1
        again, _ = await alongside(
            db_engine, first, lambda s: resume.tick(s, utcnow(), app.state.cipher)
        )
    assert again == 0
    assert len(await resumed_tasks(db_session)) == 1
    # 同一个人之后又停下来一次，是另一件事，照样续接。
    await waiting(db_session, task, user)
    assert await resume.tick(db_session, utcnow(), app.state.cipher) == 1
    await db_session.commit()
    assert len(await resumed_tasks(db_session)) == 2


# ---------------------------------------------------------------- 授权卡片


async def test_asking_for_more_while_the_last_wait_resumes_starts_a_new_wait(
    app, db_session, db_engine
):
    """上一轮正被续接时又要更高的授权：另记一条等待，不把已续接的那条改回去。

    改回去的话，这一轮授权完成后续接会被当成重复的，再也接不上。
    """
    bot, user, task = await setup(db_session, app)
    await connected(db_session, app, bot, user)
    await waiting(db_session, task, user)

    async def ask(session: Any) -> Any:
        scope = await policy.task_scope(session, task.id, str(user.id))
        return await inflow.request(session, app.state.cipher, scope, need="send_messages")

    async with uncommitted(db_engine) as first:
        assert await resume.tick(first, utcnow(), app.state.cipher) == 1
        await first.flush()
        out, _ = await alongside(db_engine, first, ask)
    assert out["status"] == "upgrade_offered"
    done, new = await fresh(db_session, FeishuAuthWait)
    assert (done.status, done.need) == ("resumed", "general")
    assert (new.status, new.need) == ("offered", "send_messages")


async def test_asking_again_after_the_old_card_expired_sends_a_new_card(app, db_session):
    bot, user, task = await setup(db_session, app)
    await connected(db_session, app, bot, user)
    scope = await policy.task_scope(db_session, task.id, str(user.id))

    async def ask() -> str:
        out = await inflow.request(db_session, app.state.cipher, scope, need="send_messages")
        await db_session.commit()
        return out["status"]

    assert await ask() == "upgrade_offered"
    # 旧卡还能点：再问一次不多发。
    assert await ask() == "authorization_sent"
    [first] = await cards(db_session, "send")
    [old] = await fresh(db_session, FeishuAuthWait)
    old.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    await resume.tick(db_session, utcnow(), app.state.cipher)
    await db_session.commit()
    assert await ask() == "upgrade_offered"
    [_, new] = await cards(db_session, "send")
    # 新卡指向新的等待，点它才接得上这一轮。
    waits = {str(w.id): w.status for w in await fresh(db_session, FeishuAuthWait)}
    pressed = [
        c.payload["card"]["body"]["elements"][1]["behaviors"][0]["value"]["level"]
        for c in (first, new)
    ]
    assert [waits[level] for level in pressed] == ["expired", "offered"]


async def press_upgrade(
    session: Any, app: Any, bot: Bot, wait: FeishuAuthWait, *, click_id: int
) -> str:
    inbound = SimpleNamespace(
        id=click_id,
        chat_id="oc_private",
        reply_context={"message_id": "om_card"},
        sender_platform_user_id="human",
        sender_open_id="ou_human",
        payload={"raw": {"header": {"tenant_key": "tenant-test"}}},
    )
    ctx = SimpleNamespace(cipher=app.state.cipher)
    action = {"level": str(wait.id), "event_key": inflow.UPGRADE_EVENT}
    return await inflow.handle_upgrade(session, ctx, bot, inbound, action)


async def test_an_upgrade_click_is_answered_once_and_again_when_pressed_again(app, db_session):
    """同一次点击被处理两遍，只改一次卡片；人再点一次，要再给一次答复。"""
    bot, user, task = await setup(db_session, app)
    await connected(db_session, app, bot, user)
    wait = await waiting(db_session, task, user, status="expired")
    for click_id, answers in ((1, 1), (1, 1), (2, 2)):
        assert await press_upgrade(db_session, app, bot, wait, click_id=click_id) == "expired"
        await db_session.commit()
        assert len(await cards(db_session, "card_update")) == answers


async def test_a_click_landing_as_the_wait_resumes_does_not_reopen_it(
    app, db_session, db_engine, monkeypatch
):
    bot, user, task = await setup(db_session, app)
    await connected(db_session, app, bot, user)
    wait = await waiting(db_session, task, user)
    _stub_scopes(monkeypatch)

    async def click(session: Any) -> str:
        return await press_upgrade(session, app, bot, wait, click_id=1)

    with respx.mock(assert_all_called=False) as mock:
        link = device(mock)
        async with uncommitted(db_engine) as first:
            assert await resume.tick(first, utcnow(), app.state.cipher) == 1
            await first.flush()
            outcome, _ = await alongside(db_engine, first, click)
    assert outcome == "expired" and not link.called
    [row] = await fresh(db_session, FeishuAuthWait)
    assert row.status == "resumed"
    [shown] = await cards(db_session, "card_update")
    assert "已过期" in str(shown.payload)


# ---------------------------------------------------------------- 以本人名义发邮件


async def test_a_mail_retry_overlapping_the_send_learns_it_was_sent(app, db_session, db_engine):
    """上一次没发成、草稿还在；两次重试撞在一起时，后到的要等前一次的结果，不能再发一封。"""
    _, user, task = await setup(db_session, app)

    async def claimed(session: Any) -> Any:
        scope = await policy.task_scope(session, task.id, str(user.id))
        return await sends.claim(session, scope, "report-1", "same-mail")

    async def seen(session: Any) -> tuple[str, str | None]:
        record = await claimed(session)
        return record.status, record.draft_id

    (await claimed(db_session)).draft_id = "d1"
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        record = await claimed(first)
        assert (record.status, record.draft_id) == ("drafted", "d1")
        # 前一次还在等飞书答复，库里没有它的改动；结果随提交一起落下。
        with first.no_autoflush:
            record.status = "sent"
            later, _ = await alongside(db_engine, first, seen)
    assert later == ("sent", "d1")
