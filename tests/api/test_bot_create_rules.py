"""新建员工：团队归属、打码值与通知地址的拒绝、开关落库，以及斜杠指令配置失败不影响创建。"""

import uuid

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.routers import bots as bots_router
from coreman.core.bots.secrets import CREDENTIALS_AAD, decrypt_json
from coreman.core.db.models import Bot, FeishuAppRegistration, RelayServer
from coreman.core.feishu_apps import management, registration
from coreman.core.platforms.feishu import FeishuClient
from tests.api.conftest import login_as
from tests.api.test_bots import _bot_body, _team
from tests.api.test_feishu_app_registrations import CIPHER, _body, _due, _fake, _member
from tests.fakes.runtime_node import attach_node


async def _bot_count(session: AsyncSession) -> int:
    return await session.scalar(select(func.count()).select_from(Bot)) or 0


async def _own_team_and_dedicated_runtimes(session: AsyncSession) -> tuple[str, str, str]:
    """两个团队，其中 other 有一台专用运行时：返回（own 团队，other 团队，other 的运行时）。"""
    own, other = await _team(session, "own"), await _team(session, "other")
    relay = RelayServer(name="dedicated", model_provider="claude", team_id=other.id)
    session.add(relay)
    await attach_node(session, relay)
    await session.commit()
    return str(own.id), str(other.id), str(relay.id)


@pytest.mark.parametrize("role", ["member", "team_lead"])
async def test_bot_lands_in_the_creators_team_whatever_team_was_requested(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    own, other, dedicated = await _own_team_and_dedicated_runtimes(db_session)
    await login_as(client, db_session, role=role, team_id=uuid.UUID(own))
    # 指定别的团队也不能因此用上那个团队的专用运行时。
    r = await client.post(
        "/api/admin/bots", json=_bot_body(team_id=other, relay_server_id=dedicated)
    )
    assert r.status_code == 422, r.text
    assert r.json()["message"] == "目标运行时不属于本团队或公共池"
    r = await client.post("/api/admin/bots", json=_bot_body(team_id=other))
    assert r.status_code == 201, r.text
    assert r.json()["data"]["team_id"] == own
    assert str(await db_session.scalar(select(Bot.team_id))) == own


async def test_manager_can_create_a_bot_for_another_team(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    own, other, dedicated = await _own_team_and_dedicated_runtimes(db_session)
    await login_as(client, db_session, role="platform_admin", team_id=uuid.UUID(own))
    r = await client.post(
        "/api/admin/bots", json=_bot_body(team_id=other, relay_server_id=dedicated)
    )
    assert r.status_code == 201, r.text
    assert (r.json()["data"]["team_id"], r.json()["data"]["team_name"]) == (other, "other")
    # 没指定团队时落在自己的团队。
    r = await client.post("/api/admin/bots", json=_bot_body(bot_key="second"))
    assert r.status_code == 201, r.text
    assert r.json()["data"]["team_id"] == own


# 两个开关取值总是相反：存串了或漏存成默认值都看得出来。
@pytest.mark.parametrize(("rich_cards", "dev_mode"), [(False, True), (True, False)])
async def test_create_saves_the_rich_card_and_dev_mode_switches(
    client: httpx.AsyncClient, db_session: AsyncSession, rich_cards: bool, dev_mode: bool
) -> None:
    team = await _team(db_session)
    await login_as(client, db_session, team_id=team.id)
    r = await client.post(
        "/api/admin/bots", json=_bot_body(rich_cards=rich_cards, dev_mode=dev_mode)
    )
    assert r.status_code == 201, r.text
    detail = (await client.get(f"/api/admin/bots/{r.json()['data']['id']}")).json()["data"]
    assert (detail["rich_cards"], detail["dev_mode"]) == (rich_cards, dev_mode)
    saved = (await db_session.execute(select(Bot.rich_cards, Bot.dev_mode))).one()
    assert tuple(saved) == (rich_cards, dev_mode)


async def test_create_refuses_masked_env_values(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    team = await _team(db_session)
    await login_as(client, db_session, team_id=team.id)
    r = await client.post(
        "/api/admin/bots",
        json=_bot_body(env_vars={"API_BASE": "https://example.com", "DB_PASSWORD": "pw••••56"}),
    )
    assert r.status_code == 422, r.text
    assert r.json()["message"] == "新建时环境变量不能填脱敏值"
    assert "pw••••56" not in r.text
    assert await _bot_count(db_session) == 0


async def test_create_refuses_a_plain_http_notify_address(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    team = await _team(db_session)
    await login_as(client, db_session, team_id=team.id)
    r = await client.post(
        "/api/admin/bots",
        json=_bot_body(notify_webhook_url="http://hooks.example.com/send?key=notify-key-1"),
    )
    assert r.status_code == 422, r.text
    # 地址里带着密钥，报错时也不能把它带回去。
    assert "hooks.example.com" not in r.text and "notify-key-1" not in r.text
    assert await _bot_count(db_session) == 0


@pytest.mark.parametrize("failure", ["unreachable", "refused"])
async def test_scanned_bot_is_created_even_if_slash_commands_cannot_be_set(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    ensure_default_commands = management.ensure_default_commands
    fake = _fake(monkeypatch)
    # 指令配置走真实实现，只把飞书那一端换成连不上或报错。
    monkeypatch.setattr(management, "ensure_default_commands", ensure_default_commands)
    attempts: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        attempts.append(request.url.path)
        if failure == "unreachable":
            raise httpx.ConnectError("connection reset", request=request)
        return httpx.Response(400, json={"code": 99991672, "msg": "no permission"})

    def feishu(app_id: str, secret: str) -> FeishuClient:
        http = httpx.AsyncClient(
            base_url="https://open.feishu.cn", transport=httpx.MockTransport(answer)
        )
        return FeishuClient(app_id, secret, http=http)

    monkeypatch.setattr(bots_router, "FeishuClient", feishu)
    await _member(client, db_session)
    started = (
        await client.post("/api/admin/feishu-app-registrations", json={"purpose": "create"})
    ).json()["data"]
    fake.results.append(registration.Poll("succeeded", "cli_new", "app-secret-value", "ou_owner"))
    await _due(db_session, started["id"])
    await client.get(f"/api/admin/feishu-app-registrations/{started['id']}")

    r = await client.post("/api/admin/bots", json=_body(feishu_registration_id=started["id"]))
    assert attempts == [management.SLASH]
    assert r.status_code == 201, r.text
    bot = (await db_session.execute(select(Bot))).scalar_one()
    assert r.json()["data"]["id"] == str(bot.id)
    assert decrypt_json(CIPHER, bot.credentials_enc, CREDENTIALS_AAD) == {
        "app_id": "cli_new",
        "app_secret": "app-secret-value",
    }
    row = await db_session.get(
        FeishuAppRegistration, uuid.UUID(started["id"]), populate_existing=True
    )
    assert row is not None and (row.status, row.bot_id) == ("consumed", bot.id)
