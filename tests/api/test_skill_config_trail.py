"""技能配置的管理面：哪些技能能开账号池、怎么找到续期地址，以及谁改了什么查得到。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from coreman.api.routers import skill_mcp_pool
from coreman.core.db.models import (
    AuditLog,
    BotSkill,
    SkillMcpAccount,
    SkillMcpPool,
    Task,
)
from coreman.core.knowledge import installation as installs
from coreman.core.knowledge import mcp_pool
from tests.api import test_global_skills
from tests.api.conftest import login_as
from tests.api.test_mcp_oauth import REMOTE, prepare
from tests.api.test_skill_mcp_pool import (
    TOKEN_URL,
    add_account,
    fake_node,
    upstream,  # noqa: F401 假的远程 MCP 与授权服务器
)

ISSUER = "https://auth.example.com"


async def trail(session, like: str) -> list[tuple[str, str | None, str, str | None, Any]]:
    """审计里这一类动作：动作、操作人、对象类型、对象编号、改动。"""
    rows = await session.scalars(
        select(AuditLog).where(AuditLog.action.like(like)).order_by(AuditLog.id)
    )
    return [(r.action, r.actor_login, r.target_type, r.target_id, r.diff) for r in rows]


# ---------------------------------------------------------------- 哪些技能能开账号池


@pytest.mark.parametrize("kind", ["git", "plain-mcp"])
async def test_only_mcp_skills_that_need_oauth_can_be_pooled(client, db_session, kind):
    bot, skill, _ = await prepare(client, db_session, oauth=False)
    if kind == "git":
        skill.install_type, skill.mcp_config_enc = "git", None
        await db_session.commit()
    await login_as(client, db_session, role="ai_committee")

    refused = await client.put(f"/api/admin/skills/{skill.id}/mcp-pool", json={"enabled": True})

    assert refused.status_code == 422, refused.text
    assert "只有需要 OAuth 授权的远程 MCP 技能" in refused.json()["message"]
    # 没有开成：装好的员工照常直连，不排重装，也不留改动记录。
    pool = (await client.get(f"/api/admin/skills/{skill.id}/mcp-pool")).json()["data"]
    assert pool == {"enabled": False, "poolable": False, "accounts": []}
    assert await db_session.scalar(select(func.count()).select_from(SkillMcpPool)) == 0
    assert await db_session.scalar(select(func.count()).select_from(Task)) == 0
    row = await db_session.get(BotSkill, (bot.id, skill.id), populate_existing=True)
    assert row.status == "installed"
    assert await trail(db_session, "skill.mcp_pool%") == []


@pytest.mark.parametrize(
    ("config", "reason"),
    [
        (None, "技能没有 MCP 配置"),
        ({"type": "stdio", "command": "tool"}, "只有 HTTPS 远程 MCP 服务能用账号池"),
        ({"type": "http", "url": "http://mcp.example.com/mcp"}, "只有 HTTPS 远程 MCP 服务"),
    ],
    ids=["missing", "local", "plain-http"],
)
async def test_authorizing_needs_an_https_service(client, db_session, monkeypatch, config, reason):
    _, skill, _ = await prepare(client, db_session, installed=False)
    actor = await login_as(client, db_session, role="ai_committee")
    cipher = client._transport.app.state.cipher
    # 池开着的时候，技能的 MCP 配置又被改成了代理不了的样子。
    db_session.add(SkillMcpPool(skill_id=skill.id, set_by=actor.id))
    skill.mcp_config_enc = cipher.encrypt(json.dumps(config), installs.MCP_AAD) if config else None
    await db_session.commit()
    asked = fake_node(monkeypatch, ())

    started = await client.post(f"/api/admin/skills/{skill.id}/mcp-pool/login")

    assert started.status_code == 422 and reason in started.json()["message"]
    assert asked == []


@pytest.mark.parametrize("kind", ["http", "sse"])
async def test_both_kinds_of_remote_service_can_be_authorized(
    client, db_session, monkeypatch, kind
):
    _, skill, _ = await prepare(client, db_session, installed=False)
    actor = await login_as(client, db_session, role="ai_committee")
    url = "https://mcp.example.com/events"
    config = json.dumps({"type": kind, "url": url})
    skill.mcp_config_enc = client._transport.app.state.cipher.encrypt(config, installs.MCP_AAD)
    db_session.add(SkillMcpPool(skill_id=skill.id, set_by=actor.id))
    await db_session.commit()
    asked = fake_node(monkeypatch, ())

    started = await client.post(f"/api/admin/skills/{skill.id}/mcp-pool/login")

    assert started.status_code == 200, started.text
    assert asked[-1] == ("mcp-pool-login-start", {"url": url})


# ---------------------------------------------------------------- 找授权服务器的令牌端点


class Directory:
    """假的元数据服务：按地址给内容，没登记的一律 404；记下问过哪些地址。"""

    def __init__(self, pages: dict[str, Any]) -> None:
        self.pages = pages
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.asked.append(url)
        if url not in self.pages:
            return httpx.Response(404)
        return httpx.Response(200, json=self.pages[url])


@pytest.fixture
def directory(monkeypatch):
    def serve(pages: dict[str, Any]) -> Directory:
        fake = Directory(pages)
        monkeypatch.setattr(mcp_pool, "transport_factory", lambda: httpx.MockTransport(fake))
        return fake

    return serve


OAUTH_META = f"{ISSUER}/.well-known/oauth-authorization-server"
OIDC_META = f"{ISSUER}/.well-known/openid-configuration"
RESOURCE_META = "https://mcp.example.com/.well-known/oauth-protected-resource"


@pytest.mark.parametrize(
    "first",
    [
        {},
        # 第一处有内容，但给的端点不是 HTTPS 或者没给：同样往下找。
        {OAUTH_META: {"token_endpoint": "http://auth.example.com/token"}},
        {OAUTH_META: {"issuer": ISSUER}},
    ],
    ids=["not-found", "plain-http", "no-endpoint"],
)
async def test_the_token_endpoint_may_be_published_at_the_second_address(directory, first):
    fake = directory({**first, OIDC_META: {"token_endpoint": TOKEN_URL}})

    assert await mcp_pool.discover_token_endpoint(ISSUER, REMOTE["url"]) == TOKEN_URL
    assert fake.asked == [OAUTH_META, OIDC_META]


async def test_the_first_address_wins_and_keeps_the_issuer_path(directory):
    fake = directory({f"{OAUTH_META}/team": {"token_endpoint": TOKEN_URL}})

    found = await mcp_pool.discover_token_endpoint(f"{ISSUER}/team/", REMOTE["url"])

    assert found == TOKEN_URL and fake.asked == [f"{OAUTH_META}/team"]


@pytest.mark.parametrize(
    ("issuer", "pages", "reason"),
    [
        # 服务没说自己的授权服务器是谁。
        ("", {RESOURCE_META: {"resource": REMOTE["url"]}}, "找不到这个服务的授权服务器"),
        ("", {}, "授权服务器元数据不可用"),
        ("http://auth.example.com", {}, "找不到这个服务的授权服务器"),
        (ISSUER, {}, "找不到授权服务器的令牌端点"),
        # 续期要把长期凭据发过去，明文地址一律不用。
        (
            ISSUER,
            {
                OAUTH_META: {"token_endpoint": "http://auth.example.com/token"},
                OIDC_META: {"token_endpoint": "http://auth.example.com/token"},
            },
            "找不到授权服务器的令牌端点",
        ),
    ],
    ids=["no-server", "no-resource", "plain-issuer", "nothing", "plain-endpoint"],
)
async def test_no_usable_token_endpoint_is_explained(directory, issuer, pages, reason):
    fake = directory(pages)

    with pytest.raises(mcp_pool.PoolError) as failed:
        await mcp_pool.discover_token_endpoint(issuer, REMOTE["url"])

    assert reason in failed.value.reason
    assert all(url.startswith("https://") for url in fake.asked)


async def test_an_account_is_added_when_only_the_service_knows_its_server(
    client,
    db_session,
    monkeypatch,
    upstream,  # noqa: F811
):
    """节点没记下发行者、服务又只在第二处公布端点：管理员照样能授权成功，之后也能续期。"""
    _, skill, _ = await prepare(client, db_session, installed=False)
    actor = await login_as(client, db_session, role="ai_committee")
    db_session.add(SkillMcpPool(skill_id=skill.id, set_by=actor.id))
    await db_session.commit()
    pages = Directory(
        {
            RESOURCE_META: {"resource": REMOTE["url"], "authorization_servers": [ISSUER]},
            OIDC_META: {"token_endpoint": TOKEN_URL},
        }
    )

    def service(request: httpx.Request) -> httpx.Response:
        return (pages if "/.well-known/" in request.url.path else upstream)(request)

    monkeypatch.setattr(mcp_pool, "transport_factory", lambda: httpx.MockTransport(service))
    fake_node(monkeypatch, ("tok-A",))
    capable = skill_mcp_pool.call_agent

    async def forgetful(relay, cipher, operation, payload=None):
        data = await capable(relay, cipher, operation, payload)
        data.get("credentials", {}).pop("issuer", None)
        return data

    monkeypatch.setattr(skill_mcp_pool, "call_agent", forgetful)

    pool = await add_account(client, skill, label="设计")

    assert [(a["label"], a["status"]) for a in pool["accounts"]] == [("设计", "active")]
    account = await db_session.scalar(select(SkillMcpAccount))
    kept = mcp_pool.unseal(client._transport.app.state.cipher, account)
    assert kept["token_endpoint"] == TOKEN_URL
    assert pages.asked == [RESOURCE_META, OAUTH_META, OIDC_META]


# ---------------------------------------------------------------- 谁改了什么


async def test_account_pool_changes_are_on_record(
    client,
    db_session,
    monkeypatch,
    upstream,  # noqa: F811
):
    bot, skill, _ = await prepare(client, db_session)
    keeper = await login_as(client, db_session, role="ai_committee", login_name="keeper")
    keeper_id = keeper.id
    path = f"/api/admin/skills/{skill.id}/mcp-pool"
    assert (await client.put(path, json={"enabled": True})).status_code == 200
    fake_node(monkeypatch, ("tok-A",))
    account = (await add_account(client, skill, label="设计"))["accounts"][0]["id"]
    changed = await client.patch(
        f"{path}/accounts/{account}", json={"label": "设计部", "enabled": False}
    )
    assert changed.status_code == 200, changed.text
    # 值没变就不算一次改动。
    await client.patch(f"{path}/accounts/{account}", json={"label": "设计部", "enabled": False})
    # 开池时排的重装已经做完，关池时这位员工还要再重装一次。
    row = await db_session.get(BotSkill, (bot.id, skill.id), populate_existing=True)
    row.status = "installed"
    await db_session.commit()
    # 删账号、关池换一个人来做：记录要落在真正动手的人头上。
    cleaner = await login_as(client, db_session, role="platform_admin", login_name="cleaner")
    assert (await client.delete(f"{path}/accounts/{account}")).status_code == 200
    assert (await client.put(path, json={"enabled": False})).status_code == 200

    skill_id = str(skill.id)
    found = await trail(db_session, "skill.mcp_pool%")
    assert found == [
        (
            "skill.mcp_pool_on",
            "keeper",
            "skill_config",
            skill_id,
            {"mcp_pool": [False, True], "reinstalled": [None, 1]},
        ),
        (
            "skill.mcp_pool_account_add",
            "keeper",
            "skill_config",
            skill_id,
            {"account": [None, account], "label": [None, "设计"]},
        ),
        (
            "skill.mcp_pool_account_update",
            "keeper",
            "skill_config",
            account,
            {"label": ["设计", "设计部"], "enabled": [True, False]},
        ),
        (
            "skill.mcp_pool_account_remove",
            "cleaner",
            "skill_config",
            skill_id,
            {"account": [account, None], "label": ["设计部", None]},
        ),
        (
            "skill.mcp_pool_off",
            "cleaner",
            "skill_config",
            skill_id,
            {"mcp_pool": [True, False], "reinstalled": [None, 1]},
        ),
    ]
    assert not any(secret in str(found) for secret in ("tok-A", "secret-1", "client-1"))
    actors = select(AuditLog.actor_id).where(AuditLog.action.like("skill.mcp_pool%"))
    assert set(await db_session.scalars(actors)) == {keeper_id, cleaner.id}


async def test_making_a_skill_global_and_back_is_on_record(client, db_session, monkeypatch):
    bot, _, skill, _, _ = await test_global_skills.prepare(client, db_session, monkeypatch)
    skill_id = skill.id
    await login_as(client, db_session, role="ai_committee", login_name="keeper")

    made = await test_global_skills.toggle(client, skill_id, is_global=True)
    assert made.status_code == 200, made.text
    # 再勾一次只是重试没装上的：记成本来就是全局，不当成又设了一回。
    repeated = await test_global_skills.toggle(client, skill_id, is_global=True)
    assert repeated.status_code == 200, repeated.text
    await login_as(client, db_session, role="platform_admin", login_name="cleaner")
    undone = await test_global_skills.toggle(client, skill_id, is_global=False)
    assert undone.status_code == 200, undone.text

    removed = undone.json()["data"]["uninstalled"]
    assert await trail(db_session, "skill.%global") == [
        (
            "skill.global",
            "keeper",
            "skill_config",
            str(skill_id),
            {"is_global": [False, True], "queued": [None, 1]},
        ),
        (
            "skill.global",
            "keeper",
            "skill_config",
            str(skill_id),
            {"is_global": [True, True], "queued": [None, 0]},
        ),
        (
            "skill.unglobal",
            "cleaner",
            "skill_config",
            str(skill_id),
            {"is_global": [True, False], "uninstalled": [None, len(removed)]},
        ),
    ]
    assert [item["bot_id"] for item in removed] == [str(bot.id)]


async def test_source_and_preset_changes_are_on_record_without_their_secrets(client, db_session):
    await login_as(client, db_session, role="ai_committee", login_name="keeper")
    source = {
        "key": "tools",
        "label": "Tools",
        "git_url": "https://git.example.com/tools.git",
        "access_token": "demo-access-token",
    }
    made = await client.post("/api/admin/skill-sources", json=source)
    assert made.status_code == 200, made.text
    source_id = made.json()["data"]["id"]
    await login_as(client, db_session, role="platform_admin", login_name="cleaner")
    renamed = await client.put(
        f"/api/admin/skill-sources/{source_id}",
        json=source | {"label": "Tooling"},
        headers={"If-Match": "1"},
    )
    assert renamed.status_code == 200, renamed.text
    preset = {"group_key": "db_demo", "label": "Demo", "vars": {"DB_PASSWORD": "demo-db-password"}}
    saved = await client.put(
        "/api/admin/env-presets/db_demo", json=preset, headers={"If-Match": "0"}
    )
    assert saved.status_code == 200, saved.text

    found = [*await trail(db_session, "skill_source.%"), *await trail(db_session, "env_preset.%")]
    # 只记动了哪一个，不记令牌和变量的取值。
    assert found == [
        ("skill_source.create", "keeper", "skill_config", source_id, None),
        ("skill_source.update", "cleaner", "skill_config", source_id, None),
        ("env_preset.save", "cleaner", "skill_config", "db_demo", None),
    ]
