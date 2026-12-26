"""同一个人接连有几件要他处理的事：每一件都有自己的卡片、提示和后续任务，不会被前一件顶掉。"""

from __future__ import annotations

import dataclasses
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import CredentialRequest, OutboxItem, Task
from coreman.core.personal_credentials import cards, service
from tests.api import test_browser_secret_deliver as browser
from tests.api import test_credential_deliver as typed
from tests.api import test_personal_schedule_api as schedule_api
from tests.api.conftest import login_existing
from tests.api.test_browser_secret_deliver import bridge, business, fake
from tests.api.test_wecom_personal import setup as wecom_setup
from tests.fakes.browser_bridge import FakeBridge
from tests.integration.credential_helpers import cap_for, login_app, seed_chat_session
from tests.integration.lockstep import at_once

# 沿用这几个夹具。
__all__ = ["bridge", "business", "fake"]

SECOND_TICKET = "bsec_demo00000002"


async def sent(session: AsyncSession) -> list[OutboxItem]:
    rows = await session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "send").order_by(OutboxItem.id)
    )
    return list(rows)


async def requested(session: AsyncSession) -> list[CredentialRequest]:
    rows = await session.scalars(select(CredentialRequest).order_by(CredentialRequest.created_at))
    return list(rows)


async def delivery_jobs(session: AsyncSession) -> list[tuple[str, bool]]:
    """投递队列里每一项是哪个请求的、是不是作废。"""
    rows = await session.scalars(
        select(Task).where(Task.kind == service.DELIVER_KIND).order_by(Task.id)
    )
    return [(t.payload["credential_request_id"], bool(t.payload.get("discard"))) for t in rows]


async def two_browser_secrets(
    client: Any, app: Any, db_session: AsyncSession, bridge: FakeBridge, *, group: bool = False
) -> tuple[Any, list[CredentialRequest]]:
    """同一轮里先后取到两个密钥，各发起一次确认。"""
    bridge.add(SECOND_TICKET, "app-code-112233abc")
    bot, user, task = await browser.seed(db_session, app)
    await seed_chat_session(db_session, bot, task)
    cap = cap_for(bot, user, task)
    if group:
        cap = dataclasses.replace(cap, chat_id="oc_group", chat_type="group")
    for ticket in (browser.TICKET, SECOND_TICKET):
        reply = await client.post(
            browser.URL,
            json={**browser.BODY, "source": {"browser_secret": ticket}},
            headers=browser.headers(app, cap),
        )
        assert reply.status_code == 202, reply.text
    rows = await requested(db_session)
    assert len(rows) == 2
    return user, rows


@pytest.mark.usefixtures("business")
@pytest.mark.parametrize("group", [False, True], ids=["private", "group"])
async def test_each_browser_secret_has_its_own_confirm_card(
    client: Any, app: Any, db_session: AsyncSession, bridge: FakeBridge, group: bool
) -> None:
    _, rows = await two_browser_secrets(client, app, db_session, bridge, group=group)

    items = await sent(db_session)
    confirm = [i for i in items if "card" in i.payload]
    assert [i.target["chat_id"] for i in confirm] == ["oc_private"] * 2
    assert {r.request_outbox_id for r in rows} == {i.id for i in confirm}
    for row in rows:
        [mine] = [i for i in confirm if i.id == row.request_outbox_id]
        assert str(row.id) in str(mine.payload)
    # 在群里发起的，群里每次都说一声去私聊确认；私聊里发起的不用多说。
    notices = [i for i in items if "card" not in i.payload]
    assert [(i.target["chat_id"], i.payload["markdown"]) for i in notices] == (
        [("oc_group", cards.BROWSER_GROUP_NOTICE)] * 2 if group else []
    )


@pytest.mark.usefixtures("business")
@pytest.mark.parametrize("decline", [False, True], ids=["confirm", "cancel"])
async def test_each_answered_browser_secret_is_delivered_or_discarded(
    client: Any, app: Any, db_session: AsyncSession, bridge: FakeBridge, decline: bool
) -> None:
    user, rows = await two_browser_secrets(client, app, db_session, bridge)

    for expected in ("declined", "expired") if decline else ("saved", "duplicate"):
        for row in rows:
            async with app.state.session_factory() as session:
                if decline:
                    done = await service.decline(session, row.id, actor_id=user.id)
                else:
                    done = await service.confirm(session, row.id, actor_id=user.id, via_card=True)
                await session.commit()
            assert done.status == expected
    assert await delivery_jobs(db_session) == [(str(row.id), decline) for row in rows]


async def test_each_submitted_form_is_delivered_once(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811 夹具
) -> None:
    await login_app(db_session, "feishu")
    bot, user, task = await typed.seed(db_session)
    await seed_chat_session(db_session, bot, task)
    auth = typed.headers(app, cap_for(bot, user, task))
    for number in ("42", "43"):
        deliver = {**typed.DELIVER, "path_params": {"id": number}}
        reply = await client.post(typed.URL, json={**typed.BODY, "deliver": deliver}, headers=auth)
        assert reply.status_code == 202, reply.text
    rows = await requested(db_session)
    await login_existing(client, db_session, user)

    for row in rows:
        replies = await at_once(
            db_engine,
            select(CredentialRequest.id).where(CredentialRequest.id == row.id),
            *(
                client.post(
                    f"/api/me/credential-requests/{row.id}/submit",
                    json={"values": {"DEMO_SECRET": typed.SECRET}},
                )
                for _ in range(2)
            ),
        )
        assert [r.status_code for r in replies] == [200, 409]
        assert "正在直接提交" in replies[0].json()["data"]["message"]
    assert await delivery_jobs(db_session) == [(str(row.id), False) for row in rows]


@pytest.mark.parametrize("platform", ["feishu", "wecom"])
async def test_each_schedule_draft_has_its_own_card(
    client: Any, app: Any, db_session: AsyncSession, platform: str
) -> None:
    """一句话要设两个定时任务：两张确认卡都要发到，企业微信上每张前面还有一条写明内容的消息。"""
    if platform == "wecom":
        _, user, task = await wecom_setup(db_session, app, chat_type="group")
    else:
        bot, user, _ = await schedule_api.feishu_setup(db_session, app)
        task = await schedule_api.feishu_group_turn(db_session, bot)
    auth = await schedule_api.auth(app, task, user)
    drafts = []
    # 两个任务同名也是两件事。
    for part in ("早报", "晚报"):
        body = schedule_api.body(name="整理", prompt=f"整理{part}")
        reply = await client.post(schedule_api.URL + "/drafts", headers=auth, json=body)
        assert reply.status_code == 200, reply.text
        drafts.append(reply.json()["data"]["draft_id"])

    items = await sent(db_session)
    shown = [str(i.payload["card"]) for i in items if "card" in i.payload]
    assert len(shown) == 2
    for draft, card in zip(drafts, shown, strict=True):
        assert draft in card or uuid.UUID(draft).hex in card
    details = [i.payload["markdown"] for i in items if "card" not in i.payload]
    if platform == "wecom":
        assert len(details) == 2
        assert "整理早报" in details[0] and "整理晚报" in details[1]
        assert ["card" in i.payload for i in items] == [False, True, False, True]
    else:
        assert details == []
