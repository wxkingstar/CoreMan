"""审批等了几个小时才有结论：续接前重新核对发起人、运行时、公告与会话；回复按来源平台的方式送出。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import sessions
from coreman.core.cloud_proxy import resume
from coreman.core.db.models import (
    Announcement,
    Bot,
    BotAllowedUser,
    ChatSession,
    InboundEvent,
    OutboxItem,
    RelayServer,
    Task,
    User,
)
from coreman.core.db.models.cloud_proxy import CloudPendingApproval
from coreman.runtime.worker.approval_resume import ApprovalResumeHandler
from coreman.runtime.worker.commands import do_reset
from coreman.runtime.worker.context import TaskContext
from tests.fakes.fake_relay import FakeRelay
from tests.integration.credential_helpers import DEMO_RELAY_SESSION, owner, seed_chat_session
from tests.integration.test_chat_handler import stream_of
from tests.integration.worker_helpers import build_ctx, user_input

NOTICE = "approval:apv-1:resume-skipped"


async def approved(session: AsyncSession, platform: str = "wecom") -> tuple[Bot, User, Task]:
    """发起人提交的审批已被批准，续接任务已认领；返回员工、发起人与续接任务。"""
    bot, user, origin, _ = await owner(session, platform=platform)
    await seed_chat_session(session, bot, origin)
    row = CloudPendingApproval(
        external_id="cm-1-aa",
        task_id=origin.id,
        bot_id=bot.id,
        user_id=user.id,
        session_key=origin.session_key,
        origin_event_id=origin.inbound_event_id,
        origin_relay_session_id=str(DEMO_RELAY_SESSION),
        product="slb",
        action="AddAccessControlListEntry",
        request_hash="h",
        status="approved",
        approval_id="apv-1",
    )
    session.add(row)
    await tasks.finish(session, origin.id, status="succeeded")
    await session.flush()
    assert await resume.start(session, row) is not None
    await session.commit()
    claimed = await tasks.claim(session, lane="normal", instance_id="worker-test")
    await session.commit()
    assert claimed is not None and claimed.kind == resume.RESUME_KIND
    return bot, user, claimed


async def run(
    engine: AsyncEngine,
    session: AsyncSession,
    claimed: Task,
    handler: ApprovalResumeHandler | None = None,
) -> tuple[Task, FakeRelay]:
    relay = FakeRelay("normal")
    ctx = build_ctx(engine, claimed, relay_client_factory=lambda _r: relay.client())
    await (handler or ApprovalResumeHandler()).run(ctx)
    await ctx.chat_logs.drain(5)
    done = await session.get(Task, claimed.id, populate_existing=True)
    assert done is not None
    return done, relay


async def notices(session: AsyncSession) -> list[OutboxItem]:
    return list(await session.scalars(select(OutboxItem).where(OutboxItem.dedupe_key == NOTICE)))


async def allow(session: AsyncSession, bot: Bot, login: str) -> None:
    """把一位同事加进可用名单：名单非空之后，不在里面的人就用不了这个员工。"""
    other = User(login_name=login, display_name="同事", source="sync")
    session.add(other)
    await session.flush()
    session.add(BotAllowedUser(bot_id=bot.id, user_id=other.id))


# ---- 发起人、运行时、公告 ---------------------------------------------------------


@pytest.mark.parametrize("change", ["disabled", "removed_from_the_allowlist"])
async def test_an_approval_is_not_resumed_as_someone_who_lost_access(
    db_engine: AsyncEngine, db_session: AsyncSession, change: str
) -> None:
    bot, user, claimed = await approved(db_session)
    if change == "disabled":
        user.status = "disabled"
    else:
        await allow(db_session, bot, "colleague")
    await db_session.commit()
    done, relay = await run(db_engine, db_session, claimed)
    assert (done.status, done.error_code) == ("cancelled", "approval_owner_changed")
    assert relay.requests == []


async def test_an_approval_is_resumed_while_its_owner_is_still_on_the_allowlist(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, user, claimed = await approved(db_session)
    await allow(db_session, bot, "colleague")
    db_session.add(BotAllowedUser(bot_id=bot.id, user_id=user.id))
    await db_session.commit()
    done, relay = await run(db_engine, db_session, claimed)
    assert done.status == "succeeded"
    assert "Tower 审批 apv-1" in user_input(relay.requests[0])


async def test_the_allowlist_of_another_bot_does_not_block_the_resume(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """名单按员工算：别的员工设了名单，与这个人人可用的员工无关。"""
    bot, _, claimed = await approved(db_session)
    other = Bot(
        bot_key="other_bot",
        platform="wecom",
        name="别的员工",
        created_by=bot.created_by,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir="/data/skills/other_bot",
        credentials_enc=bot.credentials_enc,
    )
    db_session.add(other)
    await db_session.flush()
    await allow(db_session, other, "colleague")
    await db_session.commit()
    done, relay = await run(db_engine, db_session, claimed)
    assert done.status == "succeeded" and len(relay.requests) == 1


async def test_an_approval_is_not_resumed_on_a_disabled_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, claimed = await approved(db_session)
    relay_row = await db_session.get(RelayServer, bot.relay_server_id)
    assert relay_row is not None
    relay_row.is_active = False
    await db_session.commit()
    done, relay = await run(db_engine, db_session, claimed)
    assert (done.status, done.error_code) == ("failed", "relay_unavailable")
    assert relay.requests == []


@pytest.mark.parametrize("scope", ["global", "relay", "bot"])
async def test_an_approval_is_not_resumed_during_maintenance(
    db_engine: AsyncEngine, db_session: AsyncSession, scope: str
) -> None:
    bot, _, claimed = await approved(db_session)
    target = {"relay": {"relay_server_id": bot.relay_server_id}, "bot": {"bot_id": bot.id}}
    db_session.add(Announcement(scope=scope, content="维护中", **target.get(scope, {})))
    await db_session.commit()
    done, relay = await run(db_engine, db_session, claimed)
    assert (done.status, done.error_code) == ("cancelled", "approval_resume_announced")
    assert relay.requests == []


# ---- 回复送到哪里 ----------------------------------------------------------------


async def test_a_resume_on_feishu_streams_into_the_origin_conversation(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    _, _, claimed = await approved(db_session, "feishu")
    origin = await db_session.get(InboundEvent, claimed.inbound_event_id)
    assert origin is not None
    done, relay = await run(db_engine, db_session, claimed)
    assert done.status == "succeeded" and len(relay.requests) == 1
    # 飞书网关只给 stream 的流画流式卡片；回复上下文就是提交审批的那条消息的。
    stream = await stream_of(db_session, claimed.id)
    assert stream.delivery_mode == "stream" and stream.is_complete
    assert stream.reply_context["req_id"] == origin.reply_context["req_id"]
    # 没有另外主动推一条：终稿只由那张卡片给出。
    sent = await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert list(sent) == []


async def test_a_resume_on_wecom_is_pushed_because_the_reply_window_is_gone(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    _, _, claimed = await approved(db_session, "wecom")
    done, _ = await run(db_engine, db_session, claimed)
    assert done.status == "succeeded"
    stream = await stream_of(db_session, claimed.id)
    assert stream.delivery_mode == "proactive"
    assert "req_id" not in stream.reply_context
    assert stream.reply_context["chat_id"] == claimed.session_key
    [sent] = await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert sent.target["chat_id"] == claimed.session_key


# ---- 会话变了 --------------------------------------------------------------------


async def assert_not_resumed_elsewhere(
    session: AsyncSession, claimed: Task, done: Task, relay: FakeRelay
) -> None:
    """按取消收尾、模型没被调用，发起人收到一条说明；会话映射没有被顺手换成空会话。"""
    assert (done.status, done.error_code) == ("cancelled", "approval_resume_session_changed")
    assert relay.requests == []
    [notice] = await notices(session)
    assert notice.kind == "send" and notice.target == {"chat_id": claimed.session_key}
    assert "已批准，但对话已经变化，没有自动继续" in notice.payload["markdown"]


@pytest.mark.parametrize("change", ["backend_changed", "idle_too_long"])
async def test_a_resume_never_opens_a_replacement_session(
    db_engine: AsyncEngine, db_session: AsyncSession, change: str
) -> None:
    """会话行还指着原来那个，但一开轮就会换新会话：那里没有提交审批时的上下文。"""
    bot, _, claimed = await approved(db_session)
    if change == "backend_changed":
        relay_row = await db_session.get(RelayServer, bot.relay_server_id)
        assert relay_row is not None
        relay_row.model_provider = "codex"
    else:
        row = await db_session.get(ChatSession, (bot.id, claimed.session_key))
        assert row is not None
        row.last_active_at = datetime.now(UTC) - timedelta(days=365)
    await db_session.commit()
    done, relay = await run(db_engine, db_session, claimed)
    await assert_not_resumed_elsewhere(db_session, claimed, done, relay)
    kept = await db_session.get(ChatSession, (bot.id, claimed.session_key), populate_existing=True)
    assert kept is not None and kept.relay_session_id == DEMO_RELAY_SESSION


class _ChangedBeforeOpen(ApprovalResumeHandler):
    """让变化恰好落在续接核对过之后、开轮拿 bot 行锁之前。"""

    def __init__(self, change: Any) -> None:
        super().__init__()
        self._change = change

    async def _wait_superseded(self, ctx: TaskContext, bot_id: uuid.UUID, session_key: str) -> bool:
        ready = await super()._wait_superseded(ctx, bot_id, session_key)
        async with ctx.session_factory() as session:
            await self._change(session, ctx, bot_id, session_key)
            await session.commit()
        return ready


async def test_a_session_replaced_after_the_check_is_not_resumed(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, claimed = await approved(db_session)

    async def replaced(
        session: AsyncSession, _ctx: TaskContext, bot_id: uuid.UUID, session_key: str
    ) -> None:
        await sessions.renew(
            session, bot_id=bot_id, session_key=session_key, backend="claude", speaker_user_id=None
        )

    done, relay = await run(db_engine, db_session, claimed, _ChangedBeforeOpen(replaced))
    await assert_not_resumed_elsewhere(db_session, claimed, done, relay)


async def test_a_session_cleared_after_the_check_is_not_recreated(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, claimed = await approved(db_session)

    async def cleared(
        session: AsyncSession, _ctx: TaskContext, bot_id: uuid.UUID, _key: str
    ) -> None:
        await session.execute(delete(ChatSession).where(ChatSession.bot_id == bot_id))

    done, relay = await run(db_engine, db_session, claimed, _ChangedBeforeOpen(cleared))
    await assert_not_resumed_elsewhere(db_session, claimed, done, relay)
    assert await db_session.scalar(select(ChatSession).where(ChatSession.bot_id == bot.id)) is None


class _ResetWhileOpening(ApprovalResumeHandler):
    """用户的 /reset 恰好在开轮事务核对过取消标记之后提交。"""

    async def _session_info(
        self, session: AsyncSession, ctx: TaskContext, intake: Any, backend: str
    ) -> sessions.SessionInfo:
        async with ctx.session_factory() as other:
            await do_reset(other, ctx, intake.bot.id, intake.session_key)
            await other.commit()
        return await super()._session_info(session, ctx, intake, backend)


async def test_a_session_the_user_reset_meanwhile_is_dropped_quietly(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """会话是用户自己清的：他知道对话变了，不再发「对话已经变化」。"""
    _, _, claimed = await approved(db_session)
    done, relay = await run(db_engine, db_session, claimed, _ResetWhileOpening())
    assert done.cancel_reason == "user_reset"
    assert (done.status, done.error_code) == ("cancelled", "approval_resume_session_changed")
    assert relay.requests == [] and await notices(db_session) == []
