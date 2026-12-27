"""账号池代理的一次调用：什么时候拒绝、用哪个账号、令牌怎么续、断线和限流之后怎么办。"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text

from coreman.api.routers import skill_mcp_pool
from coreman.core.auth.system_access import MCP_MOUNTS_ENV
from coreman.core.db.models import Bot, BotSkill, Skill, SkillMcpAccount, Task, User
from coreman.core.knowledge import mcp_pool
from tests.api.test_bot_skills import execute
from tests.api.test_skill_mcp_pool import TOKEN_URL, Upstream, mounted, pooled_setup, rpc
from tests.integration.assistant_helpers import into_assistant

TOOL = {"name": "get_design_context"}
REFRESH_FAILED = "续期失败"


class Service(Upstream):
    """远程 MCP 与授权服务器：另可让工具调用中途断掉，让续期出错或停在半路。"""

    def __init__(self) -> None:
        super().__init__()
        self.tool_failure: Exception | httpx.Response | None = None
        self.refresh_failure: Exception | httpx.Response | None = None
        # 给了就停在这里等放行；刷新令牌用过一次就作废（有些服务每次都换新的）。
        self.refresh_gate: asyncio.Event | None = None
        self.single_use = False
        self._used: set[str] = set()

    async def answer(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            if self.refresh_failure is not None:
                self.refreshed += 1
                return self._fail(self.refresh_failure)
            response = self(request)
            if self.refresh_gate is not None:
                await self.refresh_gate.wait()
            sent = request.content.decode()
            if self.single_use and sent in self._used:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self._used.add(sent)
            return response
        if self.tool_failure is not None and b'"tools/call"' in request.content:
            self.calls.append(
                (request.headers["authorization"].removeprefix("Bearer "), "tools/call")
            )
            return self._fail(self.tool_failure)
        return self(request)

    @staticmethod
    def _fail(failure: Exception | httpx.Response) -> httpx.Response:
        if isinstance(failure, Exception):
            raise failure
        return failure

    def used(self) -> list[str]:
        """每次工具调用用的是哪个令牌，按先后。"""
        return [token for token, method in self.calls if method == "tools/call"]


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Any:
    fake = Service()
    monkeypatch.setattr(mcp_pool, "transport_factory", lambda: httpx.MockTransport(fake.answer))
    mcp_pool.reset_cache()
    yield fake
    mcp_pool.reset_cache()


@dataclass
class Pool:
    """一位装好了账号池技能的员工，拿着这一轮的挂载令牌。"""

    client: httpx.AsyncClient
    session: Any
    bot: Bot
    skill: Skill
    cipher: Any
    url: str
    token: str

    @property
    def admin_path(self) -> str:
        return f"/api/admin/skills/{self.skill.id}/mcp-pool"

    async def post(self) -> httpx.Response:
        return await rpc(self.client, self.url, self.token, "tools/call", TOOL)

    async def call(self) -> dict[str, Any]:
        response = await self.post()
        assert response.status_code == 200, response.text
        return response.json()

    async def text(self) -> str:
        """调用成功时工具返回的文字（写着用的是哪个令牌）。"""
        result = (await self.call())["result"]
        assert not result.get("isError"), result
        return result["content"][0]["text"]

    async def account(self, label: str) -> SkillMcpAccount:
        found = await self.session.scalar(
            select(SkillMcpAccount)
            .where(SkillMcpAccount.label == label)
            .execution_options(populate_existing=True)
        )
        assert found is not None
        return found

    async def expires(self, label: str, at: datetime | None) -> None:
        """改这个账号的令牌过期时间。"""
        account = await self.account(label)
        stored = mcp_pool.unseal(self.cipher, account)
        stored["expires_at"] = at.timestamp() if at else None
        account.credentials_enc = mcp_pool.seal(self.cipher, stored)
        await self.session.commit()

    async def switch(self, label: str, enabled: bool) -> None:
        """管理员停用或启用一个账号。"""
        account = await self.account(label)
        changed = await self.client.patch(
            f"{self.admin_path}/accounts/{account.id}", json={"enabled": enabled}
        )
        assert changed.status_code == 200, changed.text

    async def shown(self) -> dict[str, Any]:
        """管理台上看到的第一个账号。"""
        data = (await self.client.get(self.admin_path)).json()["data"]
        return data["accounts"][0]


async def opened(client, db_session, db_engine, monkeypatch, tokens=("A", "B")) -> Pool:  # type: ignore[no-untyped-def]
    bot, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=tokens)
    cipher = client._transport.app.state.cipher
    env = await mounted(db_session, bot, cipher)
    [mount] = json.loads(env[MCP_MOUNTS_ENV])
    [token] = [value for name, value in env.items() if name != MCP_MOUNTS_ENV]
    if len(tokens) > 1:
        # 用得一样多时轮到更久没用的：让第二个显得刚用过，第一次调用就总是落在第一个上。
        second = await db_session.scalar(
            select(SkillMcpAccount).where(SkillMcpAccount.label == "设计2")
        )
        second.last_used_at = datetime.now(UTC)
        await db_session.commit()
    return Pool(client, db_session, bot, skill, cipher, mount["url"], token)


# ---- 挂载令牌还没到期，但人、技能或账号池已经变了 ----------------------------------


@pytest.mark.parametrize(
    "change",
    [
        "employee_off",
        "skill_off",
        "skill_removed",
        "install_failed",
        "now_an_assistant",
        "pool_closed",
        "expired",
    ],
)
async def test_a_mount_stops_working_once_it_should_not(
    client, db_session, db_engine, monkeypatch, service, change: str
) -> None:  # type: ignore[no-untyped-def]
    """令牌能用 12 小时，但每次调用都重新核对：不该再用时拒绝，也不去动公司账号。"""
    pool = await opened(client, db_session, db_engine, monkeypatch, tokens=("A",))
    assert await pool.text() == "design via A"
    before = len(service.calls)

    if change == "employee_off":
        pool.bot.enabled = False
    elif change == "skill_off":
        pool.skill.enabled = False
    elif change == "skill_removed":
        pool.skill.deleted_at = datetime.now(UTC)
    elif change == "install_failed":
        # 重装没成：装的是哪一版说不准，这一行还在也不能算装着。
        row = await db_session.get(BotSkill, (pool.bot.id, pool.skill.id), populate_existing=True)
        row.status = "failed"
    elif change == "now_an_assistant":
        pool.bot.platform = "feishu"
        owner = await db_session.get(User, pool.bot.created_by)
        await into_assistant(db_session, pool.bot, owner)
    elif change == "pool_closed":
        closed = await client.put(pool.admin_path, json={"enabled": False})
        assert closed.status_code == 200, closed.text
        # 关掉后员工会重装成自己授权的那种；装好了，之前的挂载也不能再用。
        row = await db_session.get(BotSkill, (pool.bot.id, pool.skill.id), populate_existing=True)
        task: Task = await execute(db_session, db_engine, row.install_task_id)
        assert task.status == "succeeded", task.error_message
    else:
        later = time.time() + 12 * 3600
        clock = SimpleNamespace(time=lambda: later - 60, monotonic=time.monotonic)
        monkeypatch.setattr(mcp_pool, "time", clock)
        assert await pool.text() == "design via A"
        before = len(service.calls)
        clock.time = lambda: later + 1
    await db_session.commit()

    refused = await pool.post()
    assert refused.status_code == 401, refused.text
    assert len(service.calls) == before


# ---- 用哪个账号 ------------------------------------------------------------------


async def test_a_paused_account_is_not_used(
    client, db_session, db_engine, monkeypatch, service
) -> None:  # type: ignore[no-untyped-def]
    pool = await opened(client, db_session, db_engine, monkeypatch)
    await pool.switch("设计1", False)
    assert [await pool.text() for _ in range(3)] == ["design via B"] * 3
    assert service.used() == ["B"] * 3

    # 都停了：说清楚没有可用的账号，而不是偷偷用停掉的。
    await pool.switch("设计2", False)
    result = (await pool.call())["result"]
    assert result["isError"] is True and "没有可用的账号" in result["content"][0]["text"]
    assert service.used() == ["B"] * 3


async def test_an_account_turned_back_on_is_used_right_away(
    client, db_session, db_engine, monkeypatch, service
) -> None:  # type: ignore[no-untyped-def]
    """重新启用就是人工确认过能用了：不必等之前限流的冷却走完。"""
    pool = await opened(client, db_session, db_engine, monkeypatch)
    service.limited.add("A")
    assert await pool.text() == "design via B"
    service.limited.clear()
    assert await pool.text() == "design via B"  # A 还在歇着

    await pool.switch("设计1", False)
    # 停用那一刻还在跑的调用又撞上限流：冷却是停用之后才记上的，启用时一样要清。
    account = await pool.account("设计1")
    account.cooldown_until = datetime.now(UTC) + timedelta(hours=1)
    await db_session.commit()
    await pool.switch("设计1", True)
    assert (await pool.shown())["cooling_until"] is None
    assert await pool.text() == "design via A"


async def test_an_account_limited_again_right_after_resting_rests_an_hour(
    client, db_session, db_engine, monkeypatch, service
) -> None:  # type: ignore[no-untyped-def]
    """刚歇完又被限流，多半是当天额度用完：歇一小时，不再每分钟试一次；隔得久的仍按短的算。"""
    pool = await opened(client, db_session, db_engine, monkeypatch, tokens=("A",))
    service.limited.add("A")
    clock = SimpleNamespace(now=datetime(2026, 3, 2, 8, 0, tzinfo=UTC))
    for module in (mcp_pool, skill_mcp_pool):
        monkeypatch.setattr(module, "utcnow", lambda: clock.now)

    async def limited() -> timedelta:
        """再调一次；返回账号这次要歇多久（没去试它就是剩下的时间）。"""
        assert (await pool.call())["result"]["isError"] is True
        until = datetime.fromisoformat((await pool.shown())["cooling_until"])
        return until - clock.now

    assert await limited() == timedelta(minutes=1)
    clock.now += timedelta(seconds=61)
    assert await limited() == timedelta(hours=1)
    assert "冷却 3600 秒" in (await pool.shown())["last_error"]
    assert service.used() == ["A", "A"]
    clock.now += timedelta(minutes=59)
    assert await limited() == timedelta(minutes=1)
    assert service.used() == ["A", "A"]

    clock.now += timedelta(minutes=1) + timedelta(minutes=15)
    assert await limited() == timedelta(minutes=1)
    assert service.used() == ["A", "A", "A"]


# ---- 令牌续期 --------------------------------------------------------------------


@pytest.mark.parametrize("left", [timedelta(minutes=1), timedelta(days=6)])
async def test_a_token_about_to_expire_is_renewed_before_the_call(
    client, db_session, db_engine, monkeypatch, service, left: timedelta
) -> None:  # type: ignore[no-untyped-def]
    pool = await opened(client, db_session, db_engine, monkeypatch, tokens=("A",))
    await pool.expires("设计1", datetime.now(UTC) + left)
    assert await pool.text() == "design via fresh-r-A"
    # 旧令牌一次都没拿去试；续好的存下来，下次直接用。
    assert service.used() == ["fresh-r-A"]
    assert await pool.text() == "design via fresh-r-A"
    assert service.refreshed == 1
    stored = mcp_pool.unseal(pool.cipher, await pool.account("设计1"))
    assert stored["access_token"] == "fresh-r-A"
    assert stored["expires_at"] > (datetime.now(UTC) + timedelta(days=80)).timestamp()


@pytest.mark.parametrize("left", [timedelta(days=8), None])
async def test_a_token_with_time_left_is_not_renewed(
    client, db_session, db_engine, monkeypatch, service, left: timedelta | None
) -> None:  # type: ignore[no-untyped-def]
    """续期会让旧令牌立即失效，没到时候（或服务没说什么时候过期）就不续。"""
    pool = await opened(client, db_session, db_engine, monkeypatch, tokens=("A",))
    await pool.expires("设计1", datetime.now(UTC) + left if left else None)
    assert await pool.text() == "design via A"
    assert service.refreshed == 0


@pytest.mark.parametrize("failure", [httpx.Response(500), httpx.ConnectError("synthetic")])
async def test_the_current_token_is_kept_while_renewal_is_down(
    client, db_session, db_engine, monkeypatch, service, failure: Any
) -> None:  # type: ignore[no-untyped-def]
    """授权服务器一时出错、令牌还没过期：先用着，账号不作废，恢复后再续。"""
    pool = await opened(client, db_session, db_engine, monkeypatch, tokens=("A",))
    await pool.expires("设计1", datetime.now(UTC) + timedelta(minutes=5))
    service.refresh_failure = failure
    assert await pool.text() == "design via A"
    account = await pool.account("设计1")
    assert account.status == "active" and REFRESH_FAILED in account.last_error

    service.refresh_failure = None
    assert await pool.text() == "design via fresh-r-A"
    assert (await pool.account("设计1")).last_error is None


@pytest.mark.parametrize("state", ["expired", "rejected"])
async def test_an_unusable_token_that_cannot_be_renewed_gives_way_to_another_account(
    client, db_session, db_engine, monkeypatch, service, state: str
) -> None:  # type: ignore[no-untyped-def]
    pool = await opened(client, db_session, db_engine, monkeypatch)
    if state == "expired":
        await pool.expires("设计1", datetime.now(UTC) - timedelta(minutes=1))
    else:
        service.rejected.add("A")
    service.refresh_failure = httpx.Response(503)
    assert await pool.text() == "design via B"
    assert service.used() == ["B"]
    # 只是一时续不上，不是授权没了：账号留着，恢复后接着用。
    account = await pool.account("设计1")
    assert account.status == "active" and REFRESH_FAILED in account.last_error


async def test_two_calls_at_once_renew_the_token_once(
    client, db_session, db_engine, monkeypatch, service
) -> None:  # type: ignore[no-untyped-def]
    """刷新令牌只能用一次的服务上各续各的，后到的会被拒、账号被标成失效：后到的要等前一个续完。"""
    pool = await opened(client, db_session, db_engine, monkeypatch, tokens=("A",))
    await pool.expires("设计1", datetime.now(UTC) + timedelta(minutes=1))
    service.single_use, service.refresh_gate = True, asyncio.Event()

    async def until(ready: Any) -> None:
        async with asyncio.timeout(10):
            while not await ready():  # noqa: ASYNC110 等的是数据库与对端的状态
                await asyncio.sleep(0.01)

    async def renewing() -> bool:
        return service.refreshed >= 1

    async def second_is_waiting() -> bool:
        blocked = await db_session.scalar(
            select(func.count())
            .select_from(text("pg_stat_activity"))
            .where(
                text("datname = current_database()"),
                text("cardinality(pg_blocking_pids(pid)) > 0"),
            )
        )
        await db_session.rollback()
        return bool(blocked) or service.refreshed >= 2

    calls = [asyncio.create_task(pool.text())]
    try:
        await until(renewing)
        calls.append(asyncio.create_task(pool.text()))
        await until(second_is_waiting)
    finally:
        # 没等到也要放行收尾，不把停在半路的调用留给后面的用例。
        service.refresh_gate.set()
        answers = await asyncio.gather(*calls, return_exceptions=True)
    assert answers == ["design via fresh-r-A"] * 2
    assert service.refreshed == 1
    account = await pool.account("设计1")
    assert (account.status, account.last_error) == ("active", None)


# ---- 调用中途断掉 -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (httpx.ReadTimeout("synthetic"), "连不上 MCP 服务（ReadTimeout）"),
        (httpx.RemoteProtocolError("synthetic"), "连不上 MCP 服务（RemoteProtocolError）"),
        (httpx.Response(500, json={"error": "boom"}), "MCP 服务出错（HTTP 500）"),
        (httpx.Response(503, text="unavailable"), "MCP 服务出错（HTTP 503）"),
    ],
    ids=["read_timeout", "disconnected", "http_500", "http_503"],
)
async def test_a_call_cut_off_midway_is_reported_and_not_sent_again(
    client, db_session, db_engine, monkeypatch, service, failure: Any, reason: str
) -> None:  # type: ignore[no-untyped-def]
    """断线、超时、对方出错时，动作可能已经做了：如实报错，不换个账号再做一遍。"""
    pool = await opened(client, db_session, db_engine, monkeypatch)
    service.tool_failure = failure
    reply = await pool.call()
    assert reply["error"]["message"] == reason and "result" not in reply
    assert service.used() == ["A"]
    first, second = await pool.account("设计1"), await pool.account("设计2")
    assert (first.last_error, first.usage_count, first.cooldown_until) == (reason, 0, None)
    assert (second.last_error, second.usage_count) == (None, 0)
