"""全新库升到最新之后的样子：与模型定义逐条一致，触发器、部分唯一索引、模型目录都在。

部署时怎么跑这里就怎么跑：子进程执行 `alembic upgrade head`，库地址只来自环境变量 DATABASE_URL。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from coreman.core.db import models  # noqa: F401  注册全部模型
from coreman.core.db.base import Base
from tests.conftest import ROOT, alembic_config, model_catalog_seed
from tests.integration.migration_helpers import NOW, Rows, query, scratch_database, sync_engine

CONSTRAINTS = (
    "SELECT conrelid::regclass || '.' || conname, pg_get_constraintdef(oid) FROM pg_constraint"
    " WHERE connamespace = 'public'::regnamespace AND conrelid::regclass::text <> 'alembic_version'"
)
INDEXES = (
    "SELECT tablename || '.' || indexname, indexdef FROM pg_indexes"
    " WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
)
TRIGGERS = (
    "SELECT tgrelid::regclass::text, pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal"
)
UPDATED_AT_TABLES = (
    "SELECT table_name FROM information_schema.columns"
    " WHERE table_schema = 'public' AND column_name = 'updated_at'"
)
# 不归任何列所有的序列：模型只在默认值里引用它，建表语句不会带上。
SEQUENCES = (
    "SELECT c.relname FROM pg_class c WHERE c.relkind = 'S'"
    " AND c.relnamespace = 'public'::regnamespace AND NOT EXISTS"
    " (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype IN ('a', 'i'))"
)

# 更新时间由数据库触发器写的表。
TRIGGERED = {
    "announcements",
    "api_clients",
    "bots",
    "departments",
    "feishu_personal_sends",
    "interaction_states",
    "model_catalog",
    "model_providers",
    "platform_apps",
    "relay_provider_bindings",
    "relay_servers",
    "systems",
    "task_streams",
    "team_rules",
    "teams",
    "user_identities",
    "users",
    "wecom_bot_provisions",
    "wecom_personal_bindings",
    "wecom_personal_grants",
}
# 没有触发器的表：更新时间由程序改动时自己写，或者没有地方用到它。
WRITTEN_BY_CODE = {
    "alert_states",
    "assistant_delivery",
    "assistant_followups",
    "assistant_gaps",
    "assistant_inbox",
    "assistant_jobs",
    "assistant_lifecycles",
    "assistant_pages",
    "assistant_settings",
    "assistant_transcripts",
    "assistant_watch",
    "background_runs",
    "bot_skills",
    "cloud_pending_approvals",
    "credential_requests",
    "cron_jobs",
    "env_presets",
    "escalations",
    "feishu_app_registrations",
    "feishu_personal_grants",
    "knowledge_pages",
    "knowledge_statements",
    "memories",
    "personal_credential_bindings",
    "personal_credential_items",
    "personal_credentials",
    "repo_gates",
    "runtime_accounts",
    "runtime_install_links",
    "runtime_nodes",
    "settings",
    "skill_mcp_accounts",
    "skill_sources",
    "skills",
    "work_tasks",
}


@dataclass(frozen=True)
class Deployed:
    url: str
    code: int
    output: str


@pytest.fixture(scope="module")
def deployed(database_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Deployed]:
    # 配置里的默认地址换成连不上的：没读到环境变量时直接失败，不会误连开发机上的库。
    source = (ROOT / "alembic.ini").read_text(encoding="utf-8")
    ini = tmp_path_factory.mktemp("alembic") / "alembic.ini"
    ini.write_text(
        "\n".join(
            "sqlalchemy.url = postgresql+asyncpg://nobody@127.0.0.1:1/nothing"
            if line.startswith("sqlalchemy.url")
            else line
            for line in source.splitlines()
        ),
        encoding="utf-8",
    )
    with scratch_database(database_url, "deployed") as url:
        done = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ini), "upgrade", "head"],
            cwd=ROOT,
            env={**os.environ, "DATABASE_URL": url},
            capture_output=True,
            text=True,
            timeout=120,
        )
        yield Deployed(url, done.returncode, done.stdout + done.stderr)


@pytest.fixture(scope="module")
def modelled(database_url: str, deployed: Deployed) -> Iterator[str]:
    """只按模型定义建表的库，用来和迁移出来的库比。"""
    with scratch_database(database_url, "modelled") as url:
        with sync_engine(url).begin() as conn:
            for (name,) in query(deployed.url, SEQUENCES):
                conn.execute(text(f'CREATE SEQUENCE "{name}"'))
            Base.metadata.create_all(conn)
        yield url


def _differences(migrated: str, modelled: str, sql: str) -> dict[str, tuple[Any, Any]]:
    left, right = dict(query(migrated, sql)), dict(query(modelled, sql))
    assert left, "没有查到任何定义"
    return {
        name: (left.get(name), right.get(name))
        for name in sorted(left.keys() | right.keys())
        if left.get(name) != right.get(name)
    }


def test_upgrade_head_finds_the_database_through_the_environment(deployed: Deployed) -> None:
    assert deployed.code == 0, deployed.output[-2000:]
    head = ScriptDirectory.from_config(alembic_config(deployed.url)).get_current_head()
    assert query(deployed.url, "SELECT version_num FROM alembic_version") == [(head,)]


def test_constraints_allow_exactly_what_the_models_declare(
    deployed: Deployed, modelled: str
) -> None:
    """`alembic check` 只比约束的名字；迁移里漏抄一个取值，要到线上写那个值时才报错。"""
    differences = _differences(deployed.url, modelled, CONSTRAINTS)
    assert not differences, f"（迁移里的, 模型里的）：{differences}"


def test_indexes_cover_exactly_what_the_models_declare(deployed: Deployed, modelled: str) -> None:
    differences = _differences(deployed.url, modelled, INDEXES)
    assert not differences, f"（迁移里的, 模型里的）：{differences}"


def test_updated_at_is_maintained_for_every_table_that_has_it(deployed: Deployed) -> None:
    assert dict(query(deployed.url, TRIGGERS)) == {
        table: f"CREATE TRIGGER trg_{table}_updated_at BEFORE UPDATE ON public.{table}"
        " FOR EACH ROW EXECUTE FUNCTION set_updated_at()"
        for table in TRIGGERED
    }
    # 新表带 updated_at 时二选一：装触发器，或确认用到它的改动都由程序写，再登记到对应的名单。
    having = {table for (table,) in query(deployed.url, UPDATED_AT_TABLES)}
    assert having == TRIGGERED | WRITTEN_BY_CODE
    with sync_engine(deployed.url).connect() as conn:
        bot = Rows(conn).add("bots")
        moved = conn.scalar(
            text("UPDATE bots SET name = 'renamed' WHERE id = :id RETURNING updated_at"),
            {"id": bot["id"]},
        )
    assert moved > bot["updated_at"]


def test_fresh_install_ships_the_expected_model_catalog(deployed: Deployed) -> None:
    """别的用例看到的目录是测试代码推算后重新写进去的；这里核对迁移真正写出来的那份。"""
    expected = model_catalog_seed()
    columns = list(expected[0])
    rows = query(deployed.url, f"SELECT {', '.join(columns)} FROM model_catalog")
    assert sorted(rows) == sorted(tuple(row[c] for c in columns) for row in expected)
    defaults = query(
        deployed.url,
        "SELECT provider, count(*) FILTER (WHERE is_default AND NOT retired),"
        " count(*) FILTER (WHERE is_default) FROM model_catalog GROUP BY provider ORDER BY 1",
    )
    assert defaults == [(p, 1, 1) for p in sorted({str(row["provider"]) for row in expected})]


Values = dict[str, Any]


def _twice(**values: Any) -> tuple[Values, Values]:
    return values, values


@pytest.mark.parametrize(
    ("index", "table", "clash", "apart"),
    [
        # 每条：撞在一起、只能留一行的两组取值，以及不受约束、可以并存的两组取值。
        ("teams_is_default_uk", "teams", _twice(is_default=True), _twice(is_default=False)),
        (
            "users_email_uk",
            "users",
            ({"email": "Demo@example.com"}, {"email": "demo@example.com"}),
            _twice(email=None),
        ),
        ("users_mobile_uk", "users", _twice(mobile="+10000000000"), _twice(mobile=None)),
        (
            "users_github_login_uk",
            "users",
            ({"github_login": "Demo-User"}, {"github_login": "demo-user"}),
            _twice(github_login=None),
        ),
        ("jwt_keys_one_active_idx", "jwt_keys", _twice(is_active=True), _twice(is_active=False)),
        (
            "background_runs_running_uq",
            "background_runs",
            _twice(session_key="single:demo", state="running"),
            (
                {"session_key": "single:demo", "state": "finished"},
                {"session_key": "single:other", "state": "running"},
            ),
        ),
        (
            "feishu_auth_waits_live_uq",
            "feishu_auth_waits",
            (
                {"chat_id": "oc_demo", "status": "offered"},
                {"chat_id": "oc_demo", "status": "waiting"},
            ),
            (
                {"chat_id": "oc_demo", "status": "resumed"},
                {"chat_id": "oc_demo", "status": "expired"},
            ),
        ),
        (
            "skill_approvals_one_pending",
            "skill_approvals",
            _twice(status="pending"),
            ({"status": "approved"}, {"status": "rejected"}),
        ),
        (
            "escalations_one_active_recipient",
            "escalations",
            ({"status": "pending"}, {"status": "replied"}),
            ({"status": "queued"}, {"status": "completed"}),
        ),
        (
            "usage_advice_open_uk",
            "usage_advice",
            _twice(status="pending"),
            ({"status": "done"}, {"status": "failed"}),
        ),
        (
            "usage_advice_open_uk",
            "usage_advice",
            ({"status": "running"}, {"status": "pending"}),
            _twice(status="done"),
        ),
        (
            "uq_api_client_group_routes_silent",
            "api_client_group_routes",
            _twice(chat_id=None),
            ({"chat_id": "oc_one"}, {"chat_id": "oc_two"}),
        ),
        (
            "work_tasks_origin_ref_idx",
            "work_tasks",
            _twice(origin_ref="demo:1"),
            _twice(origin_ref=None),
        ),
        (
            "work_tasks_client_request_idx",
            "work_tasks",
            _twice(client_key="demo-client", client_request_id="request-1"),
            (
                {"client_key": None, "client_request_id": "request-1"},
                {"client_key": "demo-client", "client_request_id": "request-2"},
            ),
        ),
        (
            "release_holds_active_idx",
            "release_holds",
            _twice(repo="demo/app", needs_pr="demo/api#1", cleared_at=None),
            (
                {"repo": "demo/app", "needs_pr": "demo/api#1", "cleared_at": NOW},
                {"repo": "demo/app", "needs_pr": "demo/api#2", "cleared_at": None},
            ),
        ),
    ],
)
def test_database_keeps_a_single_open_row(
    deployed: Deployed,
    index: str,
    table: str,
    clash: tuple[Values, Values],
    apart: tuple[Values, Values],
) -> None:
    """两个请求同时过了程序里的预先查询时，只能靠库拦住第二行；已经结束的不拦。"""
    with sync_engine(deployed.url).connect() as conn:
        rows = Rows(conn)
        rows.add(table, **clash[0])
        with pytest.raises(IntegrityError) as caught, conn.begin_nested():
            rows.add(table, **clash[1])
        assert caught.value.orig.diag.constraint_name == index  # type: ignore[union-attr]
        for values in apart:
            rows.add(table, **values)
