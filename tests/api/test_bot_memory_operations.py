"""记忆库的操作边界：工作目录处理中不改、别的员工的记忆碰不到、节点出错与中途被改，以及留痕。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.routers import bot_memories
from coreman.core.db.models import AuditLog, Bot, Memory, RelayServer, User
from coreman.core.knowledge.memory import content_hash
from coreman.core.relay.agent_client import AgentError
from tests.api.conftest import login_existing
from tests.api.test_infra_memories import prepare
from tests.fakes.runtime_node import add_node_relay

OFFLINE = "节点连接失败，请检查该实例状态"


class Node:
    """假节点：记下收到的操作，按需在某个操作上报错或顺手做点别的。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_on: str | None = None
        self.during_deploy: Any = None

    @property
    def operations(self) -> list[str]:
        return [operation for operation, _ in self.calls]

    async def __call__(
        self, relay: object, cipher: object, operation: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self.calls.append((operation, payload or {}))
        if operation == self.fail_on:
            raise AgentError(OFFLINE)
        if operation == "ping":
            return {"success": True, "memory_protocol": 2}
        if operation == "deploy-memory" and self.during_deploy is not None:
            await self.during_deploy()
        return {"success": True, "protocol_version": 2, "count": 1}


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> Node:
    fake = Node()
    monkeypatch.setattr(bot_memories, "call_agent", fake)
    return fake


async def _setup(client: httpx.AsyncClient, session: AsyncSession) -> tuple[Bot, User, str]:
    bot, _, _ = await prepare(session)
    owner = await session.get(User, bot.created_by)
    assert owner is not None
    await login_existing(client, session, owner)
    return bot, owner, f"/api/admin/bots/{bot.id}/memories"


async def _remember(session: AsyncSession, bot: Bot, name: str, content: str) -> Memory:
    row = Memory(bot_id=bot.id, file_name=name, content=content, content_hash=content_hash(content))
    session.add(row)
    await session.commit()
    return row


async def _add_bot(session: AsyncSession, like: Bot, **fields: Any) -> Bot:
    other = Bot(
        **{
            "bot_key": "other_bot",
            "name": "另一位员工",
            "platform": like.platform,
            "created_by": like.created_by,
            "relay_server_id": like.relay_server_id,
            "model": like.model,
            "working_dir": "/data/skills/other_bot",
            "credentials_enc": "unused",
            **fields,
        }
    )
    session.add(other)
    await session.commit()
    return other


async def _stored(session: AsyncSession) -> list[tuple[Any, ...]]:
    rows = await session.execute(
        select(Memory.file_name, Memory.content, Memory.version, Memory.deleted_at).order_by(
            Memory.file_name
        )
    )
    return [tuple(row) for row in rows]


async def _memory_audits(session: AsyncSession) -> list[AuditLog]:
    return list(
        await session.scalars(
            select(AuditLog).where(AuditLog.action.like("memory.%")).order_by(AuditLog.id)
        )
    )


@pytest.mark.parametrize("state", ["migrating", "initializing", "busy"])
async def test_memories_are_read_only_while_the_workspace_is_being_handled(
    client: httpx.AsyncClient, db_session: AsyncSession, node: Node, state: str
) -> None:
    bot, _, base = await _setup(client, db_session)
    row = await _remember(db_session, bot, "policy.md", "原来的规则")
    path, body = f"{base}/{row.id}", {"file_name": "policy.md", "content": "新规则"}
    bot.workspace_state = state
    await db_session.commit()

    match = {"If-Match": "1"}
    replies = {
        "新建": await client.post(base, json={"file_name": "extra.md", "content": "换机途中加的"}),
        "修改": await client.put(path, json=body, headers=match),
        "删除": await client.delete(path, headers=match),
        "部署": await client.post(f"{base}/deploy"),
    }
    assert {k: r.status_code for k, r in replies.items()} == dict.fromkeys(replies, 409)
    assert all("工作目录正在处理中" in r.json()["message"] for r in replies.values())
    assert await _stored(db_session) == [("policy.md", "原来的规则", 1, None)]
    assert node.calls == []
    # 查看不受影响。
    assert [m["file_name"] for m in (await client.get(base)).json()["data"]] == ["policy.md"]
    assert (await client.get(path)).json()["data"]["content"] == "原来的规则"

    bot.workspace_state = "ready"
    await db_session.commit()
    assert (await client.put(path, json=body, headers=match)).status_code == 200


async def test_a_memory_is_reached_only_through_its_own_employee(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, _, base = await _setup(client, db_session)
    neighbour = User(login_name="neighbour", display_name="另一位创建者")
    db_session.add(neighbour)
    await db_session.flush()
    other = await _add_bot(db_session, bot, created_by=neighbour.id)
    own = await _remember(db_session, bot, "own.md", "自己的记忆")
    foreign = await _remember(db_session, other, "secret.md", "别人的记忆")

    path, match = f"{base}/{foreign.id}", {"If-Match": "1"}
    replies = [
        await client.get(path),
        await client.put(path, json={"file_name": "secret.md", "content": "改掉"}, headers=match),
        await client.delete(path, headers=match),
    ]
    assert [r.status_code for r in replies] == [404, 404, 404]
    assert all("别人的记忆" not in r.text for r in replies)
    assert await _stored(db_session) == [
        ("own.md", "自己的记忆", 1, None),
        ("secret.md", "别人的记忆", 1, None),
    ]
    # 对照：换成自己的编号，同样的请求读得到。
    assert (await client.get(f"{base}/{own.id}")).json()["data"]["content"] == "自己的记忆"
    assert [m["file_name"] for m in (await client.get(base)).json()["data"]] == ["own.md"]


@pytest.mark.parametrize(
    ("action", "fail_on"),
    [("collect", "collect-memory"), ("deploy", "ping"), ("deploy", "deploy-memory")],
)
async def test_a_node_failure_is_reported_as_the_nodes_problem(
    client: httpx.AsyncClient, db_session: AsyncSession, node: Node, action: str, fail_on: str
) -> None:
    bot, _, base = await _setup(client, db_session)
    await _remember(db_session, bot, "policy.md", "规则")
    node.fail_on = fail_on
    reply = await client.post(f"{base}/{action}")
    assert reply.status_code == 502, reply.text
    assert reply.json()["message"] == OFFLINE
    assert node.operations[-1] == fail_on
    # 没部署成，不能留下「已部署」的记录。
    actions = [row.action for row in await _memory_audits(db_session)]
    assert "memory.deployed" not in actions
    if action == "collect":
        # 命令已经发往节点，失败了也查得到是谁发起的。
        assert actions == ["memory.collect_requested"]

    # 节点恢复后，同样的操作能做成。
    node.fail_on = None
    assert (await client.post(f"{base}/{action}")).status_code == 200


async def test_a_memory_changed_while_deploying_is_not_reported_as_deployed(
    client: httpx.AsyncClient, db_session: AsyncSession, node: Node
) -> None:
    bot, _, base = await _setup(client, db_session)
    row = await _remember(db_session, bot, "policy.md", "旧规则")

    async def someone_edits() -> None:
        await db_session.execute(
            update(Memory)
            .where(Memory.id == row.id)
            .values(content="新规则", version=Memory.version + 1)
        )
        await db_session.commit()

    node.during_deploy = someone_edits
    reply = await client.post(f"{base}/deploy")
    # 节点上落下的是旧内容，说部署成功就是误导。
    assert node.calls[-1][1]["memories"][0]["content"] == "旧规则"
    assert reply.status_code == 409 and "部署期间配置已变更" in reply.json()["message"]
    assert "memory.deployed" not in {row.action for row in await _memory_audits(db_session)}

    node.during_deploy = None
    assert (await client.post(f"{base}/deploy")).status_code == 200
    assert node.calls[-1][1]["memories"][0]["content"] == "新规则"


@pytest.mark.parametrize("action", ["collect", "deploy"])
@pytest.mark.parametrize("trouble", ["shared_directory", "no_runtime", "disabled_runtime"])
async def test_no_node_is_contacted_when_the_directory_is_not_the_employees_alone(
    client: httpx.AsyncClient, db_session: AsyncSession, node: Node, trouble: str, action: str
) -> None:
    bot, _, base = await _setup(client, db_session)
    await _remember(db_session, bot, "policy.md", "规则")
    if trouble == "shared_directory":
        # 早年的数据里可能有两位员工指着同一个目录：写进去就串到另一位那里了。
        await _add_bot(db_session, bot, working_dir=bot.working_dir)
        expected = "未唯一分配"
    elif trouble == "no_runtime":
        bot.relay_server_id = None
        expected = "未分配可用的运行时"
    else:
        relay = await db_session.get(RelayServer, bot.relay_server_id)
        assert relay is not None
        relay.is_active = False
        expected = "未分配可用的运行时"
    await db_session.commit()
    reply = await client.post(f"{base}/{action}")
    assert reply.status_code == 409, reply.text
    assert expected in reply.json()["message"]
    assert node.calls == []


async def test_only_the_same_directory_on_the_same_node_counts_as_shared(
    client: httpx.AsyncClient, db_session: AsyncSession, node: Node
) -> None:
    bot, _, base = await _setup(client, db_session)
    # 同一节点上目录不同、目录同名但在另一个节点上，都不算共用。
    await _add_bot(db_session, bot)
    elsewhere = await add_node_relay(db_session, name="node-2")
    await _add_bot(
        db_session,
        bot,
        bot_key="third_bot",
        relay_server_id=elsewhere.id,
        working_dir=bot.working_dir,
    )
    assert (await client.post(f"{base}/collect")).status_code == 200
    assert node.calls == [("collect-memory", {"working_dir": bot.working_dir})]


async def test_every_memory_operation_leaves_who_did_it_without_the_content(
    client: httpx.AsyncClient, db_session: AsyncSession, node: Node
) -> None:
    bot, owner, base = await _setup(client, db_session)
    body = {"file_name": "policy.md", "content": "PRIVATE-BODY-1"}
    created = (await client.post(base, json=body)).json()["data"]
    path = f"{base}/{created['id']}"
    edited = await client.put(
        path, json={**body, "content": "PRIVATE-BODY-2"}, headers={"If-Match": "1"}
    )
    assert edited.status_code == 200
    assert (await client.delete(path, headers={"If-Match": "2"})).status_code == 200
    assert (await client.post(f"{base}/collect")).status_code == 200
    assert (await client.post(f"{base}/deploy")).status_code == 200

    rows = await _memory_audits(db_session)
    which = {"memory_id": [None, created["id"]]}
    assert [(row.action, row.diff) for row in rows] == [
        ("memory.create", which),
        ("memory.edit", which),
        ("memory.delete", which),
        ("memory.collect_requested", None),
        ("memory.deploy_requested", None),
        ("memory.deployed", None),
    ]
    assert {(row.actor_id, row.actor_login, row.target_type, row.target_id) for row in rows} == {
        (owner.id, owner.login_name, "bot", str(bot.id))
    }
