"""Private MCP → real outbox → verified Feishu worker callback. Only SSO and MCP are fakes."""

from __future__ import annotations

import base64
import copy
import json
import time
import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select, update

from coreman.core.assistants import sealed
from coreman.core.auth.token_providers import IssuedToken
from coreman.core.bus import tasks
from coreman.core.db.models import BusinessSystem, InboundEvent, OutboxItem, Task
from coreman.core.feishu_personal import browser_files
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api.test_feishu_personal import URL, headers, rpc, setup, value
from tests.integration.worker_helpers import build_ctx


@pytest.mark.parametrize("change", ["id", "url", "audience", "allowlist", "disabled"])
async def test_private_skill_requires_live_binding(db_session, app, monkeypatch, change):
    from coreman.core.auth.system_access import sso_mcp
    from tests.api.test_assistant_extensions import sso_skill

    monkeypatch.setenv("PRIVATE_MCP_SYSTEM_KEY", "files")
    skill = await sso_skill(app, db_session, monkeypatch)
    target = sso_mcp(skill, f"skill:{skill.id}")
    system = sso_mcp(skill, "files")
    system.managed_mcp_skill_id = skill.id
    db_session.add(system)
    await db_session.commit()
    bot_id = uuid.uuid4()
    assert await browser_files.private_system(db_session, bot_id, target)
    if change == "id":
        system.managed_mcp_skill_id = None
    elif change == "url":
        system.mcp_url = "https://different.example.org/mcp"
    elif change == "audience":
        system.token_audience = "other"
    elif change == "allowlist":
        system.allowed_bot_ids = []
    else:
        system.enabled = False
    await db_session.commit()
    assert not await browser_files.private_system(db_session, bot_id, target)


@pytest.mark.parametrize(
    "case",
    [
        "allow",
        "web_allow",
        "web_assistant",
        "web_deny",
        "web_changed",
        "web_race",
        "web_wait",
        "web_late",
        "offline_click",
        "failed_upload",
        "failed_consent",
        "deny",
        "upload",
        "other",
        "changed",
        "revoked",
        "retargeted",
        "expired",
        "undelivered",
        "forwarded",
        "assistant",
        "managed_allow",
        "managed_assistant",
        "managed_revoked",
    ],
)
async def test_private_file_card_roundtrip(client, app, db_engine, db_session, monkeypatch, case):
    managed = case.startswith("managed_")
    case = case.removeprefix("managed_")
    monkeypatch.setenv("PRIVATE_MCP_FILES_V2", "true")
    monkeypatch.setenv("PRIVATE_MCP_SYSTEM_KEY", "files")
    monkeypatch.setenv("PRIVATE_MCP_TURN_KEY", "k" * 32)
    if case in ("assistant", "web_assistant"):
        from tests.api.test_assistant_extensions import owner_scope

        bot, user, task, _, prepare = await owner_scope(client, app, db_session)
    else:
        bot, user, task = await setup(db_session, app)
    user.email = "ana@example.org"
    system = BusinessSystem(
        key="files",
        name="BrowserFiles",
        environment="test",
        token_delivery="mcp",
        token_provider="sso",
        token_audience="mcp",
        mcp_url="https://example.org/mcp",
        default_for_all_bots=not managed,
    )
    if managed:
        from coreman.core.db.models import BotSkill
        from tests.api.test_assistant_extensions import sso_skill

        skill = await sso_skill(app, db_session, monkeypatch)
        system.managed_mcp_skill_id = skill.id
        system.mcp_url = skill.mcp_sso["url"]
        system.token_audience = skill.mcp_sso["audience"]
        if case != "assistant":
            db_session.add(
                BotSkill(
                    bot_id=bot.id,
                    skill_id=skill.id,
                    status="installed",
                    installed_at=utcnow(),
                    mcp_sso=skill.mcp_sso,
                )
            )
    db_session.add(system)
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    payload = copy.deepcopy(event.payload)
    payload["raw"]["header"]["event_type"] = "im.message.receive_v1"
    event.payload = payload
    await db_session.commit()
    if case in ("assistant", "web_assistant"):
        await prepare()
    kind = (
        "upload"
        if case.startswith("web_")
        or case in ("upload", "assistant", "failed_upload", "offline_click")
        else "consent"
    )

    def answer(req):
        name = req.url.path.rsplit("/", 1)[1]
        proof = req.headers["Authorization"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(proof + "=="))
        calls.append((name, claims))
        assert claims["sub"] == "ana" and claims["employee_id"] == str(bot.id)
        assert claims["task_id"] == str(task.id)
        assert claims["chat_id"] == task.session_key
        assert claims.get("assistant_owner") == (
            "ana" if case in ("assistant", "web_assistant") else None
        )
        if name == "personal_file_decide":
            if case == "offline_click":
                return httpx.Response(
                    403, json={"code": 403, "error_code": "device_offline", "message": "untrusted"}
                )
            assert claims["decision_id"] == "req1" and claims["kind"] == kind
            assert claims["decision"] == ("deny" if case == "deny" else "allow")
            result = {
                "state": "declined" if case == "deny" else "allowed",
                "kind": kind,
                "job_id": "job",
            }
        elif len(calls) == 1:
            result = {
                "state": "awaiting_confirmation"
                if kind == "upload"
                else "personal_consent_required",
                "kind": kind,
                "request_id": "req1",
                "expires_at_utc": (utcnow() + timedelta(minutes=5)).isoformat(),
                "job_id": "job",
                "device": "Mac",
                "file_name": "test.csv",
                "size": 9,
                "purpose": "预览",
                "origin": "https://merchant.example",
            }
        else:
            assert name == ("file_status" if kind == "upload" else "personal_file_list")
            assert "decision" not in claims
            result = {"state": "completed", "files": ["private.txt"], "job_id": "job"}
            if case.startswith("web_"):
                assert name == "file_status" and json.loads(req.content) == {"job_id": "job"}
                result = {
                    "job_id": "job",
                    "state": "cancelled" if case == "web_deny" else "attached",
                    "decision": "declined" if case == "web_deny" else "allowed",
                }
                if case == "web_wait":
                    result = {
                        "state": "awaiting_confirmation",
                        "job_id": "job",
                        "request_id": "req1",
                        "kind": "upload",
                    }
        return httpx.Response(200, json={"code": 0, "data": result})

    async def respond(req):
        if case == "retargeted" and req.url.path.endswith("/personal_file_decide"):
            # 等远端答复时，另一个事务改了这个系统的地址。
            async with app.state.session_factory() as session:
                await session.execute(
                    update(BusinessSystem).values(mcp_url="https://other.example.org/mcp")
                )
                await session.commit()
        return answer(req)

    calls = []

    async def issue(*args, **kwargs):
        return IssuedToken("test.payload.signature", 300, int(time.time()) + 300, "bearer")

    monkeypatch.setattr(browser_files.service, "issue_short_token", issue)
    monkeypatch.setattr(
        browser_files.mcp_client,
        "make_http",
        lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    auth = await headers(app, task, user)
    if managed:
        listing = await client.post(
            URL,
            headers=auth,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert "looply_files" in {item["name"] for item in listing.json()["result"]["tools"]}
    params = {
        "tool": "browser_upload" if kind == "upload" else "personal_file_list",
        "arguments": {},
    }
    result = value(await client.post(URL, headers=auth, json=rpc("looply_files", params)))
    assert result["state"] in browser_files.CHALLENGES
    assert "req1" not in str(result)
    if kind == "upload":
        assert "我的权限" in result["hint"]
    task.status = "succeeded"
    sent = (await db_session.scalars(select(OutboxItem))).one()
    await sealed.open_row(db_session, sent)
    sent.status = "sent"
    sent.payload = {**sent.payload, "_feishu_message_id": "mid"}
    buttons = [e for e in sent.payload["card"]["body"]["elements"] if e["tag"] == "button"]
    action = buttons[1 if case == "deny" else 0]["behaviors"][0]["value"]
    if case == "revoked":
        system.enabled = False
    if case in ("expired", "web_late"):
        from coreman.core.db.models import InteractionState

        card = (await db_session.scalars(select(InteractionState))).one()
        card.expires_at = utcnow() - timedelta(seconds=1)
    if case == "undelivered":
        sent.status = "pending"
    if case == "forwarded":
        sent.payload = {**sent.payload, "_feishu_message_id": "other"}
    if case in ("changed", "web_changed"):
        from coreman.core.db.models import ChatSession

        row = await db_session.get(ChatSession, (bot.id, task.session_key))
        row.relay_session_id = uuid.uuid4()
    await db_session.commit()
    if case.startswith("failed_"):
        from coreman.core.db.models import InteractionState
        from coreman.core.systems_catalog import confirm

        sent.status = "failed"
        await db_session.commit()
        assert await confirm.undelivered(db_session, utcnow()) == 1
        await db_session.commit()
        assert await confirm.undelivered(db_session, utcnow()) == 0
        card = (await db_session.scalars(select(InteractionState))).one()
        assert card.status == "open"
        notices = list(
            await db_session.scalars(select(OutboxItem).where(OutboxItem.status == "pending"))
        )
        await sealed.open_rows(db_session, notices)
        if kind == "consent":
            assert len(notices) == 1 and notices[0].dedupe_key.endswith(":resend:1")
            notices[0].status = "failed"
            await db_session.commit()
            assert await confirm.undelivered(db_session, utcnow()) == 1
            await db_session.commit()
            notices = list(
                await db_session.scalars(select(OutboxItem).where(OutboxItem.status == "pending"))
            )
        assert len(notices) == 1 and notices[0].dedupe_key.endswith(":undelivered")
        assert len(calls) == 1
        return
    if case.startswith("web_"):
        from coreman.core.db.session import make_session_factory
        from coreman.core.feishu_personal import browser_receipts
        from tests.api.test_assistant_proxied_writes import issuance

        factory = make_session_factory(db_engine)
        if case == "web_race":
            import asyncio

            await asyncio.gather(
                browser_receipts.tick(factory, issuance(app)),
                browser_receipts.tick(factory, issuance(app)),
            )
        else:
            await browser_receipts.tick(factory, issuance(app))
            await browser_receipts.tick(factory, issuance(app))
        resumed = list(
            await db_session.scalars(select(Task).where(Task.kind == "chat", Task.id != task.id))
        )
        assert len(resumed) == int(case in ("web_allow", "web_race", "web_late", "web_assistant"))
        assert len(calls) == (1 if case == "web_changed" else 2)
        if case not in ("web_changed", "web_wait"):
            assert await db_session.scalar(
                select(OutboxItem).where(OutboxItem.kind == "card_update")
            )
        return
    for _ in range(2):
        ev = InboundEvent(
            bot_id=bot.id,
            platform="feishu",
            platform_msg_id=str(uuid.uuid4()),
            kind="card_action",
            chat_type="group",
            chat_id=task.session_key,
            sender_platform_user_id="human",
            sender_open_id="ou_human",
            reply_context={"chat_id": task.session_key, "message_id": "mid"},
            payload={
                "raw": {
                    "header": {
                        "event_type": "card.action.trigger",
                        "app_id": "cli_test",
                        "tenant_key": "tenant-test",
                    },
                    "event": {
                        "operator": {
                            "user_id": "human",
                            "open_id": "stranger" if case == "other" else "ou_human",
                        },
                        "context": {"open_chat_id": task.session_key, "open_message_id": "mid"},
                        "action": {"value": action},
                    },
                }
            },
        )
        db_session.add(ev)
        await db_session.flush()
        click = await tasks.enqueue(
            db_session,
            tasks.NewTask(
                bot_id=bot.id,
                kind="card_action",
                lane="fast",
                payload={"card_action": action, "platform_user_id": "human"},
                session_key=task.session_key,
                inbound_event_id=ev.id,
            ),
        )
        click.status = "running"
        await db_session.commit()
        ctx = build_ctx(db_engine, click)
        ctx.cipher = app.state.cipher
        await CardActionHandler().run(ctx)
    resumed = list(
        await db_session.scalars(select(Task).where(Task.kind == "chat", Task.id != task.id))
    )
    if case == "offline_click":
        from coreman.core.db.models import InteractionState

        note = await db_session.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key.endswith(":device_offline"))
        )
        assert note and "唤醒" in note.payload["text"] and "untrusted" not in str(note.payload)
        assert (await db_session.scalars(select(InteractionState))).one().status == "open"
        assert not resumed
        return
    accepted = case in ("allow", "upload", "assistant")
    assert len(calls) == (3 if accepted else 2 if case in ("deny", "retargeted") else 1)
    assert len(resumed) == (1 if accepted else 0)
    if case == "retargeted":
        updated = await db_session.scalar(
            select(OutboxItem).where(OutboxItem.kind == "card_update")
        )
        assert "授权结果未确认" in str(updated.payload)
    if resumed:
        await sealed.open_rows(db_session, resumed)
        assert resumed[0].session_key == task.session_key and resumed[0].user_id == user.id
        assert browser_files.RESULT in resumed[0].payload
        assert "private.txt" not in str(resumed[0].payload)
    if case == "allow":
        from coreman.runtime.worker.chat_handler import ChatTaskHandler
        from tests.api.test_feishu_personal_worker import intake_for
        from tests.fakes.fake_relay import FakeRelay

        system.enabled = False
        resumed[0].status = "running"
        await intake_for(db_session, bot, resumed[0], "read my messages")
        await db_session.commit()
        relay = FakeRelay("normal")
        ctx = build_ctx(db_engine, resumed[0], relay_client_factory=lambda _: relay.client())
        ctx.cipher = app.state.cipher
        await ChatTaskHandler().run(ctx)
        await ctx.chat_logs.drain(5)
        assert len(relay.requests) == 1
        messages = str(relay.requests[0]["messages"])
        assert "private.txt" in messages and "不得重复执行" in messages


async def test_assistant_browser_remains_on_existing_approval_route(
    client, app, db_session, monkeypatch
):
    from types import SimpleNamespace

    from coreman.core.assistants import extension_tools
    from tests.api.test_assistant_extensions import owner_scope

    monkeypatch.setenv("PRIVATE_MCP_FILES_V2", "true")
    monkeypatch.setenv("PRIVATE_MCP_SYSTEM_KEY", "files")
    monkeypatch.setenv("PRIVATE_MCP_TURN_KEY", "k" * 32)
    bot, user, task, auth, prepare = await owner_scope(client, app, db_session)
    user.email = "ana@example.org"
    system = BusinessSystem(
        key="files",
        name="BrowserFiles",
        environment="test",
        token_delivery="mcp",
        token_provider="sso",
        token_audience="mcp",
        mcp_url="https://example.org/mcp",
    )
    db_session.add(system)
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    payload = copy.deepcopy(event.payload)
    payload["raw"]["header"]["event_type"] = "im.message.receive_v1"
    event.payload = payload
    await db_session.commit()
    await prepare()

    async def forbidden(*args, **kwargs):
        pytest.fail("The file gateway must not execute browser_run")

    monkeypatch.setattr(browser_files.service, "issue_short_token", forbidden)
    args = {"tool": "browser_run", "arguments": {}}
    assert value(await client.post(URL, headers=auth, json=rpc("looply_files", args))) == {
        "error": "tool_unavailable"
    }

    async def owner_token(*args):
        return "test.payload.signature", "ana"

    called = []

    async def mcp(url, token, tool, arguments, *, approved):
        called.append((token, approved))
        return SimpleNamespace(ok=True, text="", data={})

    monkeypatch.setattr(extension_tools, "owner_token", owner_token)
    monkeypatch.setattr(extension_tools.mcp_client, "call_tool", mcp)
    rule = {"name": "browser_run", "access": "write"}
    task.status = "succeeded"
    await db_session.commit()
    await extension_tools.invoke(
        db_session,
        app.state.cipher,
        user.id,
        bot.id,
        task.id + 1,
        system,
        rule,
        {},
        None,
        origin_event_id=event.id,
    )
    token, approved = called[0]
    assert approved == rule and token.startswith("cmpriv2.")
    claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
    assert claims["assistant_owner"] == "ana" and claims["task_id"] == str(task.id)


async def test_group_only_guides_to_private_chat(app, db_session, db_engine, monkeypatch):
    from coreman.runtime.worker.chat_handler import ChatTaskHandler
    from tests.api.test_feishu_personal_worker import intake_for
    from tests.fakes.fake_relay import FakeRelay

    monkeypatch.setenv("PRIVATE_MCP_FILES_V2", "true")
    bot, _, task = await setup(db_session, app, chat_type="group")
    await intake_for(db_session, bot, task, "read my messages")
    await db_session.commit()
    relay = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: relay.client())
    ctx.cipher = app.state.cipher
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    assert len(relay.requests) == 1
    messages = str(relay.requests[0]["messages"])
    assert "个人空间文件只引导本人转私聊" in messages and "looply_files" not in messages


async def test_assistant_approved_browser_session_chain(
    client, app, db_session, db_engine, monkeypatch
):
    """Tower approval → result turn → same browser, without a new human message."""
    from coreman.core.assistants import extension_tools, extensions, kinds
    from coreman.core.assistants.approvals import proxied, tower
    from coreman.core.db.models import AssistantTranscript
    from coreman.core.db.session import make_session_factory
    from tests.api.test_assistant_extensions import owner_scope
    from tests.api.test_assistant_proxied_writes import approvals, configure, issuance
    from tests.integration.approval_helpers import decided, install_tower, queued

    configure(app)
    authority = install_tower(monkeypatch)
    monkeypatch.setenv("PRIVATE_MCP_FILES_V2", "true")
    monkeypatch.setenv("PRIVATE_MCP_SYSTEM_KEY", "files")
    monkeypatch.setenv("PRIVATE_MCP_TURN_KEY", "k" * 32)
    bot, user, task, auth, prepare = await owner_scope(client, app, db_session)
    user.email = "ana@example.org"
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    payload = copy.deepcopy(event.payload)
    payload["raw"]["header"]["event_type"] = "im.message.receive_v1"
    event.payload = payload
    db_session.add(
        BusinessSystem(
            key="files",
            name="BrowserFiles",
            environment="test",
            token_delivery="mcp",
            token_provider="sso",
            token_audience="mcp",
            mcp_url="https://example.org/mcp",
        )
    )
    await db_session.commit()
    await prepare()
    transfer = await db_session.scalar(select(AssistantTranscript.pending_transfer))
    calls = []

    async def issue(*args, **kwargs):
        return IssuedToken("test.payload.signature", 300, int(time.time()) + 300, "bearer")

    async def lookup(*args):
        return {
            "tools": [
                {
                    "name": name,
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "session_id": {"type": "integer"},
                            "script": {"type": "string"},
                        }
                        if name == "browser_run"
                        else {},
                    },
                    "annotations": {"readOnlyHint": False},
                }
                for name in ("browser_open", "browser_run")
            ]
        }

    def verify(token, name):
        assert token.startswith("cmpriv2.")
        claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
        assert claims["assistant_owner"] == "ana"
        assert claims["chat_id"] == task.session_key and claims["employee_id"] == str(bot.id)
        calls.append(name)

    async def call_tool(url, token, name, arguments, *, approved):
        browser_files.mcp_client.verify_tool(await lookup(), approved)
        verify(token, name)
        return browser_files.mcp_client.ToolResult(ok=True, text="done", data={"session_id": 91})

    def download(req):
        assert req.url.path.endswith("/tools/browser_download")
        verify(req.headers["Authorization"].removeprefix("Bearer "), "browser_download")
        assert json.loads(req.content)["session_id"] == 91
        return httpx.Response(200, json={"code": 0, "data": {"state": "saved"}})

    monkeypatch.setattr(browser_files.service, "issue_short_token", issue)
    monkeypatch.setattr(browser_files.mcp_client, "list_tools", lookup)
    monkeypatch.setattr(browser_files.mcp_client, "call_tool", call_tool)
    monkeypatch.setattr(
        browser_files.mcp_client,
        "make_http",
        lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(download)),
    )

    async def invoke(name, **params):
        return value(await client.post(URL, headers=auth, json=rpc(name, params)))

    current = task
    for tool, args in (
        ("browser_open", {}),
        ("browser_run", {"session_id": 91, "script": "return 1"}),
    ):
        staged = await invoke(
            extension_tools.CALL, release_id="system:files", tool=tool, arguments=args
        )
        assert staged["status"] == "pending_approval"
        [row] = [r for r in await approvals(db_session) if r.status == "pending"]
        assert row.origin_event_id == event.id
        current.status = "succeeded"
        await db_session.commit()
        await decided(db_session, row)
        job = (await queued(db_session, kinds.APPROVAL_EXECUTE_KIND))[-1]
        assert (
            await proxied.run(
                make_session_factory(db_engine),
                row.id,
                job,
                tower.config(app.state.settings),
                settings=app.state.settings,
                issuance=issuance(app),
            )
            == "executed"
        )
        current = (await queued(db_session, kinds.APPROVAL_RESULT_KIND))[-1]
        current.status = "running"
        assert current.inbound_event_id == event.id
        if tool == "browser_open":
            await db_session.refresh(row)
            original = row.result_enc
            row.result_enc = {"results": {"data": None}}
            await db_session.flush()
            assert (
                await browser_files.approval_session(db_session, current, bot, bot.owner_id) is None
            )
            row.result_enc = original
            await db_session.flush()
        await extensions.prepare(
            db_session,
            bot_id=bot.id,
            transfer=transfer,
            task_id=current.id,
            unattended=True,
            withheld=False,
            personal=False,
        )
        await db_session.commit()
        auth = await headers(app, current, user)
        assert "error" in await invoke(
            "looply_files", tool="browser_download", arguments={"session_id": 92}
        )
        assert "error" in await invoke("looply_files", tool="personal_file_list", arguments={})
        assert "error" in await invoke(
            extension_tools.CALL,
            release_id="system:files",
            tool="browser_run",
            arguments={"session_id": 92},
        )
    assert await invoke(
        "looply_files",
        tool="browser_download",
        arguments={
            "session_id": 91,
            "page": "p1",
            "click": "a",
            "root_id": "root",
            "operation_id": "op",
        },
    ) == {"state": "saved"}
    assert len(authority.redeemed) == 2
    assert calls == ["browser_open", "browser_run", "browser_download"]


@pytest.mark.parametrize("tool", ["browser_upload", "file_transfer"])
async def test_losing_the_wait_after_submitting_keeps_the_job(
    client, app, db_session, monkeypatch, tool
):
    monkeypatch.setenv("PRIVATE_MCP_FILES_V2", "true")
    monkeypatch.setenv("PRIVATE_MCP_SYSTEM_KEY", "files")
    monkeypatch.setenv("PRIVATE_MCP_TURN_KEY", "k" * 32)
    _, user, task = await setup(db_session, app)
    user.email = "ana@example.org"
    db_session.add(
        BusinessSystem(
            key="files",
            name="BrowserFiles",
            environment="test",
            token_delivery="mcp",
            token_provider="sso",
            token_audience="mcp",
            mcp_url="https://example.org/mcp",
            default_for_all_bots=True,
        )
    )
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    payload = copy.deepcopy(event.payload)
    payload["raw"]["header"]["event_type"] = "im.message.receive_v1"
    event.payload = payload
    await db_session.commit()
    calls = []

    def answer(req):
        name = req.url.path.rsplit("/", 1)[1]
        calls.append(name)
        if name == "file_status":
            raise httpx.ReadTimeout("lost")
        state = {"state": "ready"} if name == "personal_file_preflight" else {"state": "queued"}
        return httpx.Response(200, json={"code": 0, "data": {**state, "job_id": "job-1"}})

    async def issue(*args, **kwargs):
        return IssuedToken("test.payload.signature", 300, int(time.time()) + 300, "bearer")

    class Workspace:
        async def prepare(self, upload):
            return {}

    async def workspace_for(*args):
        return Workspace()

    monkeypatch.setattr(browser_files.service, "issue_short_token", issue)
    monkeypatch.setattr(browser_files.browser_transfer, "workspace_for", workspace_for)
    monkeypatch.setattr(
        browser_files.mcp_client,
        "make_http",
        lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    arguments = (
        {"session_id": 1}
        if tool == "browser_upload"
        else {"direction": "to_agent", "entry_id": "f", "workspace_path": "report.csv"}
    )
    auth = await headers(app, task, user)
    params = {"tool": tool, "arguments": arguments}
    out = value(await client.post(URL, headers=auth, json=rpc("looply_files", params)))
    assert out["error"] == "outcome_unknown" and out["job_id"] == "job-1"
    assert "不要重复提交" in out["hint"]
    assert calls.count(tool) == 1
