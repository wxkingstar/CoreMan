"""席位的恢复、刷新登录、读额度：谁能用、账号变了额度跟着换、节点连不上时管理员看到什么。"""

import json
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import func, select

from coreman.core.db.models import AuditLog, RuntimeAccount, RuntimeNode
from coreman.core.db.session import make_session_factory
from coreman.core.relay import agent_client, seat_switch
from tests.api.conftest import login_as
from tests.integration.worker_helpers import seed_bot

SPARE = "0123456789ab"
SEATS = [
    {"id": "default", "label": "", "account": "a@example.com", "login": "ready", "active": True},
    {"id": SPARE, "label": "备用", "account": "b@example.com", "login": "ready", "active": False},
]


async def prepare(client, session, *, role="platform_admin"):
    """一台在线、两个席位都能用的节点；返回（节点，实例，接口前缀）。"""
    _, relay, _ = await seed_bot(session)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    node.heartbeat_at = datetime.now(UTC)
    node.capabilities = {
        "claude": {
            "installed": True,
            "login": "ready",
            "account": "a@example.com",
            "seat_switch_v1": True,
            "login_refresh_v1": True,
            "seat_quota_probe_v1": True,
            "seats": SEATS,
        }
    }
    await session.commit()
    await login_as(client, session, role=role)
    return node, relay, f"/api/admin/runtime-nodes/{node.id}/claude"


def fake_node(monkeypatch, answers=None):
    """平台照常组请求、认回执，只把到节点的连接换掉；返回节点收到的操作名。

    `answers` 按操作名给节点的回答，给异常表示连接在这一步断了；没写的一律成功并带回席位清单。
    """
    received = []

    def serve(request: httpx.Request) -> httpx.Response:
        operation = json.loads(request.content)["type"]
        received.append(operation)
        answer = (answers or {}).get(operation, {"success": True, "seats": SEATS})
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(
        agent_client,
        "make_http",
        lambda relay: httpx.AsyncClient(
            base_url="http://runtime", transport=httpx.MockTransport(serve)
        ),
    )
    return received


CARE = [f"/seats/{SPARE}/resume", "/refresh-login", f"/seats/{SPARE}/quota-probe"]


@pytest.mark.parametrize("role", ["team_lead", "member"])
@pytest.mark.parametrize("path", CARE)
async def test_leads_and_members_cannot_resume_refresh_or_probe(
    client, db_session, monkeypatch, role, path
):
    _, relay, base = await prepare(client, db_session, role=role)
    received = fake_node(monkeypatch)
    relay.paused_seats = [SPARE]
    await db_session.commit()
    denied = await client.post(base + path)
    assert denied.status_code == 403, denied.text
    # 没有白耗账号用量，管理员暂停的席位也还停着。
    assert received == []
    await db_session.refresh(relay)
    assert relay.paused_seats == [SPARE]


@pytest.mark.parametrize(
    ("path", "operations", "still_paused"),
    [
        (CARE[0], [], []),
        (CARE[1], ["seat-login-refresh", "seat-login-verify"], [SPARE]),
        (CARE[2], ["seat-quota-probe"], [SPARE]),
    ],
)
async def test_the_committee_can_resume_refresh_and_probe(
    client, db_session, monkeypatch, path, operations, still_paused
):
    _, relay, base = await prepare(client, db_session, role="ai_committee")
    received = fake_node(monkeypatch)
    relay.paused_seats = [SPARE]
    await db_session.commit()
    done = await client.post(base + path)
    assert done.status_code == 200, done.text
    assert received == operations
    await db_session.refresh(relay)
    assert (relay.paused_seats or []) == still_paused


@pytest.mark.parametrize(
    ("now_signed_in", "expected"),
    [
        # 新账号在别处观测过额度：马上用它的。
        ({"account": "c@example.com"}, Decimal("12")),
        # 从没见过的账号：先清空，不能拿旧账号的数字顶着。
        ({"account": "d@example.com"}, None),
        ({"account": "a@example.com"}, Decimal("80")),
        # 只是退出登录、没换账号：上次观测到的还留着。
        ({"account": "", "login": "required"}, Decimal("80")),
    ],
    ids=["known-account", "unseen-account", "same-account", "signed-out"],
)
async def test_refreshing_login_shows_the_quota_of_whoever_is_signed_in_now(
    client, db_session, monkeypatch, now_signed_in, expected
):
    _, relay, base = await prepare(client, db_session)
    relay.rate_limit_7d_used_pct = Decimal("80")
    db_session.add(
        RuntimeAccount(
            provider="claude",
            account="c@example.com",
            seven_day_used_pct=Decimal("12"),
            observation={"plan_type": "max", "shared_from": None},
        )
    )
    await db_session.commit()
    # 之后的模型验证没做成，额度不会被新读数盖掉：显示什么全看刷新这一步。
    failed = {"success": False, "code": "operation_failed", "message": "模型没有响应"}
    answers = {
        "seat-login-refresh": {"success": True, "seats": [{**SEATS[0], **now_signed_in}, SEATS[1]]},
        "seat-login-verify": failed,
    }
    received = fake_node(monkeypatch, answers)
    response = await client.post(f"{base}/refresh-login")
    if now_signed_in.get("login") == "required":
        assert response.status_code == 200 and received == ["seat-login-refresh"]
    else:
        assert response.status_code == 422 and response.json()["message"] == "模型没有响应"
        assert received == ["seat-login-refresh", "seat-login-verify"]
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == expected
    if now_signed_in["account"] in {"c@example.com", "d@example.com"}:
        # 旧账号的额度留在它自己名下，换回来时还在。
        old = await db_session.get(RuntimeAccount, ("claude", "a@example.com"))
        assert old is not None and old.seven_day_used_pct == Decimal("80")


async def test_signing_in_after_being_signed_out_drops_the_leftover_quota(
    client, db_session, monkeypatch
):
    node, relay, base = await prepare(client, db_session)
    cap = node.capabilities["claude"]
    signed_out = {**SEATS[0], "account": "", "login": "required"}
    node.capabilities = {
        "claude": {**cap, "account": "", "login": "required", "seats": [signed_out, SEATS[1]]}
    }
    # 上一个账号退出登录后，它的额度还显示在实例上。
    relay.rate_limit_7d_used_pct = Decimal("80")
    await db_session.commit()
    someone_else = {**SEATS[0], "account": "d@example.com"}
    fake_node(
        monkeypatch,
        {
            "seat-login-refresh": {"success": True, "seats": [someone_else, SEATS[1]]},
            "seat-login-verify": {"success": False, "code": "operation_failed", "message": "x"},
        },
    )
    assert (await client.post(f"{base}/refresh-login")).status_code == 422
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct is None


@pytest.mark.parametrize(
    ("method", "path", "body", "operation"),
    [
        ("POST", "/seats", {"label": "新席位"}, "seat-create"),
        ("POST", "/refresh-login", None, "seat-login-refresh"),
        ("POST", f"/seats/{SPARE}/activate", None, "seat-activate"),
        ("POST", f"/seats/{SPARE}/quota-probe", None, "seat-quota-probe"),
        ("DELETE", f"/seats/{SPARE}", None, "seat-remove"),
    ],
)
async def test_losing_the_node_midway_tells_the_admin_to_check_the_runtime(
    client, db_session, monkeypatch, method, path, body, operation
):
    node, _, base = await prepare(client, db_session)
    received = fake_node(monkeypatch, {operation: httpx.ConnectError("connection_lost")})
    response = await client.request(method, base + path, json=body)
    assert response.status_code == 502, response.text
    assert response.json()["message"] == "席位操作未完成，请检查运行时在线状态"
    assert received == [operation]
    # 没做成的事不记成做过，页面上的席位也没变。
    assert await db_session.scalar(select(func.count()).select_from(AuditLog)) == 0
    await db_session.refresh(node)
    assert node.capabilities["claude"]["seats"] == SEATS


async def test_refreshing_login_waits_its_turn_behind_a_seat_switch(
    client, db_session, db_engine, monkeypatch
):
    node, _, base = await prepare(client, db_session)
    received = fake_node(monkeypatch)
    async with seat_switch.guard(make_session_factory(db_engine), node.id, "claude"):
        busy = await client.post(f"{base}/refresh-login")
    assert busy.status_code == 409, busy.text
    assert busy.json()["message"] == "正在检测登录状态或切换席位，请稍后再试"
    assert received == []
    again = await client.post(f"{base}/refresh-login")
    assert again.status_code == 200, again.text
    assert received == ["seat-login-refresh", "seat-login-verify"]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "live-status", None),
        ("POST", "agent-probe", {"operation": "health-check"}),
    ],
)
async def test_status_and_probe_of_an_offline_runtime_explain_themselves(
    client, db_session, method, path, body
):
    node, relay, _ = await prepare(client, db_session)
    # 节点已经没有心跳：请求走真的反向通道，在平台这边就被挡回来。
    node.heartbeat_at = None
    await db_session.commit()
    response = await client.request(
        method, f"/api/admin/relay-servers/{relay.id}/{path}", json=body
    )
    assert response.status_code == 502, response.text
    assert response.json()["code"] == 502 and "Agent 请求失败" in response.json()["message"]
    assert await db_session.scalar(select(func.count()).select_from(AuditLog)) == 0
