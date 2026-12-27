"""接口调用方、技能来源、环境预设、模型价格：两位管理员改同一条，只有一个能成，另一个要先刷新。

这四个保存接口读的时候不锁行，两个请求都读到旧版本之后，只能靠写入时的版本号分出先后。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.errors import VERSION_CONFLICT
from tests.api.conftest import login_as

PRICE = {
    "provider": "claude",
    "model": "claude-demo-1",
    "effective_from": "2026-01-01",
    "output_usd": "10",
    "cache_read_usd": "0",
    "cache_write_usd": "0",
}


@dataclass(frozen=True)
class Config:
    table: str
    url: str
    field: str
    body: dict[str, Any]
    values: tuple[str, str, str]
    # 创建走另一个接口的写在这里；其余的首次保存也是 PUT，版本号填 0。
    create: str | None = None
    created: dict[str, Any] | None = None


CONFIGS = [
    Config(
        table="api_clients",
        url="/api/admin/api-clients/demo-client",
        field="name",
        body={"scopes": []},
        values=("原来的", "甲改的", "乙改的"),
        create="/api/admin/api-clients",
        created={"app_key": "demo-client"},
    ),
    Config(
        table="skill_sources",
        url="/api/admin/skill-sources/{id}",
        field="label",
        body={"key": "demo"},
        values=("原来的", "甲改的", "乙改的"),
        create="/api/admin/skill-sources",
    ),
    Config(
        table="env_presets",
        url="/api/admin/env-presets/demo",
        field="label",
        body={"group_key": "demo", "vars": {}},
        values=("原来的", "甲改的", "乙改的"),
    ),
    Config(
        table="model_prices",
        url="/api/admin/model-prices",
        field="input_usd",
        body=PRICE,
        values=("1.0000", "2.0000", "3.0000"),
    ),
]


@pytest.fixture(params=CONFIGS, ids=lambda config: config.table)
async def config(
    request: pytest.FixtureRequest, client: httpx.AsyncClient, db_session: AsyncSession
) -> Config:
    """已经建好、停在版本 1 的一条配置；当前登录的是平台管理员。"""
    await login_as(client, db_session, role="platform_admin")
    found: Config = request.param
    first = {**found.body, found.field: found.values[0]}
    if found.create:
        response = await client.post(found.create, json={**first, **(found.created or {})})
    else:
        response = await client.put(found.url, json=first, headers={"If-Match": "0"})
    assert response.is_success, response.text
    data = response.json()["data"]
    assert data["version"] == 1
    if "{id}" in found.url:
        return Config(found.table, found.url.format(**data), found.field, found.body, found.values)
    return found


async def _save(client: httpx.AsyncClient, config: Config, value: str) -> httpx.Response:
    return await client.put(
        config.url, json={**config.body, config.field: value}, headers={"If-Match": "1"}
    )


async def _stored(engine: AsyncEngine, config: Config) -> tuple[str, int]:
    async with engine.connect() as conn:
        row = (
            await conn.execute(text(f"SELECT {config.field}::text, version FROM {config.table}"))
        ).one()
    return row[0], row[1]


async def test_only_one_of_two_simultaneous_saves_wins(
    client: httpx.AsyncClient, db_engine: AsyncEngine, config: Config
) -> None:
    _, mine, theirs = config.values
    watcher = await db_engine.connect()
    await watcher.execution_options(isolation_level="AUTOCOMMIT")
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    saves: list[asyncio.Task[httpx.Response]] = []
    try:
        async with asyncio.timeout(10), db_engine.connect() as holder:
            # 先占住这一行：两个请求都读完、比对过版本号，停在写入那一步，再一起放行。
            await holder.execute(text(f"SELECT 1 FROM {config.table} FOR UPDATE"))
            saves = [asyncio.create_task(_save(client, config, v)) for v in (mine, theirs)]
            while await watcher.scalar(waiting) < 2:
                assert not any(save.done() for save in saves), "没有等到写入就返回了"
                await asyncio.sleep(0.01)
            await holder.rollback()
            responses = await asyncio.gather(*saves)
    finally:
        for save in saves:
            save.cancel()
        await watcher.close()
    assert sorted(r.status_code for r in responses) == [200, 409]
    won = 0 if responses[0].status_code == 200 else 1
    assert responses[1 - won].json()["code"] == VERSION_CONFLICT
    assert await _stored(db_engine, config) == ((mine, theirs)[won], 2)


async def test_saving_from_an_outdated_page_is_refused(
    client: httpx.AsyncClient, db_engine: AsyncEngine, config: Config
) -> None:
    _, mine, theirs = config.values
    assert (await _save(client, config, mine)).status_code == 200
    late = await _save(client, config, theirs)
    assert (late.status_code, late.json()["code"]) == (409, VERSION_CONFLICT)
    assert await _stored(db_engine, config) == (mine, 2)
