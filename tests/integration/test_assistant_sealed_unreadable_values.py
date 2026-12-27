"""助理内容解不开时谁该报错、谁该跳过；普通机器人恰好长得像密文的正文原样读回。"""

from __future__ import annotations

import base64
import os
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import keys, sealed
from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import chat_logs
from coreman.core.chat.chat_logs import ChatLogEntry
from coreman.core.crypto import Cipher, DecryptError
from coreman.core.db.models import Bot, ChatLog, Task
from coreman.core.db.session import make_session_factory
from coreman.runtime.scheduler.reaper import close_abandoned_turns
from tests.integration.assistant_helpers import SECRET, raw, seed_assistant, seed_standard
from tests.integration.worker_helpers import MASTER

pytestmark = pytest.mark.usefixtures("assistant_master")
# 以数据密钥密文的前缀开头的普通文字，以及带同名键的普通字典。
LOOKALIKE = "enc:v2:d1:AAAA"
LOOKALIKE_DICT: dict[str, Any] = {"_sealed": LOOKALIKE, "x": 1}
ERROR = f"RuntimeError: 处理「{SECRET}」时出错"


def _use_master(key: bytes) -> None:
    """换主密钥，并清掉本进程缓存的数据密钥与所有者。"""
    sealed.use_master(Cipher(key))
    keys.forget()
    sealed.forget()


def _chat(bot_id: uuid.UUID) -> NewTask:
    return NewTask(
        bot_id=bot_id, kind="chat", payload={"message": {"text": SECRET}}, session_key="oc_1"
    )


async def _ended_task(session: AsyncSession, bot: Bot, error: str) -> int:
    """一条早已失败的任务，它的对话记录还停在进行中。"""
    task = await tasks.enqueue(session, _chat(bot.id))
    assert task is not None
    entry = ChatLogEntry(
        bot_id=bot.id,
        bot_key=bot.bot_key,
        platform="feishu",
        chat_type="single",
        message_type="text",
        status="running",
        request_at=datetime.now(UTC),
        chat_id="oc_1",
        session_key="oc_1",
        task_id=task.id,
    )
    assert await chat_logs.open_turn(session, entry)
    await tasks.finish(
        session, task.id, status="failed", error_code="handler_crashed", error_message=error
    )
    await session.execute(
        text("UPDATE tasks SET finished_at = now() - interval '1 day' WHERE id = :id"),
        {"id": task.id},
    )
    await session.commit()
    return task.id


async def _tamper(session: AsyncSession, task_id: int) -> str:
    """改坏一条任务报错信息的密文（格式合法、认证标签对不上），返回改后的值。"""
    token = str(await raw(session, "SELECT error_message FROM tasks WHERE id = :id", id=task_id))
    prefix, _, body = token.rpartition(":")
    data = bytearray(base64.b64decode(body))
    data[-1] ^= 0x01
    bad = f"{prefix}:{base64.b64encode(bytes(data)).decode()}"
    await session.execute(
        text("UPDATE tasks SET error_message = :v WHERE id = :id"), {"v": bad, "id": task_id}
    )
    await session.commit()
    return bad


async def test_writing_under_a_wrong_master_key_fails_instead_of_losing_content(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """换主密钥时某个进程配错了：写内容当场报错，不把内容换成空标记悄悄存下。"""
    bot, owner = await seed_assistant(db_session)
    await keys.ensure_key(db_session, sealed.master(), owner.id)
    await db_session.commit()
    factory = make_session_factory(db_engine)
    _use_master(os.urandom(32))
    async with factory() as session:
        with pytest.raises(DecryptError):
            await tasks.enqueue(session, _chat(bot.id))
        await session.commit()
    assert await db_session.scalar(select(func.count()).select_from(Task)) == 0
    # 配置改对之后照常写、照常读。
    _use_master(MASTER)
    async with factory() as session:
        task = await tasks.enqueue(session, _chat(bot.id))
        await session.commit()
    assert task is not None
    async with factory() as session:
        got = await tasks.get(session, task.id)
        assert got is not None and got.payload["message"] == {"text": SECRET}


async def test_a_standard_bots_lookalike_content_reads_back_as_written(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await seed_standard(db_session)
    task = Task(
        bot_id=bot.id,
        kind="chat",
        payload=dict(LOOKALIKE_DICT),
        result=dict(LOOKALIKE_DICT),
        error_message=LOOKALIKE,
    )
    db_session.add(task)
    await db_session.commit()
    async with make_session_factory(db_engine)() as session:
        # 整行读。
        got = await session.get(Task, task.id)
        assert got is not None and not sealed.is_locked(got)
        assert (got.payload, got.result, got.error_message) == (
            LOOKALIKE_DICT,
            LOOKALIKE_DICT,
            LOOKALIKE,
        )
        # 只取一列读。
        for column, value in (("payload", LOOKALIKE_DICT), ("error_message", LOOKALIKE)):
            assert await sealed.open_value(session, Task, column, bot.id, value) == value


async def test_a_tampered_column_raises_unless_the_session_tolerates_it(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await seed_assistant(db_session)
    task_id = await _ended_task(db_session, bot, ERROR)
    bad = await _tamper(db_session, task_id)
    factory = make_session_factory(db_engine)
    async with factory() as session:
        with pytest.raises(DecryptError):
            await sealed.open_value(session, Task, "error_message", bot.id, bad)
    async with factory() as session:
        sealed.tolerate_undecryptable(session)
        opened = await sealed.open_value(session, Task, "error_message", bot.id, bad)
        # 读不出来就是空，不把密文当正文交出去。
        assert not opened


async def test_one_unreadable_error_does_not_hold_up_the_other_abandoned_turns(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """看护收尾漏网的对话时只取任务的报错这一列：助理那条解不开，别的照样结掉。"""
    assistant, _ = await seed_assistant(db_session)
    standard = await seed_standard(db_session)
    broken = await _ended_task(db_session, assistant, ERROR)
    healthy = await _ended_task(db_session, standard, LOOKALIKE)
    await _tamper(db_session, broken)
    async with make_session_factory(db_engine)() as session:
        assert await close_abandoned_turns(session, datetime.now(UTC)) == 2
        await session.commit()
    for task_id, message in ((broken, None), (healthy, LOOKALIKE)):
        row = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task_id))
        assert row is not None and (row.status, row.error_code) == ("error", "handler_crashed")
        assert row.error_message == message
