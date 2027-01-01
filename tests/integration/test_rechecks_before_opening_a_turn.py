"""收下消息之后、开轮之前再看一眼：员工停用、协作撤回、触发消息撤回，以及顺手存群文件。"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, tasks
from coreman.core.chat import dispatch
from coreman.core.config import get_settings, reset_settings_cache
from coreman.core.db.models import (
    Bot,
    BotCollaboration,
    ChatSession,
    HumanCollaboration,
    InboundEvent,
    RelayServer,
    Task,
    TaskStream,
    WorkTask,
    WorkTaskAttachment,
    WorkTaskMessage,
)
from coreman.core.object_store import LocalObjectStore, object_store
from coreman.core.work_tasks import attachments, sources
from coreman.runtime.worker.chat.models import Intake
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from coreman.runtime.worker.context import TaskContext
from tests.fakes.fake_relay import FakeRelay
from tests.integration import test_bot_collaboration as bot_help
from tests.integration import test_colleague_reply_rechecks as colleague
from tests.integration import test_work_task_sources as work_sources
from tests.integration.test_chat_handler import chat_task
from tests.integration.test_group_dispatch import dispatcher_bot
from tests.integration.test_group_observe import (
    CHAT,
    FakeDecider,
    quiet_down,
    run_observe,
    say,
    tasks_of,
)
from tests.integration.worker_helpers import build_ctx, seed_bot

Change = Callable[[], Awaitable[None]]


class ChangedMeanwhile(ChatTaskHandler):
    """消息已经收下、还没开轮的那一刻，别处改了一笔并提交。"""

    def __init__(self, change: Change) -> None:
        super().__init__()
        self._change = change

    async def _prepare_handoff(self, ctx: TaskContext, intake: Intake) -> None:
        await self._change()
        await super()._prepare_handoff(ctx, intake)


async def not_dispatched(
    engine: AsyncEngine, session: AsyncSession, task: Task, change: Change, reason: str
) -> None:
    """这一轮没派出去：没请求模型，也没留下会话与回复流。"""
    relay = FakeRelay("normal")
    ctx = build_ctx(engine, task, relay_client_factory=lambda _r: relay.client())
    before = set(await session.scalars(select(ChatSession.relay_session_id)))
    with pytest.raises(ValueError, match=reason):
        await ChangedMeanwhile(change).run(ctx)
    assert relay.requests == []
    assert set(await session.scalars(select(ChatSession.relay_session_id))) == before
    assert await session.scalar(select(TaskStream).where(TaskStream.task_id == task.id)) is None


@pytest.mark.parametrize("what", ["bot_disabled", "relay_disabled", "relay_unbound"])
async def test_an_employee_switched_off_after_intake_is_not_dispatched(
    db_engine: AsyncEngine, db_session: AsyncSession, what: str
) -> None:
    bot, relay_row, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "你好")

    async def change() -> None:
        if what == "bot_disabled":
            bot.enabled = False
        elif what == "relay_disabled":
            (await db_session.get_one(RelayServer, relay_row.id)).is_active = False
        else:
            bot.relay_server_id = None
        await db_session.commit()

    await not_dispatched(
        db_engine, db_session, task, change, "bot_or_relay_changed_before_dispatch"
    )


async def _collaboration_turn(session: AsyncSession, phase: str) -> tuple[BotCollaboration, Task]:
    """协作里的一轮：被求助的员工去答，或答复回来后请求方接着做。"""
    asker, helper, _, _, source, row = await bot_help.setup(session)
    helping = phase == "helper"
    row.status = "helper_running" if helping else "resuming"
    row.response = None if helping else "库存 73"
    task = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=helper.id if helping else asker.id,
            kind="chat",
            inbound_event_id=source.inbound_event_id,
            session_key=f"collaboration:{row.id}" if helping else "group",
            payload={"collaboration_id": str(row.id), "collaboration_phase": phase},
        ),
    )
    assert task is not None
    if helping:
        row.helper_task_id = task.id
    else:
        row.resume_task_id = task.id
    source.status, task.status = "succeeded", "running"
    await session.commit()
    return row, task


@pytest.mark.parametrize("phase", ["helper", "resume"])
@pytest.mark.parametrize("what", ["withdrawn", "expired"])
async def test_a_bot_collaboration_ended_after_intake_is_not_dispatched(
    db_engine: AsyncEngine, db_session: AsyncSession, phase: str, what: str
) -> None:
    row, task = await _collaboration_turn(db_session, phase)

    async def change() -> None:
        if what == "withdrawn":
            row.status = "cancelled"
        else:
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db_session.commit()

    await not_dispatched(
        db_engine, db_session, task, change, "collaboration cancelled before dispatch"
    )


@pytest.mark.parametrize("what", ["withdrawn", "replaced"])
async def test_a_colleague_answer_withdrawn_after_intake_is_not_dispatched(
    db_engine: AsyncEngine, db_session: AsyncSession, what: str
) -> None:
    _, _, _, row, resume = await colleague.continuation(db_engine, db_session)

    async def change() -> None:
        found = await db_session.get_one(HumanCollaboration, row.id)
        if what == "withdrawn":
            found.status = "cancelled"
        else:
            found.resume_task_id = resume.id + 1000
        await db_session.commit()

    await not_dispatched(
        db_engine, db_session, resume, change, "collaboration cancelled before dispatch"
    )


# ---- 触发这一轮的群消息被撤回 --------------------------------------------


async def claimed(session: AsyncSession) -> Task:
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    await session.commit()
    task = await tasks.claim(session, lane="normal", instance_id="worker-test")
    await session.commit()
    assert task is not None
    return task


async def run_turn(engine: AsyncEngine, session: AsyncSession, task: Task) -> tuple[Task, Any]:
    relay = FakeRelay("normal")
    ctx = build_ctx(engine, task, relay_client_factory=lambda _r: relay.client())
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    return await session.get_one(Task, task.id, populate_existing=True), relay


async def _work_turn(session: AsyncSession) -> tuple[WorkTask, InboundEvent, Bot, Task]:
    """群里交代的一件事，执行员工接到的那一轮已被认领、还没跑。"""
    row, origin, worker = await work_sources._setup(session, datetime.now(UTC))
    assert await sources.hand_back(session, row, origin.id, "接着查")
    await session.commit()
    task = await claimed(session)
    assert task.bot_id == worker.id and task.session_key == f"work:{row.code}"
    return row, origin, worker, task


def asked_with(relay: FakeRelay) -> str:
    """交给模型的全部内容。"""
    (body,) = relay.requests
    return json.dumps(body["messages"], ensure_ascii=False)


def _still_there(monkeypatch: pytest.MonkeyPatch, *, updated: bool = False) -> None:
    """飞书上读得到触发这一轮的那条消息。"""
    text = "查一下上上周退货率" if updated else "查一下上周退货率"
    work_sources._feishu_returns(
        monkeypatch,
        {
            "msg_type": "text",
            "updated": updated,
            "create_time": "1796275015304",
            "update_time": "1796275075304" if updated else "1796275015304",
            "body": {"content": json.dumps({"text": text})},
        },
    )


async def test_a_recalled_request_is_not_worked_on(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    row, _, _, task = await _work_turn(db_session)
    work_sources._feishu_returns(monkeypatch, {"deleted": True})
    done, relay = await run_turn(db_engine, db_session, task)
    assert relay.requests == [] and done.status == "cancelled"
    assert await db_session.scalar(select(TaskStream).where(TaskStream.task_id == task.id)) is None
    await db_session.refresh(row)
    # 事情先停下，等发起人重发或表态。
    assert row.status == "waiting" and row.waiting_on["by"] == sources.RECALL_KIND


async def test_someone_elses_edit_is_not_followed_as_the_principal(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """代表人锁定、这一轮以代表人的身份做，挂着的消息是别人发的又改过：不叫员工照改后的做。"""
    row, origin, _, task = await _work_turn(db_session)
    row.principal_pinned = True
    origin.sender_platform_user_id = "u2"
    await db_session.commit()
    _still_there(monkeypatch, updated=True)
    done, relay = await run_turn(db_engine, db_session, task)
    assert done.status == "succeeded"
    assert "上上周" not in asked_with(relay) and "这一轮不要做" in asked_with(relay)


async def test_an_edit_already_handled_is_not_brought_up_again(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """以前改过、已经按改后的处理过：之后别人那一轮不说「改后的不要做」。"""
    row, origin, _, task = await _work_turn(db_session)
    origin.sender_platform_user_id = "u2"
    _still_there(monkeypatch, updated=True)
    await sources.remember(db_session, row, origin)
    mark = await db_session.scalar(select(WorkTaskMessage))
    mark.content = "查一下上上周退货率"
    await db_session.commit()
    _, relay = await run_turn(db_engine, db_session, task)
    assert "平台已经处理" in asked_with(relay) and "这一轮不要做" not in asked_with(relay)


async def test_the_turn_for_an_edit_is_told_to_follow_it(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """就是为改后的内容排的那一轮：照改后的做，不说已经处理过。"""
    row, origin, _, task = await _work_turn(db_session)
    _still_there(monkeypatch, updated=True)
    await sources.remember(db_session, row, origin)
    mark = await db_session.scalar(select(WorkTaskMessage))
    mark.content = "查一下上上周退货率"
    await db_session.commit()
    _, relay = await run_turn(db_engine, db_session, task)
    assert "以改后的这版为准" in asked_with(relay) and "不用重做" not in asked_with(relay)


@pytest.mark.parametrize("edited", [False, True])
async def test_a_request_that_is_still_there_is_worked_on(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, edited: bool
) -> None:
    """消息还在（没动过，或只是改了几个字）：照常做完，事情不停下来。"""
    row, _, _, task = await _work_turn(db_session)
    _still_there(monkeypatch, updated=edited)
    done, relay = await run_turn(db_engine, db_session, task)
    assert done.status == "succeeded" and len(relay.requests) == 1
    await db_session.refresh(row)
    assert row.status == "done"


async def test_a_dispatch_round_goes_on_when_only_its_latest_message_is_recalled(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """调度员一次看一批消息：只撤回了最新那条，这一轮照常进行，其余的还得有人安排。"""
    bot = await dispatcher_bot(db_session, "on")

    async def nobody(*_args: Any) -> tuple[list[Any], list[Any]]:
        return [], []

    async def several(*_args: Any) -> int:
        return 3

    monkeypatch.setattr(dispatch, "employees", nobody)
    monkeypatch.setattr(dispatch, "human_count", several)
    await say(db_session, bot, "om_stock", "谁帮我查一下库存")
    await say(db_session, bot, "om_last", "再把上周退货率也查一下")
    await quiet_down(db_session, bot)
    latest = (await tasks_of(db_session, bot, "group_observe"))[-1]
    await run_observe(db_engine, db_session, latest, FakeDecider(0.9))
    turn = await claimed(db_session)
    assert turn.payload["origin"] == "dispatch"

    work_sources._feishu_returns(monkeypatch, {"message_id": "om_last", "deleted": True})
    done, relay = await run_turn(db_engine, db_session, turn)
    assert done.status == "succeeded"
    assert "谁帮我查一下库存" in asked_with(relay)


# ---- 群里发给任务的文件 --------------------------------------------------


@pytest.mark.usefixtures("runtime_settings")
async def test_files_sent_for_a_task_are_kept_before_the_turn(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """发起人先发文件、再说要做什么：开工前文件存成任务附件，之后换谁接手、过几天都取得到。"""
    monkeypatch.setenv("OBJECT_STORAGE_ROOT", str(tmp_path))
    reset_settings_cache()
    row, origin, _, task = await _work_turn(db_session)
    db_session.add(
        InboundEvent(
            bot_id=origin.bot_id,
            platform="feishu",
            platform_msg_id="om_file",
            kind="message",
            chat_type="group",
            chat_id=CHAT,
            sender_platform_user_id="u1",
            sender_open_id="ou_u1",
            payload={
                "parts": [
                    {
                        "type": "file",
                        "ref": {"message_id": "om_file", "file_key": "fk_1", "type": "file"},
                        "filename": "退货明细.csv",
                    }
                ]
            },
            reply_context={"chat_id": CHAT, "message_id": "om_file"},
            received_at=origin.received_at - timedelta(minutes=1),
        )
    )
    await db_session.commit()

    async def download(bot: Bot, cipher: Any, item: Any) -> tuple[bytes, str, str | None]:
        assert (bot.id, item.message_id, item.file_key) == (origin.bot_id, "om_file", "fk_1")
        return b"sku,qty\n", "text/csv", item.filename

    monkeypatch.setattr(attachments, "_download", download)
    _still_there(monkeypatch)
    done, relay = await run_turn(db_engine, db_session, task)
    assert done.status == "succeeded"
    (kept,) = await db_session.scalars(select(WorkTaskAttachment))
    assert (kept.work_task_id, kept.filename, kept.message_id) == (
        row.id,
        "退货明细.csv",
        "om_file",
    )
    store = object_store(get_settings())
    assert isinstance(store, LocalObjectStore)
    assert store.path(kept.object_id).read_bytes() == b"sku,qty\n"
    # 这一轮就看得到：告诉员工这件事有哪些附件、怎么取。
    assert "这件事的附件：退货明细.csv" in asked_with(relay)
