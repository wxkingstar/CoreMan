"""带子目录的全局技能：平台发布、节点按本轮交接下载并解开，内容与执行位都不变。"""

import uuid

import httpx
import pytest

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
from runtime_daemon import assistant_extensions as node_extensions
from tests.api.conftest import login_as
from tests.api.test_assistant_admin import _assistant
from tests.api.test_assistant_extensions import clone, publish

FILES = {
    "references/a.md": "说明",
    "references/examples/deep/b.md": "例子",
    "tools/run.py": "#!/usr/bin/env python3\nprint('ok')\n",
}


def clone_with_folders(url, target, *_):
    clone(url, target)
    for name, text in FILES.items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755 if name.startswith("tools/") else 0o644)
    (target / "assets").mkdir()


@pytest.fixture
async def published(client, db_session, monkeypatch):
    """（本轮清单，本轮交接编号，以该节点身份访问平台的客户端）"""
    admin = await login_as(client, db_session, role="platform_admin")
    bot = await _assistant(db_session, admin)
    source = SkillSource(key="approved", label="global", git_url="https://example.com/approved.git")
    db_session.add(source)
    await db_session.flush()
    skill = Skill(name="demo", enabled=True, source_id=source.id)
    db_session.add_all([skill, AssistantSettings(bot_id=bot.id)])
    await db_session.commit()
    monkeypatch.setattr(extensions, "clone_repository", clone_with_folders)
    candidate = await publish(client, {"skill_id": str(skill.id), "revision": skill.revision})
    assert set(candidate["files"]) == {"SKILL.md", *FILES}

    relay = await db_session.get(RelayServer, bot.relay_server_id)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    node_token = "n" * 43
    node.token_hash = token_digest(node_token)
    transfer = uuid.uuid4()
    db_session.add(
        AssistantTranscript(
            bot_id=bot.id,
            session_id=uuid.uuid4(),
            pending_transfer=transfer,
            pending_node_id=node.id,
        )
    )
    await db_session.flush()
    packet, _ = await extensions.prepare(
        db_session,
        bot_id=bot.id,
        transfer=transfer,
        task_id=42,
        unattended=False,
        withheld=False,
        personal=False,
    )
    await db_session.commit()
    async with httpx.AsyncClient(
        transport=client._transport,
        base_url=client.base_url,
        headers={"X-Runtime-ID": str(node.id), "Authorization": "Bearer " + node_token},
    ) as node_client:
        yield packet, transfer, node_client


async def test_a_skill_with_folders_reaches_the_node_intact(published, tmp_path):
    packet, transfer, node_client = published
    skills = node_extensions.parse(packet)
    await node_extensions.prepare(node_client, transfer.hex, skills, tmp_path)
    unpacked = tmp_path / "demo"
    found = {
        path.relative_to(unpacked).as_posix(): path.read_text(encoding="utf-8")
        for path in unpacked.rglob("*")
        if path.is_file()
    }
    assert found.pop("SKILL.md").endswith("Usage")
    assert found == FILES
    # 空目录也照样建出来。
    assert (unpacked / "assets").is_dir()
    modes = {name: (unpacked / name).stat().st_mode & 0o777 for name in FILES}
    assert modes == {
        "references/a.md": 0o600,
        "references/examples/deep/b.md": 0o600,
        "tools/run.py": 0o700,
    }
