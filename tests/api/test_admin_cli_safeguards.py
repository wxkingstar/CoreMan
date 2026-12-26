"""管理命令：增减一项时其余项原样保留；删除类命令不带 --yes 就停下，什么都不动。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.routers import runtime_seats
from coreman.core.db.models import (
    Bot,
    BotConversationAlias,
    BotSystemGrant,
    BusinessSystem,
    RuntimeNode,
    Team,
    TeamRule,
)
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.api.test_admin_cli_runtimes import SEAT, online_node
from tests.integration.worker_helpers import seed_bot


async def _rules(session: AsyncSession) -> list[tuple[str | None, str, int]]:
    rows = await session.execute(
        select(TeamRule.platform, TeamRule.dept_path_contains, TeamRule.sort_order).order_by(
            TeamRule.sort_order
        )
    )
    return [(platform, path, order) for platform, path, order in rows.all()]


async def test_adding_or_removing_one_team_rule_keeps_the_others(cli, db_session):  # noqa: F811
    await add_user(db_session, "ops", "ai_committee")
    assert (await cli("teams", "create", "sales", "--name", "销售部", "--as", "ops"))[0] == 0
    for path, *options in (
        ("/公司/销售", "--platform", "feishu", "--sort", "3"),
        ("/公司/门店", "--platform", "wecom", "--sort", "5"),
        ("/公司/客服", "--sort", "8"),
        # 路径相同、平台不同，是另一条规则。
        ("/公司/销售", "--platform", "wecom", "--sort", "9"),
    ):
        code, _, err = await cli("teams", "rule-add", "sales", path, *options, "--as", "ops")
        assert code == 0, err
    assert await _rules(db_session) == [
        ("feishu", "/公司/销售", 3),
        ("wecom", "/公司/门店", 5),
        (None, "/公司/客服", 8),
        ("wecom", "/公司/销售", 9),
    ]

    code, out, err = await cli("teams", "rule-remove", "sales", "/公司/门店", "--as", "ops")
    assert code == 0, err
    # 剩下的规则平台与排序都没变，屏幕上也照实列出来。
    assert await _rules(db_session) == [
        ("feishu", "/公司/销售", 3),
        (None, "/公司/客服", 8),
        ("wecom", "/公司/销售", 9),
    ]
    assert "/公司/销售" in out and "/公司/客服" in out and "/公司/门店" not in out


async def _scope(session: AsyncSession) -> list[Any] | None:
    system = await session.get(BusinessSystem, "crm", populate_existing=True)
    assert system is not None
    return system.allowed_bot_ids


async def _granted(session: AsyncSession) -> dict[Any, bool]:
    rows = await session.execute(select(BotSystemGrant.bot_id, BotSystemGrant.allow_write))
    return {bot_id: write for bot_id, write in rows.all()}


async def test_changing_one_bots_system_access_keeps_the_others(cli, db_session):  # noqa: F811
    first, relay, _ = await seed_bot(db_session)
    second = Bot(
        bot_key="support_bot",
        platform="wecom",
        name="客服",
        created_by=first.created_by,
        relay_server_id=relay.id,
        model=first.model,
        working_dir="/data/skills/support_bot",
        credentials_enc=first.credentials_enc,
    )
    db_session.add(second)
    await add_user(db_session, "ops", "platform_admin")
    one, two = first.id, second.id
    assert (await cli("systems", "create", "crm", "--name", "CRM", "--as", "ops"))[0] == 0
    assert (await cli("systems", "allow", "crm", "sales_bot", "--as", "ops"))[0] == 0
    code, _, err = await cli(
        "bots", "system-grant", "sales_bot", "crm", "--write", "--as", "creator"
    )
    assert code == 0, err

    code, _, err = await cli("systems", "allow", "crm", "support_bot", "--as", "ops")
    assert code == 0, err
    assert await _scope(db_session) == [one, two]
    # 名单少了谁，服务端就收回谁的授权：先开放的那位照常能写。
    assert await _granted(db_session) == {one: True}
    code, _, err = await cli("bots", "system-grant", "support_bot", "crm", "--as", "creator")
    assert code == 0, err

    code, _, err = await cli("systems", "disallow", "crm", "support_bot", "--as", "ops")
    assert code == 0, err
    assert await _scope(db_session) == [one]
    assert await _granted(db_session) == {one: True}


async def test_deleting_a_team_waits_for_yes(cli, db_session):  # noqa: F811
    await add_user(db_session, "ops", "ai_committee")
    assert (await cli("teams", "create", "sales", "--name", "销售部", "--as", "ops"))[0] == 0
    code, out, err = await cli("teams", "delete", "sales", "--as", "ops")
    assert code == 1 and "--yes" in err and "sales" in err and "已删除" not in out
    assert await db_session.scalar(select(Team.slug)) == "sales"
    code, _, err = await cli("teams", "delete", "sales", "--yes", "--as", "ops")
    assert code == 0, err
    assert await db_session.scalar(select(Team.slug)) is None


async def test_removing_a_seat_waits_for_yes(cli, db_session, monkeypatch):  # noqa: F811
    node, _ = await online_node(db_session)
    extra = {"id": SEAT, "label": "bob", "account": "b@example.com", "login": "ready"}
    claude = node.capabilities["claude"]
    node.capabilities = {
        **node.capabilities,
        "claude": {**claude, "seats": [*claude["seats"], extra]},
    }
    await db_session.commit()
    await add_user(db_session, "ops", "platform_admin")
    sent: list[tuple[str, Any]] = []

    async def agent(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        sent.append((operation, payload))
        return {"success": True, "seats": claude["seats"]}

    monkeypatch.setattr(runtime_seats, "call_agent", agent)
    command = ("runtimes", "seat-remove", "node-1", "claude", "bob")

    async def seats() -> list[str]:
        row = await db_session.get(RuntimeNode, node.id, populate_existing=True)
        return [seat["id"] for seat in row.capabilities["claude"]["seats"]]

    code, _, err = await cli(*command, "--as", "ops")
    assert code == 1 and "--yes" in err and SEAT in err
    # 没有一条指令发到节点上，席位还在。
    assert sent == [] and await seats() == ["default", SEAT]
    code, _, err = await cli(*command, "--yes", "--as", "ops")
    assert code == 0, err
    assert sent == [("seat-remove", {"seat_id": SEAT})]


async def test_unbinding_a_group_alias_waits_for_yes(cli, db_session):  # noqa: F811
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    db_session.add(BotConversationAlias(bot_id=bot.id, alias="订单异常", chat_id="oc_g"))
    await db_session.commit()
    command = ("bots", "api-alias-remove", "sales_bot", "订单异常")
    code, out, err = await cli(*command, "--as", "creator")
    assert code == 1 and "--yes" in err and "订单异常" in err and "已解绑" not in out
    assert await db_session.scalar(select(BotConversationAlias.chat_id)) == "oc_g"
    code, _, err = await cli(*command, "--yes", "--as", "creator")
    assert code == 0, err
    assert await db_session.scalar(select(BotConversationAlias.id)) is None
