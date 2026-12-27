"""The catalog while a business system is in trouble: permissions already known keep filtering, and
an unreachable system keeps its last description."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import BusinessSystem, SystemCatalog
from coreman.core.systems_catalog import context
from tests.api import test_systems_catalog as catalog
from tests.api import test_systems_catalog_member as members
from tests.api.conftest import login_as
from tests.api.test_systems_catalog import bearer, call, turn
from tests.fakes.business_system import BASE_URL, SPEC_URL, FakeBusinessSystem

fake = catalog.fake
fresh_caches = members.fresh_caches

READER = ["stock:doc:read"]
CANCEL = {"system": "stock", "operation_id": "cancelDocument"}


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    clock = [time.time()]
    monkeypatch.setattr(context.time, "time", lambda: clock[0])
    return clock


def lookups(fake: FakeBusinessSystem) -> int:
    return sum(1 for r in fake.requests if r.url.path == "/api/stock/me")


def refuse(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


# ---- 权限接口出错 --------------------------------------------------------------------------


def lookup_down(fake: FakeBusinessSystem, how: str) -> None:
    if how == "refused":
        fake.routes[("GET", "/api/stock/me")] = refuse
    else:
        fake.permissions = None


def lookup_back(fake: FakeBusinessSystem) -> None:
    fake.routes.pop(("GET", "/api/stock/me"), None)
    fake.permissions = [*READER, "stock:doc:confirm"]


async def no_more_tokens(db_session: AsyncSession) -> None:
    """The system's token issuer is no longer configured, so nothing can be asked as the member."""
    await db_session.execute(update(BusinessSystem).values(token_provider="retired"))
    await db_session.commit()


@pytest.mark.parametrize("how", ["error", "refused"])
async def test_a_task_keeps_known_permissions_when_the_recheck_fails(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,
    now: list[float],
    how: str,
) -> None:
    _, member, task = await turn(db_session)
    auth = bearer(app, task, member)
    assert (await call(client, auth, "systems_describe", CANCEL))["error"] == "permission_denied"
    assert lookups(fake) == 1

    lookup_down(fake, how)
    now[0] += context.PERMISSIONS_RECHECK_SECONDS + 1
    denied = await call(client, auth, "systems_describe", {**CANCEL, "expand": "parameters"})
    assert denied["error"] == "permission_denied"
    assert denied["missing"] == ["stock:doc:confirm"]
    assert lookups(fake) == 2
    stock = (await call(client, auth, "systems_browse", {}))["systems"][0]
    assert stock["permission_check"] == "filtered" and stock["operations"] == 2
    # 出错的接口不会每次调用都再打一遍；隔一会儿再查，恢复后新权限照样算数。
    again = await call(client, auth, "systems_describe", {**CANCEL, "expand": "body"})
    assert again["error"] == "permission_denied" and lookups(fake) == 2
    lookup_back(fake)
    now[0] += context.PERMISSIONS_RECHECK_SECONDS + 1
    assert "error" not in await call(client, auth, "systems_describe", CANCEL)


async def test_a_task_keeps_known_permissions_when_no_token_can_be_issued(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,
    now: list[float],
) -> None:
    _, member, task = await turn(db_session)
    auth = bearer(app, task, member)
    assert (await call(client, auth, "systems_describe", CANCEL))["error"] == "permission_denied"
    await no_more_tokens(db_session)
    now[0] += context.PERMISSIONS_RECHECK_SECONDS + 1
    denied = await call(client, auth, "systems_describe", {**CANCEL, "expand": "parameters"})
    assert denied["error"] == "permission_denied" and lookups(fake) == 1


@pytest.mark.parametrize("how", ["error", "refused"])
async def test_a_members_agent_keeps_known_permissions_when_the_recheck_fails(
    app: Any, db_session: AsyncSession, fake: FakeBusinessSystem, now: list[float], how: str
) -> None:
    _, _, _, access = await members.setup(db_session)
    async with members.agent(app, access) as client:
        first = await members.call(client, "systems_describe", CANCEL)
        assert first["error"] == "permission_denied" and lookups(fake) == 1

        lookup_down(fake, how)
        now[0] += context.PERMISSIONS_RECHECK_SECONDS + 1
        denied = await members.call(client, "systems_describe", CANCEL)
        assert denied["error"] == "permission_denied"
        assert denied["missing"] == ["stock:doc:confirm"] and lookups(fake) == 2
        stock = (await members.call(client, "systems_browse", {}))["systems"][0]
        assert stock["permission_check"] == "filtered" and stock["operations"] == 2
        again = await members.call(client, "systems_describe", CANCEL)
        assert again["error"] == "permission_denied" and lookups(fake) == 2
        lookup_back(fake)
        now[0] += context.PERMISSIONS_RECHECK_SECONDS + 1
        assert "error" not in await members.call(client, "systems_describe", CANCEL)


async def test_a_members_agent_keeps_known_permissions_when_no_token_can_be_issued(
    app: Any, db_session: AsyncSession, fake: FakeBusinessSystem, now: list[float]
) -> None:
    _, _, _, access = await members.setup(db_session)
    async with members.agent(app, access) as client:
        first = await members.call(client, "systems_describe", CANCEL)
        assert first["error"] == "permission_denied"
        await no_more_tokens(db_session)
        # 手里的令牌快到期要换新的，已知的权限还在有效期内。
        now[0] += context.OWN_AGENT_TOKEN_TTL - 1
        denied = await members.call(client, "systems_describe", CANCEL)
        assert denied["error"] == "permission_denied" and lookups(fake) == 1


# ---- 连不上业务系统 ------------------------------------------------------------------------


def unreachable(fake: FakeBusinessSystem) -> None:
    fake.routes[("GET", "/openapi.yaml")] = refuse


async def test_an_unreachable_system_keeps_its_last_catalog(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, fake: FakeBusinessSystem
) -> None:
    _, member, task = await turn(db_session)
    auth = bearer(app, task, member)
    args = {"system": "stock", "module": "documents"}
    before = await call(client, auth, "systems_browse", args)
    assert before["total"] == 2
    row = await db_session.get(SystemCatalog, "stock", populate_existing=True)
    assert row is not None
    row.checked_at = datetime.now(UTC) - timedelta(minutes=11)
    await db_session.commit()

    unreachable(fake)
    # 去复查的正是这一次调用：它也照旧用上一份目录。
    after = await call(client, auth, "systems_browse", args)
    assert after["operations"] == before["operations"]
    await db_session.refresh(row)
    assert (row.status, row.error) == ("stale", "unreachable")


async def test_a_system_never_reached_has_no_catalog_and_says_so(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, fake: FakeBusinessSystem
) -> None:
    unreachable(fake)
    _, member, task = await turn(db_session)
    result = await call(client, bearer(app, task, member), "systems_browse", {"system": "stock"})
    assert result["error"] == "catalog_unavailable"
    row = await db_session.get(SystemCatalog, "stock", populate_existing=True)
    assert row is not None and (row.status, row.error) == ("error", "unreachable")


async def test_an_admin_can_save_a_system_that_is_down(
    client: httpx.AsyncClient, db_session: AsyncSession, fake: FakeBusinessSystem
) -> None:
    unreachable(fake)
    await login_as(client, db_session, role="platform_admin")
    body = {
        "key": "stock",
        "name": "库存",
        "base_url": BASE_URL,
        "allowed_bot_ids": None,
        "openapi_url": SPEC_URL,
    }
    saved = await client.post("/api/admin/systems", json=body)
    assert saved.status_code == 201, saved.text
    shown = saved.json()["data"]["catalog"]
    assert (shown["status"], shown["error"]) == ("error", "unreachable")
    refreshed = await client.post("/api/admin/systems/stock/catalog/refresh")
    assert refreshed.status_code == 200
    assert refreshed.json()["data"]["error"] == "unreachable"
