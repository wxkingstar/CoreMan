from sqlalchemy import func, select

from coreman.api.routers import health_report
from coreman.core.db.models import AuditLog, ChatSession, User, UserIdentity
from coreman.core.relay.sse import FinishEvent, TextDelta
from tests.api.conftest import login_as, login_existing
from tests.integration.worker_helpers import seed_bot


async def prepare(client, session):
    bot, _, _ = await seed_bot(
        session, env={"API_KEY": "synthetic-health-secret", "BOT_USER_LOGIN": "forged"}
    )
    actor = await session.get(User, bot.created_by)
    actor.source = "sync"
    session.add(
        UserIdentity(user_id=actor.id, platform="wecom", platform_user_id="actual-operator")
    )
    await session.commit()
    await login_existing(client, session, actor)
    return bot


async def test_health_uses_operator_no_session_and_redacts_split_credentials(
    client, db_session, monkeypatch
):
    bot = await prepare(client, db_session)
    requests = []
    closed = []

    class Fake:
        async def chat_stream(self, request, **kwargs):
            requests.append(request)
            yield TextDelta("检查正常，密钥 synthetic-health-")
            yield TextDelta("secret 不应展示。")
            yield FinishEvent("stop")

        async def aclose(self):
            closed.append(True)

    monkeypatch.setattr(health_report, "make_client", lambda _: Fake())
    response = await client.post(f"/api/admin/bots/{bot.id}/health-report")
    assert response.status_code == 200, response.text
    assert "event: done" in response.text and "synthetic-health-secret" not in response.text
    assert "[REDACTED]" in response.text and closed == [True]
    sent = requests[0]
    assert sent.session_id == "" and sent.env_vars["COREMAN_USER_LOGIN"] == "creator"
    assert sent.env_vars["AGENT_WEWORK_USER_ID"] == "actual-operator"
    assert "forged" not in sent.system_prompt and sent.env_vars["BOT_USER_LOGIN"] != "forged"
    assert await db_session.scalar(select(func.count()).select_from(ChatSession)) == 0
    audit = list(await db_session.scalars(select(AuditLog)))
    assert "synthetic-health-secret" not in str([row.diff for row in audit])
    await login_as(client, db_session, role="platform_admin")
    assert (await client.post(f"/api/admin/bots/{bot.id}/health-report")).status_code == 403


async def test_health_truncated_stream_is_not_success(client, db_session, monkeypatch):
    bot = await prepare(client, db_session)

    class Fake:
        async def chat_stream(self, request, **kwargs):
            yield TextDelta("partial")

        async def aclose(self):
            pass

    monkeypatch.setattr(health_report, "make_client", lambda _: Fake())
    response = await client.post(f"/api/admin/bots/{bot.id}/health-report")
    assert "event: error" in response.text and "event: done" not in response.text


def test_redactor_overlapping_credentials_keeps_longest_match():
    output = health_report.OutputFilter({"API_KEY": "abcdefgh", "API_TOKEN": "abcdefgh123456"})
    content = (
        output.feed("before abcdefgh") + output.feed("123456 after") + output.feed("", final=True)
    )
    assert content == "before [REDACTED] after"


async def test_health_token_uses_health_task_timeout_and_external_provider(
    client, db_session, app, monkeypatch
):
    from urllib.parse import parse_qs

    import respx

    from coreman.core.auth.provider_config import HTTPTokenProviderConfig
    from coreman.core.db.models import BusinessSystem

    bot = await prepare(client, db_session)
    db_session.add(
        BusinessSystem(key="erp", name="ERP", token_provider="company", default_for_all_bots=True)
    )
    await db_session.commit()
    app.state.settings.business_token_providers = {
        "company": HTTPTokenProviderConfig(
            token_url="https://identity.example/token",
            client_id="agent",
            client_secret="health-service-secret",
            max_token_ttl_seconds=28800,
        )
    }
    requests = []

    class Fake:
        async def chat_stream(self, request, **kwargs):
            requests.append(request)
            yield TextDelta("检查完成")
            yield FinishEvent("stop")

        async def aclose(self):
            pass

    monkeypatch.setattr(health_report, "make_client", lambda _: Fake())
    with respx.mock:
        route = respx.post("https://identity.example/token").respond(
            200,
            json={"access_token": "health-issued-token", "token_type": "Bearer", "expires_in": 300},
        )
        response = await client.post(f"/api/admin/bots/{bot.id}/health-report")
    assert "event: done" in response.text
    fields = parse_qs(route.calls.last.request.content.decode())
    assert fields == {"username": ["creator"], "audience": ["erp"], "expires_in": ["300"]}
    assert requests[0].env_vars["BOT_TOKEN_ERP"] == "health-issued-token"
    assert "health-service-secret" not in repr(requests[0])


async def test_health_refuses_an_assistant_and_sends_nothing(client, db_session, monkeypatch):
    from tests.integration.assistant_helpers import into_assistant

    bot = await prepare(client, db_session)
    owner = await db_session.get(User, bot.created_by)
    bot.platform = "feishu"
    db_session.add(
        UserIdentity(user_id=owner.id, platform="feishu", platform_user_id="owner-feishu")
    )
    await into_assistant(db_session, bot, owner)
    sent = []

    class Fake:
        async def chat_stream(self, request, **kwargs):
            sent.append(request)
            yield FinishEvent("stop")

        async def aclose(self):
            pass

    monkeypatch.setattr(health_report, "make_client", lambda _: Fake())
    response = await client.post(f"/api/admin/bots/{bot.id}/health-report")
    assert response.status_code == 422 and "个人助理暂不支持" in response.text
    assert sent == []


async def test_health_rechecks_the_reloaded_bot_before_sending(client, db_session, monkeypatch):
    bot = await prepare(client, db_session)
    sent = []

    class Fake:
        async def chat_stream(self, request, **kwargs):
            sent.append(request)
            yield FinishEvent("stop")

        async def aclose(self):
            pass

    calls = []

    def flips(candidate):
        calls.append(candidate)
        return len(calls) > 1  # the entry check sees a standard bot, the reloaded one is not

    monkeypatch.setattr(health_report, "make_client", lambda _: Fake())
    monkeypatch.setattr(health_report, "is_assistant", flips)
    response = await client.post(f"/api/admin/bots/{bot.id}/health-report")
    assert "event: error" in response.text and "event: done" not in response.text
    assert sent == [] and len(calls) == 2


async def test_health_request_body_for_an_ordinary_bot_has_no_sandbox_fields(
    client, db_session, monkeypatch
):
    bot = await prepare(client, db_session)
    sent = []

    class Fake:
        async def chat_stream(self, request, **kwargs):
            sent.append(request.to_body())
            yield TextDelta("ok")
            yield FinishEvent("stop")

        async def aclose(self):
            pass

    monkeypatch.setattr(health_report, "make_client", lambda _: Fake())
    await client.post(f"/api/admin/bots/{bot.id}/health-report")
    assert "sandbox" not in sent[0] and "transcript" not in sent[0]


async def test_health_report_passes_provider_config_for_external_model(
    client, db_session, monkeypatch
):
    bot = await prepare(client, db_session)
    bot.model = "claude/ext/gw/claude-sonnet-4-6"
    await db_session.commit()
    config = {
        "slug": "gw",
        "protocol": "anthropic",
        "base_url": "https://gw.example.com/anthropic",
        "api_key": "sk-ext-secret",
        "model_id": "claude-sonnet-4-6",
        "allowed_models": ["claude-sonnet-4-6"],
        "extra_headers": {},
    }
    resolved = []

    async def fake_resolve(session, relay, model, cipher, **kwargs):
        resolved.append((relay.id, model))
        return config

    monkeypatch.setattr(health_report, "resolve_provider_config", fake_resolve)
    sent = []

    class Fake:
        async def chat_stream(self, request, **kwargs):
            sent.append(request)
            yield TextDelta("检查正常")
            yield FinishEvent("stop")

        async def aclose(self):
            pass

    monkeypatch.setattr(health_report, "make_client", lambda _: Fake())
    response = await client.post(f"/api/admin/bots/{bot.id}/health-report")
    assert response.status_code == 200 and "event: done" in response.text, response.text
    assert resolved == [(bot.relay_server_id, "claude/ext/gw/claude-sonnet-4-6")]
    assert sent[0].provider_config == config
    assert sent[0].to_body()["provider_config"] == config
