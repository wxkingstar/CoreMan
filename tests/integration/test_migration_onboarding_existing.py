"""迁移 0179：已有启用的普通 AI 员工的部署视为已完成首次引导；没有员工的不写。"""

from __future__ import annotations

import asyncio

from alembic import command

from tests.conftest import alembic_config
from tests.integration.test_migration_native_model_names import _execute, _rows

BOT = (
    "INSERT INTO bots (bot_key, platform, name, created_by, model, working_dir, credentials_enc,"
    " enabled) SELECT 'mig-onb', 'feishu', 'demo-bot', u.id, 'm', '/w', '', :enabled"
    " FROM users u WHERE u.login_name = 'mig-onb-user'"
)
USER = ("INSERT INTO users (login_name, display_name) VALUES ('mig-onb-user', 'demo')", {})
ROWS = "SELECT key FROM settings WHERE key = 'onboarding_completed_at'"


def _run(url: str, *seed: tuple[str, dict[str, object]]) -> list[tuple[object, ...]]:
    cfg = alembic_config(url)
    command.downgrade(cfg, "0178")
    try:
        asyncio.run(
            _execute(url, ("DELETE FROM settings WHERE key = 'onboarding_completed_at'", {}), *seed)
        )
        command.upgrade(cfg, "0179")
        return asyncio.run(_rows(url, ROWS))
    finally:
        command.upgrade(cfg, "head")
        asyncio.run(_execute(url, ("TRUNCATE bots, users CASCADE", {})))
        asyncio.run(
            _execute(url, ("DELETE FROM settings WHERE key = 'onboarding_completed_at'", {}))
        )


def test_0179_marks_completed_when_an_enabled_employee_exists(migrated_database: str) -> None:
    assert _run(migrated_database, USER, (BOT, {"enabled": True})) == [("onboarding_completed_at",)]


def test_0179_leaves_fresh_deployments_alone(migrated_database: str) -> None:
    assert _run(migrated_database) == []
    assert _run(migrated_database, USER, (BOT, {"enabled": False})) == []
