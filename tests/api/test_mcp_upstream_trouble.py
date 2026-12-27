"""上游 MCP 服务不按常理回应时：会话作废了重新握手、已批准的写不重发，回的不是结果就说清楚。"""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from coreman.core.assistants import extension_tools
from coreman.core.assistants.approvals import service
from coreman.core.auth.system_access import MCP_MOUNTS_ENV, token_env_var
from coreman.core.db.models import AssistantRelease, BusinessSystem, SkillMcpAccount
from coreman.core.knowledge import mcp_pool
from coreman.core.systems_catalog import mcp_client
from tests.api.test_assistant_extensions import LISTING, owner_scope
from tests.api.test_assistant_tool_groups import call
from tests.api.test_skill_mcp_pool import Upstream, mounted, pooled_setup, rpc

URL = "https://mcp.example.com/mcp"
TOOL = "get_design_context"
PAGE = "<html><body>502 Bad Gateway</body></html>"


# 账号池：同一个账号的会话反复用 -----------------------------------------------------------------


class Restarting(Upstream):
    """会重启的上游：`restart` 之后旧会话一律回 `gone`，握手一次才恢复；`broken` 为真时握了也没用。

    `answers` 排着的状态码先用在接下来的几次工具调用上。
    """

    def __init__(self) -> None:
        super().__init__()
        self.gone: int | None = None
        self.broken = False
        self.answers: list[int] = []

    def restart(self, status: int, *, broken: bool = False) -> None:
        self.gone, self.broken = status, broken
        self.calls.clear()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if "mcp-session-id" in request.headers:
            method = json.loads(request.content)["method"]
            token = request.headers["authorization"].removeprefix("Bearer ")
            if self.gone is not None:
                self.calls.append((token, method))
                return httpx.Response(self.gone)
            if method == "tools/call" and self.answers:
                self.calls.append((token, method))
                return httpx.Response(self.answers.pop(0))
        elif not self.broken:
            self.gone = None
        return super().__call__(request)

    def methods(self) -> list[str]:
        return [method for _, method in self.calls]


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch):
    fake = Restarting()
    monkeypatch.setattr(mcp_pool, "transport_factory", lambda: httpx.MockTransport(fake))
    mcp_pool.reset_cache()
    yield fake
    mcp_pool.reset_cache()


async def employee(client, session, db_engine, monkeypatch, *tokens: str):
    """装了账号池技能的普通员工；返回它调一次工具的办法。"""
    bot, skill, _ = await pooled_setup(client, session, db_engine, monkeypatch, tokens=tokens)
    env = await mounted(session, bot, client._transport.app.state.cipher)
    url = json.loads(env[MCP_MOUNTS_ENV])[0]["url"]
    token = env[token_env_var(mcp_pool.mount_key(skill))]

    async def use(rid: int) -> dict[str, Any]:
        reply = await rpc(client, url, token, "tools/call", {"name": TOOL}, rid=rid)
        assert reply.status_code == 200, reply.text
        return reply.json()

    return use


@pytest.mark.parametrize("status", [404, 400])
async def test_a_restarted_upstream_is_greeted_again_without_the_employee_noticing(
    client, db_session, db_engine, monkeypatch, pool, status
):
    use = await employee(client, db_session, db_engine, monkeypatch, "A")
    assert (await use(1))["result"]["content"][0]["text"] == "design via A"
    pool.restart(status)

    again = await use(2)

    assert again["id"] == 2 and again["result"]["content"][0]["text"] == "design via A"
    assert pool.methods() == ["tools/call", "initialize", "notifications/initialized", "tools/call"]
    # 新会话留着接着用，不用每次都握手。
    pool.calls.clear()
    assert "result" in await use(3)
    assert pool.methods() == ["tools/call"]


async def test_an_upstream_that_keeps_refusing_is_tried_once_more_and_then_reported(
    client, db_session, db_engine, monkeypatch, pool
):
    use = await employee(client, db_session, db_engine, monkeypatch, "A")
    await use(1)
    pool.restart(404, broken=True)

    failed = await use(2)

    assert failed["error"]["message"] == "MCP 服务出错（HTTP 404）"
    assert pool.methods().count("tools/call") == 2 and pool.methods().count("initialize") == 1
    account = await db_session.scalar(
        select(SkillMcpAccount).execution_options(populate_existing=True)
    )
    assert account.last_error == "MCP 服务出错（HTTP 404）" and account.usage_count == 1


async def test_a_service_without_sessions_is_not_asked_twice(
    client, db_session, db_engine, monkeypatch, pool
):
    """上游没给会话号：404 不是会话过期，再发一遍也没用。"""
    use = await employee(client, db_session, db_engine, monkeypatch, "A")
    asked: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        asked.append(body["method"])
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        return httpx.Response(404 if body["method"] == "tools/call" else 202)

    monkeypatch.setattr(mcp_pool, "transport_factory", lambda: httpx.MockTransport(handle))
    assert (await use(1))["error"]["message"] == "MCP 服务出错（HTTP 404）"
    assert asked == ["initialize", "notifications/initialized", "tools/call"]


@pytest.mark.parametrize(
    ("status", "said"),
    [(404, "MCP 服务出错（HTTP 404）"), (401, "写入结果未确认，不自动重试")],
)
async def test_an_approved_write_is_sent_once_whatever_the_upstream_says(
    client, db_session, db_engine, monkeypatch, pool, status, said
):
    """可能已经写进去了：不重新握手再发，不续期令牌再发，也不换账号再发。"""
    _, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A", "B"))
    cipher = client._transport.app.state.cipher
    listing = await mcp_pool.call(db_session, cipher, skill, 1, "tools/list", {}, fresh=True)

    async def approved(access: str, *answers: int) -> dict[str, Any]:
        digest = mcp_client.tool_digest(listing["result"], TOOL)
        rule = {"name": TOOL, "access": access, "schema_digest": digest}
        pool.calls.clear()
        pool.answers = list(answers)
        params = {"name": TOOL, "arguments": {}}
        return await mcp_pool.call(
            db_session, cipher, skill, 2, "tools/call", params, approved=rule
        )

    refused = await approved("write", status)
    assert refused["error"]["message"] == said and "result" not in refused
    assert pool.methods().count("tools/call") == 1 and pool.refreshed == 0
    # 只读的没有这个顾虑：照样换个会话或令牌再试一次。
    assert "result" in await approved("read", status)
    assert pool.methods().count("tools/call") == 2


@pytest.mark.parametrize(
    ("answer", "unsure"),
    [
        (httpx.ReadTimeout("x"), True),
        (500, True),
        ("page", True),
        ("no_result", True),
        (httpx.ConnectError("x"), False),
        (404, False),
        ("refused", False),
    ],
    ids=["no_reply", "http_500", "not_json", "no_result", "unreachable", "http_404", "rpc_error"],
)
async def test_an_approved_write_without_a_clear_answer_is_reported_as_unknown(
    client, db_session, db_engine, monkeypatch, pool, answer, unsure
):
    """请求发出去了、没拿到结果：助理要先核对，不能当成失败再提交一次。"""
    _, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    cipher = client._transport.app.state.cipher
    listing = await mcp_pool.call(db_session, cipher, skill, 1, "tools/list", {}, fresh=True)
    rule = {
        "name": TOOL,
        "access": "write",
        "schema_digest": mcp_client.tool_digest(listing["result"], TOOL),
    }
    sent = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        body = json.loads(request.content)
        if body["method"] != "tools/call":
            return pool(request)
        sent += 1
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return httpx.Response(answer)
        if answer == "page":
            return page(body)
        reply = {"jsonrpc": "2.0", "id": body["id"]}
        refused = {"error": {"code": -32000, "message": "不允许"}}
        return httpx.Response(
            200, json={**reply, **(refused if answer == "refused" else {"result": "x"})}
        )

    monkeypatch.setattr(mcp_pool, "transport_factory", lambda: httpx.MockTransport(handle))
    release = AssistantRelease(skill_id=skill.id, revision=skill.revision)
    out = await extension_tools.invoke(
        db_session, cipher, uuid.uuid4(), uuid.uuid4(), 1, release, rule, {}, AsyncMock()
    )
    assert out == ({"error": "outcome_unknown"} if unsure else extension_tools.MCP_FAILURE)
    assert service.uncertain(out["error"]) is unsure and sent == 1


# 回的不是约定的结果 -------------------------------------------------------------------------------


def page(_body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, text=PAGE, headers={"content-type": "text/html"})


def broken_json(_body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, text='{"id": ', headers={"content-type": "application/json"})


def stream(*lines: str) -> httpx.Response:
    text = "".join(f"{line}\n\n" for line in lines)
    return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})


def others_only(body: dict[str, Any]) -> httpx.Response:
    other = {"jsonrpc": "2.0", "id": body["id"] + 100, "result": {"content": []}}
    return stream(": keep-alive", "data: [DONE]", f"data: {json.dumps(other)}")


def result(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def noisy_stream(body: dict[str, Any]) -> httpx.Response:
    """真正的结果前面夹着心跳、不是 JSON 的行和别的编号。"""
    mine = {"jsonrpc": "2.0", "id": body["id"], "result": result("找到了")}
    other = {"jsonrpc": "2.0", "id": body["id"] + 100, "result": result("别人的")}
    return stream(
        ": keep-alive", "data: ping", f"data: {json.dumps(other)}", f"data: {json.dumps(mine)}"
    )


def array(body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json=[
            {"jsonrpc": "2.0", "method": "notifications/progress"},
            {"jsonrpc": "2.0", "id": body["id"] + 100, "result": result("别人的")},
            {"jsonrpc": "2.0", "id": body["id"], "result": result("找到了")},
        ],
    )


def array_of_others(body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json=[{"jsonrpc": "2.0", "id": body["id"] + 100, "result": {}}])


NOT_JSON, NO_RESULT = "MCP 服务返回的不是 JSON", "MCP 服务没有返回结果"
UNUSABLE = [
    pytest.param(page, NOT_JSON, id="web-page"),
    pytest.param(broken_json, NOT_JSON, id="cut-off-json"),
    pytest.param(others_only, NO_RESULT, id="stream-without-the-answer"),
    pytest.param(array_of_others, NO_RESULT, id="array-without-the-answer"),
]
READABLE = [pytest.param(noisy_stream, id="noisy-stream"), pytest.param(array, id="array")]


def upstream(answer) -> httpx.MockTransport:
    """握手正常，之后调工具一律用 `answer` 回应的上游。"""

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["method"] == "initialize":
            reply = {"jsonrpc": "2.0", "id": body["id"], "result": {}}
            return httpx.Response(200, json=reply, headers={"mcp-session-id": "s-1"})
        if body["method"].startswith("notifications/"):
            return httpx.Response(202)
        return answer(body)

    return httpx.MockTransport(handle)


@pytest.mark.parametrize(("answer", "said"), UNUSABLE)
async def test_calling_a_system_reports_an_unusable_reply_in_words(answer, said):
    async with httpx.AsyncClient(transport=upstream(answer)) as http:
        with pytest.raises(mcp_client.McpError) as failed:
            await mcp_client.call_tool(URL, "tok", "run", {}, http=http)
    assert failed.value.reason == said


@pytest.mark.parametrize("answer", READABLE)
async def test_calling_a_system_picks_its_own_answer_out_of_the_reply(answer):
    async with httpx.AsyncClient(transport=upstream(answer)) as http:
        done = await mcp_client.call_tool(URL, "tok", "run", {}, http=http)
    assert done == mcp_client.ToolResult(True, "找到了", {})


@pytest.mark.parametrize(("answer", "said"), UNUSABLE)
async def test_an_employee_is_told_when_the_pooled_service_reply_is_unusable(
    client, db_session, db_engine, monkeypatch, pool, answer, said
):
    use = await employee(client, db_session, db_engine, monkeypatch, "A")
    mcp_pool.reset_cache()
    monkeypatch.setattr(mcp_pool, "transport_factory", lambda: upstream(answer))
    reply = await use(5)
    assert reply["id"] == 5 and reply["error"]["message"] == said
    # 管理员在账号池里也看得到是哪种毛病。
    account = await db_session.scalar(
        select(SkillMcpAccount).execution_options(populate_existing=True)
    )
    assert account.last_error == said


@pytest.mark.parametrize("answer", READABLE)
async def test_an_employee_gets_its_own_answer_from_the_pooled_service(
    client, db_session, db_engine, monkeypatch, pool, answer
):
    use = await employee(client, db_session, db_engine, monkeypatch, "A")
    mcp_pool.reset_cache()
    monkeypatch.setattr(mcp_pool, "transport_factory", lambda: upstream(answer))
    assert (await use(5))["result"] == result("找到了")


async def test_a_question_from_the_pooled_service_is_not_taken_for_the_answer(
    client, db_session, db_engine, monkeypatch, pool
):
    """上游自己发来的请求单独编号，可能正好和我们的撞上：它不是结果，接着往下找。"""

    def answer(body: dict[str, Any]) -> httpx.Response:
        ping = {"jsonrpc": "2.0", "id": body["id"], "method": "ping"}
        mine = {"jsonrpc": "2.0", "id": body["id"], "result": result("找到了")}
        return stream(f"data: {json.dumps(ping)}", f"data: {json.dumps(mine)}")

    use = await employee(client, db_session, db_engine, monkeypatch, "A")
    mcp_pool.reset_cache()
    monkeypatch.setattr(mcp_pool, "transport_factory", lambda: upstream(answer))
    assert (await use(5))["result"] == result("找到了")


async def test_one_system_answering_with_a_web_page_does_not_hide_the_others(
    client, app, db_session, monkeypatch
):
    """助理列扩展：网关回了网页的那个系统标成不可用，别的系统照常列出来。"""
    _, user, _, auth, prepare = await owner_scope(client, app, db_session)
    user.email = "reader@example.com"
    for key, name in (("crm", "客户"), ("stock", "库存")):
        address = f"https://{key}.example.com/mcp"
        db_session.add(BusinessSystem(key=key, name=name, token_delivery="mcp", mcp_url=address))
    await prepare()

    def listing(body: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": LISTING})

    def make_http(url: str, **_: Any) -> httpx.AsyncClient:
        broken = httpx.URL(url).host == "crm.example.com"
        return httpx.AsyncClient(transport=upstream(page if broken else listing))

    monkeypatch.setattr(mcp_client, "make_http", make_http)
    services = (await call(client, auth, extension_tools.LIST, {}))["services"]
    listed = {service["name"]: service for service in services}
    assert set(listed) == {"客户", "库存"}
    assert listed["客户"]["tools"] == [] and listed["客户"]["error"]
    assert [tool["name"] for tool in listed["库存"]["tools"]] == ["get_stock"]
    assert "error" not in listed["库存"]
