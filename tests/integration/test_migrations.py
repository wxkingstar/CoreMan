import asyncio
import logging
import os
import subprocess
import sys

from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.conftest import ROOT, alembic_config

EXPECTED_TABLES = {
    "teams",
    "users",
    "admin_sessions",
    "audit_logs",
    "settings",
    "alembic_version",
    "team_rules",
    "user_identities",
    "departments",
    "user_departments",
    "auth_nonces",
    "login_attempts",
    "platform_apps",
    "contact_sync_runs",
    "relay_servers",
    "model_catalog",
    "bots",
    "bot_members",
    "bot_allowed_users",
}


async def test_baseline_creates_tables(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as conn:
        names = await conn.run_sync(lambda sync_conn: set(inspect(sync_conn).get_table_names()))
    assert EXPECTED_TABLES <= names


async def test_updated_at_trigger(db_engine: AsyncEngine) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO teams (slug, name_zh) VALUES ('backoffice', '中后台')")
        )
        before = (await conn.execute(text("SELECT updated_at FROM teams"))).scalar_one()
        await conn.execute(text("SELECT pg_sleep(0.05)"))
        await conn.execute(text("UPDATE teams SET name_zh = '中后台2'"))
        after = (await conn.execute(text("SELECT updated_at FROM teams"))).scalar_one()
    assert after > before


def test_models_match_migrations(migrated_database: str) -> None:
    """等价于 CI 里的 alembic check：模型与迁移一致才通过。"""
    command.check(alembic_config(migrated_database))


def test_running_migrations_keeps_existing_loggers_enabled(migrated_database: str) -> None:
    """env.py 的 fileConfig 不得禁用进程里已有的 logger（进程内跑迁移时会静默别的模块日志）。"""
    logger = logging.getLogger("tests.migrations.existing")
    command.upgrade(alembic_config(migrated_database), "head")
    assert not logger.disabled


async def test_migrations_accept_a_database_password_that_needs_escaping(
    db_engine: AsyncEngine, migrated_database: str
) -> None:
    """密码含 @、/、% 时连接串里是 %40 这类写法，迁移要能照常连库。"""
    role, password = "mig_escaped_password", "p@ss/w%rd"
    url = make_url(migrated_database).set(username=role, password=password)
    rendered = url.render_as_string(hide_password=False)
    assert "%40" in rendered
    async with db_engine.begin() as conn:
        await conn.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'"))
        await conn.execute(text(f"GRANT SELECT ON alembic_version TO {role}"))
    try:
        r = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "alembic", "current"],
            cwd=ROOT,
            env={**os.environ, "DATABASE_URL": rendered},
            capture_output=True,
            text=True,
        )
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(text(f"DROP OWNED BY {role}"))
            await conn.execute(text(f"DROP ROLE {role}"))
    # 失败时也不把子进程输出带进断言信息：里面可能有连接串。
    assert r.returncode == 0
    assert "(head)" in r.stdout
