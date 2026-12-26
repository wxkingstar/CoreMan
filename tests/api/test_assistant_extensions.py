"""全局发布、节点本轮取包、本人 MCP 及撤权贯通测试。"""

import hashlib
import json
import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from coreman.core.assistants import extension_tools, extensions, web_access
from coreman.core.db.models import (
    AssistantSettings,
    AssistantTranscript,
    BusinessSystem,
    BusinessTokenIssue,
    ChatSession,
    RelayServer,
    RuntimeNode,
    Skill,
    SkillMcpPool,
    SkillSource,
)
from coreman.core.knowledge import installation, mcp_pool
from coreman.core.runtime_nodes.common import token_digest
from coreman.core.systems_catalog import mcp_client
from runtime_daemon import assistant_extensions as node_extensions
from tests.api.conftest import login_as
from tests.api.test_assistant_admin import _assistant
from tests.api.test_assistant_approval_gate import listed, owner_turn
from tests.api.test_assistant_tool_groups import call, platform_turn
from tests.api.test_feishu_personal import URL as PERSONAL_URL
from tests.api.test_feishu_personal import headers, rpc

ROOT = "/api/admin/assistants/extensions"
SETTINGS = "/api/admin/settings"
TOOL = {"name": "get_stock", "access": "read"}
LISTING = {
    "tools": [
        {
            "name": "get_stock",
            "inputSchema": {"type": "object", "properties": {"sku": {"type": "string"}}},
            "annotations": {"readOnlyHint": True},
        }
    ]
}


async def publish(client, body):
    reply = await client.post(ROOT + "/prepare", json=body)
    assert reply.status_code == 200
    candidate = reply.json()["data"]
    url = ROOT + "/" + candidate["id"]
    if candidate["size"]:
        archive = await client.get(url + "/archive")
        assert archive.status_code == 200
        assert hashlib.sha256(archive.content).hexdigest() == candidate["digest"]
        assert archive.headers["cache-control"] == "no-store"
    assert (await client.put(url, json={"digest": "0" * 64})).status_code == 409
    assert (await client.put(url, json={"digest": candidate["digest"]})).status_code == 200
    return candidate


async def test_central_mode_and_permissions(client, db_session):
    await login_as(client, db_session)
    for method, url, body in [
        ("GET", ROOT, None),
        ("POST", ROOT + "/prepare", {"revision": 1}),
        ("PUT", ROOT + "/" + str(uuid.uuid4()), {"digest": "0" * 64}),
        ("DELETE", ROOT + "/" + str(uuid.uuid4()), None),
    ]:
        assert (await client.request(method, url, json=body)).status_code == 403
    await login_as(client, db_session, role="ai_committee")
    assert (
        await client.put(SETTINGS, json={web_access.DOMAIN_KEY: ["docs.example.com"]})
    ).status_code == 403


def clone(url, target, *_):
    target.mkdir()
    (target / ".git").mkdir()
    (target / "SKILL.md").write_text("---\nname: demo\ndescription: Demo skill\n---\nUsage")


@pytest.mark.parametrize("head", ['"name": demo', "name: demo\nhooks: []", "name: demo"])
def test_bad_manifest(monkeypatch, head):
    def fake(url, target, *_):
        target.mkdir()
        (target / "SKILL.md").write_text("---\n" + head + "\n---\n")

    monkeypatch.setattr(extensions, "clone_repository", fake)
    with pytest.raises(ValueError):
        extensions.build_package("demo", ("https://example.com/demo.git", None, None))


def test_reject_nested_manifest_directory(monkeypatch):
    def fake(url, target, *_):
        clone(url, target)
        (target / "docs" / "SKILL.md").mkdir(parents=True)

    monkeypatch.setattr(extensions, "clone_repository", fake)
    with pytest.raises(ValueError):
        extensions.build_package("demo", ("https://example.com/demo.git", None, None))


async def test_only_published_bytes_for_this_transfer(
    client, app, db_session, monkeypatch, tmp_path: Path
):
    admin = await login_as(client, db_session, role="platform_admin")
    bot = await _assistant(db_session, admin)
    source = SkillSource(key="approved", label="global", git_url="https://example.com/approved.git")
    db_session.add(source)
    await db_session.flush()
    skill = Skill(name="demo", enabled=True, source_id=source.id)
    db_session.add_all([skill, AssistantSettings(bot_id=bot.id)])
    await db_session.commit()
    target = {"skill_id": str(skill.id), "revision": skill.revision}
    assert (
        await client.post(ROOT + "/prepare", json={**target, "url": "https://other.com"})
    ).status_code == 422
    monkeypatch.setattr(extensions, "clone_repository", clone)
    candidate = await publish(client, target)
    assert candidate["files"] == ["SKILL.md"]
    rid = uuid.UUID(candidate["id"])
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    transfer = uuid.uuid4()
    db_session.add(
        AssistantTranscript(
            bot_id=bot.id,
            session_id=uuid.uuid4(),
            pending_transfer=transfer,
            pending_node_id=relay.runtime_node_id,
        )
    )
    await db_session.flush()

    async def prepare(**kwargs):
        return (
            await extensions.prepare(
                db_session, bot_id=bot.id, transfer=transfer, task_id=42, withheld=False, **kwargs
            )
        )[0]

    assert not (await prepare(unattended=True, personal=False))["skills"]
    assert not (await prepare(unattended=False, personal=True))["skills"]
    packet = await prepare(unattended=False, personal=False)
    await db_session.commit()
    (item,) = node_extensions.parse(packet)

    async def download(node_id, tid):
        return await extensions.download(
            db_session, app.state.cipher, node_id=node_id, transfer=tid, release_id=rid
        )

    assert await download(uuid.uuid4(), transfer) is None
    assert await download(relay.runtime_node_id, uuid.uuid4()) is None
    archive = await download(relay.runtime_node_id, transfer)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    test_token = "n" * 43
    node.token_hash = token_digest(test_token)
    await db_session.commit()
    url = f"/api/runtime/assistant-skills/{transfer.hex}/{rid}"
    assert (await client.get(url)).status_code == 401
    response = await client.get(
        url, headers={"X-Runtime-ID": str(node.id), "Authorization": "Bearer " + test_token}
    )
    assert response.content == archive and response.headers["cache-control"] == "no-store"
    node_extensions.extract(tmp_path, item, archive, node_extensions.MAX_TOTAL)
    assert (tmp_path / "demo" / "SKILL.md").read_text().endswith("Usage")
    skill.enabled = False
    await db_session.commit()
    assert await download(relay.runtime_node_id, transfer) is None
    assert not (await client.get(ROOT)).json()["data"]["targets"][0]["release"]["valid"]
    assert (await client.delete(ROOT + "/" + str(rid))).status_code == 200


async def owner_scope(client, app, db_session, kind=None):
    if kind:
        bot, user, task = await platform_turn(db_session, app, kind)
    else:
        bot, user, task = await owner_turn(db_session, app, assistant=True)
    auth = await headers(app, task, user)
    sid = await db_session.scalar(
        select(ChatSession.relay_session_id).where(
            ChatSession.bot_id == bot.id, ChatSession.session_key == task.session_key
        )
    )
    transfer = uuid.uuid4()
    if not kind:
        db_session.add(AssistantSettings(bot_id=bot.id))
    db_session.add(AssistantTranscript(bot_id=bot.id, session_id=sid, pending_transfer=transfer))
    await db_session.commit()

    async def prepare():
        await extensions.prepare(
            db_session,
            bot_id=bot.id,
            transfer=transfer,
            task_id=task.id,
            unattended=bool(kind),
            withheld=False,
            personal=False,
        )
        await db_session.commit()

    return bot, user, task, auth, prepare


async def test_web_uses_snapshot_and_live_policy(client, app, db_session, monkeypatch):
    bot, user, task, auth, prepare = await owner_scope(client, app, db_session)
    await login_as(client, db_session, role="platform_admin")

    async def allow(*domains):
        assert (
            await client.put(SETTINGS, json={web_access.DOMAIN_KEY: list(domains)})
        ).status_code == 200

    await allow("docs.example.com")
    await prepare()
    assert extension_tools.WEB in await listed(client, app, task, user)
    await allow("other.example.com")
    for host in ("docs", "other"):
        result = await call(
            client, auth, extension_tools.WEB, {"url": f"https://{host}.example.com/"}
        )
        assert result["error"] == "domain_not_allowed"
    assert extension_tools.WEB not in await listed(client, app, task, user)


async def test_schema_rechecked_after_pool_session_expires(monkeypatch):
    account = uuid.uuid4()
    rule = {**TOOL, "schema_digest": mcp_client.tool_digest(LISTING, TOOL["name"])}
    methods = []

    def serve(request):
        body = json.loads(request.content)
        method = body["method"]
        methods.append(method)
        if request.headers.get("Mcp-Session-Id") == "expired":
            return httpx.Response(404)
        return httpx.Response(
            200,
            headers={"mcp-session-id": "new"},
            json={
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": LISTING if method == "tools/list" else {},
            },
        )

    monkeypatch.setitem(mcp_pool._sessions, account, mcp_pool._Upstream("test", "expired", "test"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        await mcp_pool._request(
            http,
            "https://stock.example.com",
            account,
            "test",
            {
                "id": 7,
                "method": "tools/call",
                "params": {"name": "get_stock", "arguments": {"sku": "abc"}},
            },
            approved=rule,
        )
    assert methods == [
        "tools/list",
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
    ]


async def pool_skill(app, db_session, admin):
    source = SkillSource(key="approved", label="approved")
    db_session.add(source)
    await db_session.flush()
    skill = Skill(
        name="stock",
        enabled=True,
        source_id=source.id,
        install_type="mcp",
        mcp_oauth=True,
        mcp_config_enc=app.state.cipher.encrypt(
            '{"type":"http","url":"https://stock.example.com/mcp"}', installation.MCP_AAD
        ),
    )
    db_session.add(skill)
    await db_session.flush()
    db_session.add(SkillMcpPool(skill_id=skill.id, set_by=admin.id))
    await db_session.commit()
    return skill


async def test_approved_pool_calls_and_revocation(client, app, db_session, monkeypatch):
    bot, user, task, auth, prepare = await owner_scope(client, app, db_session)
    admin = await login_as(client, db_session, role="platform_admin")
    skill = await pool_skill(app, db_session, admin)
    await prepare()
    assert extension_tools.CALL not in await listed(client, app, task, user)
    target = {"skill_id": str(skill.id), "revision": skill.revision}
    for tools in ([], [{"name": "create_order"}], [{"name": "get_stock", "fields": ["__class__"]}]):
        assert (
            await client.post(ROOT + "/prepare", json={**target, "tools": tools})
        ).status_code == 422

    # 管理员核准的读工具即使没有上游只读声明，也须按原始定义核对摘要。
    listing = {"tools": [{k: v for k, v in LISTING["tools"][0].items() if k != "annotations"}]}

    async def lookup(*args, fresh):
        assert fresh is True
        return {"result": listing}

    monkeypatch.setattr(mcp_pool, "call", lookup)
    body = {**target, "tools": [TOOL]}
    candidate = (await client.post(ROOT + "/prepare", json=body)).json()["data"]
    listing["tools"][0]["description"] = "changed"
    assert (
        await client.put(ROOT + "/" + candidate["id"], json={"digest": candidate["digest"]})
    ).status_code == 409
    listing["tools"][0]["annotations"] = {"destructiveHint": True}
    assert (await client.post(ROOT + "/prepare", json=body)).status_code == 422
    del listing["tools"][0]["annotations"]
    row = await publish(client, body)
    await prepare()
    assert extension_tools.CALL in await listed(client, app, task, user)
    data = await call(client, auth, extension_tools.LIST, {})
    assert data["services"] == [
        {
            "release_id": row["id"],
            "name": "stock",
            "tools": [{**TOOL, "inputSchema": LISTING["tools"][0]["inputSchema"]}],
        }
    ]
    args = {"release_id": row["id"], "tool": "get_stock", "arguments": {"sku": "abc"}}
    calls = []

    async def fake(session, cipher, skill, rid, method, params, *, approved):
        mcp_client.verify_tool(listing, approved)
        calls.append((method, params))
        return {"result": {"total": 10}}

    monkeypatch.setattr(mcp_pool, "call", fake)
    for override in [
        {"tool": "create_order"},
        {"arguments": {"extra": "abc"}},
        {"arguments": {"sku": {}}},
    ]:
        assert "error" in await call(client, auth, extension_tools.CALL, {**args, **override})
    assert (await call(client, auth, extension_tools.CALL, args))["result"] == {"total": 10}
    assert (await client.delete(ROOT + "/" + row["id"])).status_code == 200
    assert "error" in await call(client, auth, extension_tools.CALL, args)
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["error", "isError", "revision", None])
async def test_a_failed_pool_read_is_flagged_as_an_error(
    client, app, db_session, monkeypatch, failure
):
    _, _, _, auth, prepare = await owner_scope(client, app, db_session)
    admin = await login_as(client, db_session, role="platform_admin")
    skill = await pool_skill(app, db_session, admin)

    async def answer(*args, **kwargs):
        if args[4] == "tools/list":
            return {"result": LISTING}
        if failure == "error":
            return {"error": {"code": -32000, "message": "HTTP 500"}}
        return {"result": {"content": [], "isError": failure == "isError"}}

    monkeypatch.setattr(mcp_pool, "call", answer)
    row = await publish(
        client, {"skill_id": str(skill.id), "revision": skill.revision, "tools": [TOOL]}
    )
    await prepare()
    if failure == "revision":
        # 核对之后、真正去调之前技能又改了版本：平台自己拒绝，也不是外部工具的结果。
        monkeypatch.setattr(extension_tools, "invoke", _refuse)
    args = {"release_id": row["id"], "tool": "get_stock", "arguments": {"sku": "abc"}}
    response = await client.post(PERSONAL_URL, headers=auth, json=rpc(extension_tools.CALL, args))
    result = response.json()["result"]
    value = json.loads(result["content"][0]["text"])
    assert result["isError"] is (failure is not None), value
    assert ("error" in value, "notice" in value) == (failure is not None, failure is None)


async def _refuse(*_args, **_kwargs):
    return extension_tools.INVALID


@pytest.mark.parametrize("revoke", [False, True])
async def test_pool_write_requires_both_release_and_tower(
    client, app, db_session, db_engine, monkeypatch, revoke
):
    from tests.api.test_assistant_proxied_writes import approvals, approve_and_run, configure
    from tests.integration.approval_helpers import install_tower

    configure(app)
    tower = install_tower(monkeypatch)
    bot, user, task, auth, prepare = await owner_scope(client, app, db_session)
    admin = await login_as(client, db_session, role="platform_admin")
    skill = await pool_skill(app, db_session, admin)
    writes = []

    async def pool(session, cipher, target, rid, method, params, *, fresh=False, approved=None):
        assert target.id == skill.id
        if method == "tools/list":
            return {"result": {"tools": [SCRIPT]}}
        assert method == "tools/call" and approved["access"] == "write"
        writes.append(params)
        return {"result": {"ok": True}}

    monkeypatch.setattr(mcp_pool, "call", pool)
    release = await publish(
        client,
        {
            "skill_id": str(skill.id),
            "revision": skill.revision,
            "tools": [{"name": SCRIPT["name"], "access": "write"}],
        },
    )
    await prepare()
    args = {
        "release_id": release["id"],
        "tool": SCRIPT["name"],
        "arguments": {"script": "demo", "options": {"tabs": [1]}},
    }
    assert (await call(client, auth, extension_tools.CALL, args))["status"] == "pending_approval"
    assert len(tower.submitted) == 1 and not writes
    if revoke:
        assert (await client.delete(ROOT + "/" + release["id"])).status_code == 200
    [approval] = await approvals(db_session)
    status, _ = await approve_and_run(app, db_engine, db_session, approval)
    if revoke:
        assert status == "failed" and not writes
    else:
        assert status == "executed" and len(writes) == 1


async def test_personal_mcp_uses_live_owner_tools_without_a_release_or_grant(
    client, app, db_session, monkeypatch
):
    from coreman.core.assistants import capabilities

    bot, user, task, auth, prepare = await owner_scope(client, app, db_session)
    user.email = "reader@example.com"
    system = BusinessSystem(
        key="stock", name="库存", token_delivery="mcp", mcp_url="https://stock.example.com/mcp"
    )
    await prepare()
    db_session.add(system)
    await db_session.commit()
    assert extension_tools.CALL not in await listed(client, app, task, user)
    await prepare()
    assert extension_tools.CALL in await listed(client, app, task, user)
    assert (await capabilities.system_ranks(db_session, bot.id))["stock"] == 2
    tools = [{**LISTING["tools"][0], "name": f"read_{i}"} for i in range(40)]
    listing = {"tools": tools}

    async def lookup(url, token):
        return listing

    calls = []

    async def fake(url, token, name, arguments, *, approved):
        mcp_client.verify_tool(listing, approved)
        calls.append((url, name, arguments))
        return mcp_client.ToolResult(ok=True, text="done")

    monkeypatch.setattr(mcp_client, "list_tools", lookup)
    monkeypatch.setattr(mcp_client, "call_tool", fake)
    [service] = (await call(client, auth, extension_tools.LIST, {}))["services"]
    assert len(service["tools"]) == 40
    tools.append(LISTING["tools"][0])
    [live] = (await call(client, auth, extension_tools.LIST, {}))["services"]
    assert live["tools"][-1]["name"] == "get_stock"
    args = {"release_id": service["release_id"], "tool": "get_stock", "arguments": {"sku": "abc"}}
    assert "error" in await call(client, auth, extension_tools.CALL, {**args, "tool": "absent"})
    assert "error" in await call(
        client, auth, extension_tools.CALL, {**args, "arguments": {"sku": 1}}
    )
    assert (await call(client, auth, extension_tools.CALL, args))["result"]["text"] == "done"
    assert calls == [(system.mcp_url, "get_stock", {"sku": "abc"})]
    issues = (await db_session.scalars(select(BusinessTokenIssue))).all()
    assert issues and all(
        issue.user_id == user.id and issue.subject == "reader" for issue in issues
    )
    system.allowed_bot_ids = []
    await db_session.commit()
    assert extension_tools.CALL not in await listed(client, app, task, user)
    assert "error" in await call(client, auth, extension_tools.CALL, args)
    assert len(calls) == 1


async def sso_skill(app, session, monkeypatch):
    from coreman.core.auth.provider_config import HTTPTokenProviderConfig
    from coreman.core.auth.token_providers import HTTPTokenProvider, IssuedToken

    app.state.settings.business_token_providers = {
        "sso": HTTPTokenProviderConfig(
            token_url="https://sso.example.test/token", client_id="test", client_secret="test"
        )
    }

    async def issue(self, request):
        assert request.audience == "inventory"
        return IssuedToken("test-" + request.subject, 60, 123456789, "bearer", None)

    monkeypatch.setattr(HTTPTokenProvider, "issue", issue)
    source = SkillSource(key="sso", label="SSO")
    session.add(source)
    await session.flush()
    skill = Skill(
        name="inventory-mcp",
        install_type="mcp",
        enabled=True,
        source_id=source.id,
        mcp_sso={"url": "https://mcp.example.test/mcp", "audience": "inventory", "git_guide": True},
    )
    session.add(skill)
    await session.commit()
    return skill


async def test_sso_skill_no_install_no_fallback_and_live_revocation(
    client, app, db_session, monkeypatch
):
    from coreman.core.auth.system_access import managed_mcps

    bot, user, task, auth, prepare = await owner_scope(client, app, db_session)
    user.email = "reader@example.com"
    skill = await sso_skill(app, db_session, monkeypatch)
    old = BusinessSystem(
        key="old",
        name="旧入口",
        token_delivery="mcp",
        token_provider="sso",
        token_audience="inventory",
        mcp_url=skill.mcp_sso["url"],
        managed_mcp_skill_id=skill.id,
        allowed_bot_ids=[bot.id],
    )
    db_session.add(old)
    await db_session.commit()
    assert not await managed_mcps(db_session, bot.id)
    await login_as(client, db_session, role="platform_admin")
    targets = (await client.get(ROOT)).json()["data"]["targets"]
    [item] = [t for t in targets if t["skill_id"] == str(skill.id) or t["system_key"] == old.key]
    assert item["kind"] == "system" and not item["problem"] and not item["release"]
    assert item["skill_id"] == str(skill.id)
    body = {"skill_id": str(skill.id), "revision": skill.revision, "tools": [TOOL]}
    assert (await client.post(ROOT + "/prepare", json=body)).status_code == 422
    calls = []

    async def lookup(url, token):
        calls.append(url)
        if url == skill.mcp_sso["url"]:
            assert token == "test-reader"
        else:
            skill.enabled = False
            await db_session.commit()
        return LISTING

    monkeypatch.setattr(mcp_client, "list_tools", lookup)
    await prepare()
    [row] = (await call(client, auth, extension_tools.LIST, {}))["services"]
    assert row["name"] == skill.name and row["tools"][0]["access"] == "read"

    async def invoke(url, token, name, arguments, *, approved):
        assert url == skill.mcp_sso["url"] and token == "test-reader"
        assert name == "get_stock" and arguments == {"sku": "abc"}
        mcp_client.verify_tool(LISTING, approved)
        return mcp_client.ToolResult(ok=True, text="done")

    monkeypatch.setattr(mcp_client, "call_tool", invoke)
    args = {"release_id": row["release_id"], "tool": "get_stock", "arguments": {"sku": "abc"}}
    assert (await call(client, auth, extension_tools.CALL, args))["result"]["text"] == "done"
    first = BusinessSystem(
        key="stock", name="库存", token_delivery="mcp", mcp_url="https://stock.example.com/mcp"
    )
    db_session.add(first)
    await db_session.commit()
    await prepare()
    [remaining] = (await call(client, auth, extension_tools.LIST, {}))["services"]
    assert remaining["name"] == first.name
    assert "error" in await call(client, auth, extension_tools.CALL, args)
    assert calls == [skill.mcp_sso["url"], skill.mcp_sso["url"], first.mcp_url]
    assert not await managed_mcps(db_session, bot.id)


async def test_system_mcp_cannot_be_manually_published(client, db_session):
    await login_as(client, db_session, role="platform_admin")
    system = BusinessSystem(
        key="stock", name="库存", token_delivery="mcp", mcp_url="https://stock.example.com/mcp"
    )
    db_session.add(system)
    await db_session.commit()
    targets = (await client.get(ROOT)).json()["data"]["targets"]
    item = next(t for t in targets if t["system_key"] == system.key)
    assert item["kind"] == "system" and item["release"] is None
    body = {"system_key": system.key, "revision": system.version, "tools": [TOOL]}
    assert (await client.post(ROOT + "/prepare", json=body)).status_code == 422


SCRIPT = {
    "name": "browser.run",
    "inputSchema": {
        "type": "object",
        "properties": {
            "script": {"type": "string"},
            "options": {
                "type": "object",
                "properties": {"tabs": {"type": "array", "items": {"type": "integer"}}},
                "required": ["tabs"],
            },
        },
        "required": ["script", "options"],
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": True},
}


@pytest.mark.parametrize(
    "case",
    [
        "execute",
        "sso",
        "sso_change",
        "sso_disabled",
        "grant",
        "withdraw",
        "drift",
        "changed",
        "tampered",
        "background",
        "disabled",
        "identity",
        "endpoint",
        "unknown",
        "conflict",
    ],
)
async def test_mcp_write_approval(client, app, db_session, db_engine, monkeypatch, case):
    from coreman.core.assistants import capabilities, kinds
    from coreman.core.assistants.approvals import catalog, proxied, tower
    from coreman.core.db.session import make_session_factory
    from tests.api.test_assistant_proxied_writes import (
        approvals,
        approve_and_run,
        configure,
        issuance,
    )
    from tests.integration.approval_helpers import install_tower

    configure(app)
    fake = install_tower(monkeypatch)
    kind = kinds.HANDOVER_KIND if case in ("background", "disabled") else None
    bot, user, task, auth, prepare = await owner_scope(client, app, db_session, kind)
    await login_as(client, db_session, role="platform_admin")
    user.email = "writer@example.com"
    system = BusinessSystem(
        key="browser",
        name="浏览器",
        token_delivery="mcp",
        allowed_bot_ids=[bot.id],
        mcp_url="https://browser.example.com/mcp",
    )
    if case.startswith("sso"):
        skill = await sso_skill(app, db_session, monkeypatch)
    else:
        db_session.add(system)
    if case == "disabled":
        system.enabled = False
    await db_session.commit()
    listing = {"tools": [SCRIPT.copy()]}
    if case == "unknown":
        del listing["tools"][0]["annotations"]
    if case == "conflict":
        listing["tools"][0]["annotations"] = {"readOnlyHint": True, "destructiveHint": True}
    calls = []

    async def lookup(url, token):
        return listing

    async def invoke(url, token, name, arguments, *, approved):
        mcp_client.verify_tool(listing, approved)
        calls.append((name, arguments))
        return mcp_client.ToolResult(ok=True, text="done")

    monkeypatch.setattr(mcp_client, "list_tools", lookup)
    monkeypatch.setattr(mcp_client, "call_tool", invoke)
    await prepare()
    if case == "disabled":
        assert extension_tools.CALL not in await listed(client, app, task, user)
        return
    [row] = (await call(client, auth, extension_tools.LIST, {}))["services"]
    assert row["tools"][0]["access"] == "write"
    args = {
        "release_id": row["release_id"],
        "tool": SCRIPT["name"],
        "arguments": {"script": "a" * 2500 + "完成", "options": {"tabs": [1, 3]}},
    }

    async def submit(**params):
        return await call(
            client,
            auth,
            extension_tools.CALL,
            {**args, "arguments": {**args["arguments"], **params}},
        )

    assert not calls and not fake.submitted
    if not case.startswith("sso"):
        assert (await capabilities.system_ranks(db_session, bot.id))[system.key] == 2
    for params in (
        {"options": {}},
        {"options": {"tabs": ["1"]}},
        {"options": {"tabs": [], "extra": True}},
        {"extra": 1},
        {"script": "a" * 16500},
        {"script": "a" * 10100},
    ):
        assert "error" in await submit(**params)
    assert not fake.submitted
    staged = await submit()
    assert staged.get("status") == "pending_approval", staged
    assert (await submit())["duplicate"] and not calls
    [sent] = fake.submitted
    assert sent["requester"] == user.login_name
    for part in (args["release_id"], args["tool"], args["arguments"]["script"], '"tabs"'):
        assert part in sent["content"]
    [approval] = await approvals(db_session)
    assert approval.tool == catalog.MCP_CALL
    if case == "changed":
        changed = await submit(options={"tabs": [1, 4]})
        assert changed["approval_id"] != staged["approval_id"]
        assert len(fake.submitted) == 2 and not calls
        return
    if case == "grant":
        system.allowed_bot_ids = []
        await db_session.commit()
    elif case == "withdraw":
        system.enabled = False
        await db_session.commit()
    elif case == "identity":
        user.email = "different@example.com"
        await db_session.commit()
    elif case == "sso_change":
        skill.mcp_sso = {**skill.mcp_sso, "audience": "other"}
        await db_session.commit()
    elif case == "sso_disabled":
        skill.enabled = False
        await db_session.commit()
    elif case == "endpoint":
        system.mcp_url = "https://other.example.com/mcp"
        await db_session.commit()
    elif case == "drift":
        listing["tools"][0]["description"] = "changed"
    elif case == "tampered":
        stored = dict(approval.args_enc)
        original = stored["calls"][0]
        stored["calls"] = [
            {
                **original,
                "arguments": {
                    **original["arguments"],
                    "arguments": {**args["arguments"], "options": {"tabs": [2]}},
                },
            }
        ]
        approval.args_enc = stored
        await db_session.commit()
    status, job = await approve_and_run(app, db_engine, db_session, approval)
    if case in ("execute", "sso", "background", "unknown", "conflict"):
        assert status == "executed"
        assert (
            await proxied.run(
                make_session_factory(db_engine),
                approval.id,
                job,
                tower.config(app.state.settings),
                settings=app.state.settings,
                issuance=issuance(app),
            )
            == "executed"
        )
        assert calls == [(args["tool"], args["arguments"])] and len(fake.redeemed) == 1
    else:
        assert status == "failed" and not calls
