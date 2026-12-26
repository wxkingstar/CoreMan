"""Personal Feishu access is private human task scoped, never admin/group scoped."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import select

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.db.models import FeishuPersonalGrant, InboundEvent, User, UserIdentity
from coreman.core.feishu_personal import permissions, policy, service
from tests.integration.credential_helpers import resume_task
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import seed_bot

URL = "/api/runtime/feishu-personal/mcp"


async def setup(session, app, *, chat_type="single", platform="feishu"):
    bot, _, _ = await seed_bot(session)
    bot.platform = platform
    bot.credentials_enc = app.state.cipher.encrypt(
        json.dumps({"app_id": "cli_test", "app_secret": "app-secret"}), CREDENTIALS_AAD
    )
    user = User(login_name="personal-reader", display_name="Reader", source="sync")
    session.add(user)
    await session.flush()
    session.add(
        UserIdentity(
            user_id=user.id, platform="feishu", platform_user_id="human", open_id="ou_human"
        )
    )
    task = await chat_task(
        session,
        bot,
        "read my messages",
        sender="human",
        chat_type=chat_type,
        chat_id="oc_private" if chat_type == "single" else "oc_group",
    )
    event = await session.get(InboundEvent, task.inbound_event_id)
    event.sender_open_id = "ou_human"
    event.payload = {
        **event.payload,
        "sender": {**event.payload["sender"], "sender_type": "user"},
        "raw": {
            "header": {"tenant_key": "tenant-test", "app_id": "cli_test"},
            "event": {
                "sender": {
                    "sender_type": "user",
                    "sender_id": {"user_id": "human", "open_id": "ou_human"},
                },
                "message": {
                    "chat_type": "p2p" if chat_type == "single" else "group",
                    "chat_id": event.chat_id,
                },
            },
        },
    }
    await session.commit()
    return bot, user, task


def rpc(name, arguments=None):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    }


def value(response):
    assert response.status_code == 200, response.text
    return json.loads(response.json()["result"]["content"][0]["text"])


async def headers(app, task, user):
    import uuid

    from coreman.core.chat import sessions
    from coreman.core.feishu_personal.policy import issue_capability

    epoch, sid = uuid.uuid4(), uuid.uuid4()
    async with app.state.session_factory() as session:
        try:
            scope = await policy.task_scope(session, task.id, str(user.id))
            info = await sessions.get_or_create(
                session,
                bot_id=task.bot_id,
                session_key=task.session_key,
                backend="claude",
                ttl_hours=72,
                speaker_user_id=user.id,
            )
            row, _ = await service._row(session, app.state.cipher, scope)
            epoch, sid = row.context_epoch, info.relay_session_id
            await session.commit()
        except (ValueError, service.PersonalError):
            await session.rollback()
    return {
        "Authorization": "Bearer "
        + issue_capability(
            app.state.cipher,
            task_id=task.id,
            user_id=str(user.id),
            context_epoch=epoch,
            base_session_id=sid,
            ttl_seconds=1800,
        )
    }


async def start_selected(session, app, task, user):
    scope = await policy.task_scope(session, task.id, str(user.id))
    await service.begin_selection(session, app.state.cipher, scope)
    result = await service.choose_authorization(session, app.state.cipher, scope, "3")
    await session.commit()
    return result


@pytest.fixture(autouse=True)
def available_personal_scopes(monkeypatch):
    async def scopes(app_id, secret, *, http):
        return service.SCOPES.split()

    monkeypatch.setattr(permissions, "app_user_scopes", scopes)


async def test_mcp_authorize_never_returns_a_link_to_the_agent(client, app, db_session):
    _, user, task = await setup(db_session, app)
    with respx.mock as mock:
        mock.post("https://accounts.feishu.cn/oauth/v1/device_authorization").mock(
            return_value=httpx.Response(
                200,
                json={
                    "device_code": "device",
                    "verification_uri_complete": "https://accounts.feishu.cn/verify",
                    "expires_in": 600,
                    "interval": 5,
                },
            )
        )
        out = value(
            await client.post(
                URL, headers=await headers(app, task, user), json=rpc("feishu_authorize")
            )
        )
    assert out["status"] == "authorization_sent"
    assert "authorization_url" not in out and "accounts.feishu.cn" not in json.dumps(out)


async def test_long_mail_bodies_fit_in_one_tool_call(client, app, db_session):
    # A long Chinese mail escaped by the client as \\uXXXX is far above the old 16 KB limit.
    _, user, task = await setup(db_session, app)
    arguments = {"to": ["a@example.com"], "subject": "周报", "body": "进展" * 9000}
    raw = json.dumps(rpc("feishu_mail_create_draft", arguments))
    assert len(raw) > 100_000
    response = await client.post(
        URL,
        headers={**await headers(app, task, user), "Content-Type": "application/json"},
        content=raw,
    )
    # Parsed and validated in full; it stops only because nobody is connected.
    assert value(response) == {"error": "authorization_required"}


async def grant(session, app, bot, user, **kw):
    from coreman.core.db.models import FeishuPersonalGrant
    from coreman.core.feishu_personal.policy import app_credentials
    from coreman.core.feishu_personal.service import save_tokens

    app_id, secret = app_credentials(app.state.cipher, bot)
    row = FeishuPersonalGrant(
        bot_id=bot.id,
        user_id=user.id,
        app_id=app_id,
        platform_user_id="human",
        open_id="ou_human",
        tenant_key="tenant-test",
        status="connected",
    )
    session.add(row)
    await session.flush()
    save_tokens(
        app.state.cipher,
        row,
        {
            "access_token": "user-secret",
            "refresh_token": "refresh-secret",
            "expires_in": 7200,
            "scope": "search:message",
        },
        secret,
    )
    for k, v in kw.items():
        setattr(row, k, v)
    await session.commit()
    return row


async def test_a_credential_resume_keeps_the_owners_private_origin(app, db_session):
    _, user, task = await setup(db_session, app)
    resume = await resume_task(db_session, task, user)
    scope = await policy.task_scope(db_session, resume.id, str(user.id))
    assert scope.user_id == user.id and scope.chat_id == "oc_private"
    with pytest.raises(ValueError, match="personal_actor_mismatch"):
        await policy.task_scope(db_session, resume.id, str(uuid.uuid4()))


async def test_a_credential_resume_of_a_group_origin_gets_no_personal_scope(app, db_session):
    _, user, task = await setup(db_session, app, chat_type="group")
    resume = await resume_task(db_session, task, user)
    with pytest.raises(ValueError, match="feishu_private_chat_required"):
        await policy.task_scope(db_session, resume.id, str(user.id))


async def test_missing_capability_is_unauthorized(client):
    assert (await client.post(URL, json=rpc("feishu_authorization_status"))).status_code == 401


@pytest.mark.parametrize(
    "chat_type,platform", [("group", "feishu"), ("single", "wecom"), ("group", "wecom")]
)
async def test_non_private_feishu_provenance_rejected_before_any_http(
    client, app, db_session, chat_type, platform
):
    bot, user, task = await setup(db_session, app, chat_type=chat_type, platform=platform)
    with respx.mock:
        response = await client.post(
            URL, headers=await headers(app, task, user), json=rpc("feishu_authorize")
        )
    assert response.status_code == 403


@pytest.mark.parametrize(
    "mutate",
    [
        "foreign_actor",
        "cancelled",
        "finished",
        "scheduled",
        "delegated",
        "bot_sender",
        "no_tenant",
        "no_open_id",
        "disabled",
    ],
)
async def test_capability_cannot_bypass_origin_or_lifecycle(client, app, db_session, mutate):
    bot, user, task = await setup(db_session, app)
    auth = await headers(app, task, user)
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    if mutate == "foreign_actor":
        fake = User(id=uuid.uuid4())
        auth = await headers(app, task, fake)
    elif mutate == "cancelled":
        task.cancel_requested_at = datetime.now(UTC)
    elif mutate == "finished":
        task.status = "succeeded"
    elif mutate == "scheduled":
        task.kind = "cron_run"
    elif mutate == "delegated":
        task.payload = {**task.payload, "collaboration_id": str(uuid.uuid4())}
    elif mutate == "bot_sender":
        event.payload = {**event.payload, "sender": {"sender_type": "bot"}}
    elif mutate == "no_tenant":
        event.payload = {**event.payload, "raw": {}}
    elif mutate == "no_open_id":
        event.sender_open_id = None
    elif mutate == "disabled":
        user.status = "disabled"
    await db_session.commit()
    with respx.mock:
        r = await client.post(URL, headers=auth, json=rpc("feishu_authorization_status"))
    assert r.status_code == 403


async def test_device_authorization_is_durable_encrypted_and_read_only(client, app, db_session):
    bot, user, task = await setup(db_session, app)
    with respx.mock as mock:
        route = mock.post("https://accounts.feishu.cn/oauth/v1/device_authorization").mock(
            return_value=httpx.Response(
                200,
                json={
                    "device_code": "device-secret",
                    "verification_uri_complete": "https://accounts.feishu.cn/oauth/v1/device/verify?user_code=TEST",
                    "expires_in": 600,
                    "interval": 5,
                },
            )
        )
        await start_selected(db_session, app, task, user)
    from urllib.parse import parse_qs

    scopes = parse_qs(route.calls[0].request.content.decode())["scope"][0]
    assert "search:message" in scopes and "send" not in scopes and "write" not in scopes
    from coreman.core.db.models import FeishuPersonalGrant

    row = (await db_session.scalars(select(FeishuPersonalGrant))).one()
    assert row.pending_enc.startswith("enc:") and "device-secret" not in row.pending_enc
    assert row.user_id == user.id


@pytest.mark.parametrize("mismatch", ["user", "tenant", "open_id"])
async def test_authorization_cannot_be_completed_by_different_identity(
    client, app, db_session, mismatch
):
    bot, user, task = await setup(db_session, app)
    with respx.mock as mock:
        mock.post("https://accounts.feishu.cn/oauth/v1/device_authorization").mock(
            return_value=httpx.Response(
                200,
                json={
                    "device_code": "device",
                    "verification_uri_complete": "https://accounts.feishu.cn/verify",
                    "expires_in": 600,
                    "interval": 1,
                },
            )
        )
        await start_selected(db_session, app, task, user)
        mock.post("https://open.feishu.cn/open-apis/authen/v2/oauth/token").mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "foreign-secret",
                    "refresh_token": "refresh",
                    "expires_in": 7200,
                },
            )
        )
        ident = {"user_id": "human", "open_id": "ou_human", "tenant_key": "tenant-test"}
        ident[{"user": "user_id", "tenant": "tenant_key", "open_id": "open_id"}[mismatch]] = (
            "foreign"
        )
        mock.get("https://open.feishu.cn/open-apis/authen/v1/user_info").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": ident})
        )
        out = value(
            await client.post(
                URL, headers=await headers(app, task, user), json=rpc("feishu_authorization_status")
            )
        )
    assert out["error"] == "identity_mismatch"
    from coreman.core.db.models import FeishuPersonalGrant

    row = (await db_session.scalars(select(FeishuPersonalGrant))).one()
    await db_session.refresh(row)
    assert not row.token_enc and not row.pending_enc


async def test_completing_authorization_records_when_and_refreshing_keeps_it(
    client, app, db_session
):
    """普通员工：授权完成的应答不变，只多记下完成的时刻；之后刷新令牌不动它。"""
    from coreman.core.db.models import FeishuPersonalGrant

    bot, user, task = await setup(db_session, app)
    token_url = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
    with respx.mock as mock:
        mock.post("https://accounts.feishu.cn/oauth/v1/device_authorization").mock(
            return_value=httpx.Response(
                200,
                json={
                    "device_code": "device",
                    "verification_uri_complete": "https://accounts.feishu.cn/verify",
                    "expires_in": 600,
                    "interval": 1,
                },
            )
        )
        await start_selected(db_session, app, task, user)
        row = (await db_session.scalars(select(FeishuPersonalGrant))).one()
        assert row.authorized_at is None
        issued = {
            "access_token": "first",
            "refresh_token": "refresh",
            "expires_in": 7200,
            "scope": "search:message",
        }
        mock.post(token_url).mock(return_value=httpx.Response(200, json=issued))
        ident = {"user_id": "human", "open_id": "ou_human", "tenant_key": "tenant-test"}
        mock.get("https://open.feishu.cn/open-apis/authen/v1/user_info").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": ident})
        )
        before = datetime.now(UTC)
        out = value(
            await client.post(
                URL, headers=await headers(app, task, user), json=rpc("feishu_authorization_status")
            )
        )
        assert out["status"] == "connected" and "authorized_at" not in out
        await db_session.refresh(row)
        completed = row.authorized_at
        assert completed is not None and before <= completed <= datetime.now(UTC)
        # 访问令牌过期后的下一次调用会刷新：换了令牌，授权完成的时刻不变。
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await db_session.commit()
        mock.post(token_url).mock(
            return_value=httpx.Response(200, json={**issued, "access_token": "second"})
        )
        searched = mock.post("https://open.feishu.cn/open-apis/im/v1/messages/search").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"items": []}})
        )
        await client.post(
            URL,
            headers=await headers(app, task, user),
            json=rpc("feishu_search_messages", {"query": "x"}),
        )
        assert searched.calls[0].request.headers["authorization"] == "Bearer second"
    await db_session.refresh(row)
    assert row.expires_at > datetime.now(UTC)
    assert row.authorized_at == completed


async def test_search_returns_real_content_without_exposing_token(client, app, db_session):
    bot, user, task = await setup(db_session, app)
    await grant(db_session, app, bot, user)
    with respx.mock as mock:
        route = mock.post("https://open.feishu.cn/open-apis/im/v1/messages/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "items": [{"meta_data": {"message_id": "om_one"}}],
                        "has_more": True,
                        "page_token": "next",
                    },
                },
            )
        )
        mock.get("https://open.feishu.cn/open-apis/im/v1/messages/mget").mock(
            return_value=httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "items": [{"message_id": "om_one", "body": {"content": "private sample"}}]
                    },
                },
            )
        )
        out = value(
            await client.post(
                URL,
                headers=await headers(app, task, user),
                json=rpc("feishu_search_messages", {"query": "budget", "chat_type": "p2p"}),
            )
        )
    assert out["messages"][0]["body"]["content"] == "private sample" and out["has_more"] is True
    assert route.calls[0].request.headers["authorization"] == "Bearer user-secret"
    assert "user-secret" not in json.dumps(out)


async def test_refresh_rotates_durable_token_and_revocation_blocks_reads(client, app, db_session):
    bot, user, task = await setup(db_session, app)
    row = await grant(
        db_session, app, bot, user, expires_at=datetime.now(UTC) - timedelta(seconds=1)
    )
    with respx.mock as mock:
        mock.post("https://open.feishu.cn/open-apis/authen/v2/oauth/token").mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "fresh-secret",
                    "refresh_token": "rotated-refresh",
                    "expires_in": 7200,
                },
            )
        )
        route = mock.get("https://open.feishu.cn/open-apis/minutes/v1/minutes/minute-one").mock(
            return_value=httpx.Response(
                200, json={"code": 0, "data": {"minute": {"title": "My meeting"}}}
            )
        )
        mock.get("https://open.feishu.cn/open-apis/minutes/v1/minutes/minute-one/artifacts").mock(
            return_value=httpx.Response(
                200, json={"code": 0, "data": {"transcript": "Speaker: decision"}}
            )
        )
        out = value(
            await client.post(
                URL,
                headers=await headers(app, task, user),
                json=rpc("feishu_read_minutes", {"minute_token": "minute-one"}),
            )
        )
    assert out["artifacts"]["transcript"] == "Speaker: decision"
    assert route.calls[0].request.headers["authorization"] == "Bearer fresh-secret"
    with respx.mock as mock:
        revoke = mock.post("https://accounts.feishu.cn/oauth/v1/revoke").respond(200)
        out = value(
            await client.post(
                URL, headers=await headers(app, task, user), json=rpc("feishu_revoke_authorization")
            )
        )
    assert out == {"status": "revoked", "remote_revoked": True}
    assert revoke.call_count == 2
    with respx.mock:
        out = value(
            await client.post(
                URL,
                headers=await headers(app, task, user),
                json=rpc("feishu_read_minutes", {"minute_token": "minute-one"}),
            )
        )
    assert out["error"] == "authorization_required"
    await db_session.refresh(row)
    assert row.token_enc is None


@pytest.mark.parametrize(
    "name,args",
    [
        ("feishu_send_message", {}),
        ("feishu_read_minutes", {"minute_token": "../secrets"}),
        ("feishu_search_messages", {"actor": "foreign"}),
        ("feishu_search_messages", {"limit": 500}),
    ],
)
async def test_no_arbitrary_proxy_or_writes(client, app, db_session, name, args):
    bot, user, task = await setup(db_session, app)
    with respx.mock:
        out = value(
            await client.post(URL, headers=await headers(app, task, user), json=rpc(name, args))
        )
    assert out["error"] == "invalid_tool_or_arguments"


async def test_app_rotation_requires_new_authorization(client, app, db_session):
    bot, user, task = await setup(db_session, app)
    row = await grant(db_session, app, bot, user)
    bot.credentials_enc = app.state.cipher.encrypt(
        json.dumps({"app_id": "cli_test", "app_secret": "rotated-app-secret"}), CREDENTIALS_AAD
    )
    await db_session.commit()
    with respx.mock:
        out = value(
            await client.post(
                URL,
                headers=await headers(app, task, user),
                json=rpc("feishu_read_minutes", {"minute_token": "minute-one"}),
            )
        )
    assert out["error"] == "authorization_required"
    await db_session.refresh(row)
    assert row.token_enc is None


async def test_task_destination_must_match_inbound_private_chat(client, app, db_session):
    _, user, task = await setup(db_session, app)
    task.session_key = "oc_group"
    await db_session.commit()
    with respx.mock:
        response = await client.post(
            URL, headers=await headers(app, task, user), json=rpc("feishu_authorize")
        )
    assert response.status_code == 403


async def test_device_poll_interval_is_enforced(client, app, db_session):
    _, user, task = await setup(db_session, app)
    with respx.mock as mock:
        mock.post("https://accounts.feishu.cn/oauth/v1/device_authorization").mock(
            return_value=httpx.Response(
                200,
                json={
                    "device_code": "device",
                    "verification_uri_complete": "https://accounts.feishu.cn/verify",
                    "expires_in": 600,
                    "interval": 5,
                },
            )
        )
        await start_selected(db_session, app, task, user)
        poll = mock.post("https://open.feishu.cn/open-apis/authen/v2/oauth/token").mock(
            return_value=httpx.Response(400, json={"error": "authorization_pending"})
        )
        for _ in range(2):
            out = value(
                await client.post(
                    URL,
                    headers=await headers(app, task, user),
                    json=rpc("feishu_authorization_status"),
                )
            )
            assert out["status"] == "pending"
        assert poll.call_count == 1


async def test_refresh_rejection_clears_credentials(client, app, db_session):
    bot, user, task = await setup(db_session, app)
    row = await grant(
        db_session, app, bot, user, expires_at=datetime.now(UTC) - timedelta(seconds=1)
    )
    with respx.mock as mock:
        mock.post("https://open.feishu.cn/open-apis/authen/v2/oauth/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        out = value(
            await client.post(
                URL,
                headers=await headers(app, task, user),
                json=rpc("feishu_read_minutes", {"minute_token": "minute-one"}),
            )
        )
    assert out["error"] == "authorization_required"
    await db_session.refresh(row)
    assert row.status == "expired" and row.token_enc is None


TOKEN_URL = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
MINUTE_URL = "https://open.feishu.cn/open-apis/minutes/v1/minutes/minute-one"
ROTATED = {"access_token": "fresh-secret", "refresh_token": "rotated-refresh", "expires_in": 7200}


async def read_minute(client, app, task, user):
    return await client.post(
        URL,
        headers=await headers(app, task, user),
        json=rpc("feishu_read_minutes", {"minute_token": "minute-one"}),
    )


def minute_is_readable(mock):
    route = mock.get(MINUTE_URL).respond(
        json={"code": 0, "data": {"minute": {"title": "My meeting"}}}
    )
    mock.get(MINUTE_URL + "/artifacts").respond(
        json={"code": 0, "data": {"transcript": "Speaker: decision"}}
    )
    return route


@pytest.mark.parametrize(
    "outage",
    [
        httpx.Response(500, json={"code": 20050, "error": "server_error"}),
        httpx.Response(503, json={"code": 20072, "error": "temporarily_unavailable"}),
        httpx.Response(200, json={}),
    ],
    ids=["500", "503", "no-token-no-error"],
)
async def test_an_authorization_service_outage_keeps_the_grant(client, app, db_session, outage):
    """授权服务短时故障不是拒绝授权：报暂时不可用、授权留着，恢复后不用重新扫码就能读。"""
    bot, user, task = await setup(db_session, app)
    row = await grant(
        db_session, app, bot, user, expires_at=datetime.now(UTC) - timedelta(seconds=1)
    )
    before = row.token_enc
    with respx.mock as mock:
        mock.post(TOKEN_URL).mock(return_value=outage)
        out = value(await read_minute(client, app, task, user))
    assert out["error"] == "upstream_unavailable"
    await db_session.refresh(row)
    assert row.status == "connected" and row.token_enc == before
    with respx.mock as mock:
        refresh = mock.post(TOKEN_URL).respond(json=ROTATED)
        minute_is_readable(mock)
        out = value(await read_minute(client, app, task, user))
    assert out["artifacts"]["transcript"] == "Speaker: decision"
    assert "refresh_token=refresh-secret" in refresh.calls[0].request.content.decode()


async def test_an_outage_while_confirming_keeps_the_pending_authorization(client, app, db_session):
    """本人扫码确认时授权服务故障：这次授权流程不作废，恢复后再查一次就能连上。"""
    bot, user, task = await setup(db_session, app)
    with respx.mock as mock:
        mock.post("https://accounts.feishu.cn/oauth/v1/device_authorization").respond(
            json={
                "device_code": "device",
                "verification_uri_complete": "https://accounts.feishu.cn/verify?code=x",
                "expires_in": 600,
            }
        )
        await start_selected(db_session, app, task, user)
        mock.post(TOKEN_URL).respond(503, json={"error": "temporarily_unavailable"})
        out = value(
            await client.post(
                URL, headers=await headers(app, task, user), json=rpc("feishu_authorization_status")
            )
        )
    assert out["error"] == "upstream_unavailable"
    row = await db_session.get(FeishuPersonalGrant, (bot.id, user.id), populate_existing=True)
    assert row.status == "pending" and row.pending_enc


async def reads_again_without_authorizing(client, app, task, user):
    """不再刷新、不再授权，直接用上次换到的令牌读。"""
    with respx.mock as mock:
        route = minute_is_readable(mock)
        out = value(await read_minute(client, app, task, user))
    assert out["artifacts"]["transcript"] == "Speaker: decision"
    assert route.calls[0].request.headers["authorization"] == "Bearer fresh-secret"


def stored_tokens(app, row):
    return json.loads(app.state.cipher.decrypt(row.token_enc, service._aad(row, "token_enc")))


async def test_an_unexpected_error_after_refreshing_keeps_the_new_token(client, app, db_session):
    """刷新令牌一次性使用：换到新令牌后工具意外出错（502、回滚），新令牌也要留下。"""
    bot, user, task = await setup(db_session, app)
    row = await grant(
        db_session, app, bot, user, expires_at=datetime.now(UTC) - timedelta(seconds=1)
    )
    with respx.mock as mock:
        mock.post(TOKEN_URL).respond(json=ROTATED)
        mock.get(MINUTE_URL).mock(side_effect=RuntimeError("synthetic"))
        response = await read_minute(client, app, task, user)
    assert response.status_code == 502
    await db_session.refresh(row)
    assert stored_tokens(app, row)["refresh_token"] == "rotated-refresh"
    await reads_again_without_authorizing(client, app, task, user)


@pytest.mark.parametrize("during", ["refresh", "read"])
async def test_a_cancelled_request_keeps_the_new_token(client, app, db_session, during):
    """请求在换令牌途中、或换完之后读内容的途中被取消：新令牌都要留下。"""
    bot, user, task = await setup(db_session, app)
    row = await grant(
        db_session, app, bot, user, expires_at=datetime.now(UTC) - timedelta(seconds=1)
    )
    reached, release = asyncio.Event(), asyncio.Event()

    async def paused(request):
        reached.set()
        await release.wait()
        return httpx.Response(200, json=ROTATED)

    with respx.mock(assert_all_called=False) as mock:
        refresh = mock.post(TOKEN_URL)
        if during == "refresh":
            refresh.mock(side_effect=paused)
        else:
            refresh.respond(json=ROTATED)
            mock.get(MINUTE_URL).mock(side_effect=paused)
        call = asyncio.create_task(read_minute(client, app, task, user))
        await asyncio.wait_for(reached.wait(), 5)
        call.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, 5)
    await db_session.refresh(row)
    assert stored_tokens(app, row)["refresh_token"] == "rotated-refresh"
    await reads_again_without_authorizing(client, app, task, user)


@pytest.mark.parametrize(
    "limited",
    [
        httpx.Response(429, headers={"x-ogw-ratelimit-reset": "7"}, text="too many requests"),
        httpx.Response(200, headers={"retry-after": "7"}, json={"code": 99991400, "msg": "x"}),
    ],
)
async def test_a_rate_limited_refresh_keeps_an_ordinary_employees_grant(
    client, app, db_session, limited
):
    """限频不是授权失效：刷新令牌被限频时授权行原样留着，等一会儿再调就能用。"""
    from sqlalchemy import func

    from coreman.core.db.models import FeishuRateUsage

    bot, user, task = await setup(db_session, app)
    row = await grant(
        db_session, app, bot, user, expires_at=datetime.now(UTC) - timedelta(seconds=1)
    )
    before = row.token_enc
    with respx.mock as mock:
        mock.post("https://open.feishu.cn/open-apis/authen/v2/oauth/token").mock(
            return_value=limited
        )
        out = value(
            await client.post(
                URL,
                headers=await headers(app, task, user),
                json=rpc("feishu_read_minutes", {"minute_token": "minute-one"}),
            )
        )
    assert out == {"error": "rate_limited", "upstream_code": 99991400, "retry_after": 7}
    await db_session.refresh(row)
    assert row.status == "connected" and row.token_enc == before
    # 普通员工的调用不记用量。
    assert await db_session.scalar(select(func.count()).select_from(FeishuRateUsage)) == 0


async def test_a_rate_limited_read_reports_the_wait_for_an_ordinary_employee(
    client, app, db_session
):
    from sqlalchemy import func

    from coreman.core.db.models import FeishuRateUsage

    bot, user, task = await setup(db_session, app)
    row = await grant(db_session, app, bot, user)
    with respx.mock as mock:
        mock.get("https://open.feishu.cn/open-apis/minutes/v1/minutes/minute-one").mock(
            return_value=httpx.Response(
                400,
                headers={"x-ogw-ratelimit-reset": "12"},
                json={"code": 99991400, "msg": "request trigger frequency limit"},
            )
        )
        out = value(
            await client.post(
                URL,
                headers=await headers(app, task, user),
                json=rpc("feishu_read_minutes", {"minute_token": "minute-one"}),
            )
        )
    assert out == {"error": "rate_limited", "upstream_code": 99991400, "retry_after": 12}
    await db_session.refresh(row)
    assert row.status == "connected" and row.token_enc
    assert await db_session.scalar(select(func.count()).select_from(FeishuRateUsage)) == 0


async def test_claude_mcp_metadata_does_not_become_tool_arguments(client, app, db_session):
    _, user, task = await setup(db_session, app)
    body = rpc("feishu_authorization_status")
    body["params"]["_meta"] = {
        "claudecode/toolUseId": "toolu_probe",
        "progressToken": 2,
        "actor": "must-not-override-owner",
    }
    out = value(await client.post(URL, headers=await headers(app, task, user), json=body))
    assert out["status"] == "revoked"
    body["params"]["_meta"] = "invalid"
    response = await client.post(URL, headers=await headers(app, task, user), json=body)
    assert response.json()["error"]["code"] == -32602


async def test_a_dead_token_is_recognised_without_the_error_object(client, app, db_session):
    bot, user, task = await setup(db_session, app)
    row = await grant(db_session, app, bot, user)
    with respx.mock as mock:
        mock.post("https://open.feishu.cn/open-apis/im/v1/messages/search").mock(
            return_value=httpx.Response(400, json={"code": 99991668, "msg": "Invalid access token"})
        )
        out = value(
            await client.post(
                URL,
                headers=await headers(app, task, user),
                json=rpc("feishu_search_messages", {"query": "x"}),
            )
        )
    assert out["error"] == "authorization_required"
    await db_session.refresh(row)
    assert row.status == "expired"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, {"error": "feishu_read_failed", "upstream_code": 230001}),
        (500, {"error": "upstream_unavailable"}),
    ],
)
async def test_a_refusal_without_the_error_object_keeps_its_code(
    client, app, db_session, status, expected
):
    bot, user, task = await setup(db_session, app)
    row = await grant(db_session, app, bot, user)
    with respx.mock as mock:
        mock.post("https://open.feishu.cn/open-apis/im/v1/messages/search").mock(
            return_value=httpx.Response(status, json={"code": 230001, "msg": "invalid"})
        )
        out = value(
            await client.post(
                URL,
                headers=await headers(app, task, user),
                json=rpc("feishu_search_messages", {"query": "x"}),
            )
        )
    assert out == expected
    await db_session.refresh(row)
    assert row.status == "connected"
