"""Codex 席位登录：节点给的一次性代码要原样到管理员手里（接口与命令行），授权后不用填认证码。"""

import json
from datetime import UTC, datetime

import pytest

from coreman.api.routers import runtime_seats
from coreman.core.db.models import RuntimeNode
from tests.api.conftest import login_as
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.integration.worker_helpers import seed_bot

SEAT = "0123456789ab"
CODE = "T4RE-EK8H2"
LOGIN = {
    "session_id": "codex-login-1",
    "authorization_url": "https://auth.example.com/codex/device",
    "user_code": CODE,
    "needs_code": False,
    "expires_in": 900,
}


def seats(login="required"):
    return [
        {"id": "default", "label": "", "account": "a@example.com", "login": "ready"},
        {"id": SEAT, "label": "备用", "account": "", "login": login},
    ]


@pytest.fixture
async def node(db_session):
    _, relay, _ = await seed_bot(db_session, model="codex/gpt-5.5")
    row = await db_session.get(RuntimeNode, relay.runtime_node_id)
    row.heartbeat_at = datetime.now(UTC)
    row.capabilities = {
        "claude": {"installed": False},
        "codex": {"installed": True, "login": "ready", "seat_switch_v1": True, "seats": seats()},
    }
    await db_session.commit()
    return row


@pytest.fixture
def calls(monkeypatch):
    """假节点：设备码登录，浏览器里授权完就登录好，不收认证码。"""
    seen = []

    async def agent(relay, cipher, operation, payload=None):
        seen.append((relay.model_provider, operation, payload))
        if operation == "seat-login-start":
            return {"success": True, **LOGIN}
        rows = seats("ready")
        rows[1]["account"] = "b@example.com"
        return {"success": True, "seats": [{**r, "active": r["id"] == "default"} for r in rows]}

    monkeypatch.setattr(runtime_seats, "call_agent", agent)
    return seen


async def test_admin_gets_the_one_time_code_and_finishes_without_a_browser_code(
    client, db_session, node, calls
):
    await login_as(client, db_session, role="platform_admin")
    url = f"/api/admin/runtime-nodes/{node.id}/codex/seats/{SEAT}/login"

    started = await client.post(url, json={"method": "oauth"})
    assert started.status_code == 200, started.text
    # 五项都要到：没有代码打开链接也授权不了，needs_code 决定页面要不要认证码。
    assert started.json()["data"] == LOGIN

    done = await client.post(f"{url}/complete", json={"session_id": LOGIN["session_id"]})
    assert done.status_code == 200, done.text
    assert calls == [
        ("codex", "seat-login-start", {"seat_id": SEAT}),
        (
            "codex",
            "seat-login-complete",
            {"seat_id": SEAT, "session_id": LOGIN["session_id"], "code": None},
        ),
    ]
    seat = done.json()["data"]["seats"][1]
    assert (seat["login"], seat["account"]) == ("ready", "b@example.com")
    # 登录结果要存下来，关掉弹框再打开（或换个人看）不能又变回未登录。
    await db_session.refresh(node)
    stored = node.capabilities["codex"]["seats"][1]
    assert (stored["login"], stored["account"]) == ("ready", "b@example.com")


async def test_command_line_prints_the_one_time_code_and_the_next_command(
    cli,  # noqa: F811
    db_session,
    node,
    calls,
):
    await add_user(db_session, "ops", "platform_admin")
    login = ("runtimes", "seat-login", "node-1", "codex", "备用", "--as", "ops")

    code, out, err = await cli(*login)
    assert code == 0, err
    rows = [line.split() for line in out.splitlines()]
    assert ["一次性代码", CODE] in rows
    assert ["授权链接", LOGIN["authorization_url"]] in rows
    assert ["有效期", "15", "分钟"] in rows
    # 设备码登录没有认证码可填，给出的下一条命令不能让人去找 --code。
    assert "输入一次性代码" in out and "--code" not in out
    follow = out.strip().rsplit("：", 1)[1].split()
    assert follow == [
        *("runtimes", "seat-login-complete", "node-1", "codex", SEAT),
        *("--session", LOGIN["session_id"]),
    ]

    code, out, err = await cli(*login, "--json")
    assert code == 0, err
    assert json.loads(out) == LOGIN

    # 打印出来的命令照抄就能完成登录。
    code, out, err = await cli(*follow, "--as", "ops")
    assert code == 0, err
    assert "b@example.com" in out
    assert calls[-1] == (
        "codex",
        "seat-login-complete",
        {"seat_id": SEAT, "session_id": LOGIN["session_id"], "code": None},
    )
