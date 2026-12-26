"""账号池的把关：谁能管、在哪台节点上授权、授权没成时不入池，以及关掉之后员工恢复各自直连。"""

from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import func, select

from coreman.api.routers import skill_mcp_pool
from coreman.core.db.models import (
    AuditLog,
    Bot,
    BotSkill,
    RelayServer,
    RuntimeNode,
    Skill,
    SkillMcpAccount,
    SkillMcpPool,
    Task,
)
from coreman.core.knowledge import mcp_pool
from coreman.core.knowledge.installation import MCP_AAD
from coreman.core.relay.agent_client import AgentError
from tests.api.conftest import login_as
from tests.api.test_bot_skills import execute
from tests.api.test_mcp_oauth import REMOTE, prepare
from tests.api.test_skill_mcp_pool import Upstream, mounted, pooled_setup
from tests.fakes.runtime_node import add_node_relay

RESOURCE = "https://mcp.example.com/.well-known/oauth-protected-resource"


class Service(Upstream):
    """远程 MCP 与它的授权服务器；`down` 连不上，`busy` 限流，`broken` 握手正常但列不出工具。"""

    down = busy = broken = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == RESOURCE:
            servers = {"authorization_servers": ["https://auth.example.com"]}
            return httpx.Response(200, json=servers)
        if str(request.url).endswith("/tenant"):
            return httpx.Response(404)
        if str(request.url) == REMOTE["url"]:
            if self.down:
                raise httpx.ConnectError("refused", request=request)
            if self.busy:
                return httpx.Response(429)
            body = json.loads(request.content)
            if self.broken and body["method"] == "tools/list":
                error = {"code": -32603, "message": "no tools"}
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": error})
        return super().__call__(request)


@pytest.fixture
def upstream(monkeypatch):
    fake = Service()
    monkeypatch.setattr(mcp_pool, "transport_factory", lambda: httpx.MockTransport(fake))
    mcp_pool.reset_cache()
    yield fake
    mcp_pool.reset_cache()


CREDENTIALS = {
    "client_id": "client-1",
    "client_secret": "secret-1",
    "access_token": "A",
    "refresh_token": "r-A",
    "issuer": "https://auth.example.com",
    "expires_at": 4102444800.0,
}


def login_node(monkeypatch, *, credentials=CREDENTIALS, fail=None, during=None):
    """替账号池授权的节点；`during` 在它向服务方换令牌的那一刻执行。"""
    calls = []

    async def agent(relay, cipher, operation, payload=None):
        calls.append((operation, relay.id))
        if operation == "ping":
            return {"success": True, "mcp_pool_login": 1}
        if operation == "mcp-pool-login-start":
            url = "https://auth.example.com/oauth?state=s"
            return {"success": True, "session_id": "node-session", "authorization_url": url}
        if during is not None:
            await during()
        if fail is not None:
            raise fail
        return {"success": True, "credentials": credentials}

    monkeypatch.setattr(skill_mcp_pool, "call_agent", agent)
    return calls


async def open_pool(client, session):
    """一个开着账号池、还没有账号的技能，当前登录的是 AI 委员会成员。"""
    bot, skill, relay = await prepare(client, session, installed=False)
    actor = await login_as(client, session, role="ai_committee")
    session.add(SkillMcpPool(skill_id=skill.id, set_by=actor.id))
    await session.commit()
    return bot, skill, relay


def pool_path(skill: Skill, tail: str = "") -> str:
    return f"/api/admin/skills/{skill.id}/mcp-pool{tail}"


async def start(client, skill: Skill) -> str:
    started = await client.post(pool_path(skill, "/login"))
    assert started.status_code == 200, started.text
    return started.json()["data"]["login_id"]


async def complete(client, skill: Skill, login_id: str) -> httpx.Response:
    body = {"login_id": login_id, "callback_url": "http://localhost:1/callback?code=c&state=s"}
    return await client.post(pool_path(skill, "/login/complete"), json=body)


async def accounts(session) -> int:
    return await session.scalar(select(func.count()).select_from(SkillMcpAccount))


@pytest.mark.parametrize("role", ["member", "team_lead"])
async def test_only_managers_reach_the_account_pool(
    client, db_session, db_engine, monkeypatch, upstream, role
):
    _, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    login_id = await start(client, skill)
    account = await db_session.scalar(select(SkillMcpAccount))
    one = pool_path(skill, f"/accounts/{account.id}")
    await login_as(client, db_session, role=role)
    login = {"login_id": login_id, "callback_url": "http://localhost:1/callback?code=c&state=s"}
    for method, path, body in (
        ("GET", pool_path(skill), None),
        ("PUT", pool_path(skill), {"enabled": False}),
        ("POST", pool_path(skill, "/login"), None),
        ("POST", pool_path(skill, "/login/complete"), login),
        ("PATCH", one, {"label": "改名", "enabled": False}),
        ("DELETE", one, None),
    ):
        refused = await client.request(method, path, json=body)
        assert refused.status_code == 403, f"{method} {path}: {refused.text}"
        assert "设计1" not in refused.text
    [kept] = await db_session.scalars(
        select(SkillMcpAccount).execution_options(populate_existing=True)
    )
    assert (kept.label, kept.enabled) == ("设计1", True)
    assert await mcp_pool.pooled(db_session, skill.id)


async def test_accounts_are_only_authorized_on_shared_instances(
    client, db_session, monkeypatch, upstream
):
    """公司共用账号的令牌要经过那台节点：别人自己的、只给管理员的、助理专用的、停用的都不能用。"""
    bot, skill, shared = await open_pool(client, db_session)
    owner = bot.created_by
    await add_node_relay(db_session, name="own", visibility="private", owner_id=owner)
    await add_node_relay(db_session, name="admins", visibility="admins")
    await add_node_relay(db_session, name="assistants", assistant_pool=True)
    await add_node_relay(db_session, name="stopped", is_active=False)
    retired = await add_node_relay(db_session, name="retired")
    (await db_session.get(RuntimeNode, retired.runtime_node_id)).is_active = False
    await db_session.commit()
    calls = login_node(monkeypatch)
    await start(client, skill)
    assert calls == [("ping", shared.id), ("mcp-pool-login-start", shared.id)]

    calls.clear()
    (await db_session.get(RelayServer, shared.id)).is_active = False
    await db_session.commit()
    refused = await client.post(pool_path(skill, "/login"))
    assert refused.status_code == 409, refused.text
    assert "没有能替账号池授权的运行时节点" in refused.json()["message"]
    assert calls == []


async def test_closing_the_pool_gives_employees_their_own_connection_back(
    client, db_session, db_engine, monkeypatch, upstream
):
    bot, skill, installs = await pooled_setup(
        client, db_session, db_engine, monkeypatch, tokens=("A",)
    )
    cipher = client._transport.app.state.cipher
    assert installs[-1]["mcp_remove"] is True and await mounted(db_session, bot, cipher)
    # 另一位也装着；第三位早已卸载；第一位还装着别的技能。
    second, third = (
        Bot(
            bot_key=key,
            platform=bot.platform,
            name=key,
            created_by=bot.created_by,
            relay_server_id=bot.relay_server_id,
            model=bot.model,
            working_dir=f"/data/skills/{key}",
            credentials_enc=bot.credentials_enc,
        )
        for key in ("second_bot", "third_bot")
    )
    report = Skill(name="report", source_id=skill.source_id, enabled=True)
    db_session.add_all([second, third, report])
    await db_session.flush()
    db_session.add_all(
        [
            BotSkill(bot_id=second.id, skill_id=skill.id, status="installed"),
            BotSkill(bot_id=third.id, skill_id=skill.id, status="uninstalled"),
            BotSkill(bot_id=bot.id, skill_id=report.id, status="installed"),
        ]
    )
    await db_session.commit()
    queued = select(Task.id, Task.bot_id).where(Task.kind == "skill_install")
    before = set(await db_session.execute(queued))

    off = await client.put(pool_path(skill), json={"enabled": False})
    assert off.status_code == 200, off.text
    assert off.json()["data"]["enabled"] is False
    reinstalled = set(await db_session.execute(queued)) - before
    assert sorted(bot_id for _, bot_id in reinstalled) == sorted([bot.id, second.id])
    row = await db_session.get(BotSkill, (bot.id, skill.id), populate_existing=True)
    task = await execute(db_session, db_engine, row.install_task_id)
    assert task.status == "succeeded", task.error_message
    # 工作目录里重新写回直连配置，平台不再挂代理。
    assert installs[-1]["mcp_config"] == REMOTE and "mcp_remove" not in installs[-1]
    await db_session.refresh(row)
    assert row.status == "installed"
    assert await mounted(db_session, bot, cipher) == {}
    log = await db_session.scalar(select(AuditLog).where(AuditLog.action == "skill.mcp_pool_off"))
    assert log.diff == {"mcp_pool": [True, False], "reinstalled": [None, 2]}

    # 已经关着再关一次：不重复排安装。
    again = await client.put(pool_path(skill), json={"enabled": False})
    assert again.status_code == 200
    assert set(await db_session.execute(queued)) - before == reinstalled


@pytest.mark.parametrize("why", ["expired", "forged", "other-actor", "other-skill", "node-removed"])
async def test_login_can_only_be_finished_by_whoever_started_it_in_time(
    client, db_session, monkeypatch, upstream, why
):
    bot, skill, relay = await open_pool(client, db_session)
    calls = login_node(monkeypatch)
    if why == "expired":
        monkeypatch.setattr(mcp_pool, "LOGIN_TTL", -1)
    login_id, target = await start(client, skill), skill
    if why == "forged":
        login_id = "forged-login-id"
    elif why == "other-actor":
        await login_as(client, db_session, role="platform_admin")
    elif why == "other-skill":
        target = Skill(
            name="slides",
            source_id=skill.source_id,
            enabled=True,
            install_type="mcp",
            mcp_oauth=True,
            mcp_config_enc=skill.mcp_config_enc,
        )
        db_session.add(target)
        await db_session.flush()
        db_session.add(SkillMcpPool(skill_id=target.id, set_by=bot.created_by))
        await db_session.commit()
    elif why == "node-removed":
        bot.relay_server_id = None
        await db_session.flush()
        await db_session.delete(relay)
        await db_session.commit()
    refused = await complete(client, target, login_id)
    assert refused.status_code == 422, refused.text
    assert refused.json()["message"] == "授权已过期，请重新开始"
    assert "mcp-pool-login-complete" not in [operation for operation, _ in calls]
    assert await accounts(db_session) == 0


NODE_FAILURES = [
    pytest.param(
        {"fail": AgentError("failed", detail="登录已超时，请重新打开授权链接")},
        "登录已超时，请重新打开授权链接",
        id="node-explains",
    ),
    pytest.param(
        {"fail": AgentError("offline")},
        "授权操作未完成，请检查运行时在线状态",
        id="node-offline",
    ),
    pytest.param({"credentials": None}, "节点没有交回授权结果", id="nothing-returned"),
    *(
        pytest.param(
            {"credentials": {k: v for k, v in CREDENTIALS.items() if k != key}},
            "授权结果不完整，平台无法自行续期",
            id=f"without-{key}",
        )
        for key in ("client_id", "client_secret", "access_token", "refresh_token")
    ),
    pytest.param(
        {"credentials": CREDENTIALS | {"refresh_token": ""}},
        "授权结果不完整，平台无法自行续期",
        id="empty-refresh_token",
    ),
    pytest.param(
        {"credentials": CREDENTIALS | {"issuer": "https://auth.example.com/tenant"}},
        "找不到授权服务器的令牌端点，平台无法续期",
        id="no-token-endpoint",
    ),
]


@pytest.mark.parametrize(("node", "reason"), NODE_FAILURES)
async def test_account_is_not_added_when_the_node_returns_no_usable_result(
    client, db_session, monkeypatch, upstream, node, reason
):
    _, skill, _ = await open_pool(client, db_session)
    login_node(monkeypatch, **node)
    refused = await complete(client, skill, await start(client, skill))
    assert refused.status_code == 422, refused.text
    assert refused.json()["message"] == reason
    assert await accounts(db_session) == 0


@pytest.mark.parametrize(
    ("trouble", "reason"),
    [
        ({"rejected": {"A"}}, "新令牌调用 MCP 服务被拒绝"),
        ({"busy": True}, "新令牌调用 MCP 服务被拒绝"),
        ({"down": True}, "连不上 MCP 服务"),
        ({"broken": True}, "新令牌调用 MCP 服务失败"),
    ],
    ids=["rejected", "busy", "down", "broken"],
)
async def test_new_account_must_work_before_it_joins_the_pool(
    client, db_session, monkeypatch, upstream, trouble, reason
):
    _, skill, _ = await open_pool(client, db_session)
    login_node(monkeypatch)
    for name, value in trouble.items():
        setattr(upstream, name, value)
    refused = await complete(client, skill, await start(client, skill))
    assert refused.status_code == 422, refused.text
    assert refused.json()["message"] == reason
    assert await accounts(db_session) == 0

    # 服务恢复后重新授权就能入池，说明挡下的只是那次不能用的令牌。
    for name in trouble:
        setattr(upstream, name, set() if name == "rejected" else False)
    added = await complete(client, skill, await start(client, skill))
    assert added.status_code == 200, added.text
    assert await accounts(db_session) == 1


async def test_account_is_not_added_after_the_pool_was_closed(
    client, db_session, monkeypatch, upstream
):
    _, skill, _ = await open_pool(client, db_session)

    async def close():
        await db_session.delete(await db_session.get(SkillMcpPool, skill.id))
        await db_session.commit()

    login_node(monkeypatch, during=close)
    refused = await complete(client, skill, await start(client, skill))
    assert refused.status_code == 409, refused.text
    assert refused.json()["message"] == "账号池已关闭"
    assert await accounts(db_session) == 0


async def test_login_stops_when_the_skill_no_longer_points_to_a_remote_service(
    client, db_session, monkeypatch, upstream, app
):
    _, skill, _ = await open_pool(client, db_session)
    calls = login_node(monkeypatch)
    login_id = await start(client, skill)
    local = json.dumps({"type": "stdio", "command": "demo"})
    skill.mcp_config_enc = app.state.cipher.encrypt(local, MCP_AAD)
    await db_session.commit()
    refused = await complete(client, skill, login_id)
    assert refused.status_code == 422, refused.text
    assert refused.json()["message"] == "只有 HTTPS 远程 MCP 服务能用账号池"
    assert "mcp-pool-login-complete" not in [operation for operation, _ in calls]
    assert await accounts(db_session) == 0
