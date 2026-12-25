"""Real DB tests for discovery authorization and durable loop guards."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from coreman.core.bus import tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import BotAllowedUser, BotCollaboration
from tests.integration.credential_helpers import resume_task
from tests.integration.test_bot_collaboration import setup
from tests.integration.test_chat_handler import chat_task


async def fresh(session):
    a, b, actor, route, old, row = await setup(session)
    row.status = "completed"
    await tasks.finish(session, old.id, status="succeeded")
    b.description = "日本仓 库存查询 可用数量"
    task = await chat_task(
        session, a, "查询库存", sender="human-id", chat_type="group", chat_id="group"
    )
    await session.commit()
    return a, b, actor, route, task


async def call(session, task, actor, name, args, *, here=True):
    """`here`: what Feishu answers when asked whether each peer is in the group."""
    from coreman.core.chat.collaboration_tools import invoke

    presence = AsyncMock(side_effect=here) if callable(here) else AsyncMock(return_value=here)
    with (
        patch("coreman.core.chat.collaboration_setup.in_chat", new=presence),
        patch("coreman.core.chat.collaboration_setup.check_current_group", new_callable=AsyncMock),
        patch("coreman.core.chat.collaboration_setup.available", new=AsyncMock(return_value=True)),
        patch("coreman.core.chat.collaboration_setup.begin_runtime", new_callable=AsyncMock),
    ):
        result = await invoke(
            session,
            task_id=task.id,
            actor=str(actor.id),
            name=name,
            arguments=args,
            cipher=Cipher(b"t" * 32),
        )
    await session.commit()
    return result


async def test_discover_detail_and_handoff_without_catalog_in_prompt(db_session):
    a, b, actor, route, task = await fresh(db_session)
    result = await call(db_session, task, actor, "search_collaborators", {"query": "库存"})
    assert result["items"][0]["id"] == b.bot_key
    assert "description" not in result["items"][0]
    detail = await call(db_session, task, actor, "get_collaborator", {"id": b.bot_key})
    assert "日本仓" in detail["description"]
    args = {"collaborator_id": b.bot_key, "question": "可用库存?", "context": "只读核对"}
    first = await call(db_session, task, actor, "request_collaboration", args)
    second = await call(db_session, task, actor, "request_collaboration", args)
    assert first["collaboration_id"] == second["collaboration_id"]
    await db_session.refresh(task)
    assert task.payload["collaboration_handoff"] is True
    rows = list(
        await db_session.scalars(
            select(BotCollaboration).where(BotCollaboration.source_task_id == task.id)
        )
    )
    assert len(rows) == 1


async def test_revocation_hides_peer_and_blocks_cached_detail(db_session):
    a, b, actor, route, task = await fresh(db_session)
    assert (await call(db_session, task, actor, "search_collaborators", {}))["items"]
    db_session.add(BotAllowedUser(bot_id=b.id, user_id=a.created_by))
    await db_session.commit()
    assert (await call(db_session, task, actor, "search_collaborators", {}))["items"] == []
    detail = await call(db_session, task, actor, "get_collaborator", {"id": b.bot_key})
    assert detail["error"]


async def test_peers_outside_the_group_or_closed_to_help_are_hidden(db_session):
    a, b, actor, route, task = await fresh(db_session)
    assert (await call(db_session, task, actor, "search_collaborators", {}, here=False))[
        "items"
    ] == []
    detail = await call(db_session, task, actor, "get_collaborator", {"id": b.bot_key}, here=False)
    assert detail["error"] == "peer not in current group"
    b.accept_bot_help = False
    await db_session.commit()
    assert (await call(db_session, task, actor, "search_collaborators", {}))["items"] == []
    args = {"collaborator_id": b.bot_key, "question": "可用库存?"}
    result = await call(db_session, task, actor, "request_collaboration", args)
    assert result["error"] == "peer does not accept help requests"


async def test_unverifiable_presence_is_reported_not_listed(db_session):
    a, b, actor, route, task = await fresh(db_session)

    async def denied(*_args, **_kwargs):
        raise ValueError("无法确认「B」是否在当前群：应用缺少群成员查询权限")

    result = await call(db_session, task, actor, "search_collaborators", {}, here=denied)
    assert result["items"] == []
    assert "群成员查询权限" in result["unverified"][0]


async def test_repeat_search_cancels_instead_of_unbounded_retry(db_session):
    a, b, actor, route, task = await fresh(db_session)
    for _ in range(2):
        assert (await call(db_session, task, actor, "search_collaborators", {}))["items"]
    result = await call(db_session, task, actor, "search_collaborators", {})
    assert result["error"] == "collaboration_budget_exhausted"
    await db_session.refresh(task)
    assert task.cancel_reason == "collaboration_budget_exhausted"
    assert task.cancel_requested_at is not None


async def test_overlong_context_gets_field_feedback_and_retry(db_session):
    a, b, actor, route, task = await fresh(db_session)
    args = {"collaborator_id": b.bot_key, "question": "可用库存?", "context": "背景" * 1501}
    bad = await call(db_session, task, actor, "request_collaboration", args)
    assert bad["stop"] is False
    assert "context 最多 3000 字符，实际 3002" in bad["error"]
    await db_session.refresh(task)
    assert "collaboration_attempt_error" not in task.payload
    args["context"] = "只读核对"
    ok = await call(db_session, task, actor, "request_collaboration", args)
    assert ok["collaboration_id"]


async def test_combined_length_is_retryable(db_session):
    a, b, actor, route, task = await fresh(db_session)
    args = {"collaborator_id": b.bot_key, "question": "问" * 3500, "context": "景" * 800}
    bad = await call(db_session, task, actor, "request_collaboration", args)
    assert bad["stop"] is False and "合计最多 4000" in bad["error"]
    args["question"] = "可用库存?"
    assert (await call(db_session, task, actor, "request_collaboration", args))["collaboration_id"]


async def test_distinct_bad_calls_share_failure_budget(db_session):
    a, b, actor, route, task = await fresh(db_session)
    for n in range(3):
        result = await call(db_session, task, actor, "get_collaborator", {"id": f"missing-{n}"})
    assert result["error"] == "collaboration_budget_exhausted"
    await db_session.refresh(task)
    assert task.cancel_requested_at is not None


@pytest.mark.parametrize("phase", ["helper", "resume"])
async def test_no_discovery_or_delegation_from_descendant(db_session, phase):
    a, b, actor, route, task = await fresh(db_session)
    task.payload = {"collaboration_id": "present", "collaboration_phase": phase}
    await db_session.commit()
    with pytest.raises(ValueError, match="cannot delegate"):
        await call(db_session, task, actor, "search_collaborators", {})


async def test_credential_resume_turn_keeps_collaboration_available(db_session):
    from coreman.core.chat.collaboration_tools import task_scope

    a, b, actor, route, task = await fresh(db_session)
    resume = await resume_task(db_session, task, actor)
    scoped, source = await task_scope(db_session, resume.id, str(actor.id))
    assert scoped.id == resume.id
    # 来源是提问那一轮的原始人类消息，授权按它核对。
    assert source is not None and source.id == task.inbound_event_id
    found = await call(db_session, resume, actor, "search_collaborators", {"query": "库存"})
    assert found["items"][0]["id"] == b.bot_key
    args = {"collaborator_id": b.bot_key, "question": "可用库存?"}
    result = await call(db_session, resume, actor, "request_collaboration", args)
    assert result["stop"] is True and result["status"] in ("requested", "waiting_identity")
    row = await db_session.scalar(
        select(BotCollaboration).where(BotCollaboration.source_task_id == resume.id)
    )
    assert row is not None and row.source_session_key == task.session_key


@pytest.mark.parametrize(
    "key", ["collaboration_id", "collaboration_phase", "human_collaboration_id"]
)
async def test_credential_resume_cannot_delegate_from_a_collaboration_turn(db_session, key):
    from coreman.core.chat.collaboration_tools import task_scope

    a, b, actor, route, task = await fresh(db_session)
    resume = await resume_task(db_session, task, actor)
    resume.payload = {**resume.payload, key: "present"}
    await db_session.commit()
    with pytest.raises(ValueError, match="cannot delegate"):
        await task_scope(db_session, resume.id, str(actor.id))


async def test_credential_resume_actor_must_match_the_original_speaker(db_session):
    from coreman.core.chat.collaboration_tools import task_scope

    a, b, actor, route, task = await fresh(db_session)
    resume = await resume_task(db_session, task, actor)
    with pytest.raises(ValueError, match="capability actor mismatch"):
        await task_scope(db_session, resume.id, "00000000-0000-4000-8000-000000000001")


async def test_parallel_calls_cannot_reset_or_overspend_budget(db_session, db_engine):
    a, b, actor, route, task = await fresh(db_session)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)

    async def run(n):
        async with factory() as session:
            try:
                return await call(session, task, actor, "search_collaborators", {"query": str(n)})
            except ValueError:
                return {}

    # call() 每次进出同一组 patch；并发时进出交错，最后一个退出的会把别人的替身当成「原函数」
    # 留在模块上，污染同一进程里之后的测试。外面先包一层，交错只发生在这一层之内。
    with (
        patch("coreman.core.chat.collaboration_setup.in_chat", new=AsyncMock(return_value=True)),
        patch("coreman.core.chat.collaboration_setup.check_current_group", new_callable=AsyncMock),
        patch("coreman.core.chat.collaboration_setup.available", new=AsyncMock(return_value=True)),
        patch("coreman.core.chat.collaboration_setup.begin_runtime", new_callable=AsyncMock),
    ):
        results = await asyncio.gather(*(run(n) for n in range(15)))
    assert sum("items" in result for result in results) == 12
    await db_session.refresh(task)
    assert task.cancel_requested_at is not None
    assert task.payload["collaboration_budget"]["calls"] == 13


async def test_worker_stops_model_after_registered_handoff(db_session, db_engine):
    from tests.fakes.fake_relay import FakeRelay
    from tests.integration.test_chat_handler import run

    a, b, actor, route, task = await fresh(db_session)
    fake = FakeRelay("normal", first_byte_delay=4)
    running = asyncio.create_task(run(db_engine, task, fake))
    try:
        for _ in range(100):
            if fake.requests:
                break
            await asyncio.sleep(0.02)
        assert fake.requests
        await call(
            db_session,
            task,
            actor,
            "request_collaboration",
            {"collaborator_id": b.bot_key, "question": "库存?"},
        )
        await asyncio.wait_for(running, 3)
    finally:
        if not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
    assert fake.aborted == 1
    row = await db_session.scalar(
        select(BotCollaboration).where(BotCollaboration.source_task_id == task.id)
    )
    assert row.status == "waiting_helper"
    await db_session.refresh(task)
    assert task.status == "succeeded"


async def test_worker_tool_loop_is_cut_off(db_session, db_engine, monkeypatch):
    from tests.fakes.fake_relay import DONE, FINISH, SCENARIOS, FakeRelay, _text, _tool
    from tests.integration.test_chat_handler import run, stream_of

    a, b, actor, route, task = await fresh(db_session)
    # 本轮已经调用过协作工具：之后的工具循环要封顶。
    task.payload = {**task.payload, "collaboration_budget": {"calls": 1, "seen": {}}}
    await db_session.commit()
    monkeypatch.setitem(
        SCENARIOS,
        "loop",
        lambda: (
            [_text("第一步已完成")] + [_tool("Bash", f"t{n}") for n in range(100)] + [FINISH, DONE]
        ),
    )
    fake = FakeRelay("loop")
    await run(db_engine, task, fake)
    await db_session.refresh(task)
    assert task.status == "cancelled"
    assert task.error_code == "collaboration_budget_exhausted"
    assert fake.aborted == 1
    stream = await stream_of(db_session, task.id)
    assert "第一步已完成" in (stream.final_text or "")


async def test_long_turn_with_peers_mounted_is_not_capped(db_session, db_engine, monkeypatch):
    """群里有别的 AI 员工、但本轮没调用协作工具：写代码这类长任务不能被 64 次封顶截停。"""
    from tests.fakes.fake_relay import DONE, FINISH, SCENARIOS, FakeRelay, _text, _tool
    from tests.integration.test_chat_handler import run

    a, b, actor, route, task = await fresh(db_session)
    monkeypatch.setitem(
        SCENARIOS,
        "long",
        lambda: [_tool("Bash", f"t{n}") for n in range(100)] + [_text("做完了"), FINISH, DONE],
    )
    fake = FakeRelay("long")
    await run(db_engine, task, fake)
    await db_session.refresh(task)
    assert task.status == "succeeded"
    assert fake.aborted == 0


async def test_search_pages_and_detail_size_are_bounded(db_session):
    from coreman.core.db.models import Bot, BotCollaborationRoute

    a, b, actor, route, task = await fresh(db_session)
    b.description = "库存" * 3000
    for n in range(11):
        peer = Bot(
            bot_key=f"peer-{n:02}",
            platform="feishu",
            name=f"P{n}",
            created_by=a.created_by,
            relay_server_id=a.relay_server_id,
            model=a.model,
            working_dir="/helper",
            description="库存",
            credentials_enc=a.credentials_enc,
            env_vars_enc=a.env_vars_enc,
        )
        db_session.add(peer)
        await db_session.flush()
        db_session.add(
            BotCollaborationRoute(
                source_bot_id=a.id,
                target_bot_id=peer.id,
                chat_id="group",
                tenant_key="tenant",
                source_open_id="oa",
                target_open_id=f"ob{n}",
                source_union_id="ua",
                target_union_id=f"ub{n}",
                enabled=True,
            )
        )
    await db_session.commit()
    page = await call(db_session, task, actor, "search_collaborators", {"query": "库存"})
    assert len(page["items"]) == 5
    assert all(len(item["summary"]) <= 160 for item in page["items"])
    second = await call(
        db_session,
        task,
        actor,
        "search_collaborators",
        {"query": "库存", "cursor": page["next_cursor"]},
    )
    assert len(second["items"]) == 5
    assert not ({item["id"] for item in page["items"]} & {item["id"] for item in second["items"]})
    detail = await call(db_session, task, actor, "get_collaborator", {"id": b.bot_key})
    assert len(detail["description"]) == 4000


async def test_cancellation_at_finalization_cannot_become_success(
    db_session, db_engine, monkeypatch
):
    from coreman.runtime.worker.chat_handler import ChatTaskHandler
    from tests.fakes.fake_relay import FakeRelay
    from tests.integration.test_chat_handler import run

    a, b, actor, route, task = await fresh(db_session)
    original = ChatTaskHandler._converse

    async def cancel_on_completion(self, ctx, pre):
        outcome = await original(self, ctx, pre)
        async with ctx.session_factory() as session:
            await tasks.request_cancel(session, task.id, "collaboration_budget_exhausted")
            await session.commit()
        return outcome

    monkeypatch.setattr(ChatTaskHandler, "_converse", cancel_on_completion)
    await run(db_engine, task, FakeRelay("normal"))
    await db_session.refresh(task)
    assert task.status == "cancelled"
    assert task.error_code == "collaboration_budget_exhausted"


async def test_helper_loop_stops_without_resuming_source(db_session, db_engine, monkeypatch):
    from datetime import UTC, datetime

    from coreman.core.chat import bot_collaboration as service
    from coreman.core.db.models import OutboxItem
    from tests.fakes.fake_relay import DONE, FINISH, SCENARIOS, FakeRelay, _tool
    from tests.integration.test_bot_collaboration import receipt
    from tests.integration.test_chat_handler import run

    a, b, actor, route, source, row = await setup(db_session)
    await tasks.finish(db_session, source.id, status="succeeded")
    await service.send_message(db_session, row, route)
    item = await db_session.get(OutboxItem, row.request_outbox_id)
    item.payload = {**item.payload, "_feishu_message_id": "request"}
    item.status = "sent"
    await receipt(db_session, b, mid="request", union="ua")
    await db_session.flush()
    await service.tick(db_session, datetime.now(UTC))
    await db_session.commit()
    helper = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert helper.id == row.helper_task_id
    monkeypatch.setitem(
        SCENARIOS,
        "helper-loop",
        lambda: [_tool("mcp__database__query", f"t{n}") for n in range(100)] + [FINISH, DONE],
    )
    fake = FakeRelay("helper-loop")
    await run(db_engine, helper, fake)
    await db_session.refresh(row)
    assert row.status == "failed"
    assert row.resume_task_id is None
    assert fake.aborted == 1
    await db_session.refresh(helper)
    assert helper.status == "cancelled"


async def test_registered_handoff_survives_eof_before_poll(db_session, db_engine, monkeypatch):
    from coreman.runtime.worker.chat.models import Outcome
    from coreman.runtime.worker.chat_handler import ChatTaskHandler
    from tests.fakes.fake_relay import FakeRelay
    from tests.integration.test_chat_handler import run

    a, b, actor, route, task = await fresh(db_session)

    async def disconnect_after_registration(self, ctx, pre):
        async with ctx.session_factory() as session:
            await call(
                session,
                task,
                actor,
                "request_collaboration",
                {"collaborator_id": b.bot_key, "question": "库存?"},
            )
        return Outcome(error=ConnectionError("EOF before handoff polling"))

    monkeypatch.setattr(ChatTaskHandler, "_converse", disconnect_after_registration)
    await run(db_engine, task, FakeRelay("normal"))
    row = await db_session.scalar(
        select(BotCollaboration).where(BotCollaboration.source_task_id == task.id)
    )
    assert row.status == "waiting_helper"
    await db_session.refresh(task)
    assert task.status == "succeeded"


async def test_handoff_sized_context_is_accepted(db_session):
    # 交接类求助常带 PR、分支、测试链接与验收结论，约 1.6k 字的背景应能直接登记。
    a, b, actor, route, task = await fresh(db_session)
    args = {"collaborator_id": b.bot_key, "question": "请审核上线安排", "context": "背景" * 815}
    assert (await call(db_session, task, actor, "request_collaboration", args))["collaboration_id"]
