"""管理员发布、本人绑定和独立沙箱交接。"""

import base64
import hashlib
import io
import json
import secrets
import tarfile
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from coreman.api.routers import runtime_protocol
from coreman.core.assistants import extensions, managed_skills
from coreman.core.bots.secrets import encrypt_json
from coreman.core.db.models import (
    AssistantSettings,
    AssistantTranscript,
    EnvPreset,
    RelayServer,
    RuntimeCall,
    RuntimeNode,
    Skill,
    SkillSource,
)
from coreman.core.knowledge import installation
from coreman.core.personal_credentials import policy, service, store
from coreman.core.runtime_nodes.transport import envelope_aad
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as
from tests.api.test_assistant_admin import _assistant
from tests.api.test_assistant_extensions import ROOT, clone

SCRIPT = "tools/report.py"


def repository(url, target, *args):
    clone(url, target)
    (target / "tools").mkdir()
    (target / SCRIPT).write_text("pass")
    (target / "tools/other.py").write_text("pass")


async def test_managed_release(client, app, db_session, monkeypatch):
    session = db_session
    cipher = app.state.cipher
    other = await login_as(client, session, role="ai_committee")
    source = SkillSource(key="approved", label="global", git_url="https://example.com/approved.git")
    session.add(source)
    await session.flush()
    skill = Skill(
        name="demo",
        source_id=source.id,
        enabled=True,
        env_groups=["fixed"],
        selectable_env_groups={"reports": {}},
        data_sources={"doris": {}},
        default_data_source="doris",
        doris_enabled_groups=["reports"],
        user_env_vars={"USER_KEY": {"required": True}},
    )
    session.add(skill)
    await session.commit()
    prepare = {
        "skill_id": str(skill.id),
        "revision": skill.revision,
        "selected_env_groups": ["reports"],
    }
    url = ROOT + "/prepare"
    assert (await client.post(url, json=prepare)).status_code == 403
    admin = await login_as(client, session, role="platform_admin")
    bot = await _assistant(session, admin)
    monkeypatch.setattr(extensions, "clone_repository", repository)
    assert (await client.post(url, json=prepare)).status_code == 422
    hidden = secrets.token_hex(14)

    def preset(group, key):
        return EnvPreset(
            group_key=group,
            label=group,
            vars_enc=encrypt_json(cipher, {key: hidden}, installation.PRESET_AAD),
        )

    session.add(preset("fixed", "API_KEY"))
    choice = preset("reports_doris", "USER_KEY")
    session.add(choice)
    await session.commit()
    assert (await client.post(url, json=prepare)).status_code == 422
    choice.vars_enc = encrypt_json(cipher, {"DB_KEY": hidden}, installation.PRESET_AAD)
    await session.commit()
    for extra in (
        {"background": True},
        {"selected_env_groups": ["foreign"]},
        {"data_source": "oracle"},
        {"env": {"OTHER": "untrusted"}},
    ):
        assert (await client.post(url, json=prepare | extra)).status_code == 422
    preview = await client.post(url, json=prepare)
    assert preview.status_code == 200 and hidden not in preview.text
    data = preview.json()["data"]
    assert data["config"]["env_groups"] == ["fixed", "reports_doris"]
    alias = data["config"]["bindings"]["USER_KEY"]
    publish = ROOT + "/" + data["id"]
    confirm = {"digest": data["digest"], "allow_shared": True, "entrypoints": [SCRIPT]}
    for extra in (
        {"allow_shared": False},
        {"entrypoints": []},
        {"entrypoints": ["tools/missing.py"]},
    ):
        assert (await client.put(publish, json=confirm | extra)).status_code == 422
    result = await client.put(publish, json=confirm)
    assert result.status_code == 200 and hidden not in result.text
    assert result.json()["data"]["config"]["entrypoints"] == [SCRIPT]
    assert hidden not in (await client.get(ROOT)).text

    relay = await session.get(RelayServer, bot.relay_server_id)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    relay.assistant_pool = True
    node.uid = 2000
    node.machine_fingerprint = "machine"
    node.heartbeat_at = utcnow()
    transfer = uuid.uuid4()
    session.add_all(
        [
            AssistantSettings(bot_id=bot.id),
            AssistantTranscript(
                bot_id=bot.id,
                session_id=uuid.uuid4(),
                pending_transfer=transfer,
                pending_node_id=node.id,
            ),
        ]
    )
    await session.commit()

    async def turn(**kwargs):
        delivery, note = await extensions.prepare(
            session,
            bot_id=bot.id,
            transfer=transfer,
            task_id=11,
            withheld=False,
            personal=False,
            **kwargs,
        )
        assert hidden not in note + json.dumps(delivery)
        return delivery["skills"], note

    assert not (await turn(unattended=False))[0]
    node.capabilities = {
        "claude": {
            "assistant_sandbox_v1": True,
            "assistant_extensions_v1": True,
            "assistant_skill_run_v1": True,
            "login": "ready",
        }
    }
    await session.commit()
    assert not (await turn(unattended=True))[0]
    files, note = await turn(unattended=False)
    assert files and alias in note and SCRIPT in note and "tools/other.py" not in note
    guide = await extensions.download(
        session, cipher, node_id=node.id, transfer=transfer, release_id=uuid.UUID(data["id"])
    )
    assert guide and hashlib.sha256(guide).hexdigest() == files[0]["sha256"]
    with tarfile.open(fileobj=io.BytesIO(guide)) as archive:
        assert archive.getnames() == ["SKILL.md"]
    ask = {
        "entrypoint": SCRIPT,
        "args": [],
        "skill": "demo",
        "domains": [],
        "release_id": data["id"],
    }
    fake = AsyncMock(return_value={"ok": True, "output": "done"})
    monkeypatch.setattr(managed_skills, "call_agent", fake)

    async def bind(user, name):
        cred = await store.create(
            session,
            cipher,
            user_id=user.id,
            env_key=name,
            label="test",
            secret=True,
            value=secrets.token_hex(14),
        )
        await store.bind(session, cred, bot_id=bot.id, env_key=name)
        await session.commit()
        return cred

    await bind(other, alias)
    assert await managed_skills.execute(session, cipher, bot, ask) == {
        "error": "skill_credential_missing"
    }
    fake.assert_not_awaited()
    cred = await bind(admin, alias)
    with pytest.raises(policy.CredentialError):
        await store.bind(session, cred, bot_id=bot.id, env_key="PLAIN")
    options, _ = await store.choices(
        session, bot_id=bot.id, user_id=admin.id, fields=[{"key": "PLAIN"}]
    )
    assert not options
    monkeypatch.setattr(service, "capability_scope", AsyncMock(return_value=(bot, admin)))
    with pytest.raises(policy.CredentialError, match="save=true"):
        await service.open_request(
            session,
            cipher,
            None,
            {"fields": [{"key": alias, "label": "field"}], "purpose": "test"},
            base_url="https://example.org",
        )

    assert not (await store.injected(session, cipher, bot_id=bot.id, user_id=admin.id)).env
    for extra in (
        {"domains": ["other.example.com"]},
        {"entrypoint": "tools/other.py"},
        {"release_id": str(uuid.uuid4())},
    ):
        assert not await managed_skills.available(session, bot, ask | extra)
    assert (await managed_skills.execute(session, cipher, bot, ask))["output"] == "done"
    args = fake.await_args.args
    assert args[2] == "assistant-skill-run"
    scope = args[3]
    assert "env" not in scope and hidden not in json.dumps(scope)
    assert not await managed_skills.claim(session, cipher, uuid.uuid4(), "claude", scope)

    async def claim_queued():
        call_id = uuid.uuid4()
        envelope = {
            "path": "/assistant-skill-run",
            "method": "POST",
            "body": base64.b64encode(json.dumps(scope).encode()).decode(),
        }
        queued = RuntimeCall(
            id=call_id,
            provider="claude",
            sandbox=True,
            request_enc=cipher.encrypt(json.dumps(envelope), envelope_aad(call_id)),
        )
        commands = []
        await runtime_protocol._dispatch(
            session, SimpleNamespace(app=app), node.id, queued, commands
        )
        assert queued.request_enc == ""
        if not commands:
            assert queued.status == "failed"
            return None
        [message] = commands
        assert message["path"] == "/"
        return json.loads(base64.b64decode(message["body"]))

    command = await claim_queued()
    assert set(command["env"]) == {"API_KEY", "DB_KEY", "USER_KEY"}
    fake.return_value = {"ok": True, "output": hidden}
    assert "error" in await managed_skills.execute(session, cipher, bot, ask)
    relay.assistant_pool = False
    await session.commit()
    assert not await managed_skills.available(session, bot, ask)
    relay.assistant_pool = True
    await session.commit()
    assert await managed_skills.available(session, bot, ask)
    assert (await client.delete(publish)).status_code == 200
    assert await claim_queued() is None
    assert not await managed_skills.available(session, bot, ask)
    assert not (await store.injected(session, cipher, bot_id=bot.id, user_id=admin.id)).env
