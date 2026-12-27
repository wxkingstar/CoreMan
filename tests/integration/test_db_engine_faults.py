"""各进程自己建的数据库引擎：断掉的旧连接借出前自动换新，出错的文字里不带 SQL 参数。"""

from __future__ import annotations

import asyncio
import multiprocessing
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from coreman.core.db.session import make_engine
from coreman.core.runtime_nodes import transport
from coreman.runtime.gateway_feishu import app_child, child

Engines = dict[str, AsyncEngine]


async def _bot_child_engines(monkeypatch: pytest.MonkeyPatch) -> list[AsyncEngine]:
    """普通员工的飞书子进程：引擎建在入口里，跑一遍真的入口，员工不存在时它建完就退出。"""
    made: list[AsyncEngine] = []

    def capture(url: str, **kwargs: Any) -> AsyncEngine:
        made.append(create_async_engine(url, **kwargs))
        return made[-1]

    monkeypatch.setattr(child, "create_async_engine", capture)
    monkeypatch.setattr(child, "configure_logging", lambda **_: None)
    monkeypatch.setattr(multiprocessing, "parent_process", multiprocessing.current_process)
    await child.run_child(uuid.uuid4(), "instance", 1)
    return made


@pytest.fixture
async def engines(
    migrated_database: str, runtime_settings: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Engines]:
    transport.configure(None)
    bot_pool, bot_guard = await _bot_child_engines(monkeypatch)
    app_pool, app_guard, _ = app_child.open_database(migrated_database)
    found = {
        "platform": make_engine(migrated_database),
        "runtime_transport": transport.session_factory().kw["bind"],
        "feishu_bot": bot_pool,
        "feishu_bot_guard": bot_guard,
        "feishu_app": app_pool,
        "feishu_app_guard": app_guard,
    }
    try:
        yield found
    finally:
        for engine in found.values():
            await engine.dispose()
        transport._fallback.pop(asyncio.get_running_loop(), None)


async def _disconnect(url: str, pid: int) -> None:
    """像数据库重启那样从服务端断开这条连接，等到它真的没了。"""
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
            for _ in range(200):
                alive = text("SELECT count(*) FROM pg_stat_activity WHERE pid = :pid")
                if not await conn.scalar(alive, {"pid": pid}):
                    return
                await asyncio.sleep(0.01)
        raise AssertionError("连接没有断开")
    finally:
        await admin.dispose()


@pytest.mark.parametrize("owner", ["platform", "runtime_transport", "feishu_bot", "feishu_app"])
async def test_connection_dropped_while_idle_is_replaced_before_use(
    engines: Engines, migrated_database: str, owner: str
) -> None:
    """数据库重启后池里留着断掉的旧连接：下一次借出要直接能用，不能先失败一次。"""
    engine = engines[owner]
    async with engine.connect() as conn:
        before = await conn.scalar(text("SELECT pg_backend_pid()"))
    await _disconnect(migrated_database, before)
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT pg_backend_pid()")) != before


@pytest.mark.parametrize(
    "owner",
    [
        "platform",
        "runtime_transport",
        "feishu_bot",
        "feishu_bot_guard",
        "feishu_app",
        "feishu_app_guard",
    ],
)
async def test_failed_statement_does_not_spell_out_its_parameters(
    engines: Engines, owner: str
) -> None:
    """异常文字会进日志，参数里有对话原文、系统提示词和密文。"""
    with pytest.raises(DBAPIError) as caught:
        async with engines[owner].connect() as conn:
            await conn.execute(
                text("SELECT CAST(:content AS text), 1 / CAST(:zero AS integer)"),
                {"content": "只有当事人能看的对话", "zero": 0},
            )
    assert "division by zero" in str(caught.value)
    assert "只有当事人能看的对话" not in str(caught.value)
    assert "只有当事人能看的对话" not in repr(caught.value)
