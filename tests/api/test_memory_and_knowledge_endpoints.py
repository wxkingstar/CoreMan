"""记忆查询与部署接口的拒绝、失败分支；知识库管理页按状态和类型筛选群与条目。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from coreman.core.db.models import AuditLog, Bot, KnowledgeChat, KnowledgeItem, Memory
from coreman.core.knowledge.memory import MAX_FILES, content_hash
from coreman.core.relay import agent_client
from coreman.core.relay.agent_client import AgentError
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as
from tests.api.test_infra_memories import prepare
from tests.api.test_knowledge_admin import BASE, seed
from tests.fakes.runtime_node import add_node_relay

QUERY = "/api/infra/memories"
DEPLOY = "/api/infra/memories/deploy"


def note(bot: Bot, name: str, content: str = "先核对单号再回复") -> Memory:
    return Memory(
        bot_id=bot.id,
        file_name=name,
        content=content,
        content_hash=content_hash(content),
        file_mtime=utcnow(),
    )


def fake_node(monkeypatch, *, ping=None, reply=None, during=None):
    """部署目标所在的节点：`ping`、`reply` 覆盖默认应答（给异常就抛），`during` 在写文件时执行。"""
    calls = []

    async def call(relay, cipher, operation, payload=None):
        calls.append(operation)
        answer = ping if operation == "ping" else reply
        if isinstance(answer, Exception):
            raise answer
        if operation == "ping":
            return {"success": True, "memory_protocol": 2} | (answer or {})
        if during is not None:
            await during()
        count = len(payload["memories"])
        return {"success": True, "protocol_version": 2, "count": count} | (answer or {})

    monkeypatch.setattr(agent_client, "call_agent", call)
    return calls


async def audited(session, action: str) -> list[AuditLog]:
    return list(await session.scalars(select(AuditLog).where(AuditLog.action == action)))


async def test_deploy_reports_how_many_files_the_node_confirmed(client, db_session, monkeypatch):
    bot, relay, headers = await prepare(db_session)
    db_session.add_all([note(bot, "a.md"), note(bot, "b.md")])
    await db_session.commit()
    fake_node(monkeypatch)
    body = {"server_id": str(relay.id), "working_dir": bot.working_dir}
    response = await client.post(DEPLOY, json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"count": 2}
    [row] = await audited(db_session, "memory.infra_deployed")
    assert (row.target_id, row.actor_login) == (str(bot.id), f"runtime:{relay.id}")
    assert row.diff == {"count": [None, 2]}


@pytest.mark.parametrize(
    ("node", "status", "reason", "asked"),
    [
        pytest.param({"ping": {"memory_protocol": 1}}, 409, "请先升级", ["ping"], id="old-node"),
        pytest.param({"ping": AgentError("offline")}, 502, "未完成", ["ping"], id="offline"),
        pytest.param(
            {"reply": AgentError("offline")},
            502,
            "未完成",
            ["ping", "deploy-memory"],
            id="lost-while-writing",
        ),
        pytest.param(
            {"reply": {"count": 1}},
            502,
            "未确认完整",
            ["ping", "deploy-memory"],
            id="one-file-short",
        ),
        pytest.param(
            {"reply": {"protocol_version": 1}},
            502,
            "未确认完整",
            ["ping", "deploy-memory"],
            id="old-reply",
        ),
    ],
)
async def test_unfinished_deploy_is_not_reported_as_done(
    client, db_session, monkeypatch, node, status, reason, asked
):
    bot, relay, headers = await prepare(db_session)
    db_session.add_all([note(bot, "a.md"), note(bot, "b.md")])
    await db_session.commit()
    calls = fake_node(monkeypatch, **node)
    body = {"server_id": str(relay.id), "working_dir": bot.working_dir}
    response = await client.post(DEPLOY, json=body, headers=headers)
    assert response.status_code == status, response.text
    assert reason in response.json()["message"]
    assert calls == asked
    # 记下有人发起过，但不留「已部署」。
    assert len(await audited(db_session, "memory.infra_deploy_requested")) == 1
    assert await audited(db_session, "memory.infra_deployed") == []


@pytest.mark.parametrize("changed", ["memory", "new-memory", "bot"])
async def test_deploy_is_rechecked_against_changes_made_meanwhile(
    client, db_session, monkeypatch, changed
):
    bot, relay, headers = await prepare(db_session)
    memory = note(bot, "a.md")
    db_session.add(memory)
    await db_session.commit()

    async def edit():
        if changed == "memory":
            memory.content = "改成先问负责人"
        elif changed == "new-memory":
            db_session.add(note(bot, "b.md"))
        else:
            bot.working_dir = "/data/skills/moved"
        await db_session.commit()

    fake_node(monkeypatch, during=edit)
    body = {"server_id": str(relay.id), "working_dir": bot.working_dir}
    response = await client.post(DEPLOY, json=body, headers=headers)
    assert response.status_code == 409, response.text
    assert "配置已变化" in response.json()["message"]
    assert await audited(db_session, "memory.infra_deployed") == []


@pytest.mark.parametrize(
    ("files", "size"),
    [pytest.param(MAX_FILES + 1, 1, id="count"), pytest.param(17, 256 * 1024, id="bytes")],
)
async def test_deploy_too_large_for_the_node_is_refused_before_sending(
    client, db_session, monkeypatch, files, size
):
    bot, relay, headers = await prepare(db_session)
    db_session.add_all([note(bot, f"{index:03}.md", "x" * size) for index in range(files)])
    await db_session.commit()
    calls = fake_node(monkeypatch)
    body = {"server_id": str(relay.id), "working_dir": bot.working_dir}
    response = await client.post(DEPLOY, json=body, headers=headers)
    assert response.status_code == 413, response.text
    assert calls == []
    assert await audited(db_session, "memory.infra_deploy_requested") == []


@pytest.mark.parametrize("operation", ["query", "deploy"])
async def test_memory_directory_must_belong_to_exactly_one_employee(
    client, db_session, monkeypatch, operation
):
    bot, relay, headers = await prepare(db_session)
    other_relay = await add_node_relay(db_session, name="other")
    elsewhere = "/data/skills/elsewhere"
    db_session.add_all(
        Bot(
            bot_key=key,
            platform=bot.platform,
            name=key,
            created_by=bot.created_by,
            relay_server_id=on.id,
            model=bot.model,
            working_dir=directory,
            credentials_enc=bot.credentials_enc,
        )
        for key, on, directory in (
            ("ops_bot", relay, bot.working_dir),
            ("remote_bot", other_relay, elsewhere),
        )
    )
    await db_session.commit()
    calls = fake_node(monkeypatch)

    async def ask(directory: str):
        body = {"server_id": str(relay.id), "working_dir": directory}
        if operation == "query":
            return await client.get(QUERY, params=body, headers=headers)
        return await client.post(DEPLOY, json=body, headers=headers)

    escaped = await ask("/data/skills/../other")
    assert (escaped.status_code, escaped.json()["message"]) == (422, "记忆工作目录无效")
    # 没人用、两个员工共用、归别的实例上的员工：都不返回也不部署。
    for directory in ("/data/skills/nobody", bot.working_dir, elsewhere):
        refused = await ask(directory)
        assert refused.status_code == 409, refused.text
        assert "未唯一分配" in refused.json()["message"]
    assert calls == []


async def test_group_and_item_filters_return_only_the_matching_rows(client, db_session):
    admin = await login_as(client, db_session, role="platform_admin")
    lead = await seed(db_session, admin.id)
    db_session.add_all(
        [
            KnowledgeChat(platform="feishu", chat_id="oc_manual", name="人事", manual=True),
            KnowledgeItem(
                bot_id=lead.id,
                topic="术语",
                text="到仓指入库完成。",
                source_kind="task",
                source_ref="T-2",
                kind="term",
            ),
        ]
    )
    await db_session.commit()

    async def rows(path: str, **params: str):
        response = await client.get(BASE + path, params=params)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["total"] == len(data["items"])
        return data["items"]

    # 「正在读」不含平台自动跳过的群，也不含管理员拉黑的群。
    assert [row["chat_id"] for row in await rows("/chats", state="scanning")] == ["oc_a_b"]
    assert {row["topic"] for row in await rows("/items", kind="term")} == {"", "术语"}
    assert {row["topic"] for row in await rows("/items", status="pending")} == {
        "分工",
        "别的群",
        "术语",
    }
    assert [row["dropped_reason"] for row in await rows("/items", status="dropped")] == ["金额"]
    both = await rows("/items", kind="term", status="pending")
    assert [row["topic"] for row in both] == ["术语"]
