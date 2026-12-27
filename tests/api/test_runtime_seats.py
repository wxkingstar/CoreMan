"""运行时席位：平台管理员与 AI 委员会在管理台给节点添加账号、远程登录、切换当前席位、移除。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from coreman.api.routers import runtime_seats
from coreman.core.db.models import AuditLog, RelayServer, RuntimeAccount, RuntimeNode
from coreman.core.db.session import make_session_factory
from coreman.core.relay.agent_client import AgentError
from coreman.core.relay.quota import Quota, QuotaWindow, save_quota
from tests.api.conftest import login_as
from tests.integration.worker_helpers import seed_bot

SEAT = "0123456789ab"


def seats(active="default", *, extra=True):
    rows = [{"id": "default", "label": "", "account": "a@example.com", "login": "ready"}]
    if extra:
        rows.append({"id": SEAT, "label": "张三", "account": "b@example.com", "login": "ready"})
    return [{**row, "active": row["id"] == active} for row in rows]


async def prepare(client, session, *, supported=True, role="platform_admin"):
    _, relay, _ = await seed_bot(session)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    node.heartbeat_at = datetime.now(UTC)
    node.capabilities = {
        "claude": {
            "installed": True,
            "login": "ready",
            **({"seat_switch_v1": True, "seats": seats(extra=False)} if supported else {}),
        },
        "codex": {"installed": False},
    }
    await session.commit()
    await login_as(client, session, role=role)
    return node, relay


def fake_node(monkeypatch, *, fail=None):
    calls = []
    state = {"active": "default"}

    async def agent(relay, cipher, operation, payload=None):
        calls.append((operation, payload))
        if fail is not None:
            raise fail
        if operation == "seat-create":
            return {"success": True, "seat_id": SEAT, "seats": seats()}
        if operation == "seat-login-start":
            return {
                "success": True,
                "session_id": "login-1",
                "authorization_url": "https://claude.com/cai/oauth/authorize?code=true&state=s",
                "user_code": "",
                "needs_code": True,
                "expires_in": 900,
            }
        if operation == "seat-activate":
            state["active"] = payload["seat_id"]
        if operation == "seat-remove":
            return {"success": True, "seats": seats(state["active"], extra=False)}
        return {"success": True, "seats": seats(state["active"])}

    monkeypatch.setattr(runtime_seats, "call_agent", agent)
    return calls


def base(node, provider="claude"):
    return f"/api/admin/runtime-nodes/{node.id}/{provider}/seats"


async def test_admin_adds_signs_in_and_switches_a_seat(client, db_session, monkeypatch):
    node, relay = await prepare(client, db_session)
    calls = fake_node(monkeypatch)
    relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = Decimal("100"), Decimal("80")
    relay.rate_limit_5h_resets_at = datetime(2026, 11, 1, 12, tzinfo=UTC)
    await db_session.commit()

    created = await client.post(base(node), json={"label": "张三"})
    assert created.status_code == 201, created.text
    assert created.json()["data"]["seat_id"] == SEAT
    assert calls[-1] == ("seat-create", {"label": "张三"})
    await db_session.refresh(node)
    assert [s["id"] for s in node.capabilities["claude"]["seats"]] == ["default", SEAT]

    started = await client.post(f"{base(node)}/{SEAT}/login")
    assert started.status_code == 200, started.text
    assert started.json()["data"]["needs_code"] is True
    assert started.json()["data"]["authorization_url"].startswith("https://claude.com/")
    done = await client.post(
        f"{base(node)}/{SEAT}/login/complete", json={"session_id": "login-1", "code": "abc#s"}
    )
    assert done.status_code == 200, done.text
    assert calls[-1] == (
        "seat-login-complete",
        {"seat_id": SEAT, "session_id": "login-1", "code": "abc#s"},
    )

    switched = await client.post(f"{base(node)}/{SEAT}/activate")
    assert switched.status_code == 200, switched.text
    assert [s["active"] for s in switched.json()["data"]["seats"]] == [False, True]
    await db_session.refresh(node)
    assert node.capabilities["claude"]["account"] == "b@example.com"
    assert node.capabilities["claude"]["login"] == "ready"
    await db_session.refresh(relay)
    # 新席位的账号没有观测过额度：清空；旧席位的额度留在它的账号行上，不再写快照。
    assert relay.rate_limit_5h_used_pct is None and relay.rate_limit_7d_used_pct is None
    assert relay.seat_quotas is None
    old = await db_session.get(RuntimeAccount, ("claude", "a@example.com"), populate_existing=True)
    assert old is not None and old.five_hour_used_pct == Decimal("100")
    # 新席位的账号在别处观测到了额度（另一台节点、备用席位读取）。
    await save_quota(
        db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=3), plan_type="max")
    )
    await db_session.commit()
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == Decimal("3")

    back = await client.post(f"{base(node)}/default/activate")
    assert back.status_code == 200, back.text
    await db_session.refresh(relay)
    assert relay.rate_limit_5h_used_pct == Decimal("100")
    assert relay.rate_limit_5h_resets_at == datetime(2026, 11, 1, 12, tzinfo=UTC)
    assert relay.rate_limit_7d_used_pct == Decimal("80")
    assert relay.health_status == "unknown" and relay.seat_quotas is None
    again = await client.post(f"{base(node)}/{SEAT}/activate")
    assert again.status_code == 200, again.text
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == Decimal("3") and relay.rate_limit_5h_used_pct is None
    assert relay.quota_observation["plan_type"] == "max"
    back = await client.post(f"{base(node)}/default/activate")
    assert back.status_code == 200, back.text

    removed = await client.delete(f"{base(node)}/{SEAT}")
    assert removed.status_code == 200, removed.text
    actions = (
        await db_session.scalars(
            select(AuditLog.action).where(AuditLog.target_id == str(node.id)).order_by(AuditLog.id)
        )
    ).all()
    assert actions == [
        "runtime.seat_create",
        "runtime.seat_login",
        "runtime.seat_activate",
        "runtime.seat_activate",
        "runtime.seat_activate",
        "runtime.seat_activate",
        "runtime.seat_remove",
    ]


async def test_switching_to_a_seat_uses_the_legacy_snapshot_until_its_account_reports(
    client, db_session, monkeypatch
):
    node, relay = await prepare(client, db_session)
    fake_node(monkeypatch)
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seats": seats()},
    }
    relay.rate_limit_7d_used_pct = Decimal("80")
    relay.seat_quotas = {SEAT: {"rate_limit_7d_used_pct": 5.0, "rate_limit_5h_used_pct": None}}
    await db_session.commit()
    switched = await client.post(f"{base(node)}/{SEAT}/activate")
    assert switched.status_code == 200, switched.text
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == Decimal("5")


async def test_switch_uses_the_seat_account_known_before_the_switch(
    client, db_session, monkeypatch
):
    node, relay = await prepare(client, db_session)
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seats": seats()},
    }
    db_session.add(
        RuntimeAccount(
            provider="claude",
            account="b@example.com",
            seven_day_used_pct=Decimal("42"),
            observation={"plan_type": "max", "shared_from": None},
        )
    )
    relay.rate_limit_7d_used_pct = Decimal("80")
    await db_session.commit()

    async def old_daemon(relay, cipher, operation, payload=None):
        # 未升级的节点：切换结果里新当前席位给的仍是旧账号。
        rows = [{**row, "account": "a@example.com", "active": row["id"] == SEAT} for row in seats()]
        return {"success": True, "seats": rows}

    monkeypatch.setattr(runtime_seats, "call_agent", old_daemon)
    switched = await client.post(f"{base(node)}/{SEAT}/activate")
    assert switched.status_code == 200, switched.text
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == Decimal("42")
    # 存进 capabilities 的新当前席位也是切换前知道的账号，不是旧节点回的旧账号。
    await db_session.refresh(node)
    stored = node.capabilities["claude"]
    assert stored["account"] == "b@example.com"
    assert next(s for s in stored["seats"] if s["active"])["account"] == "b@example.com"


async def test_relogin_of_the_active_seat_to_another_account_reprojects(
    client, db_session, monkeypatch
):
    node, relay = await prepare(client, db_session)
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seats": seats(extra=False)},
    }
    db_session.add(
        RuntimeAccount(
            provider="claude",
            account="a@example.com",
            seven_day_used_pct=Decimal("80"),
            observation={"plan_type": "max", "shared_from": None},
        )
    )
    relay.rate_limit_7d_used_pct = Decimal("80")
    await db_session.commit()

    async def agent(relay, cipher, operation, payload=None):
        rows = seats(extra=False)
        rows[0] = {**rows[0], "account": "b@example.com"}
        return {"success": True, "seats": rows}

    monkeypatch.setattr(runtime_seats, "call_agent", agent)
    done = await client.post(
        f"{base(node)}/default/login/complete", json={"session_id": "login-1", "code": "abc"}
    )
    assert done.status_code == 200, done.text
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct is None
    old = await db_session.get(RuntimeAccount, ("claude", "a@example.com"), populate_existing=True)
    assert old is not None and old.seven_day_used_pct == Decimal("80")


async def test_ai_committee_manages_seats(client, db_session, monkeypatch):
    node, _ = await prepare(client, db_session, role="ai_committee")
    calls = fake_node(monkeypatch)
    response = await client.post(base(node), json={"label": "张三"})
    assert response.status_code == 201
    response = await client.post(f"{base(node)}/{SEAT}/login")
    assert response.status_code == 200
    response = await client.post(
        f"{base(node)}/{SEAT}/login/complete", json={"session_id": "login-1", "code": "abc"}
    )
    assert response.status_code == 200
    response = await client.post(f"{base(node)}/{SEAT}/activate")
    assert response.status_code == 200
    response = await client.post(f"{base(node)}/default/activate")
    assert response.status_code == 200
    response = await client.delete(f"{base(node)}/{SEAT}")
    assert response.status_code == 200
    assert [op for op, _ in calls] == [
        "seat-create",
        "seat-login-start",
        "seat-login-complete",
        "seat-activate",
        "seat-activate",
        "seat-remove",
    ]


@pytest.mark.parametrize("role", ["team_lead", "member"])
async def test_leads_and_members_cannot_manage_seats(client, db_session, monkeypatch, role):
    node, _ = await prepare(client, db_session, role=role)
    calls = fake_node(monkeypatch)
    requests = [
        client.post(base(node), json={"label": "张三"}),
        client.post(f"{base(node)}/{SEAT}/login"),
        client.post(f"{base(node)}/{SEAT}/login/complete", json={"session_id": "login-1"}),
        client.post(f"{base(node)}/{SEAT}/activate"),
        client.delete(f"{base(node)}/{SEAT}"),
    ]
    for request in requests:
        assert (await request).status_code == 403
    assert calls == []


async def test_old_or_offline_runtime_is_refused(client, db_session, monkeypatch):
    node, _ = await prepare(client, db_session, supported=False)
    calls = fake_node(monkeypatch)
    response = await client.post(base(node), json={"label": "张三"})
    assert response.status_code == 409 and "升级" in response.json()["message"]
    node.capabilities = {"claude": {"installed": True, "seat_switch_v1": True}}
    node.heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
    await db_session.commit()
    response = await client.post(base(node), json={"label": "张三"})
    assert response.status_code == 409 and "在线" in response.json()["message"]
    # 这台节点上没有 Codex 实例。
    response = await client.post(base(node, "codex"), json={"label": "张三"})
    assert response.status_code == 404
    assert calls == []


async def test_node_errors_and_bad_ids_are_reported(client, db_session, monkeypatch):
    node, _ = await prepare(client, db_session)
    fake_node(
        monkeypatch,
        fail=AgentError(
            "x", code="operation_failed", detail="还没有在浏览器里完成授权，完成后再确认"
        ),
    )
    response = await client.post(
        f"{base(node)}/{SEAT}/login/complete", json={"session_id": "login-1"}
    )
    assert response.status_code == 422 and "浏览器" in response.json()["message"]
    response = await client.post(f"{base(node)}/ABC/activate")
    assert response.status_code == 422


def test_heartbeat_keeps_reported_seats():
    from coreman.api.routers.runtime_protocol import Capability

    cap = Capability.model_validate(
        {"installed": True, "seat_switch_v1": True, "seats": seats(SEAT)}
    ).model_dump()
    assert cap["seats"][1] == {
        "id": SEAT,
        "label": "张三",
        "account": "b@example.com",
        "login": "ready",
        "active": True,
        "auth": "oauth",
        "token_expires_at": None,
    }


async def test_node_list_shows_each_seat_with_its_account_quota(client, db_session):
    node, relay = await prepare(client, db_session)
    node.capabilities = {
        **node.capabilities,
        "claude": {
            **node.capabilities["claude"],
            "account": "a@example.com",
            "plan_type": "max",
            "seats": seats(),
        },
    }
    await db_session.commit()
    await save_quota(db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=40)))
    await save_quota(
        db_session, relay.id, Quota(seat_id=SEAT, five_hour=QuotaWindow(used_percentage=100))
    )
    from coreman.core.relay import accounts

    await accounts.note_limit_hit(db_session, relay.id, SEAT)
    await db_session.commit()
    listed = await client.get("/api/admin/runtime-nodes")
    assert listed.status_code == 200, listed.text
    row = next(n for n in listed.json()["data"] if n["id"] == str(node.id))
    by_id = {s["id"]: s for s in row["capabilities"]["claude"]["seats"]}
    assert by_id["default"]["quota"]["rate_limit_7d_used_pct"] == 40.0
    assert by_id["default"]["quota"]["exhausted_until"] is None
    assert by_id[SEAT]["quota"]["rate_limit_5h_used_pct"] == 100.0
    assert by_id[SEAT]["quota"]["exhausted_until"] is not None
    backend = row["backends"][0]
    assert backend["account"] == "a@example.com" and backend["plan_type"] == "max"
    assert backend["rate_limit_7d_used_pct"] == 40.0


async def test_seat_operations_return_each_seat_with_its_account_quota(
    client, db_session, monkeypatch
):
    node, relay = await prepare(client, db_session)
    fake_node(monkeypatch)
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seats": seats()},
    }
    relay.seat_quotas = {SEAT: {"rate_limit_7d_used_pct": 5.0}}
    await db_session.commit()
    await save_quota(db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=40)))
    await db_session.commit()
    switched = await client.post(f"{base(node)}/{SEAT}/activate")
    assert switched.status_code == 200, switched.text
    listed = {s["id"]: s for s in switched.json()["data"]["seats"]}
    assert listed[SEAT]["active"] is True and listed[SEAT]["account"] == "b@example.com"
    # 切走的席位显示它账号的额度；新席位的账号还没有观测，先用旧版留下的快照。
    assert listed["default"]["quota"]["rate_limit_7d_used_pct"] == 40.0
    assert listed[SEAT]["quota"]["rate_limit_7d_used_pct"] == 5.0
    removed = await client.delete(f"{base(node)}/{SEAT}")
    assert removed.status_code == 200, removed.text
    assert [s["id"] for s in removed.json()["data"]["seats"]] == ["default"]
    assert "quota" in removed.json()["data"]["seats"][0]


async def test_opencode_seats_show_the_provider_name_and_their_own_exhaustion(client, db_session):
    from coreman.core.relay import accounts
    from tests.fakes.runtime_node import add_node_relay

    node, _ = await prepare(client, db_session)
    listed_seats = [
        {"id": "default", "label": "", "account": "opencode-go", "login": "ready", "active": True},
        {"id": SEAT, "label": "B", "account": "opencode-go", "login": "ready", "active": False},
    ]
    node.capabilities = {
        **node.capabilities,
        "opencode": {
            "installed": True,
            "login": "ready",
            "account": "opencode-go",
            "seat_switch_v1": True,
            "seats": listed_seats,
        },
    }
    relay = await add_node_relay(db_session, node=node, provider="opencode")
    await db_session.commit()
    await accounts.note_limit_hit(db_session, relay.id, None)
    await db_session.commit()
    listed = await client.get("/api/admin/runtime-nodes")
    assert listed.status_code == 200, listed.text
    row = next(n for n in listed.json()["data"] if n["id"] == str(node.id))
    backend = next(b for b in row["backends"] if b["model_provider"] == "opencode")
    # 给人看的账号仍是服务商名，不带节点和席位。
    assert backend["account"] == "opencode-go"
    by_id = {s["id"]: s for s in row["capabilities"]["opencode"]["seats"]}
    assert by_id["default"]["account"] == "opencode-go" and by_id[SEAT]["account"] == "opencode-go"
    # 两个席位名字相同，但各是各的账号：只有撞限的那个标「已用完」。
    assert by_id["default"]["quota"]["exhausted_until"] is not None
    assert by_id[SEAT]["quota"] is None
    # 按席位区分的账号键只在服务端用，不出现在响应里。
    assert "#" not in listed.text


async def test_seat_quota_probe_saves_the_standby_seat_quota_on_its_account(
    client, db_session, monkeypatch
):
    from coreman.core.relay import seat_probe

    node, relay = await prepare(client, db_session)
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seats": seats()},
    }
    relay.rate_limit_7d_used_pct = Decimal("80")
    await db_session.commit()
    calls = []

    async def agent(relay, cipher, operation, payload=None):
        calls.append((operation, payload))
        return {
            "success": True,
            "seat_id": SEAT,
            "rate_limits": {"seven_day": {"used_percentage": 12.5}, "source": "probe"},
        }

    monkeypatch.setattr(seat_probe, "call_agent", agent)
    # 未升级的节点没有声明能力：不发操作。
    refused = await client.post(f"{base(node)}/{SEAT}/quota-probe")
    assert refused.status_code == 409 and "升级" in refused.json()["message"] and not calls
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seat_quota_probe_v1": True},
    }
    await db_session.commit()
    done = await client.post(f"{base(node)}/{SEAT}/quota-probe")
    assert done.status_code == 200, done.text
    assert calls == [("seat-quota-probe", {"seat_id": SEAT})]
    data = done.json()["data"]
    assert data["observed"] is True
    listed = {s["id"]: s["quota"] for s in data["seats"]}
    assert listed[SEAT]["rate_limit_7d_used_pct"] == 12.5
    # 当前席位（另一个账号）还没有账号记录：显示实例上的额度，实例也没被这次读取改动。
    assert listed["default"]["rate_limit_7d_used_pct"] == 80.0
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == Decimal("80")
    row = await db_session.get(RuntimeAccount, ("claude", "b@example.com"))
    assert row is not None and row.seven_day_used_pct == Decimal("12.5")
    action = await db_session.scalar(
        select(AuditLog.action).where(AuditLog.action == "runtime.seat_quota_probe")
    )
    assert action == "runtime.seat_quota_probe"


async def test_seat_quota_probe_without_usage_and_node_errors(client, db_session, monkeypatch):
    from coreman.core.relay import seat_probe

    node, _ = await prepare(client, db_session)
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seats": seats(), "seat_quota_probe_v1": True},
    }
    await db_session.commit()
    reply: dict = {"success": True, "rate_limits": {"read_status": "no_data"}}

    async def agent(relay, cipher, operation, payload=None):
        if isinstance(reply.get("error"), Exception):
            raise reply["error"]
        return reply

    monkeypatch.setattr(seat_probe, "call_agent", agent)
    empty = await client.post(f"{base(node)}/{SEAT}/quota-probe")
    assert empty.status_code == 200 and empty.json()["data"]["observed"] is False
    # 节点读到了用量，但这个席位的账号未知，没有地方存：不能说「已刷新」。
    node.capabilities = {
        **node.capabilities,
        "claude": {
            **node.capabilities["claude"],
            "seats": [
                *seats(),
                {"id": "feedfeedfeed", "label": "x", "account": "", "login": "ready"},
            ],
        },
    }
    await db_session.commit()
    reply["rate_limits"] = {"seven_day": {"used_percentage": 7}, "source": "probe"}
    unknown = await client.post(f"{base(node)}/feedfeedfeed/quota-probe")
    assert unknown.status_code == 200 and unknown.json()["data"]["observed"] is False
    stored = await client.post(f"{base(node)}/{SEAT}/quota-probe")
    assert stored.status_code == 200 and stored.json()["data"]["observed"] is True
    reply["error"] = AgentError("x", code="operation_failed", detail="额度请求没有完成")
    failed = await client.post(f"{base(node)}/{SEAT}/quota-probe")
    assert failed.status_code == 422 and "额度请求" in failed.json()["message"]


@pytest.mark.parametrize(
    ("provider", "capable", "text"),
    [
        ("antigravity", True, "不支持"),
        ("opencode", True, "不支持"),
        ("claude", False, "升级"),
    ],
)
async def test_seat_quota_probe_refusal_text_depends_on_why(
    client, db_session, monkeypatch, provider, capable, text
):
    from coreman.core.relay import seat_probe

    node, relay = await prepare(client, db_session)
    node.capabilities = {
        **node.capabilities,
        provider: {
            "installed": True,
            "login": "ready",
            "seat_switch_v1": True,
            "seats": seats(extra=False),
            **({"seat_quota_probe_v1": True} if capable else {}),
        },
    }
    relay.model_provider = provider
    await db_session.commit()

    async def agent(relay, cipher, operation, payload=None):
        raise AssertionError("不该发操作")

    monkeypatch.setattr(seat_probe, "call_agent", agent)
    refused = await client.post(f"{base(node, provider)}/default/quota-probe")
    assert refused.status_code == 409
    assert text in refused.json()["message"]
    assert ("升级" in refused.json()["message"]) == (text == "升级")


def test_heartbeat_keeps_the_seat_quota_probe_capability():
    from coreman.api.routers.runtime_protocol import Capability

    assert Capability.model_validate({"seat_quota_probe_v1": True}).seat_quota_probe_v1 is True
    assert Capability.model_validate({}).seat_quota_probe_v1 is False


async def test_seat_switch_guard_lets_one_holder_in_at_a_time(db_engine, db_session):
    from coreman.core.db.session import make_session_factory
    from coreman.core.relay import seat_switch

    _, relay, _ = await seed_bot(db_session)
    node_id = relay.runtime_node_id
    factory = make_session_factory(db_engine)
    async with seat_switch.guard(factory, node_id, "claude"):
        # 同一台节点同一种 AI：第二个人等不到就放弃。
        with pytest.raises(seat_switch.SeatSwitchBusy):
            async with seat_switch.guard(
                factory, node_id, "claude", wait_seconds=0.2, poll_seconds=0.05
            ):
                raise AssertionError("不该进来")
        # 另一种 AI、另一台节点各用各的锁。
        async with seat_switch.guard(factory, node_id, "codex", wait_seconds=0.2):
            pass
    # 前一个人做完就能进。
    async with seat_switch.guard(factory, node_id, "claude", wait_seconds=0.2, poll_seconds=0.05):
        pass


async def test_manual_switch_is_refused_while_another_switch_is_in_flight(
    client, db_session, db_engine, monkeypatch
):
    from coreman.core.db.session import make_session_factory
    from coreman.core.relay import seat_switch

    node, _ = await prepare(client, db_session)
    calls = fake_node(monkeypatch)
    original = seat_switch.guard

    def impatient(factory, node_id, provider, **kwargs):
        return original(factory, node_id, provider, wait_seconds=0.2, poll_seconds=0.05)

    monkeypatch.setattr(seat_switch, "guard", impatient)
    async with original(make_session_factory(db_engine), node.id, "claude"):
        response = await client.post(f"{base(node)}/{SEAT}/activate")
    assert response.status_code == 409 and "正在切换席位" in response.json()["message"]
    assert calls == []
    # 锁放开之后照常能换。
    response = await client.post(f"{base(node)}/{SEAT}/activate")
    assert response.status_code == 200, response.text
    assert [name for name, _ in calls] == ["seat-activate"]


async def test_switching_seats_wakes_messages_parked_for_quota(client, db_session, monkeypatch):
    from coreman.core.db.models import Bot
    from tests.integration.evacuate_helpers import due, parked

    node, relay = await prepare(client, db_session)
    fake_node(monkeypatch)
    bot = await db_session.scalar(select(Bot).where(Bot.relay_server_id == relay.id))
    waiting = await parked(db_session, bot)
    later = await parked(db_session, bot, waiting=False)

    # 换到本来就在用的席位：什么都没变，不提前。
    same = await client.post(f"{base(node)}/default/activate")
    assert same.status_code == 200, same.text
    assert not await due(db_session, waiting)

    switched = await client.post(f"{base(node)}/{SEAT}/activate")
    assert switched.status_code == 200, switched.text
    # 换了账号：等额度的那条不用等到原定时间了；本来就定在以后的不动。
    assert await due(db_session, waiting)
    assert not await due(db_session, later)


async def test_token_login_needs_a_node_that_supports_it(client, db_session, monkeypatch):
    node, _ = await prepare(client, db_session)
    calls = fake_node(monkeypatch)
    refused = await client.post(f"{base(node)}/default/login", json={"method": "token"})
    assert refused.status_code == 422 and "升级" in refused.text and calls == []
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "claude_setup_token_v1": True},
    }
    await db_session.commit()
    started = await client.post(f"{base(node)}/default/login", json={"method": "token"})
    assert started.status_code == 200, started.text
    assert calls[-1] == ("seat-login-start", {"seat_id": "default", "method": "token"})
    # 不带方式、或带 oauth：照旧浏览器登录，不往节点传方式。
    await client.post(f"{base(node)}/default/login", json={"method": "oauth"})
    assert calls[-1] == ("seat-login-start", {"seat_id": "default"})
    bad = await client.post(f"{base(node)}/default/login", json={"method": "other"})
    assert bad.status_code == 422


async def test_token_seat_state_is_stored(client, db_session, monkeypatch):
    node, _ = await prepare(client, db_session)
    token_seats = [
        {
            "id": "default",
            "label": "",
            "account": "",
            "login": "ready",
            "active": True,
            "auth": "token",
            "token_expires_at": 1830000000,
        },
    ]

    async def agent(relay, cipher, operation, payload=None):
        return {"success": True, "seats": token_seats}

    monkeypatch.setattr(runtime_seats, "call_agent", agent)
    done = await client.post(
        f"{base(node)}/default/login/complete", json={"session_id": "login-1", "code": "abc"}
    )
    assert done.status_code == 200, done.text
    seat = done.json()["data"]["seats"][0]
    assert seat["auth"] == "token" and seat["token_expires_at"] == 1830000000


async def test_pausing_the_current_seat_moves_bots_and_blocks_new_ones(
    client, db_session, monkeypatch
):
    node, relay = await prepare(client, db_session)
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seats": seats()},
    }
    await db_session.commit()
    moves = []
    monkeypatch.setattr(
        runtime_seats.auto_switch_act,
        "start_move_off_paused",
        lambda *args, relay_id: moves.append(relay_id),
    )

    # 备用席位暂停：只记下，不换人。
    paused = await client.post(f"{base(node)}/{SEAT}/pause")
    assert paused.status_code == 200, paused.text
    assert [s["paused"] for s in paused.json()["data"]["seats"]] == [False, True]
    assert paused.json()["data"]["moving"] is False and moves == []
    # 暂停的席位不能切成当前席位。
    refused = await client.post(f"{base(node)}/{SEAT}/activate")
    assert refused.status_code == 409

    current = await client.post(f"{base(node)}/default/pause")
    assert current.status_code == 200, current.text
    assert moves == [relay.id]
    await db_session.refresh(relay)
    assert relay.paused_seats == [SEAT, "default"]
    listed = await client.get("/api/admin/runtime-nodes")
    (row,) = [n for n in listed.json()["data"] if n["id"] == str(node.id)]
    assert [s["paused"] for s in row["capabilities"]["claude"]["seats"]] == [True, True]
    (backend,) = [b for b in row["backends"] if b["model_provider"] == "claude"]
    assert backend["unavailable_reason"] == "seat_paused"

    resumed = await client.post(f"{base(node)}/default/resume")
    assert resumed.status_code == 200, resumed.text
    await db_session.refresh(relay)
    assert relay.paused_seats == [SEAT]
    missing = await client.post(f"{base(node)}/ffffffffffff/pause")
    assert missing.status_code == 404
    actions = (
        await db_session.scalars(
            select(AuditLog.action)
            .where(AuditLog.action.like("runtime.seat_%"))
            .order_by(AuditLog.id)
        )
    ).all()
    assert actions == ["runtime.seat_pause", "runtime.seat_pause", "runtime.seat_resume"]


async def test_members_cannot_pause_seats(client, db_session):
    node, _ = await prepare(client, db_session, role="member")
    denied = await client.post(f"{base(node)}/default/pause")
    assert denied.status_code == 403


@pytest.mark.parametrize("ready", [True, False])
async def test_refresh_login_checks_model_only_when_signed_in(
    client, db_session, monkeypatch, ready
):
    node, _ = await prepare(client, db_session)
    url = f"/api/admin/runtime-nodes/{node.id}/claude/refresh-login"
    assert (await client.post(url)).status_code == 409
    node.capabilities = {"claude": {**node.capabilities["claude"], "login_refresh_v1": True}}
    await db_session.commit()
    calls = []

    async def agent(relay, cipher, operation, payload):
        calls.append((operation, payload))
        states = seats(extra=False)
        states[0].update(
            login="ready" if ready else "required", account="new@example.com" if ready else ""
        )
        return {"success": True, "seats": states}

    monkeypatch.setattr(runtime_seats, "call_agent", agent)
    response = await client.post(url)
    assert response.status_code == 200, response.text
    await db_session.refresh(node)
    assert node.capabilities["claude"]["login"] == ("ready" if ready else "required")
    expected = [("seat-login-refresh", {})]
    if ready:
        expected.append(("seat-login-verify", {"seat_id": "default"}))
    assert calls == expected


async def test_import_claude_token_updates_quota_without_returning_secret(
    client, db_session, monkeypatch
):
    node, relay = await prepare(client, db_session)
    path = f"{base(node)}/default/login/complete"
    token = "sk-ant-oat01-" + "B" * 60
    body = {"method": "import_token", "token": token}
    calls = []

    async def agent(relay, cipher, operation, payload):
        calls.append(operation)
        assert payload == {**body, "seat_id": "default"}
        return {
            "success": True,
            "seats": [{"id": "default", "active": True, "login": "ready", "auth": "token"}],
            "rate_limits": {"five_hour": {"used_percentage": 12}},
        }

    monkeypatch.setattr(runtime_seats, "call_agent", agent)
    assert (await client.post(path, json=body)).status_code == 422
    node.capabilities = {"claude": {**node.capabilities["claude"], "claude_token_import_v1": True}}
    relay.health_status = "auth_fail"
    await db_session.commit()
    for bad in (token + ";bad", token * 40, "bad-code#state"):
        response = await client.post(path, json={**body, "token": bad})
        assert response.status_code == 422 and bad not in response.text
    assert not calls
    response = await client.post(path, json=body)
    assert response.status_code == 200 and token not in response.text
    assert calls == ["seat-login-complete"]
    await db_session.refresh(relay)
    assert relay.health_status == "healthy" and relay.rate_limit_5h_used_pct == 12
    await db_session.refresh(node)
    assert token not in str(node.capabilities)
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "runtime.seat_login"))
    assert audit and token not in str(audit.diff)


def while_the_node_works(monkeypatch, db_engine, change, answer):
    """节点正在办席位操作时，另一处改了库并提交；随后节点应答 `answer`。"""

    async def agent(relay, cipher, operation, payload=None):
        async with make_session_factory(db_engine)() as other:
            await change(other)
            await other.commit()
        return {"success": True, **answer}

    monkeypatch.setattr(runtime_seats, "call_agent", agent)


async def test_a_seat_removed_on_the_node_is_removed_here_despite_another_change(
    client, db_session, db_engine, monkeypatch
):
    node, relay = await prepare(client, db_session)
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seats": seats()},
    }
    relay.seat_quotas = {SEAT: {}, "default": {}}
    await db_session.commit()

    async def pause_another(session):
        (await session.get(RelayServer, relay.id)).paused_seats = ["default"]

    while_the_node_works(monkeypatch, db_engine, pause_another, {"seats": seats(extra=False)})
    response = await client.delete(f"{base(node)}/{SEAT}")
    assert response.status_code == 200, response.text
    assert [s["id"] for s in response.json()["data"]["seats"]] == ["default"]
    await db_session.refresh(node)
    await db_session.refresh(relay)
    assert [s["id"] for s in node.capabilities["claude"]["seats"]] == ["default"]
    # 两边的改动都在。
    assert (list(relay.seat_quotas), relay.paused_seats) == (["default"], ["default"])
    assert "runtime.seat_remove" in set(await db_session.scalars(select(AuditLog.action)))


async def test_a_heartbeat_during_a_seat_operation_is_kept(
    client, db_session, db_engine, monkeypatch
):
    node, _ = await prepare(client, db_session)

    async def heartbeat(session):
        # 节点上刚装好另一种 AI。
        row = await session.get(RuntimeNode, node.id, with_for_update=True)
        row.capabilities = {**row.capabilities, "codex": {"installed": True, "login": "ready"}}

    while_the_node_works(monkeypatch, db_engine, heartbeat, {"seat_id": SEAT, "seats": seats()})
    created = await client.post(base(node), json={"label": "备用"})
    assert created.status_code == 201, created.text
    await db_session.refresh(node)
    assert [s["id"] for s in node.capabilities["claude"]["seats"]] == ["default", SEAT]
    assert node.capabilities["codex"] == {"installed": True, "login": "ready"}
