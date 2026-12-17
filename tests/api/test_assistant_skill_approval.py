"""托管技能仅允许本人前台发起，逐次绑定 Tower 审批。"""

import json
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from coreman.core.assistants import kinds, managed_skills, web_access
from coreman.core.assistants.approvals import proxied, tower
from coreman.core.db.models import AssistantTranscript
from coreman.core.db.session import make_session_factory
from tests.api.conftest import login_as
from tests.api.test_assistant_approval_gate import listed
from tests.api.test_assistant_extensions import SETTINGS, owner_scope
from tests.api.test_assistant_proxied_writes import approvals, approve_and_run, configure, issuance
from tests.api.test_assistant_tool_groups import call
from tests.integration.approval_helpers import install_tower

RUN = "assistant_skill_run"
ARGS = {"skill": "demo", "entrypoint": "tools/demo.py", "args": ["--query", "中文\n第二行", ""]}


async def bind(db_session, task):
    rid = str(uuid.uuid4())
    row = await db_session.scalar(
        select(AssistantTranscript).where(AssistantTranscript.bot_id == task.bot_id)
    )
    row.pending_extensions = {
        "task": task.id,
        "managed": {"demo": rid},
        "reads": 0,
        "domains": ["removed.example.com", "docs.example.com"],
    }
    await db_session.commit()
    return rid


@pytest.mark.parametrize(
    "kind", [kinds.HANDOVER_KIND, kinds.SUBTASK_KIND, kinds.APPROVAL_RESULT_KIND]
)
async def test_no_background_skill_run(client, app, db_session, monkeypatch, kind):
    configure(app)
    fake = install_tower(monkeypatch)
    available = AsyncMock(return_value=True)
    monkeypatch.setattr(managed_skills, "available", available)
    _, user, task, auth, _ = await owner_scope(client, app, db_session, kind)
    await bind(db_session, task)
    assert RUN not in await listed(client, app, task, user)
    assert "error" in await call(client, auth, RUN, ARGS)
    available.assert_not_awaited()
    assert not fake.submitted


@pytest.mark.parametrize("case", ["execute", "revoked", "tampered", "owner_changed"])
async def test_skill_run_approval(client, app, db_session, db_engine, monkeypatch, case):
    configure(app)
    fake = install_tower(monkeypatch)
    bot, user, task, auth, _ = await owner_scope(client, app, db_session)
    admin = await login_as(client, db_session, role="platform_admin")
    domains = ["docs.example.com", "new.example.com"]
    assert (await client.put(SETTINGS, json={web_access.DOMAIN_KEY: domains})).status_code == 200
    assert RUN not in await listed(client, app, task, user)
    rid = await bind(db_session, task)
    tool = (await listed(client, app, task, user))[RUN]
    assert tool["inputSchema"]["properties"]["args"]["items"] == {"type": "string"}
    available = AsyncMock(return_value=False)
    execute = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(managed_skills, "available", available)
    monkeypatch.setattr(managed_skills, "execute", execute)
    for override in (
        {"skill": "other"},
        {"release_id": rid},
        {"domains": []},
        {"entrypoint": []},
        {"args": "text"},
        {"args": [1]},
        {"args": [""] * 65},
        {"args": ["a" * 4096, "b" * 4097]},
        {"args": ["a\x00"]},
    ):
        assert "error" in await call(client, auth, RUN, {**ARGS, **override})
    available.assert_not_awaited()
    assert "error" in await call(client, auth, RUN, ARGS)
    assert not fake.submitted
    available.return_value = True
    oversized = await call(client, auth, RUN, {**ARGS, "args": ["\n" * 8192]})
    assert oversized["error"] == proxied.TOO_LARGE and not fake.submitted
    expected = {**ARGS, "release_id": rid, "domains": ["docs.example.com"]}
    assert (await call(client, auth, RUN, ARGS))["status"] == "pending_approval"
    assert (await call(client, auth, RUN, ARGS))["duplicate"]
    assert available.await_args.args[-1] == expected
    execute.assert_not_awaited()
    [sent] = fake.submitted
    assert sent["requester"] == user.login_name
    assert json.loads(sent["body"]) == {
        "tool": RUN,
        "calls": [{**expected, "owner_id": str(user.id)}],
    }
    for part in (rid, "demo", "tools/demo.py", "--query", "中文\\n第二行", "docs.example.com"):
        assert part in sent["content"]
    [row] = await approvals(db_session)
    [staged] = row.args_enc["calls"]
    assert staged["owner_id"] == str(user.id) and staged["arguments"] == expected
    if case == "revoked":
        available.return_value = False
    elif case == "owner_changed":
        bot.owner_id = admin.id
        await db_session.commit()
    elif case == "tampered":
        altered = {**staged, "arguments": {**expected, "args": ["changed"]}}
        row.args_enc = {**row.args_enc, "calls": [altered]}
        await db_session.commit()
    status, job = await approve_and_run(app, db_engine, db_session, row)
    if case != "execute":
        assert status == "failed" and not fake.redeemed
        execute.assert_not_awaited()
        return
    assert status == "executed"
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
    assert len(fake.redeemed) == 1
    execute.assert_awaited_once()
    assert execute.await_args.args[-1] == expected
