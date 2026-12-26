"""对话记录：按成员编号筛选，以及按员工统计时哪些结局算「出错」。"""

import uuid
from datetime import UTC, datetime

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, ChatLog
from tests.api.conftest import login_as
from tests.api.test_chat_logs import _seed

LIST = "/api/admin/chat-logs"
STATS = "/api/admin/chat-logs/stats"


def _log(bot: Bot, status: str, **fields: object) -> ChatLog:
    return ChatLog(
        bot_id=bot.id,
        bot_key=bot.bot_key,
        platform="wecom",
        chat_type="single",
        chat_id="c",
        session_key="c",
        message_type="text",
        message_content="问题",
        status=status,
        request_at=datetime.now(UTC),
        **fields,
    )


async def test_every_failed_ending_counts_as_an_error_of_the_employee(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """超时、失败也是出错：只数 error 的话，天天超时的员工看起来很健康。"""
    mine, theirs, _ = await _seed(db_session)
    db_session.add_all(
        [_log(mine, status) for status in ("timeout", "timeout", "failed", "running", "ask_user")]
    )
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")

    stats = (await client.get(STATS)).json()["data"]
    counted = {b["bot_id"]: (b["total"], b["success"], b["error"]) for b in stats["by_bot"]}
    # 原有 success、error 各一条；被人停下、在等人回答、还在跑的都不算出错。
    assert counted[str(mine.id)] == (7, 1, 4)
    assert counted[str(theirs.id)] == (2, 1, 0)


async def test_a_member_id_finds_only_that_members_records(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    mine, theirs, creator = await _seed(db_session)
    # 有人把编号形状的字符串当登录名用：照登录名也要找得到。
    odd_login = str(uuid.uuid4())
    db_session.add(_log(mine, "success", user_id=theirs.created_by, user_login=odd_login))
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")

    async def found(value: str) -> list[tuple[str, str | None]]:
        listed = (await client.get(LIST, params={"user": value})).json()["data"]
        stats = (await client.get(STATS, params={"user": value})).json()["data"]
        assert stats["total"] == listed["total"] == len(listed["items"])
        return sorted((row["bot_key"], row["user_login"]) for row in listed["items"])

    assert await found(str(creator.id)) == [("mine", "creator"), ("theirs", "creator")]
    assert await found(odd_login) == [("mine", odd_login)]
    assert await found(str(uuid.uuid4())) == []
