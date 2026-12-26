"""飞书授权没能走完、或用着用着失效：说清楚现在怎么样，并且让本人还能再授权一次。"""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from sqlalchemy import select

from coreman.core.db.models import FeishuAuthWait, FeishuPersonalGrant, OutboxItem
from coreman.core.feishu_personal import inflow, service
from coreman.core.timeutils import utcnow
from tests.api import test_feishu_group_docs as docs
from tests.api.test_feishu_inflow import _revoke, _stub_scopes, device, private_scope
from tests.api.test_feishu_personal import URL, grant, headers, rpc, setup, start_selected, value

OPEN = "https://open.feishu.cn/open-apis"
SEARCH = f"{OPEN}/im/v1/messages/search"


def dead_token(code: int) -> httpx.Response:
    return httpx.Response(
        400, json={"code": code, "msg": "invalid access token", "error": {"log_id": "log-1"}}
    )


@pytest.fixture(autouse=True)
def app_permissions(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_scopes(monkeypatch)


async def the_grant(session: Any) -> FeishuPersonalGrant:
    query = select(FeishuPersonalGrant).execution_options(populate_existing=True)
    return (await session.scalars(query)).one()


async def cards(session: Any) -> list[str]:
    rows = await session.scalars(select(OutboxItem).order_by(OutboxItem.id))
    return [json.dumps(row.payload["card"], ensure_ascii=False) for row in rows]


# 点「升级授权」


async def offered(app: Any, session: Any, *needs: str) -> tuple[Any, FeishuAuthWait]:
    """本人只授权了读消息，先后要用到 `needs`：私聊里留着一张「升级授权」卡。"""
    bot, user, task = await setup(session, app)
    await grant(session, app, bot, user, authorization_level="messages_readonly")
    scope = await private_scope(session, task, user)
    for need in needs:
        out = await inflow.request(session, app.state.cipher, scope, need=need)
        assert out["status"] in ("upgrade_offered", "authorization_sent")
    await session.commit()
    return bot, (await session.scalars(select(FeishuAuthWait))).one()


async def click(app: Any, session: Any, bot: Any, wait: FeishuAuthWait) -> str:
    inbound = SimpleNamespace(
        id=1,
        chat_id="oc_private",
        reply_context={"message_id": "om_card"},
        sender_platform_user_id="human",
        sender_open_id="ou_human",
        payload={"raw": {"header": {"tenant_key": "tenant-test"}}},
    )
    outcome = await inflow.handle_upgrade(
        session,
        SimpleNamespace(cipher=app.state.cipher),
        bot,
        inbound,
        {"level": str(wait.id), "event_key": inflow.UPGRADE_EVENT},
    )
    await session.commit()
    return outcome


async def updated(session: Any) -> OutboxItem:
    return (await session.scalars(select(OutboxItem).where(OutboxItem.kind == "card_update"))).one()


@pytest.mark.parametrize("ended", ["past_the_deadline", "already_resumed", "origin_deleted"])
async def test_clicking_an_old_upgrade_card_keeps_the_current_authorization(app, db_session, ended):
    """几小时前的旧卡：没有等着续接的事了，不能为它作废还能用的授权。"""
    bot, wait = await offered(app, db_session, "general")
    if ended == "past_the_deadline":
        wait.expires_at = utcnow() - timedelta(seconds=1)
    elif ended == "already_resumed":
        wait.status = "resumed"
    else:
        wait.origin_task_id = None
    await db_session.commit()
    with respx.mock(assert_all_called=False) as mock:
        link = device(mock)
        revoke = mock.post("https://accounts.feishu.cn/oauth/v1/revoke").respond(200, json={})
        assert await click(app, db_session, bot, wait) == "expired"
    assert not link.called and not revoke.called
    row = await the_grant(db_session)
    assert row.status == "connected" and row.token_enc
    assert row.authorization_level == "messages_readonly"
    card = await updated(db_session)
    assert card.target == {"chat_id": "oc_private", "message_id": "om_card"}
    assert "已过期" in str(card.payload) and "open_url" not in str(card.payload)
    if ended == "past_the_deadline":
        await db_session.refresh(wait)
        assert wait.status == "expired"


async def test_one_click_covers_everything_asked_for_while_waiting(app, db_session, monkeypatch):
    """先要读文档、后又要代发消息：点一次就按代发授权；之后再提读文档也不往回降。"""

    async def scopes(*args: Any, **kwargs: Any) -> list[str]:
        return ["docx:document", "im:message", "im:message.send_as_user", "offline_access"]

    monkeypatch.setattr(service.permissions, "app_user_scopes", scopes)
    bot, wait = await offered(app, db_session, "general", "send_messages", "general")
    assert wait.need == "send_messages"
    with respx.mock as mock:
        link = device(mock)
        _revoke(mock)
        assert await click(app, db_session, bot, wait) == "personal_authorization_pending"
    asked = parse_qs(link.calls[0].request.content.decode())["scope"][0].split()
    assert "im:message.send_as_user" in asked
    assert (await the_grant(db_session)).authorization_level == "all"


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500, text="busy"),
        httpx.Response(400, json={"error": "invalid_scope", "code": 20084}),
    ],
    ids=["feishu_down", "refused"],
)
async def test_a_click_that_cannot_get_a_link_says_so(app, db_session, answer):
    bot, wait = await offered(app, db_session, "general")
    with respx.mock as mock:
        mock.post("https://accounts.feishu.cn/oauth/v1/device_authorization").mock(
            return_value=answer
        )
        _revoke(mock)
        outcome = await click(app, db_session, bot, wait)
    assert outcome == "personal_authorization_unavailable"
    text = str((await updated(db_session)).payload)
    assert "暂时无法生成授权链接。稍后再告诉我一次要做的事" in text and "open_url" not in text


# 授权进行中


async def pending(client: Any, app: Any, session: Any, mock: Any) -> tuple[Any, Any, Any]:
    """本人拿到了授权链接还没点完：返回链接接口、本人与这一轮。"""
    _, user, task = await setup(session, app)
    link = device(mock)
    await start_selected(session, app, task, user)
    return link, user, task


async def status(client: Any, app: Any, task: Any, user: Any) -> dict[str, Any]:
    auth = await headers(app, task, user)
    asked = rpc("feishu_authorization_status")
    return value(await client.post(URL, headers=auth, json=asked))


async def authorize_again(client: Any, app: Any, session: Any, task: Any, user: Any) -> None:
    """换一条新链接发给本人，而不是接着用那条已经没用的。"""
    auth = await headers(app, task, user)
    out = value(await client.post(URL, headers=auth, json=rpc("feishu_authorize")))
    assert out["status"] == "authorization_sent"
    [card] = await cards(session)
    assert "一键授权" in card


async def test_slow_down_widens_the_polling_interval(client, app, db_session):
    with respx.mock as mock:
        _, user, task = await pending(client, app, db_session, mock)
        token = mock.post(service.TOKEN_URL).mock(
            return_value=httpx.Response(400, json={"error": "slow_down"})
        )
        before = utcnow()
        first = await status(client, app, task, user)
        assert first["status"] == "pending" and first["retry_after"] == 10
        row = await the_grant(db_session)
        assert row.next_poll_at >= before + timedelta(seconds=10)
        # 还没到下一次该查的时候：直接答还在等，不去问飞书。
        row.next_poll_at = utcnow() + timedelta(hours=1)
        await db_session.commit()
        assert (await status(client, app, task, user))["status"] == "pending"
        assert token.call_count == 1
        # 一直被要求放慢也有上限，不会拖到链接过期都没查。
        row = await the_grant(db_session)
        row.poll_interval, row.next_poll_at = 58, None
        await db_session.commit()
        assert (await status(client, app, task, user))["retry_after"] == 60


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(400, json={"error": "access_denied"}),
        httpx.Response(200, json={"code": 20050, "msg": "system error"}),
    ],
    ids=["refused_by_the_owner", "no_token_in_the_reply"],
)
async def test_an_authorization_that_failed_can_be_started_over(client, app, db_session, answer):
    """本人在飞书页面点了拒绝，或飞书没给出令牌：如实说没成，不再说「请先完成授权」。"""
    with respx.mock as mock:
        link, user, task = await pending(client, app, db_session, mock)
        mock.post(service.TOKEN_URL).mock(return_value=answer)
        out = await status(client, app, task, user)
        assert out == {"error": "authorization_failed"}
        row = await the_grant(db_session)
        assert row.status == "expired" and not row.pending_enc and not row.token_enc
        await authorize_again(client, app, db_session, task, user)
        assert link.call_count == 2


async def test_a_link_past_its_deadline_can_be_replaced(client, app, db_session):
    with respx.mock as mock:
        link, user, task = await pending(client, app, db_session, mock)
        row = await the_grant(db_session)
        row.pending_expires_at = utcnow() - timedelta(seconds=1)
        await db_session.commit()
        # 没有登记查结果的接口：过期的设备码不再拿去问飞书。
        assert (await status(client, app, task, user))["status"] == "expired"
        row = await the_grant(db_session)
        assert row.status == "expired" and not row.pending_enc
        await authorize_again(client, app, db_session, task, user)
        assert link.call_count == 2


# 用着用着失效


async def search(client: Any, app: Any, task: Any, user: Any) -> dict[str, Any]:
    auth = await headers(app, task, user)
    asked = rpc("feishu_search_messages", {"query": "budget"})
    return value(await client.post(URL, headers=auth, json=asked))


@pytest.mark.parametrize("code", [99991663, 99991668, 99991671, 99991677, "no_refresh_token"])
async def test_a_dead_token_asks_for_authorization_right_away(client, app, db_session, code):
    """本人在飞书里取消了授权，或令牌到期又没法刷新：立刻改为要求重新授权。"""
    bot, user, task = await setup(db_session, app)
    row = await grant(db_session, app, bot, user)
    with respx.mock as mock:
        if code == "no_refresh_token":
            service.save_tokens(
                app.state.cipher, row, {"access_token": "user-secret"}, "app-secret"
            )
            row.expires_at = utcnow() - timedelta(seconds=1)
            await db_session.commit()
        else:
            mock.post(SEARCH).mock(return_value=dead_token(code))
        assert await search(client, app, task, user) == {"error": "authorization_required"}
        # 已经落库：不留着死令牌，下一次也不再拿它去试。
        row = await the_grant(db_session)
        assert row.status == "expired" and row.token_enc is None and row.scopes == []
        asked = len(mock.calls)
        assert await search(client, app, task, user) == {"error": "authorization_required"}
        assert len(mock.calls) == asked
        device(mock)
        await authorize_again(client, app, db_session, task, user)


async def test_a_dead_token_in_a_group_sends_the_asker_a_new_card(client, app, db_session):
    bot, user, task = await docs.group(db_session, app)
    await docs.connected(db_session, app, bot, user)
    with respx.mock as mock:
        docs.tenant(mock)
        docs.permissions(mock)
        mock.post(f"{OPEN}/docs_ai/v1/documents/DocToken1234/fetch").mock(
            return_value=dead_token(99991668)
        )
        device(mock)
        out = value(
            await client.post(
                docs.URL,
                headers=await docs.headers(app, task),
                json=rpc("feishu_doc_read", {"url": docs.DOC}),
            )
        )
    assert out["status"] == "authorization_sent"
    [item] = await db_session.scalars(select(OutboxItem))
    assert item.target == {"user_id": "human"} and "一键授权" in str(item.payload["card"])


async def test_credentials_in_a_reply_never_reach_the_model(client, app, db_session):
    """消息里恰好贴着本人的令牌或应用密钥：换掉这几个值，其余内容照常给。"""
    bot, user, task = await setup(db_session, app)
    await grant(db_session, app, bot, user)
    found = {
        "message_id": "om_one",
        "body": {"content": "令牌 user-secret，刷新用 refresh-secret，密钥 app-secret，周五截止"},
        "mentions": [{"id": "ou_1", "name": "user-secret"}],
    }
    with respx.mock as mock:
        mock.post(SEARCH).respond(
            json={"code": 0, "data": {"items": [{"meta_data": {"message_id": "om_one"}}]}}
        )
        mock.get(f"{OPEN}/im/v1/messages/mget").respond(
            json={"code": 0, "data": {"items": [found]}}
        )
        out = await search(client, app, task, user)
    text = json.dumps(out, ensure_ascii=False)
    assert "令牌 [redacted]，刷新用 [redacted]，密钥 [redacted]，周五截止" in text
    assert not any(secret in text for secret in ("user-secret", "refresh-secret", "app-secret"))
