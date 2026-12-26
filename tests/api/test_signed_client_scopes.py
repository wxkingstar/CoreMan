"""外部系统的签名调用按接口组放行：签名正确、只开了别的组，一律拒绝，也不能留下任何效果。

每个接口都用同一个请求发两次：先开它自己以外的全部组，再换成只开它自己的组。第二次过得了接口组
检查，才说明第一次的 403 是缺接口组，而不是签名或请求本身不对。
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.infra_auth import INFRA_SCOPES
from coreman.api.routers import infra_system_test
from coreman.core.auth.signatures import sign_request
from coreman.core.db.models import (
    ApiClient,
    ApiTask,
    ApiTaskUpload,
    BusinessSystem,
    OutboxItem,
    PlatformApp,
    Task,
    UserIdentity,
)
from tests.api.conftest import login_as
from tests.api.test_api_task_clients_api import _setup

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
# 接口 → 它要求的接口组；`{task}` 换成这个调用方先前发起的一个任务。
CALLS: dict[str, tuple[str, dict[str, Any]]] = {
    "POST /api/infra/notify/user": ("notify", {"user_login": "u-alice", "content": "提醒"}),
    "POST /api/infra/push": ("push", {"bot_key": "sales_bot", "chat_id": "g", "content": "通知"}),
    "GET /api/infra/relay/servers": ("relay", {}),
    "GET /api/robot/clawrelay-servers": ("relay", {}),
    "GET /api/infra/tasks/run": ("tasks", {}),
    "POST /api/infra/tasks/run/cancel": ("tasks", {}),
    "POST /api/infra/tasks/uploads": (
        "tasks",
        {"user": "alice", "sha256": hashlib.sha256(PNG).hexdigest()},
    ),
    "GET /api/infra/tasks/run/{task}": ("tasks", {"user": "alice"}),
    "POST /api/infra/tasks/run/{task}/cancel": ("tasks", {"user": "alice"}),
    "POST /api/infra/systems/test-access": ("systems", {"system_key": "demo"}),
}


async def _send(client: httpx.AsyncClient, entry: str, params: dict[str, Any]) -> httpx.Response:
    method, path = entry.split(" ")
    ts = str(int(time.time()))
    headers = {
        "X-App-Key": "intake",
        "X-Timestamp": ts,
        "X-Signature": sign_request(method, path, params, ts, "intake", "client-secret"),
    }
    if method == "GET":
        return await client.get(path, params=params, headers=headers)
    if path.endswith("/uploads"):
        files = {"file": ("shot.png", PNG, "image/png")}
        return await client.post(path, data=params, files=files, headers=headers)
    return await client.post(path, json=params, headers=headers)


async def _effects(session: AsyncSession) -> dict[str, list[Any]]:
    """这些接口能留下的东西：待发消息、上传的图片，以及任务有没有被要求取消。"""
    return {
        "outbox": list(await session.scalars(select(OutboxItem.kind).order_by(OutboxItem.id))),
        "uploads": list(await session.scalars(select(ApiTaskUpload.sha256))),
        "tasks": list(await session.scalars(select(Task.status))),
    }


@pytest.fixture
async def caller(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[ApiClient, str, list[httpx.Request]]:
    """一个已发起过一个任务的调用方、任务编号，以及业务系统收到的请求。"""
    await _setup(client, db_session)
    body = {"user": "alice", "bot_key": "sales_bot", "prompt": "识别截图"}
    created = await client.post("/api/infra/tasks/run", json=body)
    assert created.status_code == 202, created.text
    client.auth = None  # 后面自己签名：上传接口的签名不覆盖文件，公用的签名器不会签表单
    row = await db_session.get_one(ApiClient, "intake")
    alice = (await db_session.scalars(select(ApiTask.user_id))).one()
    db_session.add_all(
        [
            UserIdentity(user_id=alice, platform="wecom", platform_user_id="alice"),
            PlatformApp(
                platform="wecom",
                name="Notify",
                capabilities=["notify"],
                corp_id="ww1",
                app_id="1000001",
                secret_enc="unused",
            ),
            BusinessSystem(key="demo", name="Demo", base_url="https://example.test/"),
        ]
    )
    # 访问测试除了接口组还要管理角色登录：先满足它，拒绝才只可能来自接口组。
    await login_as(client, db_session, role="platform_admin")
    seen: list[httpx.Request] = []

    def target(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"Location": "/login"})

    monkeypatch.setattr(
        infra_system_test,
        "make_http",
        lambda url: httpx.AsyncClient(transport=httpx.MockTransport(target)),
    )
    return row, created.json()["data"]["id"], seen


@pytest.mark.parametrize("entry", CALLS)
async def test_a_client_without_the_scope_is_refused(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    caller: tuple[ApiClient, str, list[httpx.Request]],
    entry: str,
) -> None:
    row, task_id, seen = caller
    scope, params = CALLS[entry]
    target = entry.replace("{task}", task_id)
    row.scopes = sorted(INFRA_SCOPES - {scope})
    await db_session.commit()
    before = await _effects(db_session)
    refused = await _send(client, target, params)
    assert refused.status_code == 403, refused.text
    assert refused.json()["message"] == "调用方未获授权访问该接口组"
    assert await _effects(db_session) == before and not seen

    row.scopes = [scope]
    await db_session.commit()
    allowed = await _send(client, target, params)
    assert allowed.status_code in (200, 201), allowed.text


@pytest.mark.parametrize("role", ["member", "team_lead"])
async def test_signed_access_test_still_needs_a_manager_signed_in(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    caller: tuple[ApiClient, str, list[httpx.Request]],
    role: str,
) -> None:
    row, _, seen = caller
    row.scopes = ["systems"]
    await db_session.commit()
    await login_as(client, db_session, role=role)
    entry = "POST /api/infra/systems/test-access"
    assert (await _send(client, entry, CALLS[entry][1])).status_code == 403
    assert not seen
