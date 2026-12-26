"""库拒绝写入时的报错文字：不带被拒那一行的内容，约束名等排障信息照留。"""

from __future__ import annotations

import io

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from coreman.core.db.models import Bot, User
from coreman.core.db.session import make_session_factory
from coreman.core.logging import configure_logging, get_logger

CONTENT = "只有当事人能看的系统提示词"


async def test_rejected_row_is_not_copied_into_the_log(db_engine: AsyncEngine) -> None:
    out = io.StringIO()
    async with make_session_factory(db_engine)() as session:
        owner = User(login_name="demo", display_name="demo")
        session.add(owner)
        await session.flush()
        session.add(
            Bot(
                bot_key="demo-bot",
                platform="feishu",
                name="demo-bot",
                created_by=owner.id,
                model="m",
                working_dir="/d",
                credentials_enc="",
                system_prompt=CONTENT,
                group_role="unknown",  # 约束不认的取值：像迁移里漏了一个新状态
            )
        )
        with pytest.raises(IntegrityError) as caught:
            await session.flush()
    configure_logging("worker", "demo", stream=out)
    try:
        raise caught.value
    except IntegrityError:
        get_logger("demo").exception("task_handler_crashed")
    assert CONTENT not in out.getvalue()
    # 任务与对话记录里存的失败说明就是 str(exc)。
    assert CONTENT not in str(caught.value)
    assert "group_role" in str(caught.value) and "CheckViolationError" in str(caught.value)


@pytest.mark.parametrize("deferred", [False, True])
async def test_any_engine_drops_the_detail(database_url: str, deferred: bool) -> None:
    """不经 make_engine 建的引擎、提交时才检查的约束也一样。"""
    engine = create_async_engine(database_url, hide_parameters=True)
    try:
        async with engine.connect() as conn:
            rule = " UNIQUE DEFERRABLE INITIALLY DEFERRED" if deferred else ", n int NOT NULL"
            await conn.execute(text(f"CREATE TEMP TABLE demo (body text{rule})"))
            insert = text("INSERT INTO demo (body) VALUES (:body)")
            with pytest.raises(IntegrityError) as caught:
                await conn.execute(insert, {"body": CONTENT})
                await conn.execute(insert, {"body": CONTENT})
                await conn.commit()
        assert CONTENT not in str(caught.value) and CONTENT not in str(caught.value.orig)
        cause = caught.value.orig.__cause__ if caught.value.orig else None
        assert isinstance(cause, asyncpg.PostgresError) and CONTENT not in str(cause)
        assert cause.sqlstate == ("23505" if deferred else "23502")
    finally:
        await engine.dispose()
