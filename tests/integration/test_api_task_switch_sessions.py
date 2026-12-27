"""换运行时搬会话：API 任务的独立会话只搬还没了结的，等人点确认、回答、填凭证的一个都不能落下。"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import update

from coreman.core.api_tasks import service
from coreman.core.bots import workspace_transfer
from coreman.core.bus import tasks
from coreman.core.db.models import (
    ChatLog,
    ChatSession,
    CredentialRequest,
    InteractionState,
    RelayServer,
    Task,
)
from coreman.core.systems_catalog import confirm
from coreman.core.timeutils import utcnow
from tests.integration.test_api_task_clients import _create, _setup


async def _exported(session, bot, monkeypatch) -> set[uuid.UUID]:  # type: ignore[no-untyped-def]
    """搬一次会话，返回向源节点要了哪些（节点的应答是假的，选哪些会话走真实的库）。"""
    source = await session.get(RelayServer, bot.relay_server_id)
    target = RelayServer(
        runtime_node_id=source.runtime_node_id,
        name="r2",
        host="relay-2.test",
        clawrelay_port=81,
        model_provider="claude",
    )
    session.add(target)
    await session.commit()
    asked: list[str] = []

    async def call_agent(_relay, _cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        if operation == "ping":
            return {"session_transfer": 1, "session_mirror": 0}
        if operation == "session-export":
            asked.extend((payload or {}).get("sessions") or [])
            return {"files": []}
        return {"success": True}

    monkeypatch.setattr(workspace_transfer, "call_agent", call_agent)
    await workspace_transfer.copy_sessions(
        session, bot, source, target, "/ws/demo-bot", "/ws/demo-bot", None
    )
    return {uuid.UUID(sid) for sid in asked}


class Sessions:
    """给一个员工造会话，记住哪个 relay 会话是哪种情况。"""

    def __init__(self, session, bot, member, client) -> None:  # type: ignore[no-untyped-def]
        self.session, self.bot, self.member, self.client = session, bot, member, client
        self.names: dict[uuid.UUID, str] = {}

    def remember(self, name: str, session_key: str) -> None:
        sid = uuid.uuid4()
        self.names[sid] = name
        self.session.add(
            ChatSession(
                bot_id=self.bot.id, session_key=session_key, relay_session_id=sid, backend="claude"
            )
        )

    async def start(self, name: str) -> int:
        """发起一条 API 任务（还在排队），返回它那一轮的任务号。"""
        row, _ = await _create(self.session, self.client, prompt=name)
        self.remember(name, service.client_session_key(row.id))
        return int(row.task_id)

    async def done(self, task_id: int, log: str = "success") -> int:
        await tasks.finish(self.session, task_id, status="succeeded")
        self.session.add(
            ChatLog(
                bot_id=self.bot.id,
                bot_key=self.bot.bot_key,
                platform="feishu",
                chat_type="single",
                message_type="text",
                task_id=task_id,
                status=log,
                request_at=utcnow(),
            )
        )
        return task_id

    async def follow_up(self, task_id: int) -> int:
        """同一个会话里的下一轮：点了确认卡、答了问题之后接着跑的那种。"""
        first = await self.session.get(Task, task_id)
        task = await tasks.enqueue(
            self.session,
            tasks.NewTask(bot_id=self.bot.id, kind="chat", session_key=first.session_key),
        )
        assert task is not None
        return task.id

    def card(self, task_id: int, status: str) -> None:
        self.session.add(
            InteractionState(
                bot_id=self.bot.id,
                kind=confirm.KIND,
                scope_key=str(task_id),
                state={"sent": True},
                status=status,
            )
        )

    def form(self, task_id: int, status: str) -> None:
        self.session.add(
            CredentialRequest(
                bot_id=self.bot.id,
                user_id=self.member.id,
                origin_kind="chat",
                origin_task_id=task_id,
                origin_chat_id="p2p-alice",
                origin_chat_type="single",
                status=status,
                expires_at=utcnow() + timedelta(minutes=30),
            )
        )


async def test_only_unsettled_api_sessions_move_to_the_new_runtime(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    bot, member, client = await _setup(db_session)
    seed = Sessions(db_session, bot, member, client)
    seed.remember("private_chat", "p2p-alice")
    # 还没了结的：
    await seed.start("queued")
    for status in ("claimed", "running"):
        await db_session.execute(
            update(Task).where(Task.id == await seed.start(status)).values(status=status)
        )
    await seed.done(await seed.start("asked"), log="ask_user")
    seed.form(await seed.done(await seed.start("form_sent")), "open")
    seed.form(await seed.done(await seed.start("form_filled")), "submitted")
    seed.card(await seed.done(await seed.start("card_sent")), "open")
    # 卡片是前一轮出的，后面又跑过一轮：卡还能点，照样要带。
    earlier = await seed.done(await seed.start("card_from_an_earlier_turn"))
    seed.card(earlier, "open")
    await seed.done(await seed.follow_up(earlier))
    # 已经了结的：
    await seed.done(await seed.start("finished"))
    seed.card(await seed.done(await seed.start("card_answered")), "submitted")
    seed.form(await seed.done(await seed.start("form_lapsed")), "expired")
    await tasks.request_cancel(db_session, await seed.start("cancelled_in_the_queue"), "api_cancel")
    asked = await seed.done(await seed.start("question_answered"), log="ask_user")
    await seed.done(await seed.follow_up(asked))
    await db_session.commit()

    moved = await _exported(db_session, bot, monkeypatch)
    assert {seed.names[sid] for sid in moved} == {
        "private_chat",
        "queued",
        "claimed",
        "running",
        "asked",
        "form_sent",
        "form_filled",
        "card_sent",
        "card_from_an_earlier_turn",
    }
