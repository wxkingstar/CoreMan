"""运行时实例的上报令牌只能写自己那个实例：别的实例、已停用的实例都写不进去。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RelayServer
from tests.fakes.runtime_node import add_node_relay

REPORTS: dict[str, dict[str, Any]] = {
    "rate-limits": {
        "rate_limits": {"five_hour": {"used_percentage": 95, "resets_at": "2026-03-10T10:00:00Z"}}
    },
    "health": {"status": "down"},
}


@pytest.mark.parametrize("report", REPORTS)
async def test_a_report_token_writes_only_its_own_active_instance(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession, report: str
) -> None:
    async def add(name: str) -> tuple[RelayServer, str]:
        token = f"synthetic-token-of-{name}"
        sealed = app.state.cipher.encrypt(token, "relay_servers.agent_token_enc")
        return await add_node_relay(db_session, name=name, agent_token_enc=sealed), token

    (mine, token), (other, _), (retired, old_token) = [
        await add(name) for name in ("mine", "other", "retired")
    ]
    retired.is_active = False
    await db_session.commit()

    async def send(target: RelayServer, bearer: str, **named: str) -> int:
        body = {"server_id": str(target.id), **named, **REPORTS[report]}
        headers = {"Authorization": f"Bearer {bearer}"}
        response = await client.post(f"/api/infra/relay/{report}", json=body, headers=headers)
        return response.status_code

    async def written(row: RelayServer) -> bool:
        await db_session.refresh(row)
        return bool(row.rate_limit_5h_used_pct is not None or row.health_fail_count)

    assert (await send(other, token), await send(retired, old_token)) == (401, 401)
    # 名称对得上也不能顶替令牌；报的名称不是令牌那个实例的，同样不收。
    assert await send(other, token, name="other") == 401
    assert await send(mine, token, name="other") == 401
    assert [await written(row) for row in (mine, other, retired)] == [False, False, False]
    assert await send(mine, token) == 200
    assert [await written(row) for row in (mine, other, retired)] == [True, False, False]
