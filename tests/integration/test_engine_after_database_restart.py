"""数据库重启之后，池里留着的旧连接已经断了：下一次用库要直接成功，不能先失败几次。"""

from __future__ import annotations

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from coreman.core.db.session import make_engine
from tests.fakes.db_proxy import database_proxy


async def test_the_first_use_after_a_database_restart_works(migrated_database: str) -> None:
    async with database_proxy(migrated_database) as proxy:
        engine = make_engine(proxy.url)
        try:

            async def backend(conn: AsyncConnection) -> int:
                return int(await conn.scalar(text("SELECT pg_backend_pid()")) or 0)

            # 池里放进两条用过的连接。
            async with engine.connect() as one, engine.connect() as two:
                before = {await backend(one), await backend(two)}
            assert len(before) == 2
            await proxy.cut()
            await proxy.restore()
            async with asyncio.timeout(10), engine.connect() as one, engine.connect() as two:
                after = {await backend(one), await backend(two)}
            assert len(after) == 2 and not before & after
        finally:
            await engine.dispose()
