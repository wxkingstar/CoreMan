"""迁移 0179：已在使用的部署（有员工、成员或运行时节点）视为已完成首次引导；全新的不写。"""

from __future__ import annotations

import asyncio

from alembic import command

from tests.conftest import alembic_config
from tests.integration.test_migration_native_model_names import _execute, _rows

Seed = tuple[str, dict[str, object]]

ADMIN: Seed = (
    "INSERT INTO users (login_name, display_name, source)"
    " VALUES ('mig-onb-user', 'demo', 'bootstrap')",
    {},
)
MEMBER: Seed = ("INSERT INTO users (login_name, display_name) VALUES ('mig-onb-sync', 'demo')", {})
BOT = (
    "INSERT INTO bots (bot_key, platform, name, created_by, model, working_dir, credentials_enc,"
    " enabled) SELECT 'mig-onb', 'feishu', 'demo-bot', u.id, 'm', '/w', '', :enabled"
    " FROM users u WHERE u.login_name = 'mig-onb-user'"
)
APP: Seed = (
    "INSERT INTO platform_apps (id, platform, name, capabilities, secret_enc)"
    " VALUES (gen_random_uuid(), 'feishu', 'demo-app', '{}', '')",
    {},
)
ASSISTANT: Seed = (
    "INSERT INTO bots (bot_key, platform, name, created_by, model, working_dir, credentials_enc,"
    " enabled, kind, owner_id, platform_app_id)"
    " SELECT 'mig-onb-assistant', 'feishu', 'demo-assistant', u.id, 'm', '/w', '', true,"
    " 'assistant', u.id, a.id FROM users u, platform_apps a"
    " WHERE u.login_name = 'mig-onb-user' AND a.name = 'demo-app'",
    {},
)
NODE: Seed = (
    "INSERT INTO runtime_nodes (id, name, token_hash, workspace_root, hostname, username,"
    " platform, architecture, environment, version)"
    " VALUES (gen_random_uuid(), 'mig-onb-node', 'x', '/w', 'h', 'ai', 'linux', 'amd64',"
    " 'host', 'test')",
    {},
)
EARLIER = "2026-01-01T00:00:00+00:00"
PRESET: Seed = (
    "INSERT INTO settings (key, value)"
    " VALUES ('onboarding_completed_at', to_jsonb(CAST(:v AS text)))",
    {"v": EARLIER},
)
ROWS = "SELECT key FROM settings WHERE key = 'onboarding_completed_at'"
VALUE = "SELECT value #>> '{}' FROM settings WHERE key = 'onboarding_completed_at'"
CLEAN: Seed = ("TRUNCATE bots, users, runtime_nodes, platform_apps CASCADE", {})
UNSET: Seed = ("DELETE FROM settings WHERE key = 'onboarding_completed_at'", {})
MARKED = [("onboarding_completed_at",)]


def _run(url: str, *seed: Seed, query: str = ROWS) -> list[tuple[object, ...]]:
    cfg = alembic_config(url)
    command.downgrade(cfg, "0178")
    try:
        asyncio.run(_execute(url, CLEAN, UNSET, *seed))
        command.upgrade(cfg, "0179")
        return asyncio.run(_rows(url, query))
    finally:
        command.upgrade(cfg, "head")
        asyncio.run(_execute(url, CLEAN, UNSET))


def test_0179_marks_completed_when_an_enabled_employee_exists(migrated_database: str) -> None:
    assert _run(migrated_database, ADMIN, (BOT, {"enabled": True})) == MARKED


def test_0179_marks_completed_for_disabled_or_assistant_bots(migrated_database: str) -> None:
    assert _run(migrated_database, ADMIN, (BOT, {"enabled": False})) == MARKED
    assert _run(migrated_database, ADMIN, APP, ASSISTANT) == MARKED


def test_0179_marks_completed_for_synced_members_or_nodes(migrated_database: str) -> None:
    assert _run(migrated_database, MEMBER) == MARKED
    assert _run(migrated_database, NODE) == MARKED


def test_0179_leaves_fresh_deployments_alone(migrated_database: str) -> None:
    assert _run(migrated_database) == []
    # 只有引导管理员本人还算全新部署。
    assert _run(migrated_database, ADMIN) == []


def test_0179_keeps_an_existing_completion_time(migrated_database: str) -> None:
    assert _run(migrated_database, PRESET, MEMBER, query=VALUE) == [(EARLIER,)]
