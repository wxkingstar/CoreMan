"""接续摘要用例的公共件：假的摘要模型、给会话补几轮对话记录、把会话换到另一种底座。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat import sessions
from coreman.core.db.models import Bot, ChatLog, ChatSession

# 一份合格的摘要：六个小节标题都在。
SUMMARY = "\n".join(
    [
        "## 当前目标\n把发布说明写完",
        "## 已完成\n整理了上周合并的改动",
        "## 进行中\n正在写 docs/release.md 的升级步骤",
        "## 下一步\n补上迁移说明后请用户确认",
        "## 关键决定与约定\n张三要求用中文、不写内部系统名",
        "## 提到的文件\n- docs/release.md：发布说明",
    ]
)

THREE_TURNS = [
    ("帮我写发布说明", "好的，我先看看上周的改动"),
    ("重点写升级步骤", "明白，升级步骤单独成节"),
    ("记得用中文", "已经改成中文"),
]


@pytest.fixture(autouse=True)
def fresh_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    """「接口刚出过问题，暂时不问」是进程里的状态：每条用例从没出过问题开始。

    用到接续摘要的用例文件都要导入它（autouse，导入即生效），免得被前面文件里失败过的用例
    暂停住。"""
    from coreman.core.chat import handoff

    monkeypatch.setattr(handoff, "_paused_until", 0.0)


class StubSummarizer:
    """假的摘要模型：记下收到的对话记录；可以让它报错、返回别的内容或一直不回。"""

    def __init__(
        self,
        reply: str | None = SUMMARY,
        *,
        error: Exception | None = None,
        hang: bool = False,
    ) -> None:
        self.reply, self.error, self.hang = reply, error, hang
        self.transcripts: list[str] = []

    async def summarize(self, transcript: str) -> str | None:
        self.transcripts.append(transcript)
        if self.hang:
            # 永远不回：调用方不设时限的话，用例会卡在这里（由用例外面的时限判失败）。
            await asyncio.Event().wait()
        if self.error is not None:
            raise self.error
        return self.reply


async def add_turns(
    session: AsyncSession,
    bot: Bot,
    session_key: str,
    relay_session_id: uuid.UUID,
    turns: list[tuple[str, str]],
    *,
    start: datetime | None = None,
    **values: Any,
) -> list[ChatLog]:
    """给会话补几轮已结束的对话记录（问、答），一秒一轮，从 `start` 起（默认一分钟前）。"""
    start = start or datetime.now(UTC) - timedelta(minutes=1)
    rows = []
    for index, (question, answer) in enumerate(turns):
        fields: dict[str, Any] = {
            "bot_id": bot.id,
            "bot_key": bot.bot_key,
            "platform": bot.platform,
            "chat_type": "single",
            "session_key": session_key,
            "relay_session_id": relay_session_id,
            "user_name": "张三",
            "message_type": "text",
            "status": "success",
            "request_at": start + timedelta(seconds=index),
            "message_content": question,
            "response_content": answer,
            **values,
        }
        rows.append(ChatLog(**fields))
    session.add_all(rows)
    await session.flush()
    return rows


async def moved_to(
    session: AsyncSession, bot: Bot, session_key: str, backend: str
) -> tuple[uuid.UUID, uuid.UUID]:
    """像一次换运行时那样把这位员工的会话换到 `backend`（原生会话都没带过去），提交。
    返回这个会话键（换之前的 relay 会话，换之后的 relay 会话）。"""
    before = await session.get(ChatSession, (bot.id, session_key), populate_existing=True)
    assert before is not None
    old = before.relay_session_id
    await sessions.carry_over(session, bot.id, backend=backend, keep=set())
    await session.commit()
    after = await session.get(ChatSession, (bot.id, session_key), populate_existing=True)
    assert after is not None and after.relay_session_id != old
    return old, after.relay_session_id
