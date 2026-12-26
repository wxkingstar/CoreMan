"""扩展工具的边界：一轮的次数上限，暂停或停用后立即收回，一个系统坏了不连累别的。"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import extension_tools, extensions, managed_skills, web_access
from coreman.core.assistants.approvals import proxied, tower
from coreman.core.assistants.kinds import APPROVAL_EXECUTE_KIND
from coreman.core.auth.provider_config import HTTPTokenProviderConfig
from coreman.core.auth.token_providers import HTTPTokenProvider, TokenProviderError
from coreman.core.db.models import AssistantTranscript, Bot, BusinessSystem, Task, User
from coreman.core.db.session import make_session_factory
from coreman.core.knowledge import mcp_pool
from coreman.core.systems_catalog import mcp_client
from tests.api.conftest import login_as, login_existing
from tests.api.my_assistant_helpers import URL as MINE
from tests.api.test_assistant_approval_gate import listed
from tests.api.test_assistant_extensions import (
    LISTING,
    SETTINGS,
    TOOL,
    owner_scope,
    pool_skill,
    publish,
)
from tests.api.test_assistant_proxied_writes import approvals, configure, issuance
from tests.api.test_assistant_skill_approval import ARGS, RUN, bind
from tests.api.test_assistant_tool_groups import call
from tests.integration.approval_helpers import decided, install_tower, queued

pytestmark = pytest.mark.usefixtures("assistant_master")

INVALID = {"error": "invalid_tool_or_arguments"}
FAILED = {"error": "mcp_unavailable_or_changed"}
LIMIT = {"error": "extension_read_limit"}
READ = LISTING["tools"][0]
WRITE = {**READ, "name": "set_stock", "annotations": {"readOnlyHint": False}}


@dataclass
class FakeMcp:
    """按主机名应答的 MCP 服务：握手、列清单、调用都走真的协议，只换掉网络。"""

    tools: dict[str, Any] = field(default_factory=dict)
    # 连不上的主机。
    down: set[str] = field(default_factory=set)
    listings: list[str] = field(default_factory=list)
    calls: list[tuple[str, str]] = field(default_factory=list)
    # 列清单时先做的事：模拟等上游应答的这段时间里发生的变化。
    meanwhile: Callable[[], Awaitable[None]] | None = None

    async def serve(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host.split(".")[0]
        if host in self.down:
            raise httpx.ConnectError("connection refused", request=request)
        body = json.loads(request.content)
        result: dict[str, Any] = {}
        if body["method"] == "tools/list":
            self.listings.append(host)
            if self.meanwhile is not None:
                await self.meanwhile()
            result = {"tools": self.tools[host]}
        elif body["method"] == "tools/call":
            self.calls.append((host, body["params"]["name"]))
            result = {"content": [{"type": "text", "text": "done"}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": result})


@pytest.fixture
def mcp(monkeypatch: pytest.MonkeyPatch) -> FakeMcp:
    fake = FakeMcp()
    monkeypatch.setattr(
        mcp_client,
        "make_http",
        lambda url, **_: httpx.AsyncClient(transport=httpx.MockTransport(fake.serve)),
    )
    return fake


@dataclass
class Turn:
    """所有者私聊里正在跑的一轮，扩展范围已经交接好。"""

    client: httpx.AsyncClient
    app: Any
    bot: Bot
    user: User
    task: Task
    auth: dict[str, str]
    prepare: Callable[[], Awaitable[None]]

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return await call(self.client, self.auth, name, arguments or {})

    async def tools(self) -> set[str]:
        names = await listed(self.client, self.app, self.task, self.user)
        return set(names) & set(extension_tools.TOOLS)


def read(key: str, tool: str = TOOL["name"]) -> dict[str, Any]:
    return {"release_id": f"system:{key}", "tool": tool, "arguments": {"sku": "abc"}}


async def start(
    client: httpx.AsyncClient, app: Any, session: AsyncSession, mcp: FakeMcp, *keys: str
) -> Turn:
    """开一轮，登记好 `keys` 这几个以本人身份使用的 MCP（各有一个读工具）。"""
    bot, user, task, auth, prepare = await owner_scope(client, app, session)
    user.email = "reader@example.com"
    for key in keys:
        mcp.tools[key] = [READ]
        session.add(
            BusinessSystem(
                key=key,
                name=f"系统-{key}",
                token_delivery="mcp",
                mcp_url=f"https://{key}.example.com/mcp",
            )
        )
    await session.commit()
    await prepare()
    return Turn(client, app, bot, user, task, auth, prepare)


# ---- 一轮的次数上限 ----------------------------------------------------------------------------


async def test_listing_and_calling_share_one_budget_per_turn(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, mcp: FakeMcp
) -> None:
    turn = await start(client, app, db_session, mcp, "stock")
    # 列清单也要去问上游，同样占次数。
    for _ in range(2):
        [service] = (await turn.call(extension_tools.LIST))["services"]
        assert [tool["name"] for tool in service["tools"]] == ["get_stock"]
    for _ in range(18):
        out = await turn.call(extension_tools.CALL, read("stock"))
        assert out["result"]["text"] == "done"
    seen = len(mcp.listings), len(mcp.calls)
    assert seen[1] == 18
    assert await turn.call(extension_tools.CALL, read("stock")) == LIMIT
    assert await turn.call(extension_tools.LIST) == LIMIT
    assert (len(mcp.listings), len(mcp.calls)) == seen
    # 下一轮重新交接，次数从头算。
    await turn.prepare()
    assert (await turn.call(extension_tools.CALL, read("stock")))["result"]["text"] == "done"


async def test_shared_account_calls_stop_at_the_limit(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    mcp: FakeMcp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turn = await start(client, app, db_session, mcp)
    skill = await pool_skill(
        app, db_session, await login_as(client, db_session, role="platform_admin")
    )
    spent: list[str] = []

    async def pool(
        session: Any, cipher: Any, target: Any, rid: Any, method: str, params: Any, **_: Any
    ) -> dict[str, Any]:
        if method == "tools/list":
            return {"result": LISTING}
        spent.append(params["name"])
        return {"result": {"total": 10}}

    monkeypatch.setattr(mcp_pool, "call", pool)
    release = await publish(
        client, {"skill_id": str(skill.id), "revision": skill.revision, "tools": [TOOL]}
    )
    await turn.prepare()
    args = {**read("stock"), "release_id": release["id"]}
    for _ in range(20):
        assert (await turn.call(extension_tools.CALL, args))["result"] == {"total": 10}
    assert await turn.call(extension_tools.CALL, args) == LIMIT
    assert len(spent) == 20


async def test_web_reads_stop_at_the_limit(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    mcp: FakeMcp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turn = await start(client, app, db_session, mcp)
    await login_as(client, db_session, role="platform_admin")
    saved = await client.put(SETTINGS, json={web_access.DOMAIN_KEY: ["docs.example.com"]})
    assert saved.status_code == 200
    await turn.prepare()
    fetched: list[str] = []

    def page(request: httpx.Request) -> httpx.Response:
        fetched.append(str(request.url))
        return httpx.Response(200, headers={"content-type": "text/plain"}, text="正文")

    monkeypatch.setattr(extension_tools, "PublicTransport", lambda: httpx.MockTransport(page))
    url = {"url": "https://docs.example.com/guide"}
    for _ in range(20):
        assert (await turn.call(extension_tools.WEB, url))["text"] == "正文"
    assert await turn.call(extension_tools.WEB, url) == LIMIT
    assert len(fetched) == 20


async def test_skill_runs_stop_at_the_limit(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    mcp: FakeMcp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """节点上眼下没有能跑的发布：没提交成的也算一次，不能无限重试。"""
    turn = await start(client, app, db_session, mcp)
    await bind(db_session, turn.task)
    asked: list[str] = []

    async def unavailable(session: Any, bot: Any, request: dict[str, Any]) -> bool:
        asked.append(request["skill"])
        return False

    monkeypatch.setattr(managed_skills, "available", unavailable)
    for _ in range(20):
        assert await turn.call(RUN, ARGS) == INVALID
    assert await turn.call(RUN, ARGS) == LIMIT
    assert len(asked) == 20


# ---- 暂停、停用、换轮次 ------------------------------------------------------------------------


async def pause(turn: Turn, session: AsyncSession, paused: bool = True) -> None:
    """所有者在「我的助理」页点暂停或恢复。"""
    await login_existing(turn.client, session, turn.user)
    response = await turn.client.post(f"{MINE}/pause", json={"paused": paused})
    assert response.status_code == 200, response.text


async def deprovision(turn: Turn, session: AsyncSession) -> None:
    await login_existing(turn.client, session, turn.user)
    response = await turn.client.post(f"{MINE}/deprovision", json={"confirm": True})
    assert response.status_code == 200, response.text


async def next_turn(turn: Turn, session: AsyncSession) -> None:
    """同一个会话已经交接给下一轮：扩展范围记在那一轮名下。"""
    transfer = await session.scalar(
        select(AssistantTranscript.pending_transfer).where(
            AssistantTranscript.bot_id == turn.bot.id
        )
    )
    assert transfer is not None
    await extensions.prepare(
        session,
        bot_id=turn.bot.id,
        transfer=transfer,
        task_id=turn.task.id + 1,
        unattended=False,
        withheld=False,
        personal=False,
    )
    await session.commit()


@pytest.mark.parametrize("change", [pause, deprovision, next_turn])
async def test_a_running_turn_loses_its_extensions_at_once(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    mcp: FakeMcp,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Turn, AsyncSession], Awaitable[None]],
) -> None:
    turn = await start(client, app, db_session, mcp, "stock")
    await login_as(client, db_session, role="platform_admin")
    saved = await client.put(SETTINGS, json={web_access.DOMAIN_KEY: ["docs.example.com"]})
    assert saved.status_code == 200
    await turn.prepare()
    fetched: list[str] = []

    def page(request: httpx.Request) -> httpx.Response:
        fetched.append(str(request.url))
        return httpx.Response(200, headers={"content-type": "text/plain"}, text="正文")

    monkeypatch.setattr(extension_tools, "PublicTransport", lambda: httpx.MockTransport(page))
    url = {"url": "https://docs.example.com/guide"}
    assert await turn.tools() == {extension_tools.LIST, extension_tools.CALL, extension_tools.WEB}
    assert (await turn.call(extension_tools.CALL, read("stock")))["result"]["text"] == "done"
    assert (await turn.call(extension_tools.WEB, url))["text"] == "正文"
    before = len(mcp.listings), len(mcp.calls), len(fetched)

    await change(turn, db_session)

    assert await turn.tools() == set()
    assert await turn.call(extension_tools.LIST) == INVALID
    assert await turn.call(extension_tools.CALL, read("stock")) == INVALID
    assert await turn.call(extension_tools.WEB, url) == INVALID
    assert (len(mcp.listings), len(mcp.calls), len(fetched)) == before
    if change is pause:
        await pause(turn, db_session, paused=False)
        assert (await turn.call(extension_tools.CALL, read("stock")))["result"]["text"] == "done"


async def test_pausing_while_the_upstream_answers_stops_the_call(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, mcp: FakeMcp
) -> None:
    """取工具定义要等上游：这期间所有者点了暂停，定义回来也不再往下调。"""
    turn = await start(client, app, db_session, mcp, "stock")
    mcp.meanwhile = lambda: pause(turn, db_session)
    assert await turn.call(extension_tools.CALL, read("stock")) == INVALID
    assert mcp.listings == ["stock"] and mcp.calls == []


async def test_pausing_while_listing_leaves_the_remaining_systems_alone(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, mcp: FakeMcp
) -> None:
    turn = await start(client, app, db_session, mcp, "alpha", "beta")
    mcp.meanwhile = lambda: pause(turn, db_session)
    out = await turn.call(extension_tools.LIST)
    assert [service["release_id"] for service in out["services"]] == ["system:alpha"]
    assert mcp.listings == ["alpha"]


async def test_pausing_during_a_redirect_stops_the_web_read(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    mcp: FakeMcp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turn = await start(client, app, db_session, mcp)
    await login_as(client, db_session, role="platform_admin")
    saved = await client.put(SETTINGS, json={web_access.DOMAIN_KEY: ["docs.example.com"]})
    assert saved.status_code == 200
    await turn.prepare()
    fetched: list[str] = []

    async def page(request: httpx.Request) -> httpx.Response:
        fetched.append(request.url.path)
        if request.url.path == "/new":
            return httpx.Response(200, headers={"content-type": "text/plain"}, text="正文")
        if request.url.path == "/pausing":
            await pause(turn, db_session)
        return httpx.Response(302, headers={"location": "/new"})

    monkeypatch.setattr(extension_tools, "PublicTransport", lambda: httpx.MockTransport(page))
    base = "https://docs.example.com"
    assert (await turn.call(extension_tools.WEB, {"url": f"{base}/old"}))["text"] == "正文"
    out = await turn.call(extension_tools.WEB, {"url": f"{base}/pausing"})
    assert out == {"error": "domain_not_allowed"}
    assert fetched == ["/old", "/new", "/pausing"]


# ---- 一个系统坏了 ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "broken",
    [
        "down",
        "token",
        "not_a_tool",
        "no_name",
        "bad_schema",
        "bad_annotations",
    ],
)
async def test_one_broken_system_does_not_hide_the_others(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    mcp: FakeMcp,
    monkeypatch: pytest.MonkeyPatch,
    broken: str,
) -> None:
    # 坏的排在前面，好的在后面。
    turn = await start(client, app, db_session, mcp, "alpha", "beta")
    if broken == "down":
        mcp.down.add("alpha")
    elif broken == "token":
        # 换成外部签发方签令牌，而签发方拒绝了。
        app.state.settings.business_token_providers = {
            "sso": HTTPTokenProviderConfig(
                token_url="https://sso.example.test/token", client_id="t", client_secret="t"
            )
        }

        async def refuse(self: Any, request: Any) -> Any:
            raise TokenProviderError("provider_rejected")

        monkeypatch.setattr(HTTPTokenProvider, "issue", refuse)
        system = await db_session.get(BusinessSystem, "alpha")
        assert system is not None
        system.token_provider, system.token_audience = "sso", "alpha"
        await db_session.commit()
        await turn.prepare()
    else:
        mcp.tools["alpha"] = [
            READ,
            {
                "not_a_tool": "get_stock",
                "no_name": {"inputSchema": READ["inputSchema"]},
                "bad_schema": {**READ, "name": "other", "inputSchema": "object"},
                "bad_annotations": {**READ, "name": "other", "annotations": "readOnly"},
            }[broken],
        ]
    out = await turn.call(extension_tools.LIST)
    assert out["services"] == [
        {"release_id": "system:alpha", "name": "系统-alpha", "tools": [], **FAILED},
        {
            "release_id": "system:beta",
            "name": "系统-beta",
            "tools": [{**TOOL, "inputSchema": READ["inputSchema"]}],
        },
    ]
    assert (await turn.call(extension_tools.CALL, read("beta")))["result"]["text"] == "done"
    if broken in ("down", "token"):
        assert await turn.call(extension_tools.CALL, read("alpha")) == FAILED
        assert mcp.calls == [("beta", TOOL["name"])]


async def test_an_owner_without_an_identity_gets_a_plain_failure(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, mcp: FakeMcp
) -> None:
    """本人没有邮箱，签不出令牌：清单照常返回，标明用不了，不整个报错。"""
    turn = await start(client, app, db_session, mcp, "stock")
    turn.user.email = None
    await db_session.commit()
    [service] = (await turn.call(extension_tools.LIST))["services"]
    assert service == {"release_id": "system:stock", "name": "系统-stock", "tools": [], **FAILED}
    assert await turn.call(extension_tools.CALL, read("stock")) == FAILED
    assert mcp.listings == [] and mcp.calls == []


# ---- 批准之后、执行之前暂停 --------------------------------------------------------------------


@pytest.mark.parametrize("moment", ["before_execution", "during_redemption"])
async def test_a_write_approved_before_the_pause_is_not_executed(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    mcp: FakeMcp,
    monkeypatch: pytest.MonkeyPatch,
    moment: str,
) -> None:
    configure(app)
    fake = install_tower(monkeypatch)
    turn = await start(client, app, db_session, mcp, "stock")
    mcp.tools["stock"] = [WRITE]
    staged = await turn.call(extension_tools.CALL, read("stock", WRITE["name"]))
    assert staged["status"] == "pending_approval"
    [approval] = await approvals(db_session)
    await decided(db_session, approval)
    [job] = await queued(db_session, APPROVAL_EXECUTE_KIND)
    if moment == "before_execution":
        await pause(turn, db_session)
    else:
        # 复查刚通过、正在核销批准的时候点的暂停：真正发出之前还要再看一次。
        async def redeem(*args: Any) -> str:
            await pause(turn, db_session)
            return await fake.redeem(*args)

        monkeypatch.setattr(tower, "redeem", redeem)
    status = await proxied.run(
        make_session_factory(db_engine),
        approval.id,
        job,
        tower.config(app.state.settings),
        settings=app.state.settings,
        issuance=issuance(app),
    )
    assert status == "failed" and mcp.calls == []
    [approval] = await approvals(db_session)
    assert (approval.status, approval.error_code) == ("failed", FAILED["error"])
    assert len(fake.redeemed) == (moment == "during_redemption")
