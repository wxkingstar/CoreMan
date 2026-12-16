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
from tests.api.test_assistant_tool_groups import call
from tests.api.test_feishu_personal import headers
from tests.integration.assistant_helpers import sandbox_ready

ROOT = "/api/admin/assistants/extensions"
SETTINGS = "/api/admin/settings"
TOOL = {"name": "get_stock", "fields": ["sku"]}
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


async def support(session, bot):
    relay = await session.get(RelayServer, bot.relay_server_id)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    key = relay.model_provider
    node.capabilities = {
        **node.capabilities,
        key: {**node.capabilities[key], extensions.CAPABILITY: True},
    }
    await session.commit()
    return node


async def test_central_mode_and_permissions(client, db_session):
    owner = await login_as(client, db_session)
    bot = await _assistant(db_session, owner)
    await sandbox_ready(db_session, bot)
    db_session.add(AssistantSettings(bot_id=bot.id))
    await db_session.commit()
    path = f"/api/admin/assistants/{bot.id}/managed-extensions"
    for method, url, body in [
        ("GET", ROOT, None),
        ("POST", ROOT + "/prepare", {"revision": 1}),
        ("PUT", ROOT + "/" + str(uuid.uuid4()), {"digest": "0" * 64}),
        ("DELETE", ROOT + "/" + str(uuid.uuid4()), None),
        ("PUT", path, {"enabled": True}),
    ]:
        assert (await client.request(method, url, json=body)).status_code == 403
    await login_as(client, db_session, role="ai_committee")
    assert (
        await client.put(SETTINGS, json={web_access.DOMAIN_KEY: ["docs.example.com"]})
    ).status_code == 403
    assert (await client.put(path, json={"enabled": True})).status_code == 409
    await support(db_session, bot)
    assert (await client.put(path, json={"enabled": True})).status_code == 200
    assert (await client.put(path, json={"enabled": False})).status_code == 409
    item = (await client.get("/api/admin/assistants")).json()["data"]["items"][0]
    assert item["managed_extensions"] and item["extensions_supported"]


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
    db_session.add_all([skill, AssistantSettings(bot_id=bot.id, managed_extensions=True)])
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
            managed=True,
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


async def owner_scope(client, app, db_session):
    bot, user, task = await owner_turn(db_session, app, assistant=True)
    auth = await headers(app, task, user)
    sid = await db_session.scalar(
        select(ChatSession.relay_session_id).where(
            ChatSession.bot_id == bot.id, ChatSession.session_key == task.session_key
        )
    )
    transfer = uuid.uuid4()
    db_session.add_all(
        [
            AssistantSettings(bot_id=bot.id, managed_extensions=True),
            AssistantTranscript(
                bot_id=bot.id, session_id=sid, managed=True, pending_transfer=transfer
            ),
        ]
    )
    await db_session.commit()

    async def prepare():
        await extensions.prepare(
            db_session,
            bot_id=bot.id,
            transfer=transfer,
            task_id=task.id,
            unattended=False,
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
    rule = {**TOOL, "schema_digest": mcp_client.tool_digest(LISTING, TOOL["name"], TOOL["fields"])}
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


async def test_approved_pool_calls_and_revocation(client, app, db_session, monkeypatch):
    bot, user, task, auth, prepare = await owner_scope(client, app, db_session)
    admin = await login_as(client, db_session, role="platform_admin")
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
    target = {"skill_id": str(skill.id), "revision": skill.revision}
    for tools in ([], [{"name": "create_order"}], [{"name": "get_stock", "fields": ["__class__"]}]):
        assert (
            await client.post(ROOT + "/prepare", json={**target, "tools": tools})
        ).status_code == 422

    async def lookup(*args, fresh):
        assert fresh is True
        return {"result": LISTING}

    monkeypatch.setattr(mcp_pool, "call", lookup)
    row = await publish(client, {**target, "tools": [TOOL]})
    await prepare()
    assert extension_tools.CALL in await listed(client, app, task, user)
    data = await call(client, auth, extension_tools.LIST, {})
    assert data["services"] == [{"release_id": row["id"], "name": "stock", "tools": [TOOL]}]
    args = {"release_id": row["id"], "tool": "get_stock", "arguments": {"sku": "abc"}}
    calls = []

    async def fake(session, cipher, skill, rid, method, params, *, approved):
        mcp_client.verify_tool(LISTING, approved)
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


async def test_system_requires_live_grant(client, app, db_session, monkeypatch):
    bot, user, task, auth, prepare = await owner_scope(client, app, db_session)
    await login_as(client, db_session, role="platform_admin")
    system = BusinessSystem(
        key="stock", name="stock", token_delivery="mcp", mcp_url="https://stock.example.com/mcp"
    )
    db_session.add(system)
    await db_session.commit()
    user.email = "reader@example.com"
    await db_session.commit()

    async def lookup(url, token):
        return LISTING

    monkeypatch.setattr(mcp_client, "list_tools", lookup)
    row = await publish(
        client, {"system_key": "stock", "revision": system.version, "tools": [TOOL]}
    )
    await prepare()
    assert extension_tools.CALL not in await listed(client, app, task, user)
    system.default_for_all_bots = True
    await db_session.commit()
    assert extension_tools.CALL not in await listed(client, app, task, user)
    await prepare()
    assert extension_tools.CALL in await listed(client, app, task, user)
    from coreman.core.assistants import capabilities

    assert (await capabilities.system_ranks(db_session, bot.id))["stock"] == 1
    impact = await client.get(f"/api/admin/assistants/{bot.id}/managed-extensions")
    assert impact.json()["data"]["direct"] == ["stock"]
    calls = []

    async def fake(url, token, name, arguments, *, approved):
        mcp_client.verify_tool(LISTING, approved)
        calls.append((url, name, arguments))
        return mcp_client.ToolResult(ok=True, text="done")

    monkeypatch.setattr(mcp_client, "call_tool", fake)
    args = {"release_id": row["id"], "tool": "get_stock", "arguments": {"sku": "abc"}}
    result = await call(client, auth, extension_tools.CALL, args)
    assert result["result"]["text"] == "done"
    assert calls == [(system.mcp_url, "get_stock", {"sku": "abc"})]
    system.allowed_bot_ids = []
    await db_session.commit()
    assert extension_tools.CALL not in await listed(client, app, task, user)
    assert "error" in await call(client, auth, extension_tools.CALL, args)
    assert len(calls) == 1
