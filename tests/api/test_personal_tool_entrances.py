"""三个飞书、企业微信工具入口（群文档、飞书个人、企业微信个人）的公共约定：握手、谁能进、出错时怎么答。"""

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import delete, select, update

from coreman.api import mcp_rpc
from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.db.models import (
    ChatSession,
    FeishuAuthWait,
    FeishuPersonalGrant,
    OutboxItem,
    WecomPersonalBinding,
)
from coreman.core.feishu_docs import policy as docs_policy
from coreman.core.feishu_docs import write_policy
from coreman.core.feishu_personal import policy as feishu_policy
from coreman.core.feishu_personal import service as feishu_service
from coreman.core.wecom_personal import gateway
from tests.api import test_feishu_group_docs as docs
from tests.api import test_feishu_personal as feishu
from tests.api import test_wecom_personal as wecom
from tests.api.test_feishu_inflow import DEVICE

SERVERS = {
    docs.URL: "coreman-feishu-docs",
    feishu.URL: "coreman-feishu-personal",
    wecom.URL: "coreman-wecom-personal",
}
ENTRANCES = pytest.mark.parametrize("url", SERVERS, ids=["docs", "feishu", "wecom"])
MODERN = mcp_rpc.MODERN_VERSIONS[0]
# 上游异常里可能带着的东西：不能回给调用方，也不能进日志。
PRIVATE = "secret-token-from-upstream"


async def auth(url, app, db_session):
    """这个入口的一轮真人对话和它的有效凭据。"""
    if url == docs.URL:
        _, _, task = await docs.group(db_session, app)
        return await docs.headers(app, task)
    if url == feishu.URL:
        _, user, task = await feishu.setup(db_session, app)
        return await feishu.headers(app, task, user)
    _, user, task = await wecom.setup(db_session, app)
    await wecom.bind(db_session, app, user)
    return await wecom.headers(app, task, user)


def message(method, params=None):
    return {"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}}


@ENTRANCES
async def test_a_client_can_open_a_session(client, app, db_session, url):
    good = await auth(url, app, db_session)
    opened = await client.post(
        url,
        headers=good,
        json=message(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "cli", "version": "1"},
            },
        ),
    )
    assert opened.status_code == 200, opened.text
    body = opened.json()
    assert body["id"] == 7 and "error" not in body
    assert body["result"]["serverInfo"]["name"] == SERVERS[url]
    assert body["result"]["protocolVersion"] == "2025-06-18"
    assert body["result"]["capabilities"] == {"tools": {}}
    alive = await client.post(url, headers=good, json=message("ping"))
    assert alive.json() == {"jsonrpc": "2.0", "id": 7, "result": {}}


@ENTRANCES
async def test_a_stateless_client_can_discover_the_service(client, app, db_session, url):
    good = await auth(url, app, db_session)
    found = await client.post(
        url,
        headers={**good, "MCP-Protocol-Version": MODERN, "Mcp-Method": "server/discover"},
        json=message(
            "server/discover",
            {"_meta": {mcp_rpc.META_VERSION: MODERN, mcp_rpc.META_CAPABILITIES: {}}},
        ),
    )
    assert found.status_code == 200, found.text
    result = found.json()["result"]
    assert result["supportedVersions"] == [MODERN] and result["capabilities"] == {"tools": {}}
    assert result["_meta"][mcp_rpc.META_SERVER]["name"] == SERVERS[url]


async def test_group_document_tools_are_listed(client, app, db_session):
    good = await auth(docs.URL, app, db_session)
    listed = await client.post(docs.URL, headers=good, json=message("tools/list"))
    tools = listed.json()["result"]["tools"]
    names = [tool["name"] for tool in tools]
    assert len(names) == len(set(names))
    assert set(names) == {
        "feishu_doc_read",
        "feishu_doc_sheet_read",
        "feishu_doc_base_records",
        "feishu_doc_base_dashboard",
        "feishu_doc_media",
        "feishu_doc_offer_share",
        *write_policy.GROUP_TOOLS,
    }
    assert all(tool["description"] and tool["inputSchema"]["type"] == "object" for tool in tools)
    # 清单不收参数；不认识的方法如实说没有。
    extra = await client.post(docs.URL, headers=good, json=message("tools/list", {"all": True}))
    assert extra.json()["error"]["code"] == -32602
    unknown = await client.post(docs.URL, headers=good, json=message("tools/other"))
    assert unknown.json()["error"]["code"] == -32601


@ENTRANCES
async def test_web_pages_cannot_use_the_entrance(client, app, db_session, url):
    good = await auth(url, app, db_session)
    page = await client.post(
        url, headers={**good, "Origin": "https://example.com"}, json=message("tools/list")
    )
    assert page.status_code == 403
    assert (await client.post(url, headers=good, json=message("tools/list"))).status_code == 200


@ENTRANCES
@pytest.mark.parametrize("credential", ["none", "garbage", "other_entrance", "other_scheme"])
async def test_only_a_credential_issued_for_this_entrance_opens_it(
    client, app, db_session, url, credential
):
    good = (await auth(url, app, db_session))["Authorization"]
    if url == docs.URL:
        elsewhere = feishu_policy.issue_capability(
            app.state.cipher,
            task_id=1,
            user_id=str(uuid.uuid4()),
            context_epoch=uuid.uuid4(),
            base_session_id=uuid.uuid4(),
            ttl_seconds=600,
        )
    else:
        elsewhere = docs_policy.issue_capability(
            app.state.cipher,
            task_id=1,
            chat_id="oc_group",
            session_id=uuid.uuid4(),
            ttl_seconds=600,
        )
    headers = {
        "none": {},
        "garbage": {"Authorization": "Bearer not-a-credential"},
        "other_entrance": {"Authorization": "Bearer " + elsewhere},
        "other_scheme": {"Authorization": good.replace("Bearer ", "Digest ")},
    }[credential]
    response = await client.post(url, headers=headers, json=message("tools/list"))
    assert response.status_code == 401
    assert "result" not in response.json()


@ENTRANCES
async def test_there_is_no_event_stream(client, url):
    # 有的客户端先发 GET 试探长连接：明确说不支持，它才会改用 POST，而不是挂着等。
    response = await client.get(url)
    assert response.status_code == 405
    assert response.headers["allow"] == "POST"


@pytest.fixture
async def outside(app):
    """看得到服务端真实应答的调用方：没处理的异常按 500 返回，不直接抛进用例。"""
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


def assert_hidden(response, caplog):
    assert response.status_code == 502, response.text
    assert PRIVATE not in response.text
    assert PRIVATE not in caplog.text


async def test_a_group_document_failure_is_hidden_and_undone(
    outside, app, db_session, monkeypatch, caplog
):
    good = await auth(docs.URL, app, db_session)
    monkeypatch.setattr(feishu_service.permissions, "app_user_scopes", docs.app_scopes)
    with respx.mock as mock:
        docs.tenant(mock)
        docs.permissions(mock)
        # 提问人没连接过：先建好他的授权行，再去飞书拿授权链接时出错。
        asked = mock.post(DEVICE).mock(side_effect=RuntimeError(PRIVATE))
        response = await outside.post(
            docs.URL, headers=good, json=docs.rpc("feishu_doc_read", {"url": docs.DOC})
        )
    assert asked.called
    assert_hidden(response, caplog)
    for table in (FeishuPersonalGrant, FeishuAuthWait, OutboxItem):
        assert (await db_session.scalars(select(table))).all() == []


async def test_a_personal_feishu_failure_is_hidden_and_undone(
    outside, app, db_session, monkeypatch, caplog
):
    good = await auth(feishu.URL, app, db_session)
    monkeypatch.setattr(feishu_service.permissions, "app_user_scopes", docs.app_scopes)
    row = (await db_session.scalars(select(FeishuPersonalGrant))).one()
    before = (row.status, row.authorization_level, list(row.requested_scopes), row.context_epoch)
    with respx.mock as mock:
        asked = mock.post(DEVICE).mock(side_effect=RuntimeError(PRIVATE))
        response = await outside.post(feishu.URL, headers=good, json=feishu.rpc("feishu_authorize"))
    assert asked.called
    assert_hidden(response, caplog)
    await db_session.refresh(row)
    after = (row.status, row.authorization_level, list(row.requested_scopes), row.context_epoch)
    assert after == before
    assert (await db_session.scalars(select(FeishuAuthWait))).all() == []


async def test_a_personal_wecom_failure_is_hidden_and_undone(outside, app, db_session, caplog):
    good = await auth(wecom.URL, app, db_session)
    checked = datetime.now(UTC) - timedelta(minutes=10)
    row = (await db_session.scalars(select(WecomPersonalBinding))).one()
    row.verified_at = checked
    await db_session.commit()
    with respx.mock as mock:
        # 复核授权人成功（会记下复核时间），真正办事时才出错。
        whoami = wecom.mock_whoami(mock)
        business = mock.post(gateway.BASE_URL + "/todo/list").mock(
            side_effect=RuntimeError(PRIVATE)
        )
        response = await outside.post(wecom.URL, headers=good, json=wecom.call("todo.list"))
    assert whoami.called and business.called
    assert_hidden(response, caplog)
    await db_session.refresh(row)
    assert row.verified_at == checked and row.capabilities == {}


async def test_a_turn_from_a_replaced_feishu_app_is_refused(client, app, db_session):
    """机器人换绑了别的飞书应用：换之前那条消息开的一轮，不能再以本人身份办事。"""
    bot, user, task = await feishu.setup(db_session, app)
    await feishu.grant(db_session, app, bot, user)
    good = await feishu.headers(app, task, user)
    bot.credentials_enc = encrypt_json(
        app.state.cipher, {"app_id": "cli_other", "app_secret": "other-secret"}, CREDENTIALS_AAD
    )
    await db_session.commit()
    with respx.mock as mock:
        response = await client.post(
            feishu.URL, headers=good, json=feishu.rpc("feishu_search_messages", {"query": "x"})
        )
        assert not mock.calls
    assert response.status_code == 403


@pytest.mark.parametrize("change", ["cleared", "restarted"])
async def test_a_reset_wecom_conversation_ends_the_old_credential(client, app, db_session, change):
    """发 /new 会删掉会话，下一条消息另开一个：上一轮还没退出的进程都不能再用旧凭据。"""
    good = await auth(wecom.URL, app, db_session)
    with respx.mock as mock:
        listed = mock.post(gateway.BASE_URL + "/todo/list").mock(
            return_value=wecom.envelope({"items": []})
        )
        before = await client.post(wecom.URL, headers=good, json=wecom.call("todo.list"))
        assert wecom.value(before)["items"] == [] and listed.call_count == 1
        if change == "cleared":
            await db_session.execute(delete(ChatSession))
        else:
            await db_session.execute(update(ChatSession).values(relay_session_id=uuid.uuid4()))
        await db_session.commit()
        after = await client.post(wecom.URL, headers=good, json=wecom.call("todo.list"))
    assert after.status_code == 403
    assert listed.call_count == 1
