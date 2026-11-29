"""只改绑定之后的第一轮：开轮前把会话的原生记录从上一个实例接过来；接不过来就换新会话、退回
文字续接。会话上没有「还在上一个实例上」的记号时，开轮与以前完全一样。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.chat import sessions
from coreman.core.db.models import Bot, ChatLog, ChatSession
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task, run
from tests.integration.test_rebind import COPY, STATUS, rebound, scene
from tests.integration.test_state_mirror_platform import mirrored_scenario
from tests.integration.worker_helpers import build_ctx, turn_block


async def talked(  # type: ignore[no-untyped-def]
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    move: bool = True,
    **agent: Any,
):
    """员工在 node-1 上聊过一轮（节点确认做了镜像），然后被只改绑定到 node-2：会话原样留着、
    首轮把原对话交给驱动备用，并记着原生记录还在 node-1 上。`move=False` 时只聊过、还没改绑。
    返回（员工，原实例，目标实例，假节点，那个 relay 会话）。"""
    bot, old, target, nodes = await scene(db_session, monkeypatch, **agent)
    mirrored_scenario(monkeypatch, acknowledged=True)
    await run(db_engine, await chat_task(db_session, bot, "先问一句"), FakeRelay("observed"))
    row = await session_row(db_session, bot)
    sid = row.relay_session_id
    assert row.mirrored_session_id == sid
    if move:
        row.inherited_from = sid
        await rebound(db_session, bot, old, target, sid)
    return bot, old, target, nodes, sid


async def session_row(db_session: AsyncSession, bot: Bot) -> ChatSession:
    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    assert row is not None
    return row


async def served_on(db_session: AsyncSession, task_id: int) -> uuid.UUID | None:
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task_id))
    assert log is not None and log.status == "success"
    return log.relay_server_id


async def test_first_turn_after_a_rebind_brings_the_session_over_and_resumes_it(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, target, nodes, sid = await talked(db_engine, db_session, monkeypatch)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "接着说")

    await run(db_engine, t, fake)

    # 开轮前问了两头节点（都认可镜像，不用搬文件），然后在新实例上续同一个原生会话；原对话只
    # 交给驱动备用，不进本轮说明。只发了一次请求。
    assert nodes.calls == [STATUS, STATUS]
    (body,) = fake.requests
    assert body["session_id"] == str(sid)
    assert "先问一句" in body["resume_fallback"] and "先问一句" not in turn_block(body)
    assert await served_on(db_session, t.id) == target.id
    row = await session_row(db_session, bot)
    assert row.relay_session_id == sid and row.rebound_from is None and row.lineage == []
    # 之后的轮次不再问节点。
    await run(db_engine, await chat_task(db_session, bot, "再来一句"), fake)
    assert nodes.calls == [STATUS, STATUS]
    assert fake.requests[1]["session_id"] == str(sid)


async def test_session_is_copied_the_old_way_when_the_mirror_is_not_vouched_for(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, target, nodes, sid = await talked(db_engine, db_session, monkeypatch, current=set())
    nodes.files = {sid: b'{"type":"user"}\n'}
    fake = FakeRelay("normal")

    await run(db_engine, await chat_task(db_session, bot, "接着说"), fake)

    assert nodes.calls == [STATUS, *COPY] and nodes.imported == [(target.id, f"{sid}.jsonl")]
    assert fake.requests[0]["session_id"] == str(sid)
    assert (await session_row(db_session, bot)).rebound_from is None


@pytest.mark.parametrize("problem", ["unreachable", "no-files", "crash"])
async def test_session_falls_back_to_the_text_carry_when_it_cannot_be_brought_over(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    bot, old, target, nodes, sid = await talked(db_engine, db_session, monkeypatch, current=set())
    if problem == "unreachable":
        nodes.down = {old.id}
    elif problem == "crash":
        from coreman.core.bots import rebind

        async def boom(*_args: object, **_kwargs: object) -> bool:
            raise RuntimeError("boom")

        monkeypatch.setattr(rebind, "catch_up", boom)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "接着说")

    await run(db_engine, t, fake)

    # 换了新会话，首轮把原对话写进本轮说明；原会话记进沿革。这一轮照常答完。
    (body,) = fake.requests
    assert body["session_id"] != str(sid)
    assert "先问一句" in turn_block(body) and not body.get("resume_fallback")
    assert await served_on(db_session, t.id) == target.id
    row = await session_row(db_session, bot)
    assert row.lineage == [{"id": str(sid), "backend": "claude"}]
    assert sessions.rebound_of(row) is None
    assert nodes.imported == []


async def test_session_without_the_note_opens_exactly_as_before(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, _, nodes, sid = await talked(db_engine, db_session, monkeypatch, move=False)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "接着说")
    looked: list[object] = []

    async def spy(*args: object, **_kwargs: object) -> None:
        looked.append(args)

    monkeypatch.setattr(sessions, "rebound_for", spy)

    ctx = await run(db_engine, t, fake)

    # 没有记号：不问任何节点，不为此多查一次库，不重开，照旧续同一个会话。
    assert nodes.calls == [] and looked == [] and getattr(ctx, "rebound_result", None) is None
    assert fake.requests[0]["session_id"] == str(sid)
    assert not fake.requests[0].get("resume_fallback")
    assert await served_on(db_session, t.id) == old.id


async def test_back_on_the_instance_that_holds_the_session_nothing_is_fetched(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, _, nodes, sid = await talked(db_engine, db_session, monkeypatch)
    # 还没聊过一轮，员工又被换回了原来的实例：原生记录本来就在那里。
    bot.relay_server_id = old.id
    await db_session.commit()
    fake = FakeRelay("normal")

    await run(db_engine, await chat_task(db_session, bot, "接着说"), fake)

    assert nodes.calls == []
    assert fake.requests[0]["session_id"] == str(sid)
    assert (await session_row(db_session, bot)).rebound_from is None


async def test_a_second_rebind_while_fetching_ends_in_the_text_carry_not_in_a_loop(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import rebind
    from coreman.core.db.session import make_session_factory
    from tests.fakes.runtime_node import add_node_relay

    bot, _, _, nodes, sid = await talked(db_engine, db_session, monkeypatch)
    third = await add_node_relay(db_session, name="node-3")
    await db_session.commit()
    fetched: list[uuid.UUID] = []

    async def meanwhile(factory, cipher, **kwargs):  # type: ignore[no-untyped-def]
        # 接手的这段时间里（不持锁），员工又被改绑到了第三个实例。
        fetched.append(kwargs["target_relay_id"])
        async with make_session_factory(db_engine)() as other:
            moved = await other.get(Bot, bot.id)
            assert moved is not None
            moved.relay_server_id = third.id
            await other.commit()
        return True

    monkeypatch.setattr(rebind, "catch_up", meanwhile)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "接着说")

    await run(db_engine, t, fake)

    # 接到的是上一个目标，不是现在这个实例：只接一次，这一轮退回文字续接，不再重开。
    assert len(fetched) == 1 and len(fake.requests) == 1
    assert fake.requests[0]["session_id"] != str(sid)
    assert "先问一句" in turn_block(fake.requests[0])
    assert await served_on(db_session, t.id) == third.id


class Pinned(ChatTaskHandler):
    """自己指定 relay 会话、不经 get_or_create 的入口（问卷答案提交就是这样）。"""

    pinned: uuid.UUID

    async def _session_info(self, session, ctx, intake, backend):  # type: ignore[no-untyped-def]
        return sessions.SessionInfo(self.pinned, False, False)


@pytest.mark.parametrize("rebind_after_claim", [True, False])
async def test_entry_that_names_its_own_session_fetches_it_when_rebound_after_it_was_claimed(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    rebind_after_claim: bool,
) -> None:
    bot, old, target, nodes, sid = await talked(db_engine, db_session, monkeypatch, move=False)
    handler = Pinned()
    handler.pinned = sid
    t = await chat_task(db_session, bot, "提交答案")
    original = handler._read_group_cards

    async def then_rebind(ctx, intake):  # type: ignore[no-untyped-def]
        # 这一步在认领、定下实例之后，开流之前。
        if rebind_after_claim:
            await db_session.refresh(bot)
            row = await session_row(db_session, bot)
            row.inherited_from = sid
            await rebound(db_session, bot, old, target, sid)
        await original(ctx, intake)

    monkeypatch.setattr(handler, "_read_group_cards", then_rebind)
    fake = FakeRelay("normal")

    await handler.run(build_ctx(db_engine, t, relay_client_factory=lambda _r: fake.client()))

    assert fake.requests[0]["session_id"] == str(sid)
    # 认领之后被改绑：现查到记号，先接过来。没被改绑：一次都不多查，也不问节点。
    assert nodes.calls == ([STATUS, STATUS] if rebind_after_claim else [])
    if rebind_after_claim:
        assert (await session_row(db_session, bot)).rebound_from is None


async def test_note_is_void_once_a_turn_opened_on_the_session_without_fetching_it(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, target, nodes, sid = await talked(db_engine, db_session, monkeypatch)
    # 还不认识这个记号的旧版本在新实例上开了一轮：现在的实例上已经有更新的原生记录。
    await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "接着说")

    await run(db_engine, t, fake)

    # 记号作废：不连节点、不从上一个实例搬旧记录盖掉它，也不换新会话。
    assert nodes.calls == [] and nodes.imported == []
    assert fake.requests[0]["session_id"] == str(sid)
    assert await served_on(db_session, t.id) == target.id
    row = await session_row(db_session, bot)
    assert row.relay_session_id == sid and row.lineage == []


async def test_turn_running_at_the_rebind_leaves_the_note_and_the_text_fallback(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, target, nodes, sid = await talked(db_engine, db_session, monkeypatch, move=False)
    # 这个会话刚从更早一次切换带过来（首轮附着原对话备用）。
    row = await session_row(db_session, bot)
    row.inherited_from = sid
    await db_session.commit()
    original = ChatTaskHandler._open_turn
    moved: list[bool] = []

    async def rebind_meanwhile(self, ctx, intake, relay, started):  # type: ignore[no-untyped-def]
        pre = await original(self, ctx, intake, relay, started)
        if not moved:
            # 这一轮已经在原实例上开了流，员工被只改绑定到了 node-2。
            moved.append(True)
            await db_session.refresh(bot)
            await rebound(db_session, bot, old, target, sid)
        return pre

    monkeypatch.setattr(ChatTaskHandler, "_open_turn", rebind_meanwhile)
    first = await chat_task(db_session, bot, "第二句")
    await run(db_engine, first, FakeRelay("normal"))

    # 那一轮在原实例上跑完、收尾时清了续接；但它没开新的轮，记号仍然有效。
    assert await served_on(db_session, first.id) == old.id
    row = await session_row(db_session, bot)
    assert sessions.rebound_of(row) == sessions.Rebound(old.id, bot.working_dir)
    assert row.inherited_from is None

    fake = FakeRelay("normal")
    second = await chat_task(db_session, bot, "接着说")
    await run(db_engine, second, fake)

    # 新实例上的第一轮把它接了过来并原生续；续不上时驱动仍有原对话可用。
    assert nodes.calls == [STATUS, STATUS]
    (body,) = fake.requests
    assert body["session_id"] == str(sid)
    assert "先问一句" in body["resume_fallback"]
    assert await served_on(db_session, second.id) == target.id
    assert (await session_row(db_session, bot)).rebound_from is None


async def test_turn_without_a_note_runs_no_extra_query_while_opening(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import event

    from coreman.runtime.worker.chat.opening import OpenStage

    bot, _, _, _, _ = await talked(db_engine, db_session, monkeypatch, move=False)
    counting: list[bool] = []
    statements: list[str] = []

    def count(_conn, _cursor, statement, *_args):  # type: ignore[no-untyped-def]
        if counting:
            statements.append(statement)

    original = ChatTaskHandler._open_turn

    async def measured(self, *args):  # type: ignore[no-untyped-def]
        counting.append(True)
        try:
            return await original(self, *args)
        finally:
            counting.clear()

    monkeypatch.setattr(ChatTaskHandler, "_open_turn", measured)
    event.listen(db_engine.sync_engine, "before_cursor_execute", count)
    try:
        await run(db_engine, await chat_task(db_session, bot, "第二句"), FakeRelay("normal"))
        with_hook = len(statements)
        statements.clear()

        async def untouched(self, session, ctx, intake, info, session_key=None):  # type: ignore[no-untyped-def]
            return info

        monkeypatch.setattr(OpenStage, "_settle_rebound", untouched)
        await run(db_engine, await chat_task(db_session, bot, "第三句"), FakeRelay("normal"))
        without = len(statements)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", count)

    # 会话上没有记号：开流时这一期加的那一步一条语句都不多跑。
    assert with_hook > 0 and with_hook == without


async def test_session_is_detached_when_the_nodes_never_answer_within_the_limit(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from coreman.core.bots import rebind, workspace_transfer

    bot, _, target, nodes, sid = await talked(db_engine, db_session, monkeypatch)
    monkeypatch.setattr(rebind, "CATCH_UP_SECONDS", 0.05)

    async def silent(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        nodes.calls.append(operation)
        await asyncio.Event().wait()

    monkeypatch.setattr(workspace_transfer, "call_agent", silent)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "接着说")

    await asyncio.wait_for(run(db_engine, t, fake), 20)

    # 没挂住：换了新会话、首轮带上原对话，这一轮照常答完。
    (body,) = fake.requests
    assert body["session_id"] != str(sid) and "先问一句" in turn_block(body)
    assert await served_on(db_session, t.id) == target.id


async def test_resend_after_another_rebind_while_the_turn_was_live_falls_back_to_text(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from tests.fakes.runtime_node import add_node_relay

    bot, _, target, nodes, sid = await talked(db_engine, db_session, monkeypatch)
    third = await add_node_relay(db_session, name="node-3")
    await db_session.commit()
    original = ChatTaskHandler._converse
    rejected: list[bool] = []

    async def rejected_once(self, ctx, pre):  # type: ignore[no-untyped-def]
        if rejected:
            return await original(self, ctx, pre)
        rejected.append(True)
        # 这一轮已经接手、在 node-2 上开了流，驱动拒收之前员工又被只改绑定到 node-3。
        await db_session.refresh(bot)
        await rebound(db_session, bot, target, third, sid)
        return SimpleNamespace(live_conflict="not_live")

    monkeypatch.setattr(ChatTaskHandler, "_converse", rejected_once)
    fake = FakeRelay("normal")

    await run(db_engine, await chat_task(db_session, bot, "接着说"), fake)

    # 重发时不再接手（这一轮已经接过一次）：退回文字续接，不续一个旧的原生会话，也不出错。
    assert nodes.calls == [STATUS, STATUS]
    (body,) = fake.requests
    assert body["session_id"] != str(sid)
    assert "先问一句" in turn_block(body) and not body.get("resume_fallback")
    row = await session_row(db_session, bot)
    assert row.relay_session_id != sid and sessions.rebound_of(row) is None


async def test_choosing_the_pending_session_from_the_list_still_brings_it_over(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, target, nodes, sid = await talked(db_engine, db_session, monkeypatch)
    # 本人在会话列表里选了现在这个会话（sessions 命令的序号切换）。
    await sessions.switch_to(
        db_session,
        bot_id=bot.id,
        session_key="zs",
        relay_session_id=sid,
        backend="claude",
        speaker_user_id=None,
    )
    await db_session.commit()
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "接着说")

    await run(db_engine, t, fake)

    # 下一轮照样先接过来，再在新实例上原生续；续不上时驱动有原对话可用。
    assert nodes.calls == [STATUS, STATUS]
    (body,) = fake.requests
    assert body["session_id"] == str(sid) and "先问一句" in body["resume_fallback"]
    assert await served_on(db_session, t.id) == target.id
