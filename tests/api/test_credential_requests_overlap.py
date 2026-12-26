"""凭证请求的提交、取消、过期与巡检撞在一起：先到的算数，后到的不改口；每张表单各发各的。"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.db.models import Bot, CredentialRequest, OutboxItem, Task, User
from coreman.core.personal_credentials import cards, policy, service
from coreman.core.timeutils import utcnow
from tests.api import test_credential_deliver as delivery
from tests.api.test_credential_deliver import fake
from tests.integration.credential_helpers import BODY, VALUES, cap_for, owner, seed_chat_session
from tests.integration.overlap import alongside, uncommitted
from tests.integration.test_chat_handler import chat_task
from tests.integration.test_personal_credentials_submit import BASE, _opened, _resumes, _waiting

# 沿用投递用例的假业务系统夹具。
__all__ = ["fake"]


async def card_updates(session: AsyncSession, message_id: str) -> list[str]:
    """这张卡片先后换成的内容。"""
    items = await session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    return [
        json.dumps(item.payload, ensure_ascii=False)
        for item in items
        if item.target["message_id"] == message_id
    ]


async def told(session: AsyncSession) -> list[str]:
    """私聊里发给本人的普通消息（不含表单）。"""
    items = await session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "send").order_by(OutboxItem.id)
    )
    return [
        item.payload["markdown"]
        for item in items
        if "markdown" in item.payload and item.target["chat_id"] == "oc_private"
    ]


async def forms_of_two_chats(session: AsyncSession) -> tuple[Any, Any, Any, Any]:
    """同一个人在私聊和群里各有一张没填的表单，要的是同一份凭证。"""
    bot, user, task, cipher = await owner(session)
    group = await chat_task(
        session, bot, "再查一下", sender="owner_pid", chat_type="group", chat_id="oc_group"
    )
    for origin in (task, group):
        await seed_chat_session(session, bot, origin)
    first = await _waiting(session, cipher, cap_for(bot, user, task))
    second = await _waiting(session, cipher, cap_for(bot, user, group))
    return user, cipher, first, second


# ---- 先到的算数 -------------------------------------------------------------


async def test_a_delivery_that_just_reported_is_not_written_off(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine, fake: Any
) -> None:
    _, _, _, row = await delivery.delivered_request(client, app, db_session, session=False)
    job = await db_session.scalar(select(Task).where(Task.kind == service.DELIVER_KIND))
    assert job is not None
    await delivery.patch_target(db_session, {"sending_at": "2026-01-01T00:00:00"})
    outcome = {"status": 200, "ok": True, "maybe_sent": True, "brief": ""}
    async with uncommitted(db_engine) as first:
        held = await first.get(CredentialRequest, row.id, with_for_update=True)
        bot, user = await first.get(Bot, row.bot_id), await first.get(User, row.user_id)
        assert held is not None and bot is not None and user is not None
        await service.delivered(first, held, bot, user, outcome)
        await first.flush()
        _, waited = await alongside(
            db_engine, first, lambda s: service.lost_delivery(s, job.id, job.payload)
        )
    assert waited
    await db_session.refresh(row)
    assert row.deliver["outcome"] == outcome
    assert await delivery.delivered_count(db_session) == 1
    [notice] = await told(db_session)
    assert "成功" in notice


async def test_a_form_being_cancelled_elsewhere_is_left_alone(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    user, cipher, filled, other = await forms_of_two_chats(db_session)
    async with uncommitted(db_engine) as first:
        await service.cancel(first, other.id, "不填了")
        await first.flush()
        result, waited = await alongside(
            db_engine,
            first,
            lambda s: service.submit(s, cipher, filled.id, actor_id=user.id, values=VALUES),
        )
    # 不为别的表单排队：值照样当场保存。
    assert (result.status, waited) == ("saved", False)
    await db_session.refresh(filled)
    await db_session.refresh(other)
    assert (filled.status, other.status) == ("submitted", "cancelled")
    assert other.resume_task_id is None
    assert set(await _resumes(db_session)) == {str(filled.id)}
    [card] = await card_updates(db_session, f"om_{other.id}")
    assert "不填了" in card


Call = Callable[[AsyncSession], Awaitable[Any]]


@pytest.mark.parametrize("late", ["cancel", "expire"])
async def test_a_form_already_being_submitted_stays_submitted(
    db_session: AsyncSession, db_engine: AsyncEngine, late: str
) -> None:
    _, user, _, cipher, row = await _opened(db_session)
    after = row.expires_at + timedelta(seconds=1)
    calls: dict[str, Call] = {
        "cancel": lambda s: service.cancel(s, row.id, "不填了"),
        "expire": lambda s: service.expire_due(s, after),
    }
    async with uncommitted(db_engine) as first:
        await service.submit(first, cipher, row.id, actor_id=user.id, values=VALUES)
        await first.flush()
        result, waited = await alongside(db_engine, first, calls[late])
    # 清理任务跳过正在处理的那一张，不排队等着。
    assert (result, waited) == ((None, True) if late == "cancel" else (0, False))
    await db_session.refresh(row)
    assert row.status == "submitted"
    [card] = await card_updates(db_session, "om_form")
    assert "AI 员工会继续之前的任务" in card
    # 提交落库之后再到点，也不会改成过期。
    assert await service.expire_due(db_session, after) == 0
    await db_session.refresh(row)
    assert row.status == "submitted"


async def test_only_old_and_finished_requests_are_removed(db_session: AsyncSession) -> None:
    bot, user, _, _ = await owner(db_session)
    now = utcnow()
    old, recent = now - service.RETENTION, now - service.RETENTION + timedelta(days=1)
    rows = {}
    for name, status, created in (
        ("old open", "open", old),
        ("old finished", "cancelled", old),
        ("recent finished", "submitted", recent),
    ):
        rows[name] = CredentialRequest(
            bot_id=bot.id,
            user_id=user.id,
            origin_kind="chat",
            origin_chat_id="oc_private",
            origin_chat_type="single",
            fields=BODY["fields"],
            purpose="查询",
            save=True,
            status=status,
            created_at=created - timedelta(minutes=1),
            expires_at=now + timedelta(days=1),
        )
    db_session.add_all(rows.values())
    await db_session.commit()
    kept = {rows["old open"].id, rows["recent finished"].id}
    assert await service.cleanup(db_session, now) == 1
    await db_session.commit()
    assert set(await db_session.scalars(select(CredentialRequest.id))) == kept


# ---- 每张表单、每一步各发各的 ------------------------------------------------


async def test_the_longest_kept_requests_are_removed_first(db_session: AsyncSession) -> None:
    bot, user, _, _ = await owner(db_session)
    now = utcnow()
    rows = [
        CredentialRequest(
            bot_id=bot.id,
            user_id=user.id,
            origin_kind="chat",
            origin_chat_id="oc_private",
            origin_chat_type="single",
            fields=BODY["fields"],
            purpose="查询",
            save=True,
            status="submitted",
            created_at=now - service.RETENTION - timedelta(days=days),
            expires_at=now,
        )
        for days in (2, 3, 1)
    ]
    db_session.add_all(rows)
    await db_session.commit()
    left = {row.id for row in rows}
    # 一轮只删一批，从最早的删起，下一轮接着删。
    for oldest in (rows[1], rows[0], rows[2]):
        assert await service.cleanup(db_session, now, limit=1) == 1
        await db_session.commit()
        left.remove(oldest.id)
        assert set(await db_session.scalars(select(CredentialRequest.id))) == left


async def test_each_form_of_one_conversation_resumes_it_and_a_cancelled_one_stays_cancelled(
    db_session: AsyncSession,
) -> None:
    bot, user, task, cipher = await owner(db_session)
    await seed_chat_session(db_session, bot, task)
    cap = cap_for(bot, user, task)
    dropped = await _waiting(db_session, cipher, cap)
    await service.cancel(db_session, dropped.id, "不填了")
    await db_session.commit()
    filled = []
    # 填完一张、对话接着做，又要了一次：第二张填完照样续接。
    for _ in range(2):
        row = await _waiting(db_session, cipher, cap)
        await service.submit(db_session, cipher, row.id, actor_id=user.id, values=VALUES)
        await db_session.commit()
        filled.append(str(row.id))
    assert len(set(filled)) == 2
    assert set(await _resumes(db_session)) == set(filled)
    for request_id in filled:
        [card] = await card_updates(db_session, f"om_{request_id}")
        assert "AI 员工会继续之前的任务" in card
    await db_session.refresh(dropped)
    assert (dropped.status, dropped.resume_task_id) == ("cancelled", None)


async def test_every_delivery_reports_its_own_result(
    client: Any, app: Any, db_session: AsyncSession, fake: Any
) -> None:
    bot, user, _ = await delivery.seed(db_session)
    group = await chat_task(
        db_session, bot, "设密码", sender="owner_pid", chat_type="group", chat_id="oc_group"
    )
    # 群里发起、没有会话可以续接：结果只能私聊告诉本人；两次结果不同，两条都要收到。
    for sent in (True, False):
        asked = await client.post(
            delivery.URL,
            json=delivery.BODY,
            headers=delivery.headers(app, cap_for(bot, user, group)),
        )
        assert asked.status_code == 202, asked.text
        row = await db_session.scalar(
            select(CredentialRequest).where(CredentialRequest.status == "open")
        )
        assert row is not None
        await service.submit(
            db_session,
            app.state.cipher,
            row.id,
            actor_id=user.id,
            values={"DEMO_SECRET": delivery.SECRET},
        )
        outcome = {"status": 200, "ok": True, "maybe_sent": True, "brief": ""}
        if not sent:
            outcome = service.interrupted_outcome(sending=False)
        await service.delivered(db_session, row, bot, user, outcome)
        await db_session.commit()
    done, not_sent = await told(db_session)
    assert "成功" in done
    assert "没有提交" in not_sent


async def test_each_group_is_told_where_its_form_went(db_session: AsyncSession) -> None:
    bot, user, task, cipher = await owner(db_session, chat_type="group")
    again = await chat_task(
        db_session, bot, "再查一下", sender="owner_pid", chat_type="group", chat_id="oc_second"
    )
    other = {**BODY, "fields": [{"key": "DEMO_OTHER", "label": "另一个", "secret": True}]}
    for origin, body in ((task, BODY), (again, BODY), (task, BODY), (task, other)):
        await service.open_request(
            db_session, cipher, cap_for(bot, user, origin), body, base_url=BASE
        )
    await db_session.commit()
    items = list(await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id)))
    # 第三次是同一个群里重复索取：不再发表单，也不再提示；第四次要的是别的，照样提示。
    groups = [i.target["chat_id"] for i in items if i.payload == {"markdown": cards.GROUP_NOTICE}]
    assert groups == ["oc_group", "oc_second", "oc_group"]
    assert [i.target["chat_id"] for i in items if "card" in i.payload] == ["oc_private"] * 3


async def test_each_credential_the_platform_needs_gets_its_own_form(
    db_session: AsyncSession,
) -> None:
    bot, user, _, _ = await owner(db_session)
    now = utcnow()
    later = now + policy.PLATFORM_REQUEST_TTL
    # 没填之前重复要同一份不再发；一直没填、过期之后再要，另发一张。
    for key, at in (
        ("DEMO_TOKEN", now),
        ("OTHER_TOKEN", now),
        ("DEMO_TOKEN", now),
        ("DEMO_TOKEN", later),
    ):
        asked = await service.ask_by_platform(
            db_session,
            bot,
            user,
            fields=[{"key": key, "label": key, "secret": True}],
            purpose="发布",
            base_url=BASE,
            now=at,
        )
        assert asked is not None and asked.request_outbox_id is not None
    await db_session.commit()
    sent = list(await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id)))
    assert [i.target for i in sent] == [{"user_id": "owner_pid"}] * 3
    for item, key in zip(sent, ("DEMO_TOKEN", "OTHER_TOKEN", "DEMO_TOKEN"), strict=True):
        assert key in json.dumps(item.payload)


async def test_the_card_follows_a_delivery_to_its_result(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine, fake: Any
) -> None:
    bot, user, task = await delivery.seed(db_session)
    await seed_chat_session(db_session, bot, task)
    asked = await client.post(
        delivery.URL,
        json=delivery.BODY,
        headers=delivery.headers(app, cap_for(bot, user, task)),
    )
    assert asked.status_code == 202, asked.text
    row = await db_session.scalar(select(CredentialRequest))
    assert row is not None
    form = await db_session.get(OutboxItem, row.request_outbox_id)
    assert form is not None
    form.status, form.payload = "sent", {**form.payload, "_feishu_message_id": "om_form"}
    await db_session.commit()
    await service.submit(
        db_session,
        app.state.cipher,
        row.id,
        actor_id=user.id,
        values={"DEMO_SECRET": delivery.SECRET},
    )
    await db_session.commit()
    await delivery.run_delivery(db_session, db_engine, row)
    submitting, done = await card_updates(db_session, "om_form")
    assert "已提交" not in submitting
    assert "已提交" in done and "成功" in done
    # 续接也只排一次。
    resumed = await db_session.scalars(select(Task).where(Task.kind == service.RESUME_KIND))
    assert [t.status in tasks.OPEN for t in resumed] == [True]
