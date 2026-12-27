"""外部系统登记了却一个接口组都没开：签名再对，也什么都不能用。"""

from __future__ import annotations

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.infra_auth import INFRA_SCOPES
from coreman.core.db.models import ApiClient
from tests.api.conftest import login_as
from tests.api.test_signed_client_scopes import CALLS, _send
from tests.fakes.runtime_node import add_node_relay

NO_SCOPE = "调用方未获授权访问该接口组"


async def test_a_client_with_no_scope_at_all_opens_nothing(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    relay = await add_node_relay(db_session, name="steady")
    sealed = app.state.cipher.encrypt("client-secret", "api_clients.secret_enc")
    row = ApiClient(app_key="intake", name="Intake", secret_enc=sealed, enabled=True, scopes=[])
    db_session.add(row)
    # 访问测试还要管理角色登录：先满足它，拒绝才只可能来自接口组。
    await login_as(client, db_session, role="platform_admin")
    calls = {
        **{entry: body for entry, (_, body) in CALLS.items() if "/tasks/" not in entry},
        "POST /api/infra/relay/rate-limits": {"server_id": str(relay.id), "rate_limits": {}},
        "POST /api/infra/relay/health": {"server_id": str(relay.id), "status": "down"},
    }
    for entry, body in calls.items():
        response = await _send(client, entry, body)
        assert (response.status_code, response.json()["message"]) == (403, NO_SCOPE), entry
    await db_session.refresh(relay)
    assert relay.health_fail_count == 0

    # 同样的请求开了接口组就过得了这一关：上面拒绝的不是签名，也不是请求内容。
    row.scopes = sorted(INFRA_SCOPES)
    await db_session.commit()
    for entry, body in calls.items():
        response = await _send(client, entry, body)
        assert response.status_code != 401 and NO_SCOPE not in response.text, entry
