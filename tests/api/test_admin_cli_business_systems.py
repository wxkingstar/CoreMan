"""管理命令：业务系统的列表、启停、开放范围、删除、刷新操作目录与访问测试。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.api.routers import infra_system_test
from coreman.core.db.models import Bot, BotSystemGrant, BusinessSystem, SystemCatalog, User
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.fakes.business_system import BASE_URL, SPEC_URL, FakeBusinessSystem, install
from tests.integration.worker_helpers import seed_bot


@pytest.fixture
async def ops(db_session) -> User:
    return await add_user(db_session, "ops", "platform_admin")


async def add_system(session, key: str, **kw: Any) -> BusinessSystem:
    row = BusinessSystem(key=key, **{"name": key.upper(), "allowed_bot_ids": [], **kw})
    session.add(row)
    await session.commit()
    return row


async def add_bot(session, like: Bot, key: str, name: str) -> Bot:
    row = Bot(
        bot_key=key,
        platform=like.platform,
        name=name,
        created_by=like.created_by,
        relay_server_id=like.relay_server_id,
        model=like.model,
        working_dir=f"/data/skills/{key}",
        credentials_enc="x",
    )
    session.add(row)
    await session.commit()
    return row


async def settings(session, row: BusinessSystem) -> dict[str, Any]:
    await session.refresh(row)
    skipped = {"version", "updated_at"}
    return {
        attr.key: getattr(row, attr.key)
        for attr in BusinessSystem.__mapper__.column_attrs
        if attr.key not in skipped
    }


async def granted(session) -> set[tuple[str, Any]]:
    rows = await session.execute(select(BotSystemGrant.system_key, BotSystemGrant.bot_id))
    return {(key, bot_id) for key, bot_id in rows}


async def test_stopping_and_restarting_a_system_changes_nothing_else(
    cli,  # noqa: F811
    db_session,
    ops,
    monkeypatch,
):
    # 保存带 OpenAPI 地址的系统会顺带拉一次操作目录。
    install(monkeypatch, FakeBusinessSystem())
    bot, _, _ = await seed_bot(db_session)
    system = await add_system(
        db_session,
        "crm",
        description="客户",
        base_url=BASE_URL,
        openapi_url=SPEC_URL,
        sitemap_url=SPEC_URL,  # 旧列，保存时与 openapi_url 保持同值
        token_audience="crm-api",
        access_test_url=f"{BASE_URL}/api/me",
        environment="sand",
        sort_order=7,
        default_for_all_bots=True,
        allowed_bot_ids=[bot.id],
        batch_write_max=20,
        own_approval=True,
        test_write_confirm=True,
    )
    other = await add_system(db_session, "stock")
    db_session.add(BotSystemGrant(bot_id=bot.id, system_key="crm"))
    await db_session.commit()
    before = await settings(db_session, system)
    assert before["enabled"] is True

    code, out, err = await cli("systems", "disable", "crm", "--as", "ops")
    assert code == 0 and "已停用业务系统 crm" in out, err
    assert await settings(db_session, system) == {**before, "enabled": False}
    version = system.version
    code, out, _ = await cli("systems", "disable", "crm", "--as", "ops")
    assert code == 0 and "已经是停用状态" in out
    await db_session.refresh(system)
    assert system.version == version

    code, out, err = await cli("systems", "enable", "crm", "--as", "ops")
    assert code == 0 and "已启用业务系统 crm" in out, err
    assert await settings(db_session, system) == before
    await db_session.refresh(other)
    assert other.enabled is True
    assert await granted(db_session) == {("crm", bot.id)}


async def test_a_system_open_to_everyone_is_not_narrowed_by_mistake(cli, db_session, ops):  # noqa: F811
    sales, _, _ = await seed_bot(db_session)
    await add_bot(db_session, sales, "support_bot", "客服")
    system = await add_system(db_session, "crm", allowed_bot_ids=[sales.id])
    db_session.add(BotSystemGrant(bot_id=sales.id, system_key="crm"))
    await db_session.commit()

    code, out, err = await cli("systems", "allow-all", "crm", "--yes", "--as", "ops")
    assert code == 0 and "crm 现在开放给：全部员工" in out, err
    await db_session.refresh(system)
    assert system.allowed_bot_ids is None

    # 全员开放时没有名单可增减：真改下去会变成只剩几个人能用，其余人的授权被收回。
    for command, bot in (("allow", "support_bot"), ("disallow", "客服")):
        code, _, err = await cli("systems", command, "crm", bot, "--as", "ops")
        assert code == 1 and "开放给全部员工" in err, command
    await db_session.refresh(system)
    assert system.allowed_bot_ids is None
    assert await granted(db_session) == {("crm", sales.id)}


async def test_deleting_a_system_waits_for_yes(cli, db_session, ops):  # noqa: F811
    bot, _, _ = await seed_bot(db_session)
    for key in ("crm", "stock"):
        await add_system(db_session, key, allowed_bot_ids=[bot.id])
        db_session.add(BotSystemGrant(bot_id=bot.id, system_key=key))
    await db_session.commit()

    code, _, err = await cli("systems", "delete", "crm", "--as", "ops")
    assert code == 1 and "crm" in err and "--yes" in err
    assert await granted(db_session) == {("crm", bot.id), ("stock", bot.id)}

    code, out, err = await cli("systems", "delete", "crm", "--yes", "--as", "ops")
    assert code == 0 and "已删除业务系统 crm" in out, err
    assert list(await db_session.scalars(select(BusinessSystem.key))) == ["stock"]
    assert await granted(db_session) == {("stock", bot.id)}


async def test_list_shows_scope_and_filters_by_environment(cli, db_session, ops):  # noqa: F811
    bot, _, _ = await seed_bot(db_session)
    other = await add_bot(db_session, bot, "support_bot", "客服")
    await add_system(db_session, "crm", allowed_bot_ids=None, base_url="https://crm.example.com")
    await add_system(db_session, "erp_test", environment="test", enabled=False)
    await add_system(db_session, "stock", environment="sand", allowed_bot_ids=[bot.id, other.id])

    async def listed(*extra: str) -> dict[str, list[str]]:
        code, out, err = await cli("systems", "list", *extra, "--as", "ops")
        assert code == 0, err
        # 「2 个员工」中间有空格，先并成一格再按空白切。
        rows = [line.replace(" 个员工", "个员工").split() for line in out.splitlines()[1:]]
        return {row[0]: row[1:] for row in rows}

    rows = await listed()
    # 空名单是谁都不能用，不能显示成全部员工。
    assert rows == {
        "crm": [
            "CRM", "启用", "线上环境", "env", "builtin", "全部员工", "https://crm.example.com",
        ],
        "erp_test": ["ERP_TEST", "停用", "测试环境", "env", "builtin", "0个员工", "-"],
        "stock": ["STOCK", "启用", "仿真环境", "env", "builtin", "2个员工", "-"],
    }  # fmt: skip
    for environment, key in (("production", "crm"), ("test", "erp_test"), ("sand", "stock")):
        assert await listed("--environment", environment) == {key: rows[key]}


async def test_refresh_fetches_the_catalog_again(cli, db_session, ops, monkeypatch):  # noqa: F811
    fake = FakeBusinessSystem()
    install(monkeypatch, fake)
    await add_system(db_session, "stock", base_url=BASE_URL, openapi_url=SPEC_URL)
    await add_system(db_session, "crm", base_url="https://crm.example.com")

    code, out, err = await cli("systems", "refresh", "stock", "--as", "ops")
    assert code == 0 and "stock 操作目录：ok" in out, err
    row = await db_session.get(SystemCatalog, "stock")
    assert row is not None
    first = row.operation_count
    assert first > 1

    # 业务系统去掉一个接口后，刷新完目录就要跟着变，不能还停在旧的。
    del fake.spec["paths"]["/api/stock/refunds"]
    code, out, err = await cli("systems", "refresh", "stock", "--as", "ops")
    assert code == 0, err
    await db_session.refresh(row)
    assert row.operation_count == first - 1
    shown = dict(line.split(maxsplit=1) for line in out.splitlines()[1:])
    assert shown["operation_count"] == str(first - 1)

    code, _, err = await cli("systems", "refresh", "crm", "--as", "ops")
    assert code == 1 and "OpenAPI 地址" in err
    code, _, err = await cli("systems", "refresh", "missing", "--as", "ops")
    assert code == 1 and "找不到业务系统：missing" in err


async def test_access_test_exit_code_follows_the_target(cli, db_session, ops, monkeypatch):  # noqa: F811
    await add_system(db_session, "crm", base_url="https://crm.example.com")
    recognised = True

    def target(request: httpx.Request) -> httpx.Response:
        if "cookie" in request.headers and recognised:
            return httpx.Response(200, text="synthetic-page-body")
        return httpx.Response(302, headers={"Location": "/login"})

    monkeypatch.setattr(
        infra_system_test,
        "make_http",
        lambda url: httpx.AsyncClient(transport=httpx.MockTransport(target)),
    )
    code, out, err = await cli("systems", "test", "crm", "--as", "ops")
    assert code == 0, err
    lines = {line.split()[0]: line for line in out.splitlines()}
    assert lines["结果"].split()[1] == "通过" and "目标已识别令牌" in lines["说明"]
    assert lines["带令牌状态码"].endswith("200") and lines["无令牌状态码"].endswith("302")
    assert lines["令牌主体"].split()[1] == "ops"
    assert "synthetic-page-body" not in out

    # 对方没认下令牌：脚本要能从退出码看出来，人要能看到原因。
    recognised = False
    code, out, _ = await cli("systems", "test", "crm", "--as", "ops")
    assert code == 1
    lines = {line.split()[0]: line for line in out.splitlines()}
    assert lines["结果"].split()[1] == "未通过" and "令牌未生效" in lines["说明"]
    assert lines["跳转"].split()[1] == "/login"
