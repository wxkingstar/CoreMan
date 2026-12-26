"""管理命令：重新分配运行时、探测实例、跟看会话、改节点的启停与可见范围。"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.routers import relay_agent
from coreman.core.db.models import Bot, ChatLog, RelayServer, RuntimeNode
from coreman.core.relay import probe
from coreman.core.relay.client import RelayHealth
from coreman.core.relay.models import default_model, load_catalog
from coreman.core.runtime_nodes import transport
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.api.test_admin_cli_runtimes import online_node
from tests.fakes.runtime_node import add_node_relay
from tests.integration.auto_switch_helpers import account_quota, backend, other_relay, seat
from tests.integration.evacuate_helpers import crew, switch_tasks
from tests.integration.test_rebalance import _log


@dataclass
class Fleet:
    """要挪的三位员工：前两位的账号用完了；第三位在 Codex 上够用，只是 Claude 也有余量。"""

    first: Bot
    second: Bot
    prefers_claude: Bot
    crowded: RelayServer
    roomy: RelayServer


async def _fleet(session: AsyncSession) -> Fleet:
    """真实的额度与用量，方案由平台自己算出来；第四位员工本来就在空闲的账号上，不用动。"""
    bots, crowded, _ = await crew(session, 4)
    roomy = await other_relay(
        session,
        "node-2",
        "claude",
        used=(5, 20),
        capabilities={"claude": backend(seat("default", "b@example.com", active=True))},
    )
    codex = await other_relay(session, "node-3", "codex", used=(5, 40))
    await account_quota(
        session,
        "claude",
        "a@example.com",
        used=(10, 100),
        exhausted_until=datetime.now(UTC) + timedelta(days=2),
    )
    await account_quota(session, "claude", "b@example.com", used=(5, 20))
    bots[2].relay_server_id = codex.id
    codex_model = default_model("codex", await load_catalog(session))
    assert codex_model is not None
    bots[2].model = codex_model
    bots[3].relay_server_id = roomy.id
    session.add_all(
        [
            _log(bots[0], crowded, 100),
            _log(bots[1], crowded, 80),
            _log(bots[2], codex, 60),
            _log(bots[3], roomy, 1000),
        ]
    )
    await session.commit()
    await add_user(session, "ops", "platform_admin")
    return Fleet(bots[0], bots[1], bots[2], crowded, roomy)


async def test_rebalance_only_previews_until_confirmed(cli, db_session):  # noqa: F811
    await _fleet(db_session)

    code, out, err = await cli("runtimes", "rebalance", "--as", "ops")
    assert code == 0, err
    rows = {
        name: line for line in out.splitlines() for name in ("演示00", "演示02") if name in line
    }
    assert "node-1 / claude" in rows["演示00"] and "现在的账号已用完" in rows["演示00"]
    assert "更优先的 AI 有余量" in rows["演示02"]
    # 不用动的员工默认不列；会换 AI 的那位要说清楚默认不动。
    assert "演示03" not in out
    assert "其中 1 位" in out and "--with-priority" in out
    assert "这是预览，什么都没改" in out
    code, out, err = await cli("runtimes", "rebalance", "--all", "--as", "ops")
    assert code == 0 and "演示03" in out and "（不动）" in out, err
    code, out, err = await cli("runtimes", "rebalance", "--json", "--as", "ops")
    assert code == 0 and len(json.loads(out)["items"]) == 4, err

    code, _, err = await cli("runtimes", "rebalance", "--apply", "--as", "ops")
    assert code == 1 and "给 2 位员工各排一个切换作业" in err and "--yes" in err
    assert await switch_tasks(db_session) == []


async def _apply(cli, *options: str) -> str:  # type: ignore[no-untyped-def]  # noqa: F811
    code, out, err = await cli("runtimes", "rebalance", "--apply", "--yes", *options, "--as", "ops")
    assert code == 0, err
    return str(out)


async def test_rebalance_leaves_changes_of_ai_alone_by_default(cli, db_session):  # noqa: F811
    fleet = await _fleet(db_session)
    out = await _apply(cli)
    queued = await switch_tasks(db_session)
    assert {t.bot_id for t in queued} == {fleet.first.id, fleet.second.id}
    for task in queued:
        assert task.payload["target_relay_server_id"] == str(fleet.roomy.id)
        assert task.payload["model"] == fleet.first.model
    # 结果里每位员工对着自己的作业，拿去就能查进度。
    jobs = {line.split()[0]: line.split()[-1] for line in out.splitlines() if "已排队" in line}
    by_bot = {t.bot_id: str(t.id) for t in queued}
    assert jobs == {"演示00": by_bot[fleet.first.id], "演示01": by_bot[fleet.second.id]}
    assert "bots switch-job" in out


async def test_rebalance_moves_the_optional_ones_when_asked(cli, db_session):  # noqa: F811
    fleet = await _fleet(db_session)
    await _apply(cli, "--with-priority")
    queued = {t.bot_id: t for t in await switch_tasks(db_session)}
    assert set(queued) == {fleet.first.id, fleet.second.id, fleet.prefers_claude.id}
    # 换 AI 的那位要用新 AI 的模型，不能带着原来的过去。
    payload = queued[fleet.prefers_claude.id].payload
    assert payload["target_relay_server_id"] == str(fleet.roomy.id)
    assert payload["model"] == fleet.first.model != fleet.prefers_claude.model


@pytest.mark.parametrize("ref", ["Demo_Bot_01", "演示01"], ids=["key", "name"])
async def test_rebalance_never_moves_a_skipped_employee(cli, db_session, ref):  # noqa: F811
    """按标识（不分大小写）或名称排除都算数：服务端不知道要排除谁，只能靠命令行挑掉。"""
    fleet = await _fleet(db_session)
    assert (fleet.second.bot_key, fleet.second.name) == ("demo_bot_01", "演示01")
    await _apply(cli, "--skip", ref)
    assert [t.bot_id for t in await switch_tasks(db_session)] == [fleet.first.id]


async def test_rebalance_with_everyone_skipped_does_nothing(cli, db_session):  # noqa: F811
    await _fleet(db_session)
    out = await _apply(cli, "--skip", "演示00", "演示01")
    assert "没有要换的员工" in out
    assert await switch_tasks(db_session) == []


class Driver:
    """节点上的驱动：健康状况由用例给定。"""

    def __init__(self, status: str, detail: str | None = None) -> None:
        self.status, self.detail = status, detail

    async def health(self) -> RelayHealth:
        return RelayHealth(self.status, self.detail, 7, version="2.2.0", mode="v1")

    async def models(self) -> list[str]:
        return ["claude-demo-new"]

    async def aclose(self) -> None:
        return None


async def test_probe_exit_code_follows_the_instance_health(cli, db_session, monkeypatch):  # noqa: F811
    _, relay = await online_node(db_session)
    await add_user(db_session, "ops", "platform_admin")

    monkeypatch.setattr(probe, "make_client", lambda _: Driver("healthy"))
    code, out, err = await cli("runtimes", "probe", "node-1", "claude", "--as", "ops")
    assert code == 0, err
    assert "healthy" in out and "claude-demo-new" in out
    # 脚本按退出码判断：不健康不能返回 0，原因也要看得到。
    monkeypatch.setattr(probe, "make_client", lambda _: Driver("auth_fail", "not logged in"))
    code, out, _ = await cli("runtimes", "probe", "node-1", "claude", "--as", "ops")
    assert code == 1 and "auth_fail" in out and "not logged in" in out
    await db_session.refresh(relay)
    assert relay.health_status == "auth_fail"


async def test_health_check_is_sent_to_the_node(cli, db_session, monkeypatch):  # noqa: F811
    await online_node(db_session)
    await add_user(db_session, "ops", "platform_admin")
    sent: list[str] = []

    async def agent(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        sent.append(operation)
        return {"success": True, "started": True}

    monkeypatch.setattr(relay_agent, "call_agent", agent)
    code, out, err = await cli(
        "runtimes", "agent-probe", "node-1", "claude", "health-check", "--as", "ops"
    )
    assert code == 0 and "health-check" in out, err
    assert sent == ["health-check"]


async def test_usage_of_each_employee_on_an_instance(cli, db_session):  # noqa: F811
    _, relay = await online_node(db_session)
    await add_user(db_session, "alice")
    bot = await db_session.scalar(select(Bot).where(Bot.bot_key == "sales_bot"))
    recent, older = _log(bot, relay, 1200), _log(bot, relay, 3000, hours_ago=24 * 20)
    recent.output_tokens, recent.cost_usd = 34, Decimal("0.5")
    recent.cache_read_tokens, recent.cache_creation_tokens = 560, 78
    db_session.add_all([recent, older])
    await db_session.commit()

    async def usage(*options: str) -> tuple[str, dict[str, str]]:
        code, out, err = await cli(
            "runtimes", "bot-usage", "node-1", "claude", *options, "--as", "alice"
        )
        assert code == 0, err
        title, head, row = out.splitlines()
        # 列与列之间至少隔两个空格。
        cells = [re.split(r"\s{2,}", line) for line in (head, row)]
        return title, dict(zip(*cells, strict=True))

    title, row = await usage()
    assert "最近 7 天" in title
    assert (row["AI 员工"], row["标识"], row["对话数"]) == ("销售", "sales_bot", "1")
    assert (row["输入 token"], row["输出 token"], row["费用 USD"]) == ("1200", "34", "0.5")
    assert (row["缓存读 token"], row["缓存写 token"]) == ("560", "78")
    title, row = await usage("--days", "30")
    assert "最近 30 天" in title and (row["对话数"], row["输入 token"]) == ("2", "4200")


@pytest.mark.parametrize(
    ("provider", "found"), [("claude", True), ("codex", True), ("codex", False)]
)
async def test_following_a_session(cli, db_session, monkeypatch, provider, found):  # noqa: F811
    node, relay = await online_node(db_session)
    if provider == "codex":
        relay = RelayServer(runtime_node_id=node.id, name="node-1/codex", model_provider="codex")
        db_session.add(relay)
        await db_session.flush()
    await add_user(db_session, "ops", "platform_admin")
    bot = await db_session.scalar(select(Bot).where(Bot.bot_key == "sales_bot"))
    session_id = uuid.uuid4()
    log: ChatLog = _log(bot, relay, 10)
    log.chat_type, log.chat_id, log.relay_session_id = "group", "g1", session_id
    db_session.add(log)
    await db_session.commit()
    body = b'event: message\ndata: {"text":"first"}\n\nevent: message\ndata: {"text":"second"}\n\n'

    asked: list[str] = []

    def driver(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/session/{session_id}/events"
        return httpx.Response(200, content=body) if found else httpx.Response(404)

    def reverse(node_id: uuid.UUID, backend: str) -> httpx.MockTransport:
        asked.append(backend)
        return httpx.MockTransport(driver)

    monkeypatch.setattr(transport, "ReverseTransport", reverse)
    code, out, err = await cli(
        "runtimes", "session", "node-1", provider, str(session_id), "--as", "ops"
    )
    assert asked == [provider]
    if found:
        assert code == 0, err
        assert out.splitlines() == ['{"text":"first"}', '{"text":"second"}']
    else:
        # 节点上已经没有这次会话：不能当成「过程是空的」。
        assert code == 1 and out == "" and "已经没有这次会话的过程" in err


async def test_taking_a_node_out_of_use(cli, db_session):  # noqa: F811
    relay = await add_node_relay(db_session, name="spare")
    await db_session.commit()
    await add_user(db_session, "alice")
    await add_user(db_session, "ops", "platform_admin")

    code, _, err = await cli("runtimes", "set", "spare", "--visibility", "admins", "--as", "ops")
    assert code == 0, err
    await db_session.refresh(relay)
    # 节点上的实例跟着变，原来启用着的不受影响。
    assert (relay.visibility, relay.is_active) == ("admins", True)
    # 改成只给管理员用之后，普通成员就看不到、也选不了它。
    code, out, err = await cli("runtimes", "list", "--as", "alice")
    assert code == 0 and "spare" not in out, err

    code, _, err = await cli("runtimes", "set", "spare", "--active", "off", "--as", "ops")
    assert code == 0, err
    await db_session.refresh(relay)
    assert (relay.visibility, relay.is_active) == ("admins", False)
    code, out, err = await cli("runtimes", "list", "--as", "ops")
    assert code == 0 and "停用" in out and "仅管理员" in out, err


async def test_changing_the_workspace_root_waits_for_the_node(cli, db_session):  # noqa: F811
    relay = await add_node_relay(db_session, name="spare")
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    node.heartbeat_at, node.root_edit_supported = datetime.now(UTC), True
    await db_session.commit()
    await add_user(db_session, "ops", "platform_admin")

    code, out, err = await cli(
        "runtimes", "set", "spare", "--workspace-root", "/srv/coreman", "--as", "ops"
    )
    assert code == 0, err
    assert "要等节点确认后才生效" in out
    await db_session.refresh(node)
    assert (node.name, node.workspace_root) == ("spare", "/data/skills")
    assert (node.root_change["path"], node.root_change["status"]) == ("/srv/coreman", "pending")
    code, out, err = await cli("runtimes", "set", "spare", "--name", "spare-2", "--as", "ops")
    assert code == 0 and "节点确认" not in out, err
