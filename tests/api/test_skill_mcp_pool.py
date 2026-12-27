"""MCP 技能的账号池：平台保存、续期令牌，员工经平台代理调用，被限流时换账号。"""

import json
import re
import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from coreman.api.routers import skill_catalog, skill_mcp_pool
from coreman.core.auth.system_access import MCP_MOUNTS_ENV, token_env_var
from coreman.core.db.models import (
    BotSkill,
    Skill,
    SkillMcpAccount,
    SkillMcpPool,
    SkillSource,
    Task,
    User,
)
from coreman.core.knowledge import mcp_pool
from coreman.runtime.worker import skill_install
from tests.api.conftest import login_as, login_existing
from tests.api.test_bot_skills import execute
from tests.api.test_mcp_oauth import REMOTE, prepare

TOKEN_URL = "https://auth.example.com/token"


class Upstream:
    """假的远程 MCP 与授权服务器。`limited` 里的令牌被限流，`rejected` 里的令牌 401。"""

    def __init__(self):
        self.limited: set[str] = set()
        self.rejected: set[str] = set()
        self.refresh_status = 200
        self.limit_error = None
        self.calls: list[tuple[str, str]] = []
        self.refreshed = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://auth.example.com/.well-known/oauth-authorization-server":
            return httpx.Response(200, json={"token_endpoint": TOKEN_URL})
        if url == TOKEN_URL:
            self.refreshed += 1
            form = dict(x.split("=") for x in request.content.decode().split("&"))
            assert form["client_secret"] == "secret-1"
            if self.refresh_status != 200:
                return httpx.Response(self.refresh_status, json={"error": "invalid_grant"})
            fresh = "fresh-" + form["refresh_token"]
            return httpx.Response(200, json={"access_token": fresh, "expires_in": 7776000})
        assert url == REMOTE["url"]
        token = request.headers["authorization"].removeprefix("Bearer ")
        if token in self.rejected:
            return httpx.Response(401)
        body = json.loads(request.content)
        method = body["method"]
        self.calls.append((token, method))
        if method == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"protocolVersion": "2025-06-18"},
                },
                headers={"mcp-session-id": "s-" + token},
            )
        assert request.headers["mcp-session-id"] == "s-" + token
        if method.startswith("notifications/"):
            return httpx.Response(202)
        if method == "tools/list":
            result = {"tools": [{"name": "get_design_context", "inputSchema": {"type": "object"}}]}
        else:
            if token in self.limited:
                if self.limit_error is None:
                    return httpx.Response(429)
                return httpx.Response(
                    200,
                    json={
                        "id": body["id"],
                        "result": {"isError": True, "content": [{"text": self.limit_error}]},
                    },
                )
            result = {"content": [{"type": "text", "text": f"design via {token}"}]}
        # 回应走 SSE，带一条进度通知，平台只取对应 id 的那条。
        lines = [
            {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}},
            {"jsonrpc": "2.0", "id": body["id"], "result": result},
        ]
        text = "".join(f"data: {json.dumps(line)}\n\n" for line in lines)
        return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})


@pytest.fixture
def upstream(monkeypatch):
    fake = Upstream()
    monkeypatch.setattr(mcp_pool, "transport_factory", lambda: httpx.MockTransport(fake))
    mcp_pool.reset_cache()
    yield fake
    mcp_pool.reset_cache()


def fake_node(monkeypatch, tokens):
    """替账号池授权的节点：每次登录交回 `tokens` 里的下一个 access token。"""
    calls = []
    issued = iter(tokens)

    async def agent(relay, cipher, operation, payload=None):
        calls.append((operation, payload))
        if operation == "ping":
            return {"success": True, "mcp_pool_login": 1}
        if operation == "mcp-pool-login-start":
            return {
                "success": True,
                "session_id": "node-session",
                "authorization_url": "https://auth.example.com/oauth?state=s",
                "expires_in": 600,
            }
        token = next(issued)
        return {
            "success": True,
            "credentials": {
                "client_id": "client-1",
                "client_secret": "secret-1",
                "access_token": token,
                "refresh_token": "r-" + token,
                "issuer": "https://auth.example.com",
                "expires_at": 4102444800.0,
            },
        }

    monkeypatch.setattr(skill_mcp_pool, "call_agent", agent)
    return calls


async def add_account(client, skill, label=""):
    started = await client.post(f"/api/admin/skills/{skill.id}/mcp-pool/login")
    assert started.status_code == 200, started.text
    data = started.json()["data"]
    assert data["authorization_url"] == "https://auth.example.com/oauth?state=s"
    done = await client.post(
        f"/api/admin/skills/{skill.id}/mcp-pool/login/complete",
        json={
            "login_id": data["login_id"],
            "callback_url": "http://localhost:1/callback?code=c&state=s",
            "label": label,
        },
    )
    assert done.status_code == 200, done.text
    return done.json()["data"]


async def pooled_setup(client, session, db_engine, monkeypatch, tokens=("A", "B")):
    bot, skill, relay = await prepare(client, session)
    # 公开实例也会记着节点所有者；只有可见范围决定能不能用来授权。
    relay.owner_id = await session.scalar(select(User.id).limit(1))
    await session.commit()
    await login_as(client, session, role="ai_committee")
    installs = []

    async def install_agent(relay, cipher, operation, payload):
        installs.append(payload)
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", install_agent)
    turned = await client.put(f"/api/admin/skills/{skill.id}/mcp-pool", json={"enabled": True})
    assert turned.status_code == 200, turned.text
    fake_node(monkeypatch, tokens)
    for index, _ in enumerate(tokens):
        await add_account(client, skill, label=f"设计{index + 1}")
    # 打开账号池给已装的员工排了一次重装，装完才挂载。
    task_id = await session.scalar(
        select(Task.id).where(Task.bot_id == bot.id, Task.kind == "skill_install")
    )
    task = await execute(session, db_engine, task_id)
    assert task.status == "succeeded", task.error_message
    return bot, skill, installs


async def mounted(session, bot, cipher):
    env: dict[str, str] = {}
    await mcp_pool.mount(
        session,
        env,
        cipher=cipher,
        bot=bot,
        public_base_url="https://coreman.example",
        mcp_supported=True,
    )
    return env


async def rpc(client, url, token, method, params=None, rid=1):
    path = url.removeprefix("https://coreman.example")
    response = await client.post(
        path,
        json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {token}"},
    )
    return response


async def test_pool_replaces_per_employee_authorization(
    client, db_session, db_engine, monkeypatch, upstream
):
    bot, skill, installs = await pooled_setup(client, db_session, db_engine, monkeypatch)
    # 已装的员工排了一次重装：去掉工作目录里直连的那一项。
    assert installs[-1]["mcp_remove"] is True
    assert installs[-1]["server_name"] == f"figma-{bot.id.hex[:8]}"
    assert "mcp_config" not in installs[-1]

    pool = (await client.get(f"/api/admin/skills/{skill.id}/mcp-pool")).json()["data"]
    assert pool["enabled"] is True
    assert [(a["label"], a["status"], a["usage_today"]) for a in pool["accounts"]] == [
        ("设计1", "active", 0),
        ("设计2", "active", 0),
    ]
    # 令牌加密保存，接口里不出现。
    assert "secret-1" not in json.dumps(pool) and "r-A" not in json.dumps(pool)
    rows = list(await db_session.scalars(select(SkillMcpAccount)))
    assert all("secret-1" not in row.credentials_enc for row in rows)

    # 员工不再各自授权；技能可以设为全局。
    committee = await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    listing = await client.get(f"/api/admin/bots/{bot.id}/skills")
    item = listing.json()["data"]["items"][0]
    assert (item["mcp_oauth"], item["mcp_pooled"]) == (False, True)
    refused = await client.post(f"/api/admin/bots/{bot.id}/skills/{skill.id}/mcp-login")
    assert refused.status_code == 422
    assert committee is not None
    await login_as(client, db_session, role="ai_committee", login_name="committee-2")
    made_global = await client.put(f"/api/admin/skills/{skill.id}/global", json={"is_global": True})
    assert made_global.status_code == 200, made_global.text
    # 全局时不能关账号池（关了员工就要各自授权）。
    off = await client.put(f"/api/admin/skills/{skill.id}/mcp-pool", json={"enabled": False})
    assert off.status_code == 409


async def test_global_needs_the_pool(client, db_session, monkeypatch):
    _, skill, _ = await prepare(client, db_session)
    await login_as(client, db_session, role="ai_committee")
    refused = await client.put(f"/api/admin/skills/{skill.id}/global", json={"is_global": True})
    assert refused.status_code == 422
    assert "账号池" in refused.json()["message"]


async def test_approved_write_never_rotates_after_a_limited_response(
    client, db_session, db_engine, monkeypatch, upstream
):
    from coreman.core.systems_catalog import mcp_client

    _, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch)
    cipher = client._transport.app.state.cipher
    listing = await mcp_pool.call(db_session, cipher, skill, 1, "tools/list", {}, fresh=True)
    name = "get_design_context"
    rule = {
        "name": name,
        "access": "write",
        "schema_digest": mcp_client.tool_digest(listing["result"], name),
    }
    upstream.limited.update(("A", "B"))
    result = await mcp_pool.call(
        db_session, cipher, skill, 2, "tools/call", {"name": name, "arguments": {}}, approved=rule
    )
    assert "error" in result
    assert sum(method == "tools/call" for _, method in upstream.calls) == 1


async def test_calls_rotate_away_from_a_limited_account(
    client, db_session, db_engine, monkeypatch, upstream
):
    bot, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch)
    cipher = client._transport.app.state.cipher
    env = await mounted(db_session, bot, cipher)
    key = mcp_pool.mount_key(skill)
    assert key == "skill_figma"
    [mount] = json.loads(env[MCP_MOUNTS_ENV])
    assert mount == {
        "key": key,
        "url": f"https://coreman.example/api/runtime/skill-mcp/{skill.id}",
        "platform": True,
    }
    token = env[token_env_var(key)]

    hello = await rpc(
        client,
        mount["url"],
        token,
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}},
    )
    assert hello.status_code == 200, hello.text
    listed = await rpc(client, mount["url"], token, "tools/list")
    assert listed.json()["result"]["tools"][0]["name"] == "get_design_context"

    upstream.limited.add("A")
    for rid in (2, 3):
        called = await rpc(
            client, mount["url"], token, "tools/call", {"name": "get_design_context"}, rid=rid
        )
        assert called.status_code == 200, called.text
        assert called.json()["id"] == rid
        assert called.json()["result"]["content"][0]["text"] == "design via B"
    accounts = {
        a.label: a
        for a in await db_session.scalars(
            select(SkillMcpAccount).execution_options(populate_existing=True)
        )
    }
    assert accounts["设计1"].cooldown_until is not None
    assert accounts["设计1"].limited_count == 1
    assert accounts["设计1"].usage_count == 0
    assert accounts["设计1"].last_error == "get_design_context · HTTP 429 · 冷却 60 秒"
    assert accounts["设计2"].limited_count == 0
    assert accounts["设计2"].usage_count == 2
    # A 在歇着，第二次调用不再碰它。
    assert [c for c in upstream.calls if c == ("A", "tools/call")] == [("A", "tools/call")]

    # 都被限流时，工具结果说明原因，而不是协议错误。
    upstream.limited.add("B")
    called = await rpc(client, mount["url"], token, "tools/call", {"name": "get_design_context"})
    result = called.json()["result"]
    assert result["isError"] is True and "账号池" in result["content"][0]["text"]


@pytest.mark.parametrize(
    "message",
    [
        "Execution time exceeded",
        "File size limit exceeded",
        "Maximum output tokens exceeded",
        "Request timeout exceeded",
        "Could not retrieve quota information",
        "Quota not exceeded",
        "Invalid rate limit configuration",
    ],
)
def test_ordinary_mcp_errors_do_not_trigger_cooldown(message):
    result = {"isError": True, "content": [{"text": message}]}
    mcp_pool._check_limit(httpx.Response(200), result)


@pytest.mark.parametrize(
    "message",
    [
        "Too many requests",
        "Rate limit exceeded",
        "API rate limit has been exceeded",
        "You have reached your rate limit",
        "RATE_LIMITED",
        "RateLimitExceeded",
        "You have exceeded your monthly quota",
        "Quota has been exhausted",
        "You've reached the Figma MCP tool call limit for your seat",
        "Daily tool call limit reached",
    ],
)
def test_explicit_mcp_limits_trigger_cooldown_only_on_errors(message):
    result = {"content": [{"text": message}]}
    mcp_pool._check_limit(httpx.Response(200), result)
    with pytest.raises(mcp_pool._Limited):
        mcp_pool._check_limit(httpx.Response(200), {**result, "isError": True})


async def test_timeout_returns_original_error_without_rotating_accounts(
    client, db_session, db_engine, monkeypatch, upstream
):
    _, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch)
    cipher = client._transport.app.state.cipher
    upstream.limited.update(("A", "B"))
    upstream.limit_error = "Execution time exceeded"
    reply = await mcp_pool.call(db_session, cipher, skill, 1, "tools/call", {"name": "render"})
    assert reply["result"]["content"][0]["text"] == upstream.limit_error
    assert sum(method == "tools/call" for _, method in upstream.calls) == 1
    accounts = (await db_session.scalars(select(SkillMcpAccount))).all()
    assert len(accounts) == 2
    assert sum(a.usage_count for a in accounts) == 1
    assert all(a.limited_count == 0 and a.cooldown_until is None for a in accounts)


async def test_pool_limit_diagnostics(client, db_session, db_engine, monkeypatch, upstream):
    _, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    cipher = client._transport.app.state.cipher
    events = []
    monkeypatch.setattr(mcp_pool.log, "warning", lambda event, **kw: events.append((event, kw)))
    upstream.limited.add("A")
    upstream.limit_error = "Daily quota exceeded for private-input"
    await mcp_pool.call(db_session, cipher, skill, 1, "tools/call", {"name": "render"})
    account = await db_session.scalar(select(SkillMcpAccount))
    assert skill_mcp_pool.account_out(account, {})["limited_today"] == 1
    event, fields = events[0]
    assert event == "skill_mcp_pool_limited"
    assert fields["account_id"] == str(account.id)
    assert fields["tool"] == "render" and fields["method"] == "tools/call"
    assert fields["http_status"] == 200 and fields["signal"] == "quota"
    assert fields["error_hints"] == ["daily", "quota", "exceeded"]
    assert "private-input" not in str(events) + account.last_error
    assert account.usage_count == 0

    response = httpx.Response(429, headers={"Retry-After": "125"}, text="Daily quota private-input")
    limit = mcp_pool._Limited("initialize", response, "http_429", response.text)
    await mcp_pool._note_limited(db_session, account.id, limit, skill.name, "render")
    assert account.limited_count == 2
    assert account.cooldown_until - account.last_limited_at == timedelta(seconds=125)
    assert events[-1][1]["method"] == "initialize"
    assert events[-1][1]["retry_after_seconds"] == 125
    assert events[-1][1]["error_hints"] == ["daily", "quota"]
    assert "private-input" not in str(events) + account.last_error

    tomorrow = account.last_limited_at + timedelta(days=1)
    monkeypatch.setattr(skill_mcp_pool, "utcnow", lambda: tomorrow)
    monkeypatch.setattr(mcp_pool, "utcnow", lambda: tomorrow)
    assert skill_mcp_pool.account_out(account, {})["limited_today"] == 0
    await mcp_pool._note_limited(db_session, account.id, limit, skill.name, "render")
    assert account.limited_count == 1


async def test_rejected_tokens_are_refreshed_then_marked_invalid(
    client, db_session, db_engine, monkeypatch, upstream
):
    bot, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    cipher = client._transport.app.state.cipher
    env = await mounted(db_session, bot, cipher)
    key = mcp_pool.mount_key(skill)
    url, token = json.loads(env[MCP_MOUNTS_ENV])[0]["url"], env[token_env_var(key)]

    upstream.rejected.add("A")
    called = await rpc(client, url, token, "tools/call", {"name": "get_design_context"})
    assert called.json()["result"]["content"][0]["text"] == "design via fresh-r-A"
    assert upstream.refreshed == 1
    account = await db_session.scalar(
        select(SkillMcpAccount).execution_options(populate_existing=True)
    )
    stored = mcp_pool.unseal(cipher, account)
    assert stored["access_token"] == "fresh-r-A" and stored["refresh_token"] == "r-A"

    # 续期被拒：账号失效，等管理员重新授权。
    upstream.rejected.add("fresh-r-A")
    upstream.refresh_status = 400
    called = await rpc(client, url, token, "tools/call", {"name": "get_design_context"})
    assert called.json()["result"]["isError"] is True
    account = await db_session.scalar(
        select(SkillMcpAccount).execution_options(populate_existing=True)
    )
    assert account.status == "invalid" and "重新授权" in account.last_error


async def test_proxy_checks_the_mount_each_call(
    client, db_session, db_engine, monkeypatch, upstream
):
    bot, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    cipher = client._transport.app.state.cipher
    env = await mounted(db_session, bot, cipher)
    key = mcp_pool.mount_key(skill)
    url, token = json.loads(env[MCP_MOUNTS_ENV])[0]["url"], env[token_env_var(key)]

    assert (await rpc(client, url, "forged", "tools/list")).status_code == 401
    other = url.replace(str(skill.id), "00000000-0000-0000-0000-000000000000")
    assert (await rpc(client, other, token, "tools/list")).status_code == 401
    row = await db_session.get(BotSkill, (bot.id, skill.id))
    row.status = "uninstalled"
    await db_session.commit()
    assert (await rpc(client, url, token, "tools/list")).status_code == 401
    # 没装就不挂。
    assert await mounted(db_session, bot, cipher) == {}


async def test_accounts_can_be_paused_renamed_and_removed(
    client, db_session, db_engine, monkeypatch, upstream
):
    _, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    pool = (await client.get(f"/api/admin/skills/{skill.id}/mcp-pool")).json()["data"]
    account = pool["accounts"][0]["id"]
    path = f"/api/admin/skills/{skill.id}/mcp-pool/accounts/{account}"
    changed = await client.patch(path, json={"label": "设计部", "enabled": False})
    first = changed.json()["data"]["accounts"][0]
    assert (first["label"], first["enabled"]) == ("设计部", False)
    removed = await client.delete(path)
    assert removed.json()["data"]["accounts"] == []


async def test_login_needs_a_capable_node(client, db_session, monkeypatch, upstream):
    _, skill, _ = await prepare(client, db_session)
    await login_as(client, db_session, role="ai_committee")
    monkeypatch.setattr(skill_install, "call_agent", lambda *a, **k: {"success": True})
    await client.put(f"/api/admin/skills/{skill.id}/mcp-pool", json={"enabled": True})

    async def old_node(relay, cipher, operation, payload=None):
        return {"success": True, "mcp_oauth": 1}

    monkeypatch.setattr(skill_mcp_pool, "call_agent", old_node)
    started = await client.post(f"/api/admin/skills/{skill.id}/mcp-pool/login")
    assert started.status_code == 409
    assert "Claude Code" in started.json()["message"]


async def test_skills_with_similar_names_get_their_own_mounts(
    client, db_session, db_engine, monkeypatch, upstream
):
    """名字只差连字符、大小写或前 40 个字符相同的技能，各挂各的，令牌各归各的。"""
    bot, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    cipher = client._transport.app.state.cipher
    names = ["a-b", "a_b", "A-B", "x" * 45 + "1", "x" * 45 + "2"]
    ids = {str(skill.id)}
    for name in names:
        other = Skill(
            name=name,
            source_id=skill.source_id,
            enabled=True,
            install_type="mcp",
            mcp_oauth=True,
            mcp_config_enc=skill.mcp_config_enc,
        )
        db_session.add(other)
        await db_session.flush()
        ids.add(str(other.id))
        db_session.add_all(
            [
                SkillMcpPool(skill_id=other.id, set_by=bot.created_by),
                BotSkill(bot_id=bot.id, skill_id=other.id, status="installed"),
            ]
        )
    await db_session.commit()

    env = await mounted(db_session, bot, cipher)
    mounts = json.loads(env[MCP_MOUNTS_ENV])
    keys = [m["key"] for m in mounts]
    assert len(set(keys)) == len(names) + 1
    # 驱动只认这个格式的名字（runtime_daemon/drivers/pkg/openai/system_mcp.go）。
    assert all(re.fullmatch(r"[a-z][a-z0-9_]{0,49}", key) for key in keys)
    assert "skill_figma" in keys and "skill_a_b" in keys
    assert {m["url"].rsplit("/", 1)[1] for m in mounts} == ids
    for mount in mounts:
        skill_id = uuid.UUID(mount["url"].rsplit("/", 1)[1])
        _, granted = await mcp_pool.caller_scope(
            db_session, cipher, env[token_env_var(mount["key"])], skill_id
        )
        assert granted.id == skill_id


@pytest.mark.parametrize("change", ["git", "no_oauth"])
async def test_pool_must_be_closed_before_the_skill_stops_needing_it(
    client, db_session, db_engine, monkeypatch, upstream, change
):
    """改成用不了账号池的技能，页面上就没有账号池按钮了：先提示关闭账号池。"""
    _, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    body = {"name": skill.name, "source_id": str(skill.source_id), "enabled": True}
    body |= {"install_type": "git"} if change == "git" else {"install_type": "mcp"}
    if change == "no_oauth":
        body["mcp_oauth"] = False
    path = f"/api/admin/skills/{skill.id}"

    async def save():
        await db_session.refresh(skill)
        return await client.put(path, json=body, headers={"If-Match": str(skill.revision)})

    refused = await save()
    assert refused.status_code == 409 and "账号池" in refused.json()["message"], refused.text
    off = await client.put(f"{path}/mcp-pool", json={"enabled": False})
    assert off.status_code == 200, off.text
    saved = await save()
    assert saved.status_code == 200, saved.text


async def test_source_sync_does_not_strand_an_open_pool(
    client, db_session, db_engine, monkeypatch, upstream
):
    _, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    source = await db_session.get(SkillSource, skill.source_id)
    entry = {"name": skill.name, "description": "", "version": "2", "mcp_config": None}
    monkeypatch.setattr(skill_catalog, "fetch_catalog", lambda *args: [entry])
    synced = await client.post(
        f"/api/admin/skill-sources/{source.id}/sync", headers={"If-Match": str(source.version)}
    )
    assert synced.status_code == 409, synced.text
    assert skill.name in synced.json()["message"] and "账号池" in synced.json()["message"]
    await db_session.refresh(skill)
    assert skill.install_type == "mcp"


@pytest.mark.parametrize("closed", [False, True], ids=["open", "closed_first"])
@pytest.mark.parametrize("via", ["console", "sync"])
async def test_accounts_do_not_follow_the_service_to_another_host(
    client, db_session, db_engine, monkeypatch, upstream, via, closed
):
    """令牌是原来那个服务签发的：地址换了主机，池里的账号都要重新授权；同一主机换路径照用。"""
    _, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    path = f"/api/admin/skills/{skill.id}"
    if closed:
        off = await client.put(f"{path}/mcp-pool", json={"enabled": False})
        assert off.status_code == 200, off.text

    async def move(url: str) -> tuple[str, str | None]:
        config = {**REMOTE, "url": url}
        await db_session.refresh(skill)
        if via == "console":
            body = {"name": skill.name, "source_id": str(skill.source_id), "enabled": True}
            body |= {"install_type": "mcp", "mcp_oauth": True, "mcp_config": config}
            done = await client.put(path, json=body, headers={"If-Match": str(skill.revision)})
        else:
            source = await db_session.get(SkillSource, skill.source_id, populate_existing=True)
            entry = {"name": skill.name, "description": "", "version": None}
            entry |= {"mcp_config": config, "mcp_oauth": True}
            monkeypatch.setattr(skill_catalog, "fetch_catalog", lambda *args: [entry])
            done = await client.post(
                f"/api/admin/skill-sources/{source.id}/sync",
                headers={"If-Match": str(source.version)},
            )
        assert done.status_code == 200, done.text
        account = await db_session.scalar(
            select(SkillMcpAccount).execution_options(populate_existing=True)
        )
        return account.status, account.last_error

    assert await move(REMOTE["url"] + "/v2") == ("active", None)
    status, why = await move("https://elsewhere.example.com/mcp")
    assert status == "invalid" and "地址变了" in why
    assert await mcp_pool.candidates(db_session, skill.id) == []


async def test_leftover_pool_of_a_git_skill_is_not_mounted(
    client, db_session, db_engine, monkeypatch, upstream
):
    """以前已经改成 Git 技能、账号池还留着的：不再给员工挂必定报错的代理。"""
    bot, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    skill.install_type, skill.mcp_oauth, skill.mcp_config_enc = "git", False, None
    await db_session.commit()
    assert await mounted(db_session, bot, client._transport.app.state.cipher) == {}


@pytest.mark.parametrize(
    "path",
    [
        "/.well-known/oauth-authorization-server/realms/demo",
        "/.well-known/openid-configuration/realms/demo",
        "/realms/demo/.well-known/openid-configuration",
    ],
)
async def test_issuer_with_a_path_is_found_at_every_standard_location(monkeypatch, path):
    def serve(request):
        if str(request.url) == "https://auth.example.com" + path:
            return httpx.Response(200, json={"token_endpoint": TOKEN_URL})
        return httpx.Response(404)

    monkeypatch.setattr(mcp_pool, "transport_factory", lambda: httpx.MockTransport(serve))
    found = await mcp_pool.discover_token_endpoint(
        "https://auth.example.com/realms/demo", "https://mcp.example.com/mcp"
    )
    assert found == TOKEN_URL
