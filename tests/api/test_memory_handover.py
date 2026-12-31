"""员工记忆的上报与换机：超限、时钟不对、节点交回的东西不对时整批不动，换机停在原运行时上。"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from coreman.core.bots import workspace_transfer
from coreman.core.db.models import Bot, Memory
from coreman.core.knowledge import memory_transfer
from coreman.core.knowledge.memory import (
    MAX_BATCH_BYTES,
    MAX_FILE_BYTES,
    MAX_FILES,
    content_hash,
)
from coreman.core.relay.agent_client import AgentError
from tests.api.test_infra_memories import prepare as reporting
from tests.api.test_memory_transfer import prepare as switching
from tests.integration.assistant_helpers import seed_standard

COLLECT = "/api/infra/memories/collect"


def entry(bot: Bot, name: str = "notes.md", content: str = "note", **fields: Any) -> dict[str, Any]:
    return {
        "working_dir": bot.working_dir,
        "file_name": name,
        "content": content,
        "file_mtime": (datetime.now(UTC) - timedelta(minutes=1)).timestamp(),
        **fields,
    }


def stored(bot: Bot, name: str, content: str = "kept") -> Memory:
    return Memory(
        bot_id=bot.id,
        file_name=name,
        content=content,
        content_hash=content_hash(content),
        file_mtime=datetime.now(UTC) - timedelta(hours=1),
    )


async def memories(session: Any, bot_id: uuid.UUID) -> dict[str, str]:
    rows = await session.execute(
        select(Memory.file_name, Memory.content).where(Memory.bot_id == bot_id)
    )
    return {name: content for name, content in rows}


async def neighbour(session: Any, relay_id: uuid.UUID) -> Bot:
    """同一台节点上的另一位员工。"""
    other = await seed_standard(session)
    other.relay_server_id, other.working_dir = relay_id, "/data/skills/neighbour"
    await session.commit()
    return other


# ---- 节点定时上报 ----------------------------------------------------------------


async def test_reports_wait_while_the_employee_is_moving(client, db_session) -> None:  # type: ignore[no-untyped-def]
    """换机途中记忆由换机流程收，原节点的定时上报不能再插一份进来；换完照常。"""
    bot, relay, headers = await reporting(db_session)
    bot.workspace_state = "migrating"
    colleague = await neighbour(db_session, relay.id)
    version = bot.version
    # 节点一次报上所有员工的：同批里只要有一位在换机，整批都等下次。
    body = {"server_id": str(relay.id), "memories": [entry(colleague), entry(bot)]}
    refused = await client.post(COLLECT, json=body, headers=headers)
    assert refused.status_code == 409 and "正在迁移" in refused.json()["message"]
    await db_session.refresh(bot)
    # 员工这一行也没碰：版本号变了，正在进行的切换提交时会冲突。
    assert (bot.version, bot.memory_snapshot_at) == (version, None)
    assert await memories(db_session, bot.id) == {}
    assert await memories(db_session, colleague.id) == {}

    bot.workspace_state = "ready"
    await db_session.commit()
    accepted = await client.post(COLLECT, json=body, headers=headers)
    assert accepted.status_code == 200, accepted.text
    assert await memories(db_session, bot.id) == {"notes.md": "note"}


async def test_a_report_from_a_node_with_a_fast_clock_is_refused(client, db_session) -> None:  # type: ignore[no-untyped-def]
    """时间超前的文件会一直显得最新，之后在管理台改的都会被它盖掉；差几分钟的照收。"""
    bot, relay, headers = await reporting(db_session)

    async def report(ahead: timedelta) -> httpx.Response:
        late = entry(bot, "late.md", file_mtime=(datetime.now(UTC) + ahead).timestamp())
        body = {"server_id": str(relay.id), "memories": [entry(bot), late]}
        return await client.post(COLLECT, json=body, headers=headers)

    refused = await report(timedelta(minutes=10))
    assert refused.status_code == 422 and "时钟" in refused.json()["message"]
    assert await memories(db_session, bot.id) == {}
    assert (await report(timedelta(minutes=4))).status_code == 200
    assert set(await memories(db_session, bot.id)) == {"notes.md", "late.md"}


async def test_file_size_is_counted_in_bytes(client, db_session) -> None:  # type: ignore[no-untyped-def]
    """一个汉字三个字节：字数没超、字节超了的也不收。"""
    bot, relay, headers = await reporting(db_session)
    most = MAX_FILE_BYTES // 3

    async def report(length: int) -> int:
        body = {"server_id": str(relay.id), "memories": [entry(bot, content="记" * length)]}
        return (await client.post(COLLECT, json=body, headers=headers)).status_code

    assert await report(most + 1) == 422
    assert await memories(db_session, bot.id) == {}
    assert await report(most) == 200


async def test_an_oversized_batch_is_refused_whole(client, db_session) -> None:  # type: ignore[no-untyped-def]
    """整批也按字节算：多出一个字节就都不收。"""
    bot, relay, headers = await reporting(db_session)
    text = "记" * (MAX_FILE_BYTES // 3)
    files, left = divmod(MAX_BATCH_BYTES, len(text.encode()))
    batch = [entry(bot, f"part-{n}.md", text) for n in range(files)]
    batch.append(entry(bot, "rest.md", "x" * left))
    body = {"server_id": str(relay.id), "memories": [*batch, entry(bot, "last.md", "x")]}
    refused = await client.post(COLLECT, json=body, headers=headers)
    assert refused.status_code == 413, refused.text
    assert await memories(db_session, bot.id) == {}
    body["memories"] = batch
    assert (await client.post(COLLECT, json=body, headers=headers)).status_code == 200


async def test_an_employee_keeps_at_most_the_file_limit(client, db_session) -> None:  # type: ignore[no-untyped-def]
    bot, relay, headers = await reporting(db_session)
    colleague = await neighbour(db_session, relay.id)
    db_session.add_all([stored(bot, f"file-{n}.md") for n in range(MAX_FILES - 1)])
    # 上限按员工各算各的：同事的不占名额。
    db_session.add_all([stored(colleague, f"theirs-{n}.md") for n in range(2)])
    await db_session.commit()
    body = {
        "server_id": str(relay.id),
        "memories": [entry(bot, "file-0.md", "changed"), entry(bot, "a.md"), entry(bot, "b.md")],
    }
    refused = await client.post(COLLECT, json=body, headers=headers)
    assert refused.status_code == 409 and "上限" in refused.json()["message"]
    kept = await memories(db_session, bot.id)
    assert len(kept) == MAX_FILES - 1 and set(kept.values()) == {"kept"}

    # 正好到上限可以；到了上限，已有的文件照常更新。
    body["memories"].pop()
    assert (await client.post(COLLECT, json=body, headers=headers)).status_code == 200
    body["memories"] = [entry(bot, "file-1.md", "changed too")]
    assert (await client.post(COLLECT, json=body, headers=headers)).status_code == 200
    kept = await memories(db_session, bot.id)
    assert len(kept) == MAX_FILES
    assert (kept["file-0.md"], kept["file-1.md"]) == ("changed", "changed too")


# ---- 换机 ------------------------------------------------------------------------


class Nodes:
    """换机两端的节点：`answers` 里按（哪一端，操作）给出不一样的回答。"""

    def __init__(self, bot: Bot, old_id: uuid.UUID) -> None:
        self.old_id = old_id
        self.home = {"working_dir": bot.working_dir, "bot_id": str(bot.id)}
        self.asked: list[tuple[str, str]] = []
        self.deployed: list[str] = []
        self.answers: dict[tuple[str, str], Any] = {}
        self.normal: dict[str, Callable[[Any], dict[str, Any]]] = {
            "ping": lambda _: {"success": True, "memory_protocol": 2, "memory_read": True},
            "read-memory": lambda _: {"success": True, "memories": []},
            "deploy-memory": self._deploy,
        }

    def _deploy(self, payload: Any) -> dict[str, Any]:
        self.deployed = [row["file_name"] for row in payload["memories"] if not row["deleted"]]
        return {"success": True, "protocol_version": 2, "count": len(payload["memories"])}

    async def memory(self, relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        side = "old" if relay.id == self.old_id else "new"
        self.asked.append((side, operation))
        answer = self.answers.get((side, operation))
        if isinstance(answer, Exception):
            raise answer
        if (side, operation) == ("old", "read-memory") and payload != self.home:
            raise AgentError("synthetic")  # 真节点只交出这位员工自己目录下的
        return answer if answer is not None else self.normal[operation](payload)

    async def files(self, relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        """工作目录那条通道：文件怎么搬另有用例，这里两端都正常、目标上有员工自己的空目录。"""
        if operation == "ping":
            return {"success": True, "workspace_protocol": 1}
        if operation == "workspace-info":
            return {"success": True, "exists": True, "empty": True, "owned": True}
        if operation == "workspace-export":
            return {"success": True, "manifest": [], "excluded": []}
        return {"success": True}


class Move:
    """一位有一份已删除记忆的员工，准备从原运行时换到目标上。"""

    def __init__(self, client: httpx.AsyncClient, session: Any, bot: Bot, old: Any, new: Any):
        self.client, self.session, self.bot = client, session, bot
        self.old_id, self.new_id = old.id, new.id
        self.nodes = Nodes(bot, old.id)

    async def start(self, **options: Any) -> httpx.Response:
        return await self.client.post(
            f"/api/admin/bots/{self.bot.id}/switch-relay",
            json={"relay_server_id": str(self.new_id), **options},
            headers={"If-Match": str(self.bot.version)},
        )

    async def assert_stopped(self, response: httpx.Response, status: int, reason: str) -> None:
        """没换成：说得出原因，员工还绑在原来那台上、能接着干活，不停在「迁移中」。"""
        assert response.status_code == status, response.text
        assert reason in response.json()["message"]
        await self.session.refresh(self.bot)
        assert self.bot.relay_server_id == self.old_id
        assert self.bot.workspace_state == "ready" and reason in self.bot.workspace_error


@pytest.fixture
async def move(client, db_session, monkeypatch: pytest.MonkeyPatch) -> Move:  # type: ignore[no-untyped-def]
    bot, old, new = await switching(client, db_session)
    found = Move(client, db_session, bot, old, new)
    monkeypatch.setattr(memory_transfer, "call_agent", found.nodes.memory)
    monkeypatch.setattr(workspace_transfer, "call_agent", found.nodes.files)
    return found


def _snapshot(change: str, bot: Bot, stranger: Bot) -> dict[str, Any]:
    good = entry(bot, "latest.md", "latest")
    if change == "missing":
        return {"success": True}
    if change == "not_a_list":
        return {"success": True, "memories": {"latest.md": "latest"}}
    if change == "too_many":
        return {
            "success": True,
            "memories": [entry(bot, f"f-{n}.md") for n in range(MAX_FILES + 1)],
        }
    if change == "incomplete":
        broken = {key: value for key, value in good.items() if key != "content"}
        return {"success": True, "memories": [good, broken]}
    assert change == "someone_else"
    return {"success": True, "memories": [good, entry(stranger, "theirs.md", "theirs")]}


@pytest.mark.parametrize(
    ("change", "status", "reason"),
    [
        ("missing", 502, "记忆快照无效"),
        ("not_a_list", 502, "记忆快照无效"),
        ("too_many", 502, "记忆快照无效"),
        ("incomplete", 502, "记忆快照无效"),
        ("someone_else", 409, "返回了其他员工的记忆"),
    ],
)
async def test_a_wrong_snapshot_from_the_source_stops_the_move(
    db_session, move: Move, change: str, status: int, reason: str
) -> None:  # type: ignore[no-untyped-def]
    """原节点交回的东西不对：一条都不收，也不拿去部署到目标上。"""
    stranger = await neighbour(db_session, move.old_id)
    move.nodes.answers["old", "read-memory"] = _snapshot(change, move.bot, stranger)
    await move.assert_stopped(await move.start(), status, reason)
    assert await memories(db_session, move.bot.id) == {"deleted.md": ""}
    assert await memories(db_session, stranger.id) == {}
    assert ("new", "deploy-memory") not in move.nodes.asked


async def test_a_source_too_old_to_hand_over_memories_stops_the_move(move: Move) -> None:
    move.nodes.answers["old", "ping"] = {"success": True, "memory_protocol": 2}
    await move.assert_stopped(await move.start(), 409, "原运行时不支持记忆快照")
    assert move.nodes.asked == [("old", "ping")]


@pytest.mark.parametrize(
    ("steps", "failure"),
    [(["ping"], AgentError("synthetic")), (["ping", "read-memory"], TimeoutError())],
    ids=["offline", "lost_while_reading"],
)
@pytest.mark.parametrize(
    ("options", "had_snapshot"),
    [
        # 没人选过「用上次的快照」；选了但从没收过；整份复制时不适用这个选项。
        ({"workspace_mode": "existing"}, True),
        ({"workspace_mode": "existing", "allow_stored_memory": True}, False),
        ({"workspace_mode": "copy", "allow_stored_memory": True}, True),
    ],
    ids=["not_chosen", "nothing_stored", "copying"],
)
async def test_an_unreachable_source_stops_the_move(
    db_session,
    move: Move,
    steps: list[str],
    failure: Exception,
    options: dict[str, Any],
    had_snapshot: bool,
) -> None:  # type: ignore[no-untyped-def]
    """原节点连不上就拿不到最近写下的记忆：停下来问人，不悄悄用旧的顶上。"""
    if had_snapshot:
        move.bot.memory_snapshot_at = datetime.now(UTC) - timedelta(hours=3)
        db_session.add(stored(move.bot, "old.md"))
        await db_session.commit()
    move.nodes.answers["old", steps[-1]] = failure
    await move.assert_stopped(await move.start(**options), 502, "无法回收最新记忆")
    assert move.nodes.asked == [("old", step) for step in steps]


async def test_the_last_snapshot_is_used_when_someone_chose_it(db_session, move: Move) -> None:  # type: ignore[no-untyped-def]
    move.bot.memory_snapshot_at = datetime.now(UTC) - timedelta(hours=3)
    db_session.add(stored(move.bot, "old.md"))
    await db_session.commit()
    move.nodes.answers["old", "ping"] = AgentError("synthetic")
    done = await move.start(workspace_mode="existing", allow_stored_memory=True)
    assert done.status_code == 200, done.text
    assert done.json()["data"]["memory_status"] == "deployed_stored"
    assert move.nodes.deployed == ["old.md"]
    await db_session.refresh(move.bot)
    assert move.bot.relay_server_id == move.new_id


@pytest.mark.parametrize(
    ("operation", "answer", "status", "reason"),
    [
        ("ping", {"success": True, "memory_protocol": 1}, 409, "不支持安全记忆部署"),
        (
            "deploy-memory",
            {"success": True, "protocol_version": 2, "count": 1},
            502,
            "未确认完整的记忆部署",
        ),
        ("deploy-memory", {"success": True, "count": 2}, 502, "未确认完整的记忆部署"),
    ],
    ids=["too_old", "one_short", "old_reply"],
)
async def test_a_target_that_did_not_take_every_memory_stops_the_move(
    db_session, move: Move, operation: str, answer: dict[str, Any], status: int, reason: str
) -> None:  # type: ignore[no-untyped-def]
    """目标没说清「全收到了」就不换过去：不然员工到了新机器上像忘了事，还没有任何报错。"""
    latest = {"success": True, "memories": [entry(move.bot, "latest.md", "latest")]}
    move.nodes.answers["old", "read-memory"] = latest
    move.nodes.answers["new", operation] = answer
    await move.assert_stopped(await move.start(), status, reason)
    assert move.nodes.asked[-1] == ("new", operation)
    # 刚从原节点收回来的留在库里，重试时还在。
    assert (await memories(db_session, move.bot.id))["latest.md"] == "latest"


@pytest.mark.parametrize("limit", ["bytes", "files"])
async def test_more_memories_than_the_target_takes_in_one_go_stops_the_move(
    db_session, move: Move, limit: str
) -> None:  # type: ignore[no-untyped-def]
    if limit == "bytes":
        # 按字节算超了，按字数还远没到。
        size, count = MAX_FILE_BYTES // 3, MAX_BATCH_BYTES // MAX_FILE_BYTES
    else:
        size, count = 1, MAX_FILES  # 加上那份已删除的，多出 1 个
    db_session.add_all([stored(move.bot, f"f-{n}.md", "记" * size) for n in range(count)])
    await db_session.commit()
    await move.assert_stopped(await move.start(), 413, "记忆总量超过")
    assert ("new", "deploy-memory") not in move.nodes.asked
    total = await db_session.scalar(select(func.count()).select_from(Memory))
    assert total == count + 1


async def test_as_many_memories_as_the_target_takes_are_all_moved(db_session, move: Move) -> None:  # type: ignore[no-untyped-def]
    """正好到个数上限、约 3 MB 汉字：没超就照常换，不能把记忆多的员工挡在原机器上。"""
    kept = {f"f-{n}.md" for n in range(MAX_FILES - 1)}  # 加上那份已删除的，正好到上限
    db_session.add_all([stored(move.bot, name, "记" * 500) for name in kept])
    await db_session.commit()
    done = await move.start()
    assert done.status_code == 200, done.text
    assert set(move.nodes.deployed) == kept
    await db_session.refresh(move.bot)
    assert move.bot.relay_server_id == move.new_id
