"""新建技能撞名：在用的不能被顶替；删掉的按同名新建恢复时，旧的服务配置不带回来。"""

import json

import pytest

from coreman.core.db.models import Skill
from coreman.core.knowledge.installation import MCP_AAD
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as
from tests.api.test_skill_catalog_guards import REMOTE, add_skill, add_source


async def test_creating_a_skill_never_overwrites_one_in_use(client, db_session):
    source = await add_source(db_session)
    skill = await add_skill(db_session, source, description="在用的")
    await login_as(client, db_session, role="ai_committee")
    refused = await client.post(
        "/api/admin/skills",
        json={"name": skill.name, "source_id": str(source.id), "description": "顶替"},
    )
    assert refused.status_code == 409, refused.text
    await db_session.refresh(skill)
    assert (skill.description, skill.enabled, skill.revision) == ("在用的", True, 1)


@pytest.mark.parametrize("oauth", [False, True], ids=["static", "oauth"])
async def test_a_recreated_skill_does_not_bring_back_its_old_service(
    client, db_session, app, oauth
):
    """旧配置里可能有已经作废的密钥：不重新填就拒绝，不能悄悄接着用。"""
    source = await add_source(db_session)
    old = {**REMOTE, "headers": {"Authorization": "Bearer old-value"}}
    skill = await add_skill(
        db_session,
        source,
        install_type="mcp",
        enabled=False,
        mcp_oauth=oauth,
        mcp_config_enc=app.state.cipher.encrypt(json.dumps(old), MCP_AAD),
        deleted_at=utcnow(),
    )
    await login_as(client, db_session, role="ai_committee")
    body = {"name": skill.name, "source_id": str(source.id), "install_type": "mcp"}
    refused = await client.post("/api/admin/skills", json=body)
    assert refused.status_code == 422, refused.text
    await db_session.refresh(skill)
    assert skill.deleted_at is not None
    created = await client.post("/api/admin/skills", json={**body, "mcp_config": REMOTE})
    assert created.status_code == 200, created.text
    assert created.json()["data"]["mcp_oauth"] is False
    stored = await db_session.get(Skill, skill.id, populate_existing=True)
    assert json.loads(app.state.cipher.decrypt(stored.mcp_config_enc, MCP_AAD)) == REMOTE
