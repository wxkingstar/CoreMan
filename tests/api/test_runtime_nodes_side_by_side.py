"""节点这边两件事同时发生：改目录、删节点、心跳、回传、领取彼此不盖掉，答完的不会被改成取消。"""

from __future__ import annotations

import asyncio
import base64
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.api.routers import runtime_protocol
from coreman.core.bots.workspace import reserve_workspace
from coreman.core.db.models import (
    Bot,
    RelayServer,
    RuntimeCall,
    RuntimeChunk,
    RuntimeInstallLink,
    RuntimeNode,
)
from coreman.core.runtime_nodes import transport
from coreman.core.runtime_nodes.transport import now
from tests.api.test_assistant_runtime_protocol import handover
from tests.api.test_bots import _bot_body
from tests.api.test_runtime_call_lifecycle import CHAT, call_in, calling
from tests.api.test_runtime_node_access import BEAT, put_call, stored
from tests.api.test_runtime_nodes import enrollment, poll_command
from tests.integration.lockstep import at_once
from tests.integration.overlap import alongside, uncommitted

EDITABLE = {**BEAT, "root_edit_supported": True}


async def beat(client: httpx.AsyncClient, headers: Any, **extra: Any) -> httpx.Response:
    return await client.post("/api/runtime/heartbeat", headers=headers, json={**EDITABLE, **extra})


async def the_node(session: AsyncSession, node_id: uuid.UUID) -> RuntimeNode:
    node = await session.get(RuntimeNode, node_id, populate_existing=True)
    assert node is not None
    return node


async def test_two_directory_changes_at_once_keep_the_first(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """前一个改动还没等到节点确认，后一个要被拦下，不然节点照旧的办、平台记着新的。"""
    _, body, headers = await enrollment(client, db_session)
    assert (await beat(client, headers)).status_code == 200
    node_id = uuid.UUID(body["node_id"])
    url = f"/api/admin/runtime-nodes/{node_id}"

    replies = await at_once(
        db_engine,
        select(RuntimeNode.id).where(RuntimeNode.id == node_id),
        *(client.patch(url, json={"workspace_root": root}) for root in ("/srv/a", "/srv/b")),
    )

    assert [r.status_code for r in replies] == [200, 409], [r.text for r in replies]
    assert "等待 Runtime 确认" in replies[1].json()["message"]
    change = (await the_node(db_session, node_id)).root_change
    assert change is not None and (change["path"], change["status"]) == ("/srv/a", "pending")


async def test_a_late_directory_report_does_not_undo_a_newer_change(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """重发的旧确认到的时候，管理员正好又改了一次：新的改动要留着等节点办。"""
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    old = {"id": str(uuid.uuid4()), "path": "/srv/a", "status": "pending"}
    newer = {"id": str(uuid.uuid4()), "path": "/srv/b", "status": "pending"}
    node = await the_node(db_session, node_id)
    node.root_change = old
    await db_session.commit()

    async with uncommitted(db_engine) as first:
        await first.execute(
            update(RuntimeNode)
            .where(RuntimeNode.id == node_id)
            .values(root_change=newer, workspace_root="/srv/a")
        )
        reply, waited = await alongside(
            db_engine,
            first,
            lambda _: beat(client, headers, root_change_result={**old, "status": "applied"}),
        )

    assert waited and reply.status_code == 200, reply.text
    # 节点从这次回执里拿到新的改动，接着去办。
    assert reply.json()["data"]["root_change"] == newer
    assert (await the_node(db_session, node_id)).root_change == newer


async def test_a_node_an_employee_is_moving_onto_is_not_deleted(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """删除那一刻有员工正绑到这台节点上：等他绑完再看，说明是谁在用，而不是报错。"""
    _, body, _ = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    created = await client.post("/api/admin/bots", json=_bot_body())
    assert created.status_code == 201, created.text
    bot_id = uuid.UUID(created.json()["data"]["id"])
    relay_id = await db_session.scalar(
        select(RelayServer.id).where(
            RelayServer.runtime_node_id == node_id, RelayServer.model_provider == "claude"
        )
    )
    await db_session.commit()

    async with uncommitted(db_engine) as first:
        await reserve_workspace(first, relay_id, "/home/ai/projects/new", bot_id=bot_id)
        bot = await first.get(Bot, bot_id)
        assert bot is not None
        bot.relay_server_id, bot.working_dir = relay_id, "/home/ai/projects/new"
        await first.flush()
        name = bot.name
        reply, _ = await alongside(
            db_engine, first, lambda _: client.delete(f"/api/admin/runtime-nodes/{node_id}")
        )

    assert reply.status_code == 409, reply.text
    assert name in reply.json()["message"]
    assert (await the_node(db_session, node_id)).id == node_id


async def test_creating_an_employee_on_a_node_being_deleted_is_explained(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """选好运行时、点创建的那一刻它正被删掉：说明运行时不可用，而不是系统出错。"""
    _, body, headers = await enrollment(client, db_session)
    ready = {"installed": True, "login": "ready", "models": ["claude-demo-1"]}
    assert (await beat(client, headers, claude=ready)).status_code == 200
    node_id = uuid.UUID(body["node_id"])
    relay_id = await db_session.scalar(
        select(RelayServer.id).where(
            RelayServer.runtime_node_id == node_id, RelayServer.model_provider == "claude"
        )
    )
    await db_session.commit()

    async with uncommitted(db_engine) as first:
        # 与删除节点同一顺序：先拿目录锁，再删实例和节点。
        await first.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"workspace:{node_id}"},
        )
        await first.execute(
            update(RuntimeInstallLink)
            .where(RuntimeInstallLink.node_id == node_id)
            .values(node_id=None)
        )
        await first.execute(delete(RelayServer).where(RelayServer.runtime_node_id == node_id))
        await first.execute(delete(RuntimeNode).where(RuntimeNode.id == node_id))
        form = _bot_body(relay_server_id=str(relay_id), working_dir="/home/ai/projects/new")
        reply, waited = await alongside(
            db_engine, first, lambda _: client.post("/api/admin/bots", json=form)
        )

    assert waited and reply.status_code == 422, reply.text
    assert "目标运行时未注册或不可用" in reply.json()["message"]
    assert await db_session.scalar(select(Bot.id)) is None


async def test_deleting_a_node_ends_only_its_own_conversations(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """删节点时它手上还有对话：在等的人马上得到失败，别的节点上的对话不受牵连。"""
    # 兜底轮询拉长：几秒内收到结果只可能来自通知。
    monkeypatch.setattr(transport, "FALLBACK_POLL_SECONDS", 30.0)
    _, elsewhere, _ = await enrollment(client, db_session)
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    others = [
        await put_call(db_session, app, uuid.UUID(elsewhere["node_id"]), status=status)
        for status in ("queued", "running")
    ]
    async with calling(app, db_engine, node_id) as caller:
        chats = [asyncio.create_task(caller.post("/v1/chat/completions", extensions=CHAT))]
        try:
            await poll_command(client, headers)
            chats.append(asyncio.create_task(caller.post("/v1/chat/completions", extensions=CHAT)))
            await call_in(db_session, node_id, "queued")
            deleted = await client.delete(f"/api/admin/runtime-nodes/{node_id}")
            assert deleted.status_code == 200, deleted.text
            async with asyncio.timeout(10):
                results = await asyncio.gather(*chats, return_exceptions=True)
        finally:
            for chat in chats:
                chat.cancel()
            await asyncio.gather(*chats, return_exceptions=True)
    assert all(isinstance(result, httpx.TransportError) for result in results), results
    after = [await stored(db_session, call) for call in others]
    assert [row and row.status for row in after] == ["queued", "running"]


async def test_an_answer_piece_sent_twice_at_once_is_stored_once(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine, app: Any
) -> None:
    """节点等不及回执重发了同一片：两次都算收下，正文只有一份，后面的接得上。"""
    _, body, headers = await enrollment(client, db_session)
    call = await put_call(db_session, app, uuid.UUID(body["node_id"]), status="running")
    url = f"/api/runtime/calls/{call}/frames"
    piece = {"seq": 0, "status_code": 200, "data": base64.b64encode(b"hello").decode()}

    replies = await at_once(
        db_engine,
        select(RuntimeCall.id).where(RuntimeCall.id == uuid.UUID(call)),
        *(client.post(url, headers=headers, json=piece) for _ in range(2)),
    )

    assert [r.status_code for r in replies] == [200, 200], [r.text for r in replies]
    ending = await client.post(url, headers=headers, json={"seq": 1, "done": True})
    assert ending.status_code == 200, ending.text
    chunks = await db_session.scalars(
        select(RuntimeChunk.seq).where(RuntimeChunk.call_id == uuid.UUID(call))
    )
    assert list(chunks) == [0]
    row = await stored(db_session, call)
    assert row is not None and (row.status, row.response_bytes) == ("done", len(b"hello"))


async def test_a_call_answered_just_as_the_node_polls_stays_answered(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine, app: Any
) -> None:
    """领取时顺手叫停没人等的调用，正好撞上其中一条答完：答完的不能再改成「已取消」。"""
    _, body, headers = await enrollment(client, db_session)
    gone = {"status": "running", "consumer_at": now() - timedelta(hours=1)}
    answered, unanswered = [
        await put_call(db_session, app, uuid.UUID(body["node_id"]), **gone) for _ in range(2)
    ]

    async with uncommitted(db_engine) as last_piece:
        await last_piece.execute(
            update(RuntimeCall).where(RuntimeCall.id == uuid.UUID(answered)).values(status="done")
        )
        reply, waited = await alongside(
            db_engine,
            last_piece,
            lambda _: client.post(
                "/api/runtime/poll",
                headers=headers,
                json={"running": [answered, unanswered], "slots": 0},
            ),
        )

    assert waited and reply.status_code == 200, reply.text
    after = [await stored(db_session, call) for call in (answered, unanswered)]
    assert [row and row.status for row in after] == ["done", "cancelled"]


async def test_only_two_transcripts_travel_at_once(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一份转录在内存里要占好几份：正在传的有两份时，第三份等不到位置就先回繁忙。"""
    # 照产品设的个数另建一个，等待过的信号量不能带到别的用例的事件循环里。
    size = runtime_protocol.TRANSFER_SLOTS._value
    monkeypatch.setattr(runtime_protocol, "TRANSFER_SLOTS", asyncio.Semaphore(size))
    monkeypatch.setattr(runtime_protocol, "TRANSFER_WAIT_SECONDS", 0.1)
    _, body, headers = await enrollment(client, db_session)
    _, plan = await handover(db_session, uuid.UUID(body["node_id"]))
    url = f"/api/runtime/assistant-transcripts/{plan.transfer}"
    put = {**headers, "X-Transcript-Status": "ok"}
    started = [asyncio.Event(), asyncio.Event()]
    finish = asyncio.Event()

    async def slowly(reading: asyncio.Event) -> AsyncIterator[bytes]:
        reading.set()
        yield b"tar-"
        await finish.wait()
        yield b"bytes"

    sending = [
        asyncio.create_task(client.put(url, headers=put, content=slowly(event)))
        for event in started
    ]
    try:
        async with asyncio.timeout(10):
            await asyncio.gather(*(event.wait() for event in started))
            third = await client.put(url, headers=put, content=b"tar-bytes")
            # 技能包与转录共用这两个位置：不排队的话，几份一起下载同样会撑满内存。
            skill = await client.get(
                f"/api/runtime/assistant-skills/{plan.transfer}/{uuid.uuid4()}", headers=headers
            )
            finish.set()
            sent = await asyncio.gather(*sending)
    finally:
        for task in sending:
            task.cancel()
        await asyncio.gather(*sending, return_exceptions=True)

    for refused in (third, skill):
        assert (refused.status_code, refused.json()["message"]) == (503, "转录传输繁忙")
    # 同一份转录传了两次只收一次；位置都还了回去，之后不再回繁忙。
    assert sorted(r.status_code for r in sent) == [200, 410]
    assert (await client.put(url, headers=put, content=b"tar-bytes")).status_code == 410
