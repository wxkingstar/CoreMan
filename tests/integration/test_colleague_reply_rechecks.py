"""向同事求助：同事的答复算不算数，以及答复之后接着做的那一轮开跑前的复核。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    HumanCollaboration,
    InboundEvent,
    OutboxItem,
    RelayServer,
    Task,
    User,
    UserIdentity,
)
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import run
from tests.integration.test_human_collaboration import (
    final_text,
    handoff,
    inbound_task,
    register,
    setup,
)

IMAGE = {"type": "image", "ref": {"message_id": "x", "file_key": "img_1", "type": "image"}}
FILE = {
    "type": "file",
    "ref": {"message_id": "x", "file_key": "file_1", "type": "file"},
    "filename": "口径.csv",
}


async def asked(
    engine: AsyncEngine, session: AsyncSession
) -> tuple[Bot, User, User, Task, HumanCollaboration]:
    """提问人在群里问了一句，员工已经在群里 @ 了同事、正等他答复。"""
    bot, origin, helper, _, task = await setup(session)
    row = await register(session, task, origin, helper)
    await handoff(session, engine, task, row)
    await tasks.finish(session, task.id, status="succeeded")
    await session.commit()
    return bot, origin, helper, task, row


async def answer(
    engine: AsyncEngine,
    session: AsyncSession,
    bot: Bot,
    text: str,
    parts: list[dict[str, Any]] | None = None,
) -> str | None:
    """同事引用那条求助回一句：这一轮只收答复、不问模型，返回给同事的回话。"""
    reply = await inbound_task(
        session,
        bot,
        text,
        sender="expert-id",
        chat_type="group",
        chat_id="group",
        parent="om_ask",
        parts=parts,
    )
    relay = FakeRelay("normal")
    await run(engine, reply, relay)
    assert relay.requests == []
    said: str | None = await final_text(session, reply.id)
    return said


async def continuations(session: AsyncSession) -> int:
    """为这次答复排过几轮续接。"""
    return int(
        await session.scalar(
            select(func.count())
            .select_from(Task)
            .where(Task.payload["collaboration_phase"].astext == "human_resume")
        )
        or 0
    )


@pytest.mark.parametrize(
    ("blank", "content"), [([{"type": "text", "text": "  "}], IMAGE), ([], FILE)]
)
async def test_an_empty_reply_keeps_waiting_and_asks_for_content(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    blank: list[dict[str, Any]],
    content: dict[str, Any],
) -> None:
    bot, _, _, _, row = await asked(db_engine, db_session)
    said = await answer(db_engine, db_session, bot, "", parts=blank)
    assert said and "请用文字、图片或文件回复这条求助" in said
    await db_session.refresh(row)
    assert (row.status, row.response, row.answered_at) == ("waiting", None, None)
    assert await continuations(db_session) == 0

    # 补上内容（只发一张图、一个文件也算）之后照常接着做。
    said = await answer(db_engine, db_session, bot, "", parts=[content])
    assert said and "已转交" in said
    await db_session.refresh(row)
    assert row.status == "resuming" and await continuations(db_session) == 1


@pytest.mark.parametrize("status", ["resuming", "answered"])
async def test_answering_twice_does_not_start_another_continuation(
    db_engine: AsyncEngine, db_session: AsyncSession, status: str
) -> None:
    """已经答过（正在续接，或答复收下了在等空档）又回一次：告诉他不用再发，也不当成新的提问。"""
    bot, _, _, _, row = await asked(db_engine, db_session)
    await answer(db_engine, db_session, bot, "口径=在库-锁定")
    await db_session.refresh(row)
    assert row.status == "resuming"
    resume = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    assert resume is not None and resume.id == row.resume_task_id
    row.status = status
    await db_session.commit()

    said = await answer(db_engine, db_session, bot, "再补一句：不含调拨")
    assert said and "无需重复发送" in said
    await db_session.refresh(row)
    assert (row.status, row.response) == (status, "口径=在库-锁定")
    assert await continuations(db_session) == 1
    await db_session.refresh(resume)
    assert resume.cancel_requested_at is None


async def continuation(engine: AsyncEngine, session: AsyncSession) -> tuple[Any, ...]:
    """同事答完了、续接的那一轮已被认领还没跑。"""
    bot, origin, helper, task, row = await asked(engine, session)
    await answer(engine, session, bot, "口径=在库-锁定")
    resume = await tasks.claim(session, lane="normal", instance_id="worker-test")
    await session.commit()
    await session.refresh(row)
    assert resume is not None and resume.id == row.resume_task_id
    return bot, origin, task, row, resume


async def told(session: AsyncSession, row: HumanCollaboration) -> OutboxItem | None:
    """告诉提问人「没能继续」的那条消息。"""
    found: OutboxItem | None = await session.scalar(
        select(OutboxItem).where(
            OutboxItem.dedupe_key == f"human-collaboration:{row.id}:origin:{row.status}"
        )
    )
    return found


@pytest.mark.parametrize(
    ("change", "reason"),
    [("rebound", "发起人身份已变更"), ("not_allowed", "发起人已无权使用此 AI 员工")],
)
async def test_the_continuation_stops_when_the_requester_is_no_longer_the_same(
    db_engine: AsyncEngine, db_session: AsyncSession, change: str, reason: str
) -> None:
    """等答复可能等上一天：发起人的账号改绑给了别人、或不能再用这位员工，续接不能照跑。"""
    bot, _, task, row, resume = await continuation(db_engine, db_session)
    someone = User(login_name="newcomer", display_name="后来的人", source="sync")
    db_session.add(someone)
    await db_session.flush()
    if change == "rebound":
        identity = await db_session.scalar(
            select(UserIdentity).where(UserIdentity.platform_user_id == "asker-id")
        )
        assert identity is not None
        identity.user_id = someone.id
    else:
        db_session.add(BotAllowedUser(bot_id=bot.id, user_id=someone.id))
    await db_session.commit()

    relay = FakeRelay("normal")
    await run(db_engine, resume, relay)
    assert relay.requests == []
    await db_session.refresh(row)
    assert (row.status, row.error) == ("cancelled", reason)
    done = await db_session.get(Task, resume.id, populate_existing=True)
    assert done is not None
    assert (done.status, done.error_code) == ("cancelled", "collaboration_permission_changed")
    notice = await told(db_session, row)
    origin_event = await db_session.get(InboundEvent, task.inbound_event_id)
    assert notice is not None and origin_event is not None
    assert reason in notice.payload["text"]
    assert notice.target == {"chat_id": "group", "message_id": origin_event.platform_msg_id}


@pytest.mark.parametrize("how", ["disabled", "unbound"])
async def test_the_continuation_reports_a_missing_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession, how: str
) -> None:
    """运行时没了：求助就此了结并告诉发起人，不一直停在「续接中」。"""
    bot, _, _, row, resume = await continuation(db_engine, db_session)
    if how == "disabled":
        server = await db_session.get(RelayServer, bot.relay_server_id)
        assert server is not None
        server.is_active = False
    else:
        bot.relay_server_id = None
    await db_session.commit()

    relay = FakeRelay("normal")
    await run(db_engine, resume, relay)
    assert relay.requests == []
    await db_session.refresh(row)
    assert (row.status, row.error) == ("failed", "AI 员工运行时不可用")
    done = await db_session.get(Task, resume.id, populate_existing=True)
    assert done is not None and (done.status, done.error_code) == ("failed", "relay_unavailable")
    notice = await told(db_session, row)
    assert notice is not None and "AI 员工运行时不可用" in notice.payload["text"]


@pytest.mark.parametrize("change", ["closed", "superseded"])
async def test_a_stale_continuation_does_not_run(
    db_engine: AsyncEngine, db_session: AsyncSession, change: str
) -> None:
    """求助已经了结，或续接换成了另一轮：手上这一轮不做，也不去动那条求助。"""
    _, _, _, row, resume = await continuation(db_engine, db_session)
    if change == "closed":
        row.status, row.error = "failed", "续跑任务中断"
    else:
        row.resume_task_id = resume.id + 1000
    await db_session.commit()
    before = (row.status, row.error, row.resume_task_id)

    relay = FakeRelay("normal")
    await run(db_engine, resume, relay)
    assert relay.requests == []
    done = await db_session.get(Task, resume.id, populate_existing=True)
    assert done is not None
    assert (done.status, done.error_code) == ("cancelled", "collaboration_inactive")
    await db_session.refresh(row)
    assert (row.status, row.error, row.resume_task_id) == before
