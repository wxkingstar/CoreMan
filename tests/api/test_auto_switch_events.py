"""自动切换记录的查询接口与命令。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots import auto_switch
from coreman.core.bots.auto_switch import Candidate, Origin
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, User
from tests.api.conftest import login_as
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.integration.worker_helpers import seed_bot

URL = "/api/admin/auto-switch-events"


async def seed_events(session: AsyncSession) -> tuple[Bot, RelayServer]:
    bot, relay, _ = await seed_bot(session)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    now = datetime.now(UTC)
    origin = Origin(relay.id, "default", "a@example.com")
    target = Candidate(
        tier=1,
        kind="seat",
        node_id=node.id,
        node_name=node.name,
        provider="claude",
        relay_id=relay.id,
        seat_id="aaaaaaaaaaaa",
        account="b@example.com",
        capacity="ok",
        used=20.0,
        lossy=False,
        needs_probe=False,
    )
    await auto_switch.record(
        session,
        bot_id=bot.id,
        trigger="limit_hit",
        mode="observe",
        origin=origin,
        outcome="observed",
        now=now - timedelta(hours=2),
        chosen=target,
        plan=[target],
    )
    await auto_switch.record(
        session,
        bot_id=bot.id,
        trigger="pre_turn",
        mode="on",
        origin=origin,
        outcome="failed",
        now=now,
        error="席位操作未完成",
        duration_ms=1200,
    )
    await session.commit()
    return bot, relay


async def test_admins_list_events_with_filters(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, relay = await seed_events(db_session)
    await login_as(client, db_session, role="platform_admin", login_name="ops")
    data = (await client.get(URL)).json()["data"]
    assert data["total"] == 2
    newest, oldest = data["items"]
    assert (newest["outcome"], newest["trigger"], newest["mode"]) == ("failed", "pre_turn", "on")
    assert newest["error"] == "席位操作未完成" and newest["duration_ms"] == 1200
    assert newest["tier"] is None and newest["target_runtime"] is None
    assert (oldest["bot_id"], oldest["bot_key"], oldest["bot_name"]) == (
        str(bot.id),
        "sales_bot",
        "销售",
    )
    assert (oldest["from_runtime"], oldest["from_seat_id"], oldest["from_account"]) == (
        "node-1 / claude",
        "default",
        "a@example.com",
    )
    assert (oldest["tier"], oldest["kind"], oldest["target_runtime"]) == (
        1,
        "seat",
        "node-1 / claude",
    )
    assert (oldest["target_seat_id"], oldest["target_account"]) == (
        "aaaaaaaaaaaa",
        "b@example.com",
    )
    assert oldest["lossy"] is False and oldest["detail"]["plan"][0]["relay_id"] == str(relay.id)

    async def outcomes(**params: str) -> list[str]:
        r = await client.get(URL, params=params)
        assert r.status_code == 200, r.text
        return [item["outcome"] for item in r.json()["data"]["items"]]

    assert await outcomes(outcome="observed") == ["observed"]
    since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    assert await outcomes(since=since) == ["failed"]
    assert await outcomes(bot_id=str(bot.id)) == ["failed", "observed"]
    assert await outcomes(bot_id="00000000-0000-0000-0000-000000000000") == []
    assert (await client.get(URL, params={"outcome": "nope"})).status_code == 422


async def test_members_cannot_list_events_and_assistants_are_not_listed(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    from tests.integration.assistant_helpers import into_assistant

    bot, _ = await seed_events(db_session)
    await login_as(client, db_session, role="member", login_name="bob")
    assert (await client.get(URL)).status_code == 403
    await login_as(client, db_session, role="ai_committee", login_name="amy")
    assert (await client.get(URL)).json()["data"]["total"] == 2
    # 个人助理只对所有者可见：它的记录不出现在管理员的列表里。
    owner = await db_session.get(User, bot.created_by)
    bot.platform = "feishu"
    await into_assistant(db_session, bot, owner)
    assert (await client.get(URL)).json()["data"]["total"] == 0


async def test_cli_lists_the_log(cli, db_session):  # type: ignore[no-untyped-def]  # noqa: F811
    await seed_events(db_session)
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "bob")
    code, _, err = await cli("bots", "auto-switch-log", "--as", "bob")
    assert code == 1 and err.strip()
    code, out, err = await cli("bots", "auto-switch-log", "--as", "ops")
    assert code == 0, err
    lines = out.strip().splitlines()
    assert len(lines) == 3
    assert "销售" in lines[1] and "开轮前" in lines[1] and "失败" in lines[1]
    assert "没有可换的" in lines[1] and "席位操作未完成" in lines[1]
    assert "轮中撞限" in lines[2] and "只记录" in lines[2]
    assert "node-1 / claude · 席位 default · a@example.com" in lines[2]
    assert "第 1 层 node-1 / claude · 席位 aaaaaaaaaaaa · b@example.com" in lines[2]
    code, out, _ = await cli(
        "bots", "auto-switch-log", "--bot", "sales_bot", "--outcome", "observed", "--as", "ops"
    )
    assert code == 0 and len(out.strip().splitlines()) == 2
    code, out, _ = await cli("bots", "auto-switch-log", "--limit", "1", "--as", "ops")
    assert code == 0 and "共 2 条" in out
    code, out, _ = await cli("bots", "auto-switch-log", "--outcome", "waiting", "--as", "ops")
    assert code == 0 and "没有符合条件的自动切换记录" in out


async def test_opencode_account_keys_never_leave_the_api_or_cli(
    client: httpx.AsyncClient,
    cli,  # type: ignore[no-untyped-def]  # noqa: F811
    db_session: AsyncSession,
) -> None:
    from tests.integration.auto_switch_helpers import backend, bring_online, seat

    bot, relay, _ = await seed_bot(db_session)
    relay.model_provider = "opencode"
    bot.model = "opencode/demo"
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    await bring_online(
        db_session,
        node,
        {
            "opencode": backend(
                seat("default", "opencode-go", active=True), seat("bbbbbbbbbbbb", "opencode-go")
            )
        },
    )
    await db_session.commit()
    row = await auto_switch.observe(
        db_session,
        bot,
        relay_id=relay.id,
        seat_id=None,
        trigger="limit_hit",
        mode="observe",
        now=datetime.now(UTC),
    )
    await db_session.commit()
    assert row is not None and row.target_account == "opencode-go"
    await add_user(db_session, "ops", "platform_admin")
    await login_as(client, db_session, role="platform_admin", login_name="ops2")
    body = (await client.get(URL)).text
    code, out, err = await cli("bots", "auto-switch-log", "--as", "ops")
    assert code == 0, err
    for text in (body, out):
        assert "opencode-go" in text
        assert "#" not in text and f"{node.id}:" not in text


async def test_events_filter_by_until_and_trigger(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await seed_events(db_session)
    await login_as(client, db_session, role="platform_admin", login_name="ops")

    async def outcomes(**params: str) -> list[str]:
        r = await client.get(URL, params=params)
        assert r.status_code == 200, r.text
        return [item["outcome"] for item in r.json()["data"]["items"]]

    an_hour_ago = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    assert await outcomes(until=an_hour_ago) == ["observed"]
    three_hours_ago = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    assert await outcomes(since=three_hours_ago, until=an_hour_ago) == ["observed"]
    assert await outcomes(trigger="pre_turn") == ["failed"]
    assert await outcomes(trigger="limit_hit") == ["observed"]
    assert await outcomes(trigger="manual_evacuate") == []
    assert await outcomes(trigger="node_offline") == []
    assert (await client.get(URL, params={"trigger": "nope"})).status_code == 422


async def test_gates_show_the_mode_and_the_other_switches(
    app, client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    from pydantic import SecretStr

    gates = f"{URL}/gates"
    await login_as(client, db_session, role="member", login_name="bob")
    assert (await client.get(gates)).status_code == 403
    await login_as(client, db_session, role="ai_committee", login_name="amy")
    r = await client.get(gates)
    assert r.status_code == 200, r.text
    # 什么都没设过：档位是默认的「只记录」，其余都关着，也没配摘要模型。
    assert r.json()["data"] == {
        "auto_switch_mode": "observe",
        "session_state_mirror": "off",
        "workspace_delta_sync": "off",
        "workspace_env_carry": "off",
        "handoff_summary": False,
    }
    store = app.state.settings_store
    await store.set("auto_switch_mode", "on")
    await store.set("workspace_delta_sync", "on")
    # 库里是认不出的值时按关着显示。
    await store.set("session_state_mirror", "maybe")
    # 摘要模型的三项配置缺一项都算没配。
    cfg = app.state.settings
    cfg.handoff_summary_base_url = "https://llm.example.com/v1"
    cfg.handoff_summary_model = "demo-model"
    assert (await client.get(gates)).json()["data"]["handoff_summary"] is False
    cfg.handoff_summary_api_key = SecretStr("k")
    data = (await client.get(gates)).json()["data"]
    assert data == {
        "auto_switch_mode": "on",
        "session_state_mirror": "off",
        "workspace_delta_sync": "on",
        "workspace_env_carry": "off",
        "handoff_summary": True,
    }


async def test_cli_filters_by_until_and_trigger_and_shows_the_gates(
    app,
    cli,  # type: ignore[no-untyped-def]  # noqa: F811
    db_session: AsyncSession,
) -> None:
    await seed_events(db_session)
    await add_user(db_session, "ops", "platform_admin")
    an_hour_ago = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    code, out, err = await cli("bots", "auto-switch-log", "--until", an_hour_ago, "--as", "ops")
    assert code == 0, err
    lines = out.strip().splitlines()
    assert len(lines) == 2 and "轮中撞限" in lines[1]
    code, out, err = await cli(
        "bots", "auto-switch-log", "--trigger", "manual_evacuate", "--as", "ops"
    )
    assert code == 0 and "没有符合条件的自动切换记录" in out
    await app.state.settings_store.set("workspace_delta_sync", "on")
    code, out, err = await cli("bots", "auto-switch-log", "--gates", "--as", "ops")
    assert code == 0, err
    rows = {line.split()[0]: line.split()[1] for line in out.strip().splitlines()[1:]}
    assert rows == {
        "自动切换档位": "只记录",
        "会话状态镜像": "关",
        "跨存储增量同步": "开",
        "依赖目录跟着走": "关",
        "跨底座接续摘要": "未配置",
    }


async def test_pending_lists_switch_jobs_without_a_conclusion_yet(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    from coreman.core.db.models import Task

    bot, relay, _ = await seed_bot(db_session)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    target = Candidate(
        tier=2,
        kind="relay",
        node_id=node.id,
        node_name=node.name,
        provider="claude",
        relay_id=relay.id,
        seat_id=None,
        account="b@example.com",
        capacity="ok",
        used=10.0,
        lossy=True,
        needs_probe=False,
    )
    queued_at = datetime.now(UTC) - timedelta(minutes=5)

    def job(status: str, *, auto: bool = True) -> Task:
        payload: dict[str, object] = {
            "origin": "auto" if auto else "admin",
            "target_relay_server_id": str(relay.id),
        }
        if auto:
            payload["auto"] = {
                "trigger": "limit_hit",
                "origin": {"relay_id": str(relay.id), "seat_id": "default", "account": "a@x.com"},
                "hit": True,
                "candidate": target.as_json(),
                "candidates": 3,
                "at": queued_at.isoformat(),
            }
        return Task(bot_id=bot.id, kind="relay_switch", payload=payload, status=status)

    db_session.add_all([job("queued"), job("running"), job("succeeded"), job("queued", auto=False)])
    await db_session.commit()

    await login_as(client, db_session, role="member", login_name="bob")
    assert (await client.get(f"{URL}/pending")).status_code == 403
    await login_as(client, db_session, role="ai_committee", login_name="amy")
    r = await client.get(f"{URL}/pending")
    assert r.status_code == 200, r.text
    items = r.json()["data"]["items"]
    # 已结束的、管理台手动切换的（不进记录）都不列。
    assert [i["state"] for i in items] == ["queued", "running"]
    first = items[0]
    assert (first["bot_name"], first["trigger"], first["queued_at"]) == (
        "销售",
        "limit_hit",
        queued_at.isoformat(),
    )
    assert (first["from_runtime"], first["from_seat_id"], first["from_account"]) == (
        "node-1 / claude",
        "default",
        "a@x.com",
    )
    assert (first["tier"], first["kind"], first["target_runtime"], first["lossy"]) == (
        2,
        "relay",
        "node-1 / claude",
        True,
    )
