"""群里的飞书文档：哪些链接能以提问人身份读、本群看不看得到查不清时怎么办、刚授权完接着读、共享卡。"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.chat.card_replies import REPLY_BUTTON
from coreman.core.db.models import (
    FeishuAuthWait,
    FeishuDocConsent,
    FeishuPersonalGrant,
    InboundEvent,
    OutboxItem,
    User,
    UserIdentity,
)
from coreman.core.feishu_docs import consent
from coreman.core.feishu_personal import service
from tests.api.test_feishu_group_docs import (
    DOC,
    OPEN,
    OTHER,
    READ_SCOPES,
    SUPPORTED,
    URL,
    app_scopes,
    click,
    configure,
    connected,
    connected_scopes,
    group,
    headers,
    pending_card,
    permissions,
    raw_doc,
    tenant,
    user_fetch,
)
from tests.api.test_feishu_inflow import device
from tests.api.test_feishu_personal import grant, rpc, value
from tests.api.test_feishu_personal_worker import intake_for
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import build_ctx


async def ask(client, app, task, tool="feishu_doc_read", **arguments):
    return value(
        await client.post(
            URL, headers=await headers(app, task), json=rpc(tool, arguments or {"url": DOC})
        )
    )


@pytest.mark.parametrize("origin", ["another_group", "over_a_day_ago"])
async def test_only_links_posted_here_within_a_day_are_read_as_the_asker(
    client, app, db_session, origin
):
    bot, user, earlier = await group(db_session, app)
    await connected(db_session, app, bot, user)
    await tasks.finish(db_session, earlier.id, status="succeeded")
    await db_session.commit()
    # 同一个人在本群接着问，这句话里没有链接。
    task = await chat_task(
        db_session, bot, "按文档改", sender="human", chat_type="group", chat_id="oc_group"
    )
    posted = await db_session.get(InboundEvent, earlier.inbound_event_id)
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    event.payload, event.sender_open_id = posted.payload, posted.sender_open_id
    now = datetime.now(UTC)
    if origin == "another_group":
        posted.chat_id = "oc_elsewhere"
    else:
        posted.received_at = now - timedelta(hours=25)
    await db_session.commit()
    with respx.mock as mock:
        tenant(mock)
        permissions(mock)
        fetched = user_fetch(mock)
        refused = await ask(client, app, task)
        assert refused["error"] == "no_access" and refused["reason"] == "link_not_from_chat"
        assert not fetched.called
        # 同一条消息换成在本群、一天之内发的，就读得到。
        posted.chat_id, posted.received_at = "oc_group", now - timedelta(hours=23)
        await db_session.commit()
        assert (await ask(client, app, task))["read_as"] == "requester"


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(400, json={"code": 232011, "msg": "no permission"}),
        # 接口正常但没说是不是外部群，同样算查不清。
        httpx.Response(200, json={"code": 0, "data": {}}),
    ],
    ids=["refused", "unstated"],
)
async def test_a_group_that_cannot_be_checked_may_have_outsiders(client, app, db_session, answer):
    bot, user, task = await group(db_session, app)
    await connected(db_session, app, bot, user)
    with respx.mock as mock:
        tenant(mock)
        permissions(mock, entity="tenant_readable")
        asked = mock.get(f"{OPEN}/im/v1/chats/oc_group").mock(return_value=answer)
        as_app = raw_doc(mock)
        user_fetch(mock)
        out = await ask(client, app, task)
    # 组织内可读的文档：不用应用身份替整个群读，改以提问人自己的身份读。
    assert asked.called and not as_app.called
    assert out["read_as"] == "requester"


async def authorizing(db_session, app, bot, user):
    """授权链接已经发出去、本人还没点完。"""
    await connected(db_session, app, bot, user)
    row = (await db_session.scalars(select(FeishuPersonalGrant))).one()
    row.status, row.token_enc, row.scopes = "pending", None, []
    row.pending_enc = app.state.cipher.encrypt(
        json.dumps({"device_code": "device", "url": "https://accounts.feishu.cn/verify"}),
        service._aad(row, "pending_enc"),
    )
    row.pending_expires_at = datetime.now(UTC) + timedelta(minutes=10)
    row.next_poll_at = None
    await db_session.commit()
    return row


async def test_the_asker_can_read_right_after_finishing_authorization(client, app, db_session):
    bot, user, task = await group(db_session, app)
    row = await authorizing(db_session, app, bot, user)
    with respx.mock as mock:
        tenant(mock)
        permissions(mock)
        mock.post(service.TOKEN_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "fresh-token",
                    "refresh_token": "refresh",
                    "expires_in": 7200,
                    "scope": " ".join(READ_SCOPES),
                },
            )
        )
        who = {"user_id": "human", "open_id": "ou_human", "tenant_key": "tenant-test"}
        mock.get(f"{OPEN}/authen/v1/user_info").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": who})
        )
        fetched = user_fetch(mock)
        out = await ask(client, app, task)
    assert out["content"] == "# 方案" and out["read_as"] == "requester"
    assert fetched.calls[0].request.headers["authorization"] == "Bearer fresh-token"
    # 授权已经成了，不再发卡、不再登记等待。
    assert (await db_session.scalars(select(OutboxItem))).all() == []
    assert (await db_session.scalars(select(FeishuAuthWait))).all() == []
    await db_session.refresh(row)
    assert row.status == "connected"


async def test_a_refused_authorization_is_offered_again(client, app, db_session, monkeypatch):
    bot, user, task = await group(db_session, app)
    await authorizing(db_session, app, bot, user)
    monkeypatch.setattr(service.permissions, "app_user_scopes", app_scopes)
    with respx.mock as mock:
        tenant(mock)
        permissions(mock)
        # 本人在授权页点了拒绝。
        mock.post(service.TOKEN_URL).mock(
            return_value=httpx.Response(200, json={"error": "access_denied"})
        )
        device(mock)
        out = await ask(client, app, task)
    assert out["status"] == "authorization_sent"
    item = (await db_session.scalars(select(OutboxItem))).one()
    assert item.target == {"user_id": "human"}
    assert (await db_session.scalars(select(FeishuAuthWait))).one().status == "waiting"


async def test_asking_twice_to_share_the_same_documents_posts_one_card(client, app, db_session):
    bot, user, task = await group(db_session, app, text=f"看下 {DOC} 和 {OTHER}")
    await connected(db_session, app, bot, user)

    async def offer(*urls):
        return (await ask(client, app, task, "feishu_doc_offer_share", urls=list(urls)))["status"]

    async def cards():
        return len((await db_session.scalars(select(OutboxItem.id))).all())

    assert await offer(DOC, OTHER) == "access_requested"
    assert await offer(OTHER, DOC) == "already_requested"
    row = (await db_session.scalars(select(FeishuDocConsent))).one()
    assert row.status == "pending" and await cards() == 1
    # 不是同样几篇，或者上一张已经过期点不动了，才另发一张。
    assert await offer(DOC) == "access_requested"
    row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await db_session.commit()
    assert await offer(DOC, OTHER) == "access_requested"
    assert await cards() == 3


@pytest.mark.parametrize("belongs_to", ["another_group", "a_colleague"])
async def test_a_card_waiting_elsewhere_does_not_replace_this_one(
    client, app, db_session, belongs_to
):
    """同一篇文档在别的群、或同事名下已有待点的卡：本人在本群看不到、点不了，仍要另发一张。"""
    bot, user, task = await group(db_session, app)
    await connected(db_session, app, bot, user)
    first = await ask(client, app, task, "feishu_doc_offer_share", urls=[DOC])
    assert first["status"] == "access_requested"
    waiting = (await db_session.scalars(select(FeishuDocConsent))).one()
    if belongs_to == "another_group":
        waiting.chat_id = "oc_elsewhere"
    else:
        colleague = User(login_name="colleague", display_name="Colleague", source="sync")
        db_session.add(colleague)
        await db_session.flush()
        waiting.user_id = colleague.id
    await db_session.commit()
    again = await ask(client, app, task, "feishu_doc_offer_share", urls=[DOC])
    assert again["status"] == "access_requested"
    assert len((await db_session.scalars(select(OutboxItem.id))).all()) == 2


@pytest.mark.parametrize("missing", ["connection", "sharing_permission"])
async def test_sharing_is_not_offered_when_the_asker_cannot_share(client, app, db_session, missing):
    bot, user, task = await group(db_session, app)
    if missing == "sharing_permission":
        await connected(db_session, app, bot, user)
        await connected_scopes(db_session, ["docx:document:readonly"])
    out = await ask(client, app, task, "feishu_doc_offer_share", urls=[DOC])
    assert out["error"] == "share_unavailable"
    assert (await db_session.scalars(select(FeishuDocConsent))).all() == []
    assert (await db_session.scalars(select(OutboxItem))).all() == []


async def after_click(db_session, db_engine, bot, turn, label=consent.SHARE):
    """点击开启的那一轮开场，返回交给 AI 员工的说明。"""
    intake = await intake_for(db_session, bot, turn, label, SUPPORTED)
    ctx = build_ctx(db_engine, turn)
    ctx.turn_notes = []
    await configure(db_session, ctx, intake, uuid.uuid4(), "", {})
    await db_session.commit()
    return ctx.turn_notes


def share_route(mock, token="DocToken1234", *, allowed=True):
    answer = httpx.Response(200, json={"code": 0, "data": {}})
    if not allowed:
        answer = httpx.Response(403, json={"code": 1063002, "msg": "permission denied"})
    return mock.post(f"{OPEN}/drive/v1/permissions/{token}/members").mock(return_value=answer)


@pytest.mark.parametrize("some_shared", [True, False])
async def test_a_failed_share_is_not_reported_as_done(app, db_session, db_engine, some_shared):
    bot, user, task = await group(db_session, app, text=f"看下 {DOC} 和 {OTHER}")
    row = await pending_card(db_session, app, bot, user, task)
    row.tokens, row.urls = ["DocToken1234", "OtherToken99"], [DOC, OTHER]
    await db_session.commit()
    turn = await click(db_session, bot, task, consent.SHARE)
    with respx.mock as mock:
        share_route(mock, allowed=some_shared)
        share_route(mock, "OtherToken99", allowed=False)
        (note,) = await after_click(db_session, db_engine, bot, turn)
    done, _, failed = note.partition("共享给本群没有成功")
    assert OTHER in failed and "已把本群加为" not in failed
    assert (DOC in failed) is not some_shared
    assert (f"已把本群加为这些文档的可阅读协作者：{DOC}。" in done) is some_shared
    await db_session.refresh(row)
    assert row.shared is some_shared


async def test_a_share_after_disconnecting_is_not_reported_as_done(app, db_session, db_engine):
    bot, user, task = await group(db_session, app)
    row = await pending_card(db_session, app, bot, user, task)
    # 发卡之后、点击之前，本人的飞书授权失效了。
    authorization = (await db_session.scalars(select(FeishuPersonalGrant))).one()
    authorization.status, authorization.token_enc = "expired", None
    await db_session.commit()
    turn = await click(db_session, bot, task, consent.SHARE)
    with respx.mock as mock:
        shared = share_route(mock)
        (note,) = await after_click(db_session, db_engine, bot, turn)
    assert not shared.called
    assert "已把本群加为" not in note
    assert DOC in note.partition("共享给本群没有成功")[2]
    await db_session.refresh(row)
    assert row.shared is False


@pytest.mark.parametrize(
    ("sender", "requester"),
    [("colleague", "human"), ("colleague", "colleague"), ("human", "colleague")],
    ids=["someone_elses_button", "someone_elses_card", "button_for_another_person"],
)
async def test_only_the_asker_can_answer_the_share_card(
    app, db_session, db_engine, sender, requester
):
    bot, user, task = await group(db_session, app)
    row = await pending_card(db_session, app, bot, user, task)
    # 平台认识、自己也连接过飞书的另一位同事。
    colleague = User(login_name="colleague", display_name="Colleague", source="sync")
    db_session.add(colleague)
    await db_session.flush()
    identity = {"platform_user_id": "colleague", "open_id": "ou_colleague"}
    db_session.add(UserIdentity(user_id=colleague.id, platform="feishu", **identity))
    allowed = {"scopes": READ_SCOPES, "requested_scopes": READ_SCOPES}
    await grant(db_session, app, bot, colleague, authorization_level="all", **allowed, **identity)
    turn = await click(db_session, bot, task, consent.SHARE, sender=sender)
    event = await db_session.get(InboundEvent, turn.inbound_event_id)
    button = {**event.reply_context[REPLY_BUTTON], "requester": requester}
    event.reply_context = {**event.reply_context, REPLY_BUTTON: button}
    await db_session.commit()
    with respx.mock as mock:
        shared = share_route(mock)
        assert await after_click(db_session, db_engine, bot, turn) == []
    assert not shared.called
    await db_session.refresh(row)
    assert (row.status, row.shared, row.decided_at) == ("pending", False, None)


@pytest.mark.parametrize("card", ["expired", "answered", "another_message", "sharing_not_offered"])
async def test_a_card_that_no_longer_applies_shares_nothing(app, db_session, db_engine, card):
    bot, user, task = await group(db_session, app)
    row = await pending_card(db_session, app, bot, user, task)
    if card == "expired":
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    if card == "answered":
        row.status = "declined"
    if card == "sharing_not_offered":
        row.share_offered = False
    await db_session.commit()
    message = "om_elsewhere" if card == "another_message" else "om_card"
    turn = await click(db_session, bot, task, consent.SHARE, card_message=message)
    with respx.mock as mock:
        shared = share_route(mock)
        assert await after_click(db_session, db_engine, bot, turn) == []
    assert not shared.called
    await db_session.refresh(row)
    assert row.status == ("declined" if card == "answered" else "pending")
    assert row.shared is False
