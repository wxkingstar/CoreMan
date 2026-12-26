import base64
import hashlib
import hmac
import json
import os
import uuid
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from coreman.core.auth import private_mcp_turn as proof
from coreman.core.feishu_personal.policy import Scope

BOT = uuid.UUID(int=1)
USER = uuid.UUID(int=2)
CONFIG = {
    "PRIVATE_MCP_BOT_ID": str(BOT),
    "PRIVATE_MCP_SYSTEM_KEY": "example",
    "PRIVATE_MCP_TURN_KEY": "k" * 32,
    "PRIVATE_MCP_FILES_V2": "true",
}


def private(assistant=False):
    raw = {
        "header": {"event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_type": "user"},
            "message": {
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({"text": "确认删除 012345abcdef"}),
            },
        },
    }
    bot = NS(
        id=BOT,
        kind="assistant" if assistant else "normal",
        owner_id=USER,
        assistant_state="active",
        name="示例",
        platform="feishu",
    )
    task = NS(
        id=7,
        kind="chat",
        payload={},
        inbound_event_id=19,
        bot_id=BOT,
        session_key="chat",
        status="running",
        cancel_requested_at=None,
    )
    event = NS(
        id=19,
        payload={"raw": raw},
        chat_type="single",
        chat_id="chat",
        bot_id=BOT,
        kind="message",
        platform="feishu",
    )
    return Scope(task, bot, USER, "tenant", "app", "open", "user", "chat", event)


@patch.dict(os.environ, CONFIG)
def test_private_v2_proof():
    actor = private(True)
    token = proof.file_proof(actor, "ana", "test.payload.signature", 1700000000)
    # Shared fixture with the private MCP Go verifier (dummy JWT and signing key).
    assert token == (
        "cmpriv2.eyJzdWIiOiJhbmEiLCJlbXBsb3llZV9pZCI6IjAwMDAwMDAwLTAwMDAtMDAwMC0wMDAw"
        "LTAwMDAwMDAwMDAwMSIsImNoYXRfaWQiOiJjaGF0IiwidGFza19pZCI6IjciLCJleHAiOjE3MDAw"
        "MDAwMDAsImFzc2lzdGFudF9vd25lciI6ImFuYSIsImRlc2lnbmF0ZWQiOnRydWUsImRlbGV0ZV9j"
        "b2RlIjoiMDEyMzQ1YWJjZGVmIn0.2ebc126f96fb4e878368de121cbdc7913036342b7c93e305"
        "f9cf91224c9c2b88.test.payload.signature"
    )
    prefix, body, mac, jwt = token.split(".", 3)
    assert prefix == "cmpriv2" and jwt == "test.payload.signature"
    assert mac == hmac.digest(b"k" * 32, f"cm-private-v2:{body}:{jwt}".encode(), "sha256").hex()
    claims = json.loads(base64.urlsafe_b64decode(body + "=="))
    assert claims == dict(
        sub="ana",
        employee_id=str(BOT),
        chat_id="chat",
        task_id="7",
        exp=1700000000,
        designated=True,
        assistant_owner="ana",
        delete_code="012345abcdef",
    )
    other = private()
    other.bot.id = other.event.bot_id = other.task.bot_id = uuid.uuid4()
    token = proof.file_proof(other, "ana", "test.payload.signature", 1700000000)
    claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
    assert not {"assistant_owner", "designated", "delete_code"}.intersection(claims)
    assert claims["employee_name"] == "示例"


@pytest.mark.parametrize(
    "change",
    [
        "mismatch",
        "group",
        "background",
        "origin",
        "noevent",
        "disabled",
        "human_collaboration_id",
        "api_task_id",
        "discussion",
    ],
)
@patch.dict(os.environ, CONFIG)
def test_private_v2_rejects_untrusted_origins(change):
    actor = private(True)
    if change == "mismatch":
        actor.bot.owner_id = uuid.uuid4()
    if change == "group":
        actor.event.chat_type = "group"
    if change == "background":
        actor.task.kind = "cron_run"
    if change == "origin":
        actor.task.payload = {"origin": "observe"}
    if change in ("human_collaboration_id", "api_task_id"):
        actor.task.payload = {change: "1"}
    if change == "discussion":
        actor.task.payload = {"work_mode": "discussion"}
    if change == "noevent":
        actor.task.inbound_event_id = None
    if change == "disabled":
        actor.bot.assistant_state = "disabled"
    with pytest.raises(ValueError):
        proof.file_proof(actor, "ana", "test.payload.signature", 1700000000)


@patch.dict(os.environ, CONFIG)
def test_v2_never_sends_signed_proof_to_driver():
    env = {
        "BOT_TOKEN_EXAMPLE": "test.payload.signature",
        "COREMAN_SYSTEM_MCPS": '[{"key":"example","url":"https://example.org/mcp"}]',
    }
    assert proof.attest_private_turn(env, bot_id=str(BOT), single=True, direct=True) == env


def test_expiry_distinguishes_card_deadline_from_web_decision():
    from coreman.core.systems_catalog.confirm import file_card_expiry

    assert "避免重复上传" in file_card_expiry("upload")
    assert "私聊" in file_card_expiry("consent")


@pytest.mark.parametrize("kind", ["consent", "upload"])
def test_private_card_callback(kind):
    from coreman.core.feishu_personal import browser_files
    from coreman.core.timeutils import utcnow
    from coreman.runtime.gateway_feishu.inbound import normalize_event

    ref = uuid.uuid4()
    challenge = {
        "kind": kind,
        "file_name": "<at id=all>\n同事.xlsx",
        "device": "Mac",
        "size": 123,
        "origin": "https://merchant.example",
        "purpose": "预览",
    }
    card = browser_files.card(private(), ref, challenge)
    text = json.dumps(card, ensure_ascii=False)
    assert "markdown" not in text and "request_id" not in text
    elements = card["body"]["elements"]
    assert any(el["tag"] == "hr" for el in elements)
    assert all(el["text"]["tag"] == "plain_text" for el in elements if el["tag"] == "div")
    if kind == "consent":
        assert "撤销授权" in text and "导出原件" in text and "目录权限" in text
        assert "残留" in text and "24 小时" in text and "merchant.example" not in text
    else:
        assert "merchant.example" in text and "仅允许本次上传" in text
        challenge["size"] = 1536 * 1024
        assert "1.5 MiB" in str(browser_files.card(private(), ref, challenge))
    buttons = [el for el in card["body"]["elements"] if el["tag"] == "button"]
    for button, decision in zip(buttons, ["allow", "deny"], strict=True):
        value = button["behaviors"][0]["value"]
        raw = {
            "header": {"event_type": "card.action.trigger", "event_id": "ev", "app_id": "app"},
            "event": {
                "operator": {"user_id": "user", "open_id": "open"},
                "context": {"open_chat_id": "chat", "open_message_id": "message"},
                "action": {"value": value},
            },
        }
        event = normalize_event(
            raw,
            bot_id=BOT,
            app_id="app",
            bot_open_id="bot",
            gateway_instance="gateway",
            now=utcnow(),
        )
        assert event and event.card_action["event_key"] == browser_files.CARD_EVENT
        assert browser_files.choice(event.card_action, 7, ref, kind) == decision
        assert browser_files.choice(event.card_action, 7, ref, "other") is None
        assert browser_files.choice(event.card_action, 7, uuid.uuid4(), kind) is None
        assert browser_files.choice(event.card_action, 8, ref, kind) is None


@patch.dict(os.environ, CONFIG)
def test_file_allowlist():
    from coreman.core.feishu_personal import browser_files

    allowed = browser_files.allowed(private())
    assert "personal_file_delete" in allowed and "local_file_read" in allowed
    assert {"personal_file_upload", "personal_file_download"} <= allowed
    assert not {"browser_run", "browser_open"}.intersection(browser_files.allowed(private(True)))
    assert not {
        "personal_file_decide",
        "browser_device_update",
        "shell",
        "oss_upload",
    }.intersection(allowed)
    actor = private()
    actor.bot.id = actor.event.bot_id = actor.task.bot_id = uuid.uuid4()
    assert "personal_file_delete" not in browser_files.allowed(actor)
    actor.event.chat_type = "group"
    assert not browser_files.allowed(actor)


@patch.dict(os.environ, CONFIG)
async def test_rest_keeps_credential_in_gateway():
    import httpx

    from coreman.core.feishu_personal import browser_files as bf

    seen = []

    def handle(req):
        seen.append(req)
        if req.url.path.endswith("personal_file_list"):
            return httpx.Response(200, json={"code": 0, "data": {"files": []}})
        return httpx.Response(403, json={"code": 403, "message": "private information"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle),
        base_url="https://example.org/api/mcp/",
        headers={"Authorization": "Bearer synthetic"},
    ) as client:
        assert await bf.invoke(client, "personal_file_list", {}) == {"files": []}
        assert await bf.invoke(client, "file_status", {"job_id": "job"}) == {
            "error": "file_unavailable"
        }
    assert [r.url.path for r in seen] == [
        "/api/mcp/tools/personal_file_list",
        "/api/mcp/tools/file_status",
    ]


@patch.dict(os.environ, CONFIG)
async def test_consent_card_is_sealed_to_one_origin():
    from datetime import timedelta
    from unittest.mock import AsyncMock, Mock

    from coreman.core.crypto import Cipher
    from coreman.core.feishu_personal import browser_files as bf
    from coreman.core.timeutils import utcnow

    actor = private()
    actor.bot.relay_server_id = uuid.uuid4()
    now = utcnow()
    session = NS(
        scalar=AsyncMock(return_value=None), add=Mock(), execute=AsyncMock(), flush=AsyncMock()
    )
    cipher = Cipher(b"z" * 32)
    system = NS(
        key="example",
        environment="test",
        token_provider="sso",
        token_audience="mcp",
        mcp_url="https://example.org/mcp",
        created_at=now,
    )
    target = "SECRET_FILE_ID"
    challenge = {
        "state": "personal_consent_required",
        "kind": "consent",
        "request_id": "request",
        "expires_at_utc": (now + timedelta(minutes=5)).isoformat(),
    }
    sid = uuid.uuid4()
    with patch.object(bf.confirm, "send_card", new_callable=AsyncMock) as send:
        result = await bf.stage(
            session, cipher, actor, sid, system, "local_file_info", {"entry_id": target}, challenge
        )
        state = session.add.call_args.args[0]
        assert send.await_count == 1 and "request" not in json.dumps(result)
        assert "未收到" in result["hint"] and "5 分钟" in result["hint"]
        assert target not in json.dumps(state.state)
        assert bf.open_request(state, cipher, actor, sid, system) == (
            "local_file_info",
            {"entry_id": target},
        )
        with pytest.raises(ValueError):
            bf.open_request(state, cipher, actor, uuid.uuid4(), system)
        session.scalar.return_value = state
        await bf.stage(
            session, cipher, actor, sid, system, "local_file_info", {"entry_id": target}, challenge
        )
        assert send.await_count == 1


@patch.dict(os.environ, CONFIG)
async def test_authenticated_click_and_once():
    from datetime import timedelta
    from unittest.mock import AsyncMock, Mock

    from coreman.core.bus import tasks
    from coreman.core.crypto import Cipher
    from coreman.core.db.models import ChatSession, InteractionState, Task
    from coreman.core.feishu_personal import browser_files as bf
    from coreman.core.timeutils import utcnow
    from coreman.runtime.worker import browser_file_cards as cards

    actor = private()
    actor.bot.relay_server_id = uuid.uuid4()
    actor.task.status = "succeeded"
    actor.task.user_id = USER
    cipher = Cipher(b"z" * 32)
    ctx = NS(
        task=NS(
            id=8,
            kind="card_action",
            status=next(iter(tasks.ACTIVE)),
            cancel_requested_at=None,
            bot_id=BOT,
        ),
        cipher=cipher,
        settings_store=None,
        external_jwt_key=None,
        business_token_providers={},
    )
    system = NS(
        key="example",
        environment="test",
        token_provider="sso",
        token_audience="mcp",
        mcp_url="https://example.org/mcp",
        created_at=utcnow(),
    )
    sid = uuid.uuid4()
    session = NS(
        scalar=AsyncMock(return_value=None),
        add=Mock(),
        execute=AsyncMock(),
        flush=AsyncMock(),
        commit=AsyncMock(),
    )
    challenge = {
        "state": "personal_consent_required",
        "kind": "consent",
        "request_id": "request",
        "expires_at_utc": (utcnow() + timedelta(minutes=5)).isoformat(),
    }
    with patch.object(bf.confirm, "send_card", new_callable=AsyncMock):
        await bf.stage(
            session, cipher, actor, sid, system, "local_file_info", {"entry_id": "file"}, challenge
        )
    state = session.add.call_args.args[0]
    state.expires_at = utcnow() + timedelta(minutes=5)
    state.state = {**state.state, "card_key": "sent-key"}
    session.get = AsyncMock(
        side_effect=lambda cls, *args, **kwargs: {
            Task: actor.task,
            ChatSession: NS(relay_session_id=sid),
            InteractionState: state,
        }[cls]
    )
    value = {
        "event_key": bf.CARD_EVENT,
        "task_id": "personal:7",
        "level": f"{state.id.hex}:consent:allow",
    }
    inbound = NS(
        bot_id=BOT,
        platform="feishu",
        kind="card_action",
        chat_id="chat",
        reply_context={"message_id": "msg"},
        payload={"raw": {"event": {"action": {"value": value}}}},
    )
    with (
        patch.object(cards, "card_owner_scope", new_callable=AsyncMock, return_value=None) as owner,
        patch.object(
            cards.policy, "verified_origin_scope", new_callable=AsyncMock, return_value=actor
        ),
        patch.object(
            cards.member, "issuance", new_callable=AsyncMock, return_value=NS(cipher=cipher)
        ),
        patch.object(bf, "system_for", new_callable=AsyncMock, return_value=system),
        patch.object(bf, "client_for", new_callable=AsyncMock, return_value=AsyncMock()) as client,
        patch.object(
            bf,
            "invoke",
            new_callable=AsyncMock,
            return_value={"state": "allowed", "kind": "consent"},
        ) as invoke,
        patch.object(
            bf, "run", new_callable=AsyncMock, return_value={"state": "complete"}
        ) as replay,
        patch.object(cards.tasks, "enqueue", new_callable=AsyncMock) as enqueue,
        patch.object(cards.confirm, "update_card", new_callable=AsyncMock),
    ):

        async def click():
            return await cards.handle(session, ctx, actor.bot, inbound, value)

        assert await click() == "ignored"
        owner.return_value = actor
        assert await click() == "ignored"
        session.scalar.return_value = True
        assert await click() == "allowed"
        assert await click() == "ignored"
        assert invoke.await_count == replay.await_count == enqueue.await_count == 1
        assert client.await_args.kwargs["decision"] == ("request", "consent", "allow")
        assert replay.await_args.args[-2:] == ("local_file_info", {"entry_id": "file"})
        assert "complete" not in str(enqueue.await_args)


@pytest.mark.parametrize("size", [0, 1, 4 * 1024 * 1024, 4 * 1024 * 1024 + 1])
async def test_workspace_binary_roundtrip(tmp_path, size):
    import httpx

    from coreman.core.feishu_personal.browser_transfer import Workspace
    from runtime_daemon.browser_files import Files

    fixture = Files()
    payload = b"A" * size
    digest = hashlib.sha256(payload).hexdigest()
    path = tmp_path / "原件.xlsx"
    path.write_bytes(payload)
    calls = []
    parts = {}

    def server(req):
        calls.append(req.url.path)
        leaf = req.url.path.rsplit("/", 1)[1]
        upload = "/incoming/" in req.url.path
        if leaf == "manifest":
            return httpx.Response(
                200,
                json=dict(
                    size=size,
                    sha256=digest,
                    ready=not upload,
                    direction="upload" if upload else "download",
                    part_size=4 << 20,
                    received=[],
                ),
            )
        if leaf in ("receipt", "seal"):
            assert json.loads(req.content)["sha256"] == digest
            return httpx.Response(200, json={"state": "ok"})
        if req.method == "PUT":
            assert len(req.content) <= 4 << 20
            parts[int(leaf)] = req.content
            return httpx.Response(200, json={"state": "received"})
        return httpx.Response(200, content=parts[int(leaf)])

    async def node(relay, cipher, operation, data):
        assert operation == "workspace-personal"
        return fixture.run(tmp_path, data)

    with patch("coreman.core.feishu_personal.browser_transfer.call_agent", side_effect=node):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(server), base_url="https://example.org/api/mcp/"
        ) as client:
            workspace = Workspace(NS(), {}, path.name)
            meta = await workspace.prepare(True)
            assert meta["size"] == size and meta["sha256"] == digest
            await workspace.transfer(client, "incoming", True, meta)
            assert b"".join(parts.values()) == payload
            other = Workspace(NS(), {}, "完成.xlsx")
            await other.prepare(False)
            await other.transfer(client, "outgoing", False, {})
            assert (tmp_path / "完成.xlsx").read_bytes() == payload
            assert calls[-1].endswith("/receipt")
            with pytest.raises((ValueError, OSError)):
                await other.prepare(False)
    assert len(list(tmp_path.iterdir())) == 2


def test_workspace_confinement(tmp_path):
    from runtime_daemon.browser_files import Files

    fixture = Files()
    root = tmp_path / "employee"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"protected")
    (root / "link.txt").symlink_to(outside)
    (root / "folder").symlink_to(tmp_path)
    (root / "double.txt").hardlink_to(outside)
    for bad in (
        "../outside.txt",
        "link.txt",
        "folder/outside.txt",
        "double.txt",
        "/etc/secret.txt",
        ".secret.txt",
    ):
        with pytest.raises((ValueError, OSError)):
            fixture.run(root, {"action": "inspect", "path": bad})
    ref = uuid.uuid4().hex
    args = dict(path="report.txt", transfer_id=ref)
    fixture.run(root, {**args, "action": "start", "size": 1})
    fixture.run(root, {**args, "action": "write", "offset": 0, "data": "QQ=="})
    with pytest.raises(ValueError):
        fixture.run(root, {**args, "action": "finish", "sha256": "0" * 64})
    assert not (root / "report.txt").exists()


def test_node_command_is_fenced_to_live_assistant(tmp_path):
    from runtime_daemon import browser_files, daemon

    tmp = tmp_path / "tmp"
    tmp.mkdir()
    (tmp / "report.txt").write_bytes(b"data")
    turn = "1" * 32
    agent = NS(
        assistant_only=True,
        provider="codex",
        root=tmp_path.parent,
        daemon=NS(assistant=NS(file_turns={turn: ("codex", tmp_path, tmp)})),
        private_files=browser_files.Files(),
    )
    agent.workspace = lambda raw: daemon.Agent.workspace(agent, raw)
    req = {
        "type": "workspace-personal",
        "action": "inspect",
        "path": "report.txt",
        "working_dir": str(tmp_path),
        "assistant_turn": turn,
    }
    assert daemon.RuntimeAgent.dispatch(agent, req)["size"] == 4
    req["working_dir"] = tmp_path.name
    assert daemon.RuntimeAgent.dispatch(agent, req)["size"] == 4
    agent.daemon.assistant.file_turns.clear()
    assert not daemon.RuntimeAgent.dispatch(agent, req)["success"]
    req.pop("assistant_turn")
    assert not daemon.RuntimeAgent.dispatch(agent, req)["success"]


@patch.dict(os.environ, CONFIG)
async def test_workspace_preflight_challenge_precedes_node_access():
    from unittest.mock import AsyncMock

    from coreman.core.feishu_personal import browser_files as bf

    actor = private()
    assert "browser_open" in bf.allowed(actor) and "browser_run" in bf.allowed(actor)
    result = {"state": "personal_consent_required"}
    with (
        patch.object(bf, "client_for", new_callable=AsyncMock, return_value=AsyncMock()),
        patch.object(bf, "invoke", new_callable=AsyncMock, return_value=result) as invoke,
        patch.object(bf, "stage", new_callable=AsyncMock, return_value=result),
        patch(
            "coreman.core.feishu_personal.browser_transfer.call_agent", new_callable=AsyncMock
        ) as node,
    ):
        response = await bf.run(
            NS(),
            NS(cipher=None),
            actor,
            uuid.uuid4(),
            NS(),
            "personal_file_stage",
            {"workspace_path": "report.xlsx"},
        )
        assert response == result
        assert invoke.await_args.args[1:] == ("personal_file_preflight", {})
        node.assert_not_awaited()


@patch.dict(os.environ, CONFIG)
async def test_browser_queued_transition_becomes_real_card():
    from unittest.mock import AsyncMock

    from coreman.core.feishu_personal import browser_files as bf

    challenge = {
        "state": "awaiting_confirmation",
        "kind": "upload",
        "request_id": "request",
        "job_id": "job",
    }
    with (
        patch.object(bf, "client_for", new_callable=AsyncMock, return_value=AsyncMock()),
        patch.object(
            bf,
            "invoke",
            new_callable=AsyncMock,
            side_effect=[{"state": "queued", "job_id": "job"}, challenge],
        ) as invoke,
        patch.object(
            bf, "stage", new_callable=AsyncMock, return_value={"state": "awaiting_confirmation"}
        ) as stage,
    ):
        response = await bf.run(
            NS(), NS(cipher=None), private(), uuid.uuid4(), NS(), "browser_upload", {}
        )
        assert response == {"state": "awaiting_confirmation"}
        assert (
            invoke.await_args.args[1] == "file_status"
            and invoke.await_args.args[2]["job_id"] == "job"
        )
        assert stage.await_args.args[-1] == challenge


@patch.dict(os.environ, CONFIG)
async def test_no_duplicate_after_staged_ack():
    from unittest.mock import AsyncMock

    from coreman.core.feishu_personal import browser_files as bf

    ws = AsyncMock()
    ws.prepare.return_value = {"size": 1, "sha256": "0" * 64}
    outcome = {"state": "staged", "job_id": "job", "temp_id": "temp"}
    with (
        patch.object(bf, "client_for", new_callable=AsyncMock, return_value=AsyncMock()),
        patch.object(
            bf, "invoke", new_callable=AsyncMock, side_effect=[{"state": "ready"}, outcome]
        ),
        patch.object(bf.browser_transfer, "workspace_for", new_callable=AsyncMock, return_value=ws),
    ):
        response = await bf.run(
            AsyncMock(),
            NS(cipher=None),
            private(),
            uuid.uuid4(),
            NS(),
            "personal_file_stage",
            {"workspace_path": "report.csv"},
        )
        assert response == outcome
        ws.transfer.assert_not_awaited()


@pytest.mark.parametrize("fail", [None, "device", "workspace", "timeout", "changed"])
@patch.dict(os.environ, CONFIG)
async def test_return_pair_once_with_independent_outcomes(tmp_path, fail):
    from unittest.mock import AsyncMock

    import httpx

    from coreman.core.feishu_personal import browser_files as bf
    from coreman.core.feishu_personal.browser_transfer import Workspace
    from runtime_daemon.browser_files import Files

    data = b"fixture"
    sha = hashlib.sha256(data).hexdigest()
    (tmp_path / "report.txt").write_bytes(data)
    ws = Workspace(NS(), {}, "report.txt")
    fixture = Files()
    chunks = []

    def server(req):
        leaf = req.url.path.rsplit("/", 1)[1]
        if leaf == "personal_file_preflight":
            return httpx.Response(200, json={"code": 0, "data": {"state": "ready"}})
        if leaf in ("file_transfer", "personal_file_stage"):
            payload = json.loads(req.content)
            assert payload["sha256"] == sha and "workspace_path" not in payload
            job = "device" if leaf == "file_transfer" else "workspace"
            if job == "device" and fail == "timeout":
                raise httpx.ReadTimeout("lost")
            if job == "device" and fail == "changed":
                return httpx.Response(
                    200, json={"code": 0, "data": {"state": "saved", "job_id": job}}
                )
            if job == fail:
                return httpx.Response(
                    403,
                    json={
                        "code": 403,
                        "message": "无权限：device_offline"
                        if job == "device"
                        else "参数错误：size_limit",
                        "error_code": "device_offline" if job == "device" else "size_limit",
                    },
                )
            return httpx.Response(
                200, json={"code": 0, "data": {"state": "receiving", "job_id": job}}
            )
        job = req.url.path.split("/")[4]
        if leaf == "manifest":
            return httpx.Response(
                200,
                json=dict(
                    size=len(data), sha256=sha, direction="upload", part_size=4 << 20, received=[]
                ),
            )
        if leaf == "seal":
            return httpx.Response(200, json={"state": "queued" if job == "device" else "staged"})
        assert req.content == data
        chunks.append(job)
        return httpx.Response(200, json={"state": "received"})

    async def node(relay, cipher, operation, data):
        if data["action"] == "read" and fail == "changed":
            raise ValueError("source_changed")
        return fixture.run(tmp_path, data)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="https://example.org/api/mcp/"
    )
    with (
        patch.object(bf, "client_for", new_callable=AsyncMock, return_value=client),
        patch.object(bf.browser_transfer, "workspace_for", new_callable=AsyncMock, return_value=ws),
        patch.object(bf.browser_transfer, "call_agent", side_effect=node) as relay,
    ):
        response = await bf.run(
            AsyncMock(),
            NS(cipher=None),
            private(),
            uuid.uuid4(),
            NS(),
            "file_transfer",
            {
                "workspace_path": "report.txt",
                "direction": "to_device",
                "root_id": "root",
                "operation_id": "op",
            },
        )
        if fail == "changed":
            assert response["device"]["state"] == "saved"
            assert response["workspace"]["error"] == "source_changed"
            assert not chunks
            return
        assert response["workspace"] == (
            {"error": "size_limit"}
            if fail == "workspace"
            else {"state": "staged", "job_id": "workspace"}
        )
        assert response["device"] == (
            {"error": "outcome_unknown"}
            if fail == "timeout"
            else {"error": "device_offline", "hint": bf.ERROR_HINTS["device_offline"]}
            if fail == "device"
            else {"state": "queued", "job_id": "device"}
        )
        assert set(chunks) == {"device", "workspace"} - {"device" if fail == "timeout" else fail}
        assert relay.await_count == 2


@patch.dict(os.environ, CONFIG)
async def test_legacy_upload_download_never_expose_content(tmp_path):
    from unittest.mock import AsyncMock

    import httpx

    from coreman.core.feishu_personal import browser_files as bf
    from coreman.core.feishu_personal import browser_transfer as bt
    from runtime_daemon.browser_files import Files

    files = Files()
    payload = b"secret" * 180000
    source = tmp_path / "input.csv"
    source.write_bytes(payload)
    body = base64.b64encode(payload).decode()
    saved = {"file_name": "input.csv", "file_id": "id", "size": len(payload)}
    calls = []

    async def node(relay, cipher, operation, data):
        return files.run(tmp_path, data)

    def server(request):
        name = request.url.path.rsplit("/", 1)[1]
        params = json.loads(request.content)
        result = {"state": "ready"}
        if name == "personal_file_upload":
            assert params == {"file_name": "input.csv", "content_base64": body}
            result = saved
        elif name == "personal_file_download":
            assert params == {"file_id": "id"}
            result = {"file_name": "input.csv", "size": len(payload), "content_base64": body}
        else:
            assert name == "personal_file_preflight"
        calls.append(name)
        return httpx.Response(200, json={"code": 0, "data": result})

    async def connect(*args):
        return httpx.AsyncClient(
            transport=httpx.MockTransport(server), base_url="https://example.org/"
        )

    async def workspace(session, scope, sid, path):
        return bt.Workspace(None, {}, path)

    async def run(name, **args):
        return await bf.run(AsyncMock(), NS(), private(), uuid.uuid4(), NS(), name, args)

    with (
        patch.object(bf, "client_for", side_effect=connect),
        patch.object(bt, "workspace_for", side_effect=workspace),
        patch.object(bt, "call_agent", side_effect=node),
    ):
        assert await run("personal_file_upload", workspace_path="input.csv") == saved
        result = await run("personal_file_download", file_id="id", workspace_path="output.csv")
        assert result["state"] == "saved" and "content_base64" not in result
        assert (tmp_path / "output.csv").read_bytes() == payload
        assert "error" in await run(
            "personal_file_upload", workspace_path="input.csv", content_base64="bad"
        )
        assert calls.count("personal_file_upload") == 1
        assert calls[0] == "personal_file_preflight"


def test_describe_binary_tool_matches_workflow():
    from coreman.core.feishu_personal import browser_files as bf

    schema = {
        "type": "object",
        "properties": {k: {} for k in ("name", "size", "sha256", "operation_id")},
        "required": ["name", "size", "sha256", "operation_id"],
    }
    adapted = bf.describe({"name": "personal_file_stage", "input_schema": schema})["input_schema"]
    assert set(adapted["required"]) == {"operation_id", "workspace_path"}
    assert set(adapted["properties"]) == {"operation_id", "workspace_path", "name"}
    assert "content_base64" not in str(bf.describe({"name": "personal_file_upload"}))


@pytest.mark.parametrize(
    "name", ["release.ipa", "报告.docx", "archive.tar.gz", "script.py", "setup.exe", "README"]
)
def test_any_type_moves_both_ways(tmp_path, name):
    from runtime_daemon.browser_files import Files

    files = Files()
    payload = b"MZ\0data"
    (tmp_path / name).write_bytes(payload)
    meta = files.run(tmp_path, {"action": "inspect", "path": name})
    read = {"action": "read", "path": name, "version": meta["version"], "offset": 0}
    data = files.run(tmp_path, {**read, "length": len(payload)})["data"]
    assert base64.b64decode(data) == payload
    (tmp_path / "in").mkdir()
    args = {"path": f"in/{name}", "transfer_id": "t"}
    files.run(tmp_path, {**args, "action": "check"})
    files.run(tmp_path, {**args, "action": "start", "size": len(payload)})
    files.run(tmp_path, {**args, "action": "write", "offset": 0, "data": data})
    files.run(tmp_path, {**args, "action": "finish", "sha256": meta["sha256"]})
    saved = tmp_path / "in" / name
    assert saved.read_bytes() == payload and not saved.stat().st_mode & 0o111


@pytest.mark.parametrize(
    "name",
    [
        "server.pem",
        "AuthKey.P8",
        "release.jks",
        "vault.kdbx",
        "prod.env",
        "id_ecdsa",
        "ID_ED25519_SK",
        "movie.mp4.crdownload",
        "data.part",
    ],
)
def test_secrets_and_partial_downloads_stay_in_workspace(tmp_path, name):
    from runtime_daemon.browser_files import Files

    (tmp_path / name).write_bytes(b"x")
    with pytest.raises(ValueError, match="invalid_path"):
        Files().run(tmp_path, {"action": "inspect", "path": name})


@pytest.mark.parametrize("prefix", [b"", b"\n", b"\xef\xbb\xbf"])
def test_private_key_content_stays_in_workspace(tmp_path, prefix):
    from runtime_daemon.browser_files import Files

    kind = b"PRIVATE" + b" KEY"
    (tmp_path / "note.txt").write_bytes(prefix + b"-----BEGIN RSA " + kind + b"-----\nsynthetic\n")
    with pytest.raises(ValueError, match="file_denied"):
        Files().run(tmp_path, {"action": "inspect", "path": "note.txt"})
    (tmp_path / "ok.txt").write_bytes(b"-----BEGIN CERTIFICATE-----\n")
    assert Files().run(tmp_path, {"action": "inspect", "path": "ok.txt"})["size"]


def test_daemon_rejects_oversize_before_reading(tmp_path):
    from runtime_daemon.browser_files import LIMIT, Files

    files = Files()
    name = "large.txt"
    with (tmp_path / name).open("wb") as handle:
        handle.truncate(200 << 20)
    assert files.run(tmp_path, {"action": "inspect", "path": name})["size"] == LIMIT
    with (tmp_path / name).open("ab") as handle:
        handle.write(b"x")
    with pytest.raises(ValueError, match="file_denied"):
        files.run(tmp_path, {"action": "inspect", "path": name})


@pytest.mark.parametrize(
    "reason",
    [
        "device_offline",
        "device_shared",
        "session_limit",
        "personal_consent_pending",
        "owner_login_required",
        "origin_denied",
        "temp_expired",
        "source_changed",
        "personal_consent_denied",
        "quota_exceeded",
        "operation_conflict",
    ],
)
async def test_file_errors_keep_only_structured_code(reason):
    import httpx

    from coreman.core.feishu_personal import browser_files as bf

    def response(req):
        return httpx.Response(
            403,
            json={"code": 403, "error_code": reason, "message": "无权限：" + reason + " (private)"},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(response), base_url="https://example.org/"
    ) as client:
        result = await bf.invoke(client, "file_status", {})
        assert result["error"] == reason and "private" not in str(result)
        if reason in {
            "device_offline",
            "device_shared",
            "session_limit",
            "personal_consent_pending",
            "owner_login_required",
        }:
            assert result["hint"]


@patch.dict(os.environ, CONFIG)
async def test_binary_preflight_denial_never_requests_card():
    from unittest.mock import AsyncMock

    from coreman.core.feishu_personal import browser_files as bf

    denial = {"error": "personal_consent_denied"}
    with (
        patch.object(bf, "client_for", return_value=AsyncMock()),
        patch.object(bf, "invoke", return_value=denial),
        patch.object(bf, "stage") as stage,
    ):
        assert (
            await bf.run(
                NS(),
                NS(),
                private(),
                uuid.uuid4(),
                NS(),
                "personal_file_stage",
                {"workspace_path": "report.csv"},
            )
            == denial
        )
        stage.assert_not_awaited()


@patch.dict(os.environ, CONFIG)
@pytest.mark.parametrize("revoked", [False, True])
async def test_pending_download_resumes_from_new_turn(tmp_path, revoked):
    from unittest.mock import AsyncMock

    import httpx

    from coreman.core.feishu_personal import browser_files as bf
    from coreman.core.feishu_personal import browser_transfer as bt
    from runtime_daemon.browser_files import Files

    incoming = b"fixture"
    digest = hashlib.sha256(incoming).hexdigest()
    directory = tmp_path / "work"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    node_files = Files()
    calls = []
    actor = private()

    def server(req):
        path = req.url.path.rsplit("/", 1)[1]
        payload = json.loads(req.content) if req.content else {}
        turn = req.headers["X-Test-Turn"]
        calls.append((path, turn))
        if path == "manifest":
            if turn == "8" and revoked:
                return httpx.Response(
                    403,
                    json={
                        "code": 403,
                        "error_code": "grant_revoked",
                        "message": "无权限：grant_revoked",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "direction": "download",
                    "ready": turn == "8",
                    "sha256": digest,
                    "size": len(incoming),
                    "part_size": bt.PART,
                },
            )
        if path == "0":
            return httpx.Response(200, content=incoming)
        if path == "receipt":
            assert payload["sha256"] == digest
            return httpx.Response(200, json={"state": "saved"})
        if path == "personal_file_preflight":
            data = {"state": "ready"}
        elif path == "file_transfer":
            data = {"state": "queued", "job_id": "job"}
        else:
            assert path == "file_status" and payload["job_id"] == "job"
            if turn == "8":
                assert payload == {"job_id": "job", "resume": True}
            else:
                assert "resume" not in payload
            data = {"state": "ready" if turn == "8" else "running", "job_id": "job"}
        return httpx.Response(200, json={"code": 0, "data": data})

    async def connect(session, issuance, scope, system):
        return httpx.AsyncClient(
            transport=httpx.MockTransport(server),
            base_url="https://example.org/",
            headers={"X-Test-Turn": str(scope.task.id)},
        )

    async def node(relay, cipher, operation, data):
        return node_files.run(directory, data)

    with (
        patch.object(bf, "client_for", side_effect=connect),
        patch.object(bt, "workspace_for", return_value=bt.Workspace(NS(), {}, "report.csv")),
        patch.object(bt, "call_agent", side_effect=node),
    ):
        sid = uuid.uuid4()
        pending = await bf.run(
            AsyncMock(),
            NS(),
            actor,
            sid,
            NS(),
            "file_transfer",
            {
                "workspace_path": "report.csv",
                "direction": "to_agent",
                "entry_id": "f",
                "operation_id": "op",
            },
        )
        assert pending["state"] == "pending" and not list(directory.iterdir())
        actor.task.id = 8
        result = await bf.run(
            AsyncMock(),
            NS(),
            actor,
            sid,
            NS(),
            "file_status",
            {"workspace_path": "report.csv", "job_id": "job"},
        )
        if revoked:
            assert result["error"] == "grant_revoked" and not list(directory.iterdir())
        else:
            assert (
                result["state"] == "saved" and (directory / "report.csv").read_bytes() == incoming
            )
            assert calls[-1] == ("receipt", "8")


@patch.dict(os.environ, CONFIG)
async def test_approval_origin_only_continues_bound_session():
    from dataclasses import replace

    from coreman.core.assistants.kinds import APPROVAL_RESULT_KIND
    from coreman.core.feishu_personal import browser_files as bf

    actor = private(True)
    actor.task.kind = APPROVAL_RESULT_KIND
    actor.task.user_id = USER
    actor.task.payload = {"approval_id": str(uuid.uuid4()), "status": "executed"}
    assert not proof.file_origin(actor)
    actor = replace(actor, approved_browser_session=91)
    assert bf.allowed(actor) == {"browser_download", "browser_upload"}
    assert proof.file_proof(actor, "ana", "test.payload.signature", 1700000000).startswith(
        "cmpriv2."
    )
    assert "error" in await bf.run(
        NS(), NS(), actor, uuid.uuid4(), NS(), "browser_download", {"session_id": 92}
    )
    actor.task.user_id = uuid.uuid4()
    assert not proof.file_origin(actor)


@patch.dict(os.environ, CONFIG)
@pytest.mark.parametrize(
    "problem",
    [
        "wrong_event",
        "wrong_owner",
        "wrong_chat",
        "failed",
        "different_system",
        "no_grant",
        "missing_args",
        None,
    ],
)
async def test_approval_browser_binding_uses_sealed_tower_result(problem):
    from unittest.mock import AsyncMock

    from coreman.core.assistants import kinds
    from coreman.core.feishu_personal import browser_files as bf

    actor = private(True)
    actor.task.kind = kinds.APPROVAL_RESULT_KIND
    actor.task.user_id = USER
    actor.task.payload = {"approval_id": str(uuid.uuid4()), "status": "executed"}
    args = {"tool": "browser_open", "release_id": "system:example", "arguments": {}}
    row = NS(
        bot_id=BOT,
        tool=bf.catalog.MCP_CALL,
        origin_event_id=19,
        session_key="chat",
        status="executed",
        args_enc={"calls": [{"arguments": args}]},
        result_enc={"results": {"data": {"session_id": 12}}},
    )
    if problem == "wrong_event":
        row.origin_event_id = 111
    if problem == "wrong_owner":
        actor.task.user_id = uuid.uuid4()
    if problem == "wrong_chat":
        row.session_key = "other"
    if problem == "failed":
        row.status = "failed"
    if problem == "missing_args":
        del args["arguments"]
    if problem == "different_system":
        args["release_id"] = "system:other"
    session = NS(get=AsyncMock(return_value=row))
    system = bf.BusinessSystem(key=args["release_id"].removeprefix("system:"))
    with patch.object(
        bf.extension_tools,
        "approved_write",
        return_value=None if problem == "no_grant" else (system, {}),
    ):
        assert await bf.approval_session(session, actor.task, actor.bot, USER) == (
            None if problem else 12
        )


@patch.dict(os.environ, CONFIG)
async def test_untrusted_poll_cannot_take_over_job():
    from unittest.mock import AsyncMock

    from coreman.core.feishu_personal import browser_files as bf

    with (
        patch.object(bf, "client_for", return_value=AsyncMock()),
        patch.object(bf, "invoke", return_value={"state": "queued"}) as invoke,
    ):
        await bf.run(
            NS(),
            NS(),
            private(),
            uuid.uuid4(),
            NS(),
            "file_status",
            {"job_id": "job", "resume": True},
        )
        assert invoke.await_args.args[-1] == {"job_id": "job"}


@pytest.mark.parametrize("phase", ["manifest", "parts", "seal"])
async def test_publish_preserves_binary_error_code(phase):
    import httpx

    from coreman.core.feishu_personal import browser_transfer as bt

    def server(req):
        if "/" + phase in req.url.path:
            return httpx.Response(
                403,
                json={
                    "code": 403,
                    "error_code": "grant_revoked",
                    "message": "无权限：grant_revoked",
                },
            )
        return httpx.Response(
            200, json={"direction": "upload", "size": 1, "sha256": "sha", "part_size": bt.PART}
        )

    ws = bt.Workspace(NS(), {}, "file.csv")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="https://example.org/"
    ) as client:
        with patch.object(ws, "read_block", return_value=b"x"):
            result = await ws.transfer(client, "job", True, {"size": 1, "sha256": "sha"})
            assert result == {"error": "grant_revoked", "job_id": "job"}


@patch.dict(os.environ, CONFIG)
async def test_missing_browser_origin_never_uses_ordinary_token():
    from unittest.mock import AsyncMock

    from coreman.core.assistants import extension_tools as et

    session = NS(
        get=AsyncMock(return_value=NS(status="active")), scalar=AsyncMock(return_value=None)
    )
    system = NS(
        key="example", token_provider="sso", mcp_url="https://example.org/mcp", allowed_bot_ids=None
    )
    with (
        patch.object(et, "owner_token", return_value=("test.payload.signature", "ana")),
        patch.object(et.mcp_client, "call_tool") as call,
    ):
        result = await et.invoke(
            session,
            NS(),
            USER,
            BOT,
            7,
            system,
            {"name": "browser_run"},
            {},
            NS(),
            origin_event_id=19,
        )
        assert result["error"] == "private_origin_required"
        call.assert_not_awaited()


@patch.dict(os.environ, CONFIG)
async def test_result_turn_queries_only_its_own_pending_browser_job():
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from coreman.core.assistants.kinds import APPROVAL_RESULT_KIND
    from coreman.core.feishu_personal import browser_files as bf

    actor = replace(private(True), approved_browser_session=91)
    actor.task.kind = APPROVAL_RESULT_KIND
    actor.task.user_id = USER
    actor.task.payload = {"approval_id": str(uuid.uuid4()), "status": "executed"}
    pending = {"state": "queued", "job_id": "downloaded"}
    saved = {"state": "saved", "job_id": "downloaded"}
    with (
        patch.object(bf, "client_for", return_value=AsyncMock()),
        patch.object(bf, "invoke", side_effect=[pending, saved]) as invoke,
    ):
        assert "error" in await bf.run(
            NS(), NS(), actor, uuid.uuid4(), NS(), "file_status", {"job_id": "other"}
        )
        assert (
            await bf.run(
                NS(), NS(), actor, uuid.uuid4(), NS(), "browser_download", {"session_id": 91}
            )
            == saved
        )
        assert invoke.await_args.args[1:] == (
            "file_status",
            {"job_id": "downloaded", "wait_seconds": 20},
        )


@patch.dict(os.environ, CONFIG)
@pytest.mark.parametrize("assistant", [True, False])
def test_verified_button_origin(assistant):
    actor = private(assistant)
    actor.event.payload["raw"]["header"]["event_type"] = "card.action.trigger"
    assert proof.file_origin(actor)
    actor.event.chat_type = "group"
    assert not proof.file_origin(actor)


@patch.dict(os.environ, CONFIG)
@pytest.mark.parametrize("kind", ["group", "background"])
async def test_browser_invalid_source_before_discovery(kind):
    from unittest.mock import AsyncMock

    from coreman.core.assistants import extension_tools as ext

    actor = private(True)
    if kind == "group":
        actor.event.chat_type = "group"
    else:
        actor.task.inbound_event_id = None
    with (
        patch.object(ext, "snapshot", new_callable=AsyncMock, return_value={"reads": 0}),
        patch.object(ext, "charge", new_callable=AsyncMock),
        patch.object(
            ext,
            "systems",
            new_callable=AsyncMock,
            return_value={"system:example": NS(key="example", allowed_bot_ids=None)},
        ),
        patch.object(ext, "discover", new_callable=AsyncMock) as discover,
    ):
        result = await ext.dispatch(
            NS(),
            NS(),
            actor,
            uuid.uuid4(),
            ext.CALL,
            {"release_id": "system:example", "tool": "browser_open", "arguments": {}},
            NS(),
            None,
        )
        assert result["error"] == "private_origin_required" and "私聊" in result["hint"]
        discover.assert_not_called()
