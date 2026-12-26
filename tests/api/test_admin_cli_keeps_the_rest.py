"""管理命令只改点名的那一项：接口是整份替换，命令要把其余的原样带上，漏带就等于顺手改掉。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, BotAllowedUser, BotSystemGrant, BusinessSystem, User
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.integration.worker_helpers import seed_bot

# 每次保存都会变的列，不算「其余设置」。
BOOKKEEPING = {"version", "updated_at"}


async def stored(session: AsyncSession) -> dict[str, Any]:
    row = await session.get(BusinessSystem, "crm", populate_existing=True)
    assert row is not None
    return {
        column.key: getattr(row, column.key)
        for column in BusinessSystem.__table__.columns
        if column.key not in BOOKKEEPING
    }


async def test_editing_a_disabled_system_does_not_switch_it_back_on(cli, db_session):  # noqa: F811
    bot, _, _ = await seed_bot(db_session)
    other = Bot(
        bot_key="help_bot",
        platform="wecom",
        name="助手",
        created_by=bot.created_by,
        model=bot.model,
        working_dir="/d/help",
        credentials_enc="",
    )
    db_session.add(other)
    await db_session.flush()
    bot_id, other_id = bot.id, other.id
    await add_user(db_session, "ops", "platform_admin")
    # 代理系统能填的每一项都和接口的缺省值不同：哪一项被悄悄改回缺省都看得出来。
    db_session.add(
        BusinessSystem(
            key="crm",
            name="客户系统",
            description="旧说明",
            base_url="https://crm.example.com",
            openapi_url="https://crm.example.com/openapi.json",
            # 旧列，保存时总与上一项同值。
            sitemap_url="https://crm.example.com/openapi.json",
            token_delivery="proxy",
            token_audience="crm-api",
            access_test_url="https://crm.example.com/me",
            enabled=False,
            environment="sand",
            sort_order=7,
            default_for_all_bots=True,
            allowed_bot_ids=[other_id],
            batch_write_max=20,
            batch_destructive_max=3,
            proxy_calls_per_turn=40,
            batch_interval_ms=500,
            own_approval=True,
            test_write_confirm=True,
        )
    )
    await db_session.commit()
    before = await stored(db_session)
    assert before["enabled"] is False

    code, _, err = await cli("systems", "set", "crm", "--description", "新说明", "--as", "ops")
    assert code == 0, err
    assert await stored(db_session) == {**before, "description": "新说明"}

    code, _, err = await cli("systems", "allow", "crm", "sales_bot", "--as", "ops")
    assert code == 0, err
    assert await stored(db_session) == {
        **before,
        "description": "新说明",
        "allowed_bot_ids": [other_id, bot_id],
    }

    code, _, err = await cli("systems", "disallow", "crm", "sales_bot", "--as", "ops")
    assert code == 0, err
    assert await stored(db_session) == {**before, "description": "新说明"}


async def allowed_logins(session: AsyncSession) -> list[str]:
    stmt = select(User.login_name).join(BotAllowedUser, BotAllowedUser.user_id == User.id)
    return sorted(name for name in await session.scalars(stmt) if name)


async def test_changing_one_whitelist_member_keeps_everyone_else(cli, db_session):  # noqa: F811
    await seed_bot(db_session)
    for login in ("alice", "bob"):
        await add_user(db_session, login)

    # 重复加同一个人不报错，也不多出一条。
    for login, expected in (
        ("alice", ["alice"]),
        ("bob", ["alice", "bob"]),
        ("alice", ["alice", "bob"]),
    ):
        code, out, err = await cli("bots", "allowed-add", "sales_bot", login, "--as", "creator")
        assert code == 0, err
        assert await allowed_logins(db_session) == expected
        # 屏幕上报的是改完之后的整份名单。
        assert all(name in out for name in expected)

    await add_user(db_session, "carol")
    code, _, err = await cli("bots", "allowed-add", "sales_bot", "carol", "--as", "creator")
    assert code == 0, err
    code, _, err = await cli("bots", "allowed-remove", "sales_bot", "bob", "--as", "creator")
    assert code == 0, err
    assert await allowed_logins(db_session) == ["alice", "carol"]


async def grants(session: AsyncSession) -> dict[str, bool]:
    rows = await session.execute(select(BotSystemGrant.system_key, BotSystemGrant.allow_write))
    return {key: write for key, write in rows.all()}


async def test_granting_one_system_keeps_the_other_grants(cli, db_session):  # noqa: F811
    bot, _, _ = await seed_bot(db_session)
    db_session.add_all(
        BusinessSystem(key=key, name=key, allowed_bot_ids=[bot.id])
        for key in ("crm", "orders", "stock")
    )
    await db_session.commit()

    async def run(operation: str, *argv: str) -> str:
        code, out, err = await cli("bots", operation, "sales_bot", *argv, "--as", "creator")
        assert code == 0, err
        return out

    await run("system-grant", "crm", "--write")
    out = await run("system-grant", "orders")
    # 没说可写的只读；先授权的那个仍在，也仍可写。
    assert await grants(db_session) == {"crm": True, "orders": False}
    assert "crm（可写）" in out and "orders" in out
    # 再给一个系统写权限、收回写权限，都不动别的系统的读写。
    await run("system-grant", "stock", "--write")
    assert await grants(db_session) == {"crm": True, "orders": False, "stock": True}
    await run("system-grant", "stock", "--read-only")
    assert await grants(db_session) == {"crm": True, "orders": False, "stock": False}
    await run("system-revoke", "orders")
    assert await grants(db_session) == {"crm": True, "stock": False}
