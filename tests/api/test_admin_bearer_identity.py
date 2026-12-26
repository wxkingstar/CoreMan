"""管理接口带了 Bearer 就只按它认人：拿别处用的令牌来，浏览器里登录着的管理员也不能替它作数。"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Setting
from tests.api.conftest import login_as
from tests.api.route_access_helpers import build_world

pytestmark = pytest.mark.usefixtures("assistant_master")
URL = "/api/admin/alert-settings"


@pytest.mark.parametrize("kind", ["token", "node", "relay"])
async def test_other_tokens_are_refused_even_beside_an_admin_login(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    tmp_path: Path,
    kind: str,
) -> None:
    app.state.settings = app.state.settings.model_copy(
        update={"object_storage_root": str(tmp_path / "objects")}
    )
    world = await build_world(app, db_session)
    await login_as(client, db_session, role="platform_admin")
    assert (await client.get(URL)).status_code == 200
    auth = world.headers[kind]  # 连同真的节点编号
    read = await client.get(URL, headers=auth)
    assert read.status_code == 401 and "data" not in read.json()
    # 带 Bearer 的写请求不查跨站校验：要是回落到登录的人，别的网站就能借他的登录改设置。
    client.headers.pop("X-CSRF-Token", None)
    write = await client.put(URL, json={"channels": []}, headers={**auth, "If-Match": '"0"'})
    assert write.status_code == 401, write.text
    assert await db_session.get(Setting, "alert_channels") is None
