"""助理调 MCP 工具：上游没做成、结果过大、查工具途中授权变了，都不能当成正常结果交给助理。

假对象只放在 HTTP 这一层：握手、工具清单核对、账号池选账号、签本人令牌走的都是真代码。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.assistants import extension_tools
from coreman.core.auth.token_providers import HTTPTokenProvider, IssuedToken, TokenProviderError
from coreman.core.db.models import (
    AssistantSettings,
    BusinessSystem,
    Skill,
    SkillMcpAccount,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.knowledge import mcp_pool
from coreman.core.systems_catalog import mcp_client
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as
from tests.api.test_assistant_extensions import (
    LISTING,
    ROOT,
    SCRIPT,
    TOOL,
    owner_scope,
    pool_skill,
    publish,
    sso_skill,
)
from tests.api.test_assistant_tool_groups import call

UNAVAILABLE = {"error": "mcp_unavailable_or_changed"}
INVALID = {"error": "invalid_tool_or_arguments"}
DETAIL = "upstream-internal-detail"
DONE = {"content": [{"type": "text", "text": "done"}]}
Change = Callable[[], Awaitable[None]]


class Upstream:
    """远程 MCP 服务的替身，账号池与本人身份两条路共用。

    `reply` 是 tools/call 的回应（JSON-RPC 里除编号外的部分、HTTP 状态码，或要抛的网络错误）；
    `on_list` 在每次读工具清单时先执行，用来在「查工具」这段时间里改库。
    """

    def __init__(self, *tools: dict[str, Any]) -> None:
        self.tools = list(tools)
        self.reply: Any = {"result": DONE}
        self.on_list: Change | None = None
        self.lists = 0
        self.called: list[dict[str, Any]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method, out = body["method"], {"jsonrpc": "2.0", "id": body.get("id")}
        if method == "initialize":
            return httpx.Response(200, json={**out, "result": {"protocolVersion": "2025-06-18"}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            self.lists += 1
            if self.on_list is not None:
                await self.on_list()
            return httpx.Response(200, json={**out, "result": {"tools": self.tools}})
        assert method == "tools/call"
        self.called.append(body["params"])
        if isinstance(self.reply, Exception):
            raise self.reply
        if isinstance(self.reply, int):
            return httpx.Response(self.reply, text=DETAIL)
        return httpx.Response(200, json={**out, **self.reply})


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    fake = Upstream(LISTING["tools"][0])
    monkeypatch.setattr(mcp_pool, "transport_factory", lambda: httpx.MockTransport(fake))
    monkeypatch.setattr(
        mcp_client,
        "make_http",
        lambda *_a, **_k: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    mcp_pool.reset_cache()
    yield fake
    mcp_pool.reset_cache()


async def released(client, app, db_session, prepare, tool=TOOL) -> tuple[Skill, str]:  # type: ignore[no-untyped-def]
    """管理员把账号池里的一个工具发布给助理，池里有一个能用的账号；返回技能与发布编号。"""
    admin = await login_as(client, db_session, role="platform_admin")
    skill = await pool_skill(app, db_session, admin)
    db_session.add(
        SkillMcpAccount(
            skill_id=skill.id,
            label="账号一",
            credentials_enc=mcp_pool.seal(
                app.state.cipher, {"access_token": "test-token", "expires_at": None}
            ),
            authorized_by=admin.id,
            authorized_at=utcnow(),
        )
    )
    await db_session.commit()
    row = await publish(
        client, {"skill_id": str(skill.id), "revision": skill.revision, "tools": [tool]}
    )
    await prepare()
    return skill, row["id"]


async def personal(db_session, user, prepare) -> tuple[BusinessSystem, str]:  # type: ignore[no-untyped-def]
    """一个按本人身份调用的业务系统 MCP；返回系统与调用时用的编号。"""
    user.email = "reader@example.com"
    system = BusinessSystem(
        key="stock", name="库存", token_delivery="mcp", mcp_url="https://stock.example.com/mcp"
    )
    db_session.add(system)
    await db_session.commit()
    await prepare()
    return system, extension_tools.SYSTEM_PREFIX + system.key


def ask(release_id: str) -> dict[str, Any]:
    return {"release_id": release_id, "tool": TOOL["name"], "arguments": {"sku": "abc"}}


# 上游失败与过大的结果 ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        {"error": {"code": -32000, "message": DETAIL}},
        {"result": {"isError": True, "content": [{"type": "text", "text": DETAIL}]}},
        {"result": DETAIL},
        500,
        httpx.ConnectError(DETAIL),
    ],
    ids=["rpc_error", "tool_error", "not_an_object", "http_error", "unreachable"],
)
async def test_a_failed_pool_call_is_reported_as_a_failure(
    client, app, db_session, upstream, reply
) -> None:
    """上游自己说没做成（isError）也算失败：给固定的失败码，不把上游原文当结果带回去。"""
    _, _, _, auth, prepare = await owner_scope(client, app, db_session)
    _, rid = await released(client, app, db_session, prepare)
    upstream.reply = reply
    out = await call(client, auth, extension_tools.CALL, ask(rid))
    # 只看失败码本身，不看它放在最外层还是 result 里。
    assert {**out, **(out.get("result") or {})}.get("error") == UNAVAILABLE["error"]
    assert DETAIL not in json.dumps(out)
    assert upstream.called == [{"name": TOOL["name"], "arguments": {"sku": "abc"}}]


async def test_a_result_is_returned_up_to_the_size_limit(client, app, db_session, upstream) -> None:
    """按给助理看的字数算（中文不按转义后的长度）：刚好到上限照常返回，多一个字就拒绝。"""
    _, _, _, auth, prepare = await owner_scope(client, app, db_session)
    _, rid = await released(client, app, db_session, prepare)

    def result(size: int) -> dict[str, Any]:
        empty = {"content": [{"type": "text", "text": ""}]}
        room = size - len(json.dumps(empty, ensure_ascii=False))
        return {"content": [{"type": "text", "text": "货" * room}]}

    upstream.reply = {"result": result(65536)}
    out = await call(client, auth, extension_tools.CALL, ask(rid))
    assert out["result"] == result(65536) and out["notice"]
    upstream.reply = {"result": result(65537)}
    assert await call(client, auth, extension_tools.CALL, ask(rid)) == {"error": "result_too_large"}


@pytest.mark.parametrize(
    "reply", [500, httpx.ConnectError(DETAIL)], ids=["http_error", "unreachable"]
)
async def test_a_failed_personal_call_is_reported_as_a_failure(
    client, app, db_session, upstream, reply
) -> None:
    """查工具时还好好的，真正调用时连不上：给固定的失败码，不是内部错误。"""
    _, user, _, auth, prepare = await owner_scope(client, app, db_session)
    _, rid = await personal(db_session, user, prepare)
    upstream.reply = reply
    assert await call(client, auth, extension_tools.CALL, ask(rid)) == UNAVAILABLE
    assert len(upstream.called) == 1


@pytest.mark.parametrize(
    "reply",
    [
        {"error": {"code": -32000, "message": DETAIL}},
        {"result": {"isError": True, "content": [{"type": "text", "text": DETAIL}]}},
    ],
    ids=["rpc_error", "tool_error"],
)
async def test_a_personal_call_the_upstream_refused_is_not_marked_as_done(
    client, app, db_session, upstream, reply
) -> None:
    """按本人身份调用时，上游自己说没做成：结果必须标明没成。"""
    _, user, _, auth, prepare = await owner_scope(client, app, db_session)
    _, rid = await personal(db_session, user, prepare)
    upstream.reply = reply
    out = await call(client, auth, extension_tools.CALL, ask(rid))
    assert out["result"]["ok"] is False and len(upstream.called) == 1


async def test_an_oversized_personal_result_is_refused(client, app, db_session, upstream) -> None:
    """文字部分另有截断，结构化数据没有：同样受结果大小上限约束。"""
    _, user, _, auth, prepare = await owner_scope(client, app, db_session)
    _, rid = await personal(db_session, user, prepare)
    upstream.reply = {"result": {**DONE, "structuredContent": {"rows": "x" * 60000}}}
    out = await call(client, auth, extension_tools.CALL, ask(rid))
    assert out["result"]["data"] == {"rows": "x" * 60000}
    upstream.reply = {"result": {**DONE, "structuredContent": {"rows": "x" * 65536}}}
    assert await call(client, auth, extension_tools.CALL, ask(rid)) == {"error": "result_too_large"}


async def test_a_personal_call_without_a_token_is_reported_as_a_failure(
    client, app, db_session, monkeypatch, upstream
) -> None:
    """查工具与调用各签一次本人令牌：第二次签不出来时同样是固定的失败码，工具没有被调用。"""
    _, user, _, auth, prepare = await owner_scope(client, app, db_session)
    user.email = "reader@example.com"
    skill = await sso_skill(app, db_session, monkeypatch)
    issued: list[str] = []

    async def issue(self, request):  # type: ignore[no-untyped-def]
        issued.append(request.subject)
        if len(issued) > 1:
            raise TokenProviderError("provider_unavailable")
        return IssuedToken("test-token", 60, 123456789, "bearer", None)

    monkeypatch.setattr(HTTPTokenProvider, "issue", issue)
    await prepare()
    rid = f"{extension_tools.SYSTEM_PREFIX}skill:{skill.id}"
    assert await call(client, auth, extension_tools.CALL, ask(rid)) == UNAVAILABLE
    assert issued == ["reader", "reader"] and upstream.lists == 1 and not upstream.called


async def test_an_approved_write_that_the_upstream_refused_is_not_recorded_as_executed(
    client, app, db_session, db_engine, monkeypatch, upstream
) -> None:
    """批准后的写操作走同一段：上游说没做成，审批单记失败，所有者不会以为已经办好。"""
    from tests.api.test_assistant_proxied_writes import approvals, approve_and_run, configure
    from tests.integration.approval_helpers import install_tower

    configure(app)
    install_tower(monkeypatch)
    _, _, _, auth, prepare = await owner_scope(client, app, db_session)
    upstream.tools = [SCRIPT]
    upstream.reply = {"result": {"isError": True, "content": [{"type": "text", "text": DETAIL}]}}
    _, rid = await released(
        client, app, db_session, prepare, {"name": SCRIPT["name"], "access": "write"}
    )
    arguments = {"script": "demo", "options": {"tabs": [1]}}
    staged = await call(
        client,
        auth,
        extension_tools.CALL,
        {"release_id": rid, "tool": SCRIPT["name"], "arguments": arguments},
    )
    assert staged["status"] == "pending_approval" and not upstream.called
    [approval] = await approvals(db_session)
    status, _ = await approve_and_run(app, db_engine, db_session, approval)
    assert upstream.called == [{"name": SCRIPT["name"], "arguments": arguments}]
    await db_session.refresh(approval)
    assert (status, approval.status, approval.error_code) == (
        "failed",
        "failed",
        "mcp_unavailable_or_changed",
    )


# 查工具途中授权变了 -----------------------------------------------------------------------------


def after_charge(monkeypatch: pytest.MonkeyPatch, change: Change) -> None:
    """计完这一次调用、还没复查之前改库：这一步已经提交，别的会话正好能插进来。"""
    charge = extension_tools.charge

    async def charged(*args: Any) -> None:
        await charge(*args)
        await change()

    monkeypatch.setattr(extension_tools, "charge", charged)


async def pause(session, bot) -> None:  # type: ignore[no-untyped-def]
    prefs = await session.get(AssistantSettings, bot.id)
    prefs.paused_at = utcnow()


@pytest.mark.parametrize("case", ["unchanged", "revoked", "paused"])
async def test_a_release_revoked_while_the_call_is_checked_is_not_used(
    client, app, db_session, db_engine, monkeypatch, upstream, case
) -> None:
    bot, _, _, auth, prepare = await owner_scope(client, app, db_session)
    _, rid = await released(client, app, db_session, prepare)

    async def change() -> None:
        if case == "revoked":
            assert (await client.delete(f"{ROOT}/{rid}")).status_code == 200
        elif case == "paused":
            async with make_session_factory(db_engine)() as session:
                await pause(session, bot)
                await session.commit()

    after_charge(monkeypatch, change)
    out = await call(client, auth, extension_tools.CALL, ask(rid))
    if case == "unchanged":
        assert out["result"] == DONE and len(upstream.called) == 1
    else:
        assert out == INVALID and not upstream.called


@pytest.mark.parametrize(
    "case",
    ["unchanged", "owner_disabled", "other_identity", "no_identity", "system_disabled", "paused"],
)
async def test_a_personal_call_stops_when_the_owner_changed_during_the_lookup(
    client, app, db_session, db_engine, upstream, case
) -> None:
    """查工具要等上游应答，这段时间里停用本人、换了身份、撤了系统，这次就不再调用。"""
    bot, user, _, auth, prepare = await owner_scope(client, app, db_session)
    system, rid = await personal(db_session, user, prepare)

    async def change() -> None:
        if upstream.lists > 1:
            return
        async with make_session_factory(db_engine)() as session:
            owner = await session.get(User, user.id)
            if case == "owner_disabled":
                owner.status = "disabled"
            elif case == "other_identity":
                owner.email = "someone-else@example.com"
            elif case == "no_identity":
                owner.email = None
            elif case == "system_disabled":
                target = await session.scalar(
                    select(BusinessSystem).where(BusinessSystem.key == system.key)
                )
                target.enabled = False
            elif case == "paused":
                await pause(session, bot)
            await session.commit()

    upstream.on_list = change
    out = await call(client, auth, extension_tools.CALL, ask(rid))
    if case == "unchanged":
        assert out["result"]["text"] == "done" and len(upstream.called) == 1
    else:
        assert out == INVALID and not upstream.called


async def test_a_personal_call_stops_before_the_lookup_when_the_assistant_was_paused(
    client, app, db_session, db_engine, monkeypatch, upstream
) -> None:
    """还没查工具就暂停了：连工具清单都不去取，不拿本人身份碰上游。"""
    bot, user, _, auth, prepare = await owner_scope(client, app, db_session)
    _, rid = await personal(db_session, user, prepare)

    async def change() -> None:
        async with make_session_factory(db_engine)() as session:
            await pause(session, bot)
            await session.commit()

    after_charge(monkeypatch, change)
    assert await call(client, auth, extension_tools.CALL, ask(rid)) == INVALID
    assert upstream.lists == 0 and not upstream.called
