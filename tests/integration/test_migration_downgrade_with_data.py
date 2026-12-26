"""带数据的库也能降级；中途失败时，停住的那个版本结构完整，可以重试或升回去。"""

from __future__ import annotations

import asyncio

import pytest
from alembic import command
from sqlalchemy.exc import DBAPIError

from tests.conftest import alembic_config
from tests.integration.test_migration_native_model_names import _execute, _rows

LIMIT_COLUMNS = (
    "SELECT column_name FROM information_schema.columns WHERE table_name = 'systems'"
    " AND column_name IN ('batch_write_max', 'batch_destructive_max', 'proxy_calls_per_turn',"
    " 'batch_interval_ms')"
)
PENDING_INDEX = "SELECT 1 FROM pg_indexes WHERE indexname = 'system_batch_items_pending_idx'"


def test_0083_downgrade_keeps_service_accounts_and_their_bots(migrated_database: str) -> None:
    """服务账号建过机器人：旧版本没有这种来源，账号改记为手动创建，机器人不动。"""
    cfg = alembic_config(migrated_database)
    user = (
        "INSERT INTO users (login_name, display_name, source)"
        " VALUES ('mig-service', '服务账号', 'service')"
    )
    bot = (
        "INSERT INTO bots (bot_key, platform, name, created_by, model, working_dir,"
        " credentials_enc) SELECT 'mig_service_bot', 'wecom', 'b', id, 'm', '/w', ''"
        " FROM users WHERE login_name = 'mig-service'"
    )
    asyncio.run(_execute(migrated_database, (user, {}), (bot, {})))
    try:
        command.downgrade(cfg, "0082")
        rows = asyncio.run(
            _rows(
                migrated_database,
                "SELECT u.source, b.bot_key FROM users u JOIN bots b ON b.created_by = u.id"
                " WHERE u.login_name = 'mig-service'",
            )
        )
        assert rows == [("manual", "mig_service_bot")]
    finally:
        command.upgrade(cfg, "head")
        asyncio.run(
            _execute(
                migrated_database,
                ("DELETE FROM bots WHERE bot_key = 'mig_service_bot'", {}),
                ("DELETE FROM users WHERE login_name = 'mig-service'", {}),
            )
        )


def test_downgrade_failing_after_0114_leaves_no_half_applied_version(
    migrated_database: str,
) -> None:
    """0114 之后的步骤失败时，0114 的改动要一起撤回：版本号和表结构对得上。"""
    cfg = alembic_config(migrated_database)
    command.downgrade(cfg, "0114")
    try:
        # 视图引用了 0113 降级要删的列，让紧接着的那一步失败。
        blocker = "CREATE VIEW mig_blocker AS SELECT unprompted_system_tokens FROM bots"
        asyncio.run(_execute(migrated_database, (blocker, {})))
        with pytest.raises(DBAPIError):
            command.downgrade(cfg, "0112")
        assert asyncio.run(_rows(migrated_database, "SELECT version_num FROM alembic_version")) == [
            ("0114",)
        ]
        assert len(asyncio.run(_rows(migrated_database, LIMIT_COLUMNS))) == 4
        assert asyncio.run(_rows(migrated_database, PENDING_INDEX)) == [(1,)]
        # 障碍排除后能接着降。
        asyncio.run(_execute(migrated_database, ("DROP VIEW mig_blocker", {})))
        command.downgrade(cfg, "0112")
        assert asyncio.run(_rows(migrated_database, LIMIT_COLUMNS)) == []
        assert asyncio.run(_rows(migrated_database, PENDING_INDEX)) == []
    finally:
        asyncio.run(_execute(migrated_database, ("DROP VIEW IF EXISTS mig_blocker", {})))
        command.upgrade(cfg, "head")
