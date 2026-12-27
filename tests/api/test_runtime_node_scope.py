"""节点只碰得到自己的东西：心跳只改自己的实例，取技能包只取派给这一轮的。"""

import uuid

from sqlalchemy import select

from coreman.core.assistants import extensions
from coreman.core.db.models import (
    AssistantSettings,
    AssistantTranscript,
    RelayServer,
    RuntimeNode,
    Skill,
    SkillSource,
)
from coreman.core.runtime_nodes.common import token_digest
from tests.api.conftest import login_as
from tests.api.test_assistant_admin import _assistant
from tests.api.test_assistant_extensions import clone, publish
from tests.api.test_runtime_nodes import enrollment

READY = {"installed": True, "version": "2.0", "login": "ready", "models": ["claude-test"]}
SIGNED_OUT = {**READY, "version": "1.0", "login": "required"}


async def beat(client, headers, claude) -> dict[str, dict[str, str]]:
    response = await client.post(
        "/api/runtime/heartbeat",
        headers=headers,
        json={"claude": claude, "codex": {}, "version": "test", "service_status": "foreground"},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["backends"]


async def test_a_heartbeat_only_changes_the_instances_of_its_own_node(client, db_session):
    """邻居没登录、这台已登录：谁报的算谁的，两台的版本和登录状态不能互相盖掉。"""
    _, body, headers = await enrollment(client, db_session)
    _, other_body, other = await enrollment(client, db_session)

    async def claude_of(node: dict[str, str]) -> RelayServer:
        return await db_session.scalar(
            select(RelayServer)
            .where(
                RelayServer.runtime_node_id == uuid.UUID(node["node_id"]),
                RelayServer.model_provider == "claude",
            )
            .execution_options(populate_existing=True)
        )

    first = await beat(client, headers, SIGNED_OUT)
    second = await beat(client, other, READY)
    mine, theirs = await claude_of(body), await claude_of(other_body)
    assert (mine.relay_version, mine.health_status) == ("1.0", "auth_fail")
    assert (theirs.relay_version, theirs.health_status) == ("2.0", "unknown")
    # 节点按回执里的编号配置自己：只能是自己的实例。
    assert first["claude"]["relay_id"] == str(mine.id)
    assert second["claude"]["relay_id"] == str(theirs.id)
    # 反过来再报一次：没登录的那台也不会把邻居标成没登录。
    assert await beat(client, headers, SIGNED_OUT) == first
    assert (await claude_of(other_body)).health_status == "unknown"


async def test_a_node_only_gets_the_skills_handed_out_with_this_turn(
    client, db_session, monkeypatch
):
    """别的技能就算已发布给助理，没派进这一轮的，节点拿着交接编号也取不到。"""
    admin = await login_as(client, db_session, role="platform_admin")
    bot = await _assistant(db_session, admin)
    source = SkillSource(key="approved", label="global", git_url="https://example.com/demo.git")
    db_session.add(source)
    await db_session.flush()
    skills = [Skill(name=name, enabled=True, source_id=source.id) for name in ("demo", "extra")]
    db_session.add_all([*skills, AssistantSettings(bot_id=bot.id)])
    await db_session.commit()

    def package(url, target, *_):
        clone(url, target)
        text = (target / "SKILL.md").read_text()
        (target / "SKILL.md").write_text(text.replace("name: demo", f"name: {building}"))

    monkeypatch.setattr(extensions, "clone_repository", package)
    released = []
    for skill in skills:
        building = skill.name
        made = await publish(client, {"skill_id": str(skill.id), "revision": skill.revision})
        released.append(made["id"])
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    node.token_hash = token_digest("n" * 43)
    transfers = [uuid.uuid4(), uuid.uuid4()]
    db_session.add_all(
        AssistantTranscript(
            bot_id=bot.id,
            session_id=uuid.uuid4(),
            pending_transfer=transfer,
            pending_node_id=node.id,
            pending_extensions={"skills": [release]},
        )
        for transfer, release in zip(transfers, released, strict=True)
    )
    await db_session.commit()
    headers = {"X-Runtime-ID": str(node.id), "Authorization": "Bearer " + "n" * 43}
    got = [
        (await client.get(f"/api/runtime/assistant-skills/{t}/{r}", headers=headers)).status_code
        for t in transfers
        for r in released
    ]
    assert got == [200, 404, 404, 200]
