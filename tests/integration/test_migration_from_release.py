"""带着已发布版本的数据升到最新：CI 平时都在空库上升级，只有表里有数据才会出错的迁移发现不了。"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from alembic import command
from sqlalchemy import Engine, event, make_url
from sqlalchemy.exc import IntegrityError

from tests.conftest import alembic_config
from tests.integration.migration_helpers import (
    NOW,
    Rows,
    query,
    scratch_database,
    sync_engine,
)

# 已发布版本停在哪个迁移：v0.2.0、v1.0.0、v1.0.8。
RELEASES = ("0041", "0203", "0225")
# 升级会按设计改写的已有列；别的列升级前后必须一样。迁移要改写已有数据时登记到这里。
REWRITTEN = {
    "0041": {"bots.verbosity_level", "bots.version"},  # 0053 把输出详细度倒过来
    "0203": set(),
    "0225": set(),
}
# 模型目录随版本更新，设置里会多出「首次引导已完成」：这两张表只要求原有的行还在。
GROWING = {"model_catalog": "model", "settings": "key"}


@pytest.fixture(scope="module")
def releases(database_url: str) -> Iterator[dict[str, str]]:
    """每个已发布版本一个空库，用例各自复制一份再放数据。"""
    with scratch_database(database_url, "r0041") as first:
        command.upgrade(alembic_config(first), "0041")
        with scratch_database(database_url, "r0203", template=first) as second:
            command.upgrade(alembic_config(second), "0203")
            with scratch_database(database_url, "r0225", template=second) as third:
                command.upgrade(alembic_config(third), "0225")
                yield {"0041": first, "0203": second, "0225": third}


def _values(url: str) -> dict[str, dict[str, list[str]]]:
    """每张表每一列的全部取值（排好序），用来比较升级前后。"""
    with sync_engine(url).connect() as conn:
        rows = Rows(conn)
        found: dict[str, dict[str, list[str]]] = {}
        for table in rows.tables():
            data = conn.exec_driver_sql(f'SELECT * FROM "{table}"').mappings().all()
            found[table] = {
                column: sorted(repr(row[column]) for row in data) for column in rows.columns(table)
            }
        return found


@pytest.mark.parametrize("release", RELEASES)
def test_every_row_of_a_release_survives_the_upgrade(
    database_url: str, releases: dict[str, str], release: str
) -> None:
    with scratch_database(database_url, "filled", template=releases[release]) as url:
        with sync_engine(url).begin() as conn:
            Rows(conn).populate(repeats=True)
        before = _values(url)
        command.upgrade(alembic_config(url), "head")
        after = _values(url)
    for table, key in GROWING.items():
        assert set(before.pop(table)[key]) <= set(after.pop(table)[key])
    changed = {
        f"{table}.{column}"
        for table, columns in before.items()
        for column, values in columns.items()
        # 更新时间会因为别的列被改写而变，不单独算。
        if column != "updated_at" and after[table][column] != values
    }
    assert changed == REWRITTEN[release]


def test_upgrading_v0_2_0_fills_in_what_it_did_not_record(
    database_url: str, releases: dict[str, str]
) -> None:
    connected_at = NOW.replace(year=2025)
    with scratch_database(database_url, "backfill", template=releases["0041"]) as url:
        with sync_engine(url).begin() as conn:
            rows = Rows(conn)
            owner = rows.add("users")["id"]
            node = rows.add("runtime_nodes", name="linked")["id"]
            rows.add("runtime_install_links", created_by=owner, node_id=node)
            rows.add("relay_servers", name="linked", runtime_node_id=node)
            # 后来的人、没有安装链接的节点：不能算到上面那位头上。
            rows.add("users")
            unlinked = rows.add("runtime_nodes", name="unlinked")["id"]
            rows.add("relay_servers", name="unlinked", runtime_node_id=unlinked)

            rows.add("systems", key="listed", sitemap_url="https://docs.example.com/openapi.json")
            rows.add("systems", key="unlisted", sitemap_url=None)

            rows.add("bots", bot_key="other")
            bot = rows.add("bots", bot_key="demo", model="claude-opus-5", verbosity_level=1)["id"]
            task = rows.add("tasks", bot_id=bot)["id"]
            rows.add("task_streams", task_id=task, bot_id=bot)
            rows.add("feishu_deliveries", task_id=task)

            rows.add("feishu_personal_grants", status="connected", created_at=connected_at)
            rows.made.clear()
            rows.add("feishu_personal_grants", status="revoked", created_at=connected_at)
        command.upgrade(alembic_config(url), "head")

        for table in ("runtime_nodes", "relay_servers"):
            owners = dict(query(url, f"SELECT name, owner_id FROM {table}"))
            assert owners.pop("linked") == owner
            assert set(owners.values()) == {None}
        assert dict(query(url, "SELECT key, openapi_url FROM systems")) == {
            "listed": "https://docs.example.com/openapi.json",
            "unlisted": None,
        }
        assert query(url, "SELECT bot_id FROM feishu_deliveries") == [(bot,)]
        assert dict(query(url, "SELECT status, authorized_at FROM feishu_personal_grants")) == {
            "connected": connected_at,
            "revoked": None,
        }
        # 退役的模型一路换到还在用的那一个；详细度按新的刻度倒过来。
        assert query(
            url,
            "SELECT b.model <> 'claude-opus-5', c.retired, b.verbosity_level"
            " FROM bots b JOIN model_catalog c ON c.model = b.model WHERE b.bot_key = 'demo'",
        ) == [(True, False, 4)]


INDEX_VALID = (
    "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass('chat_logs_running_task_uk')"
)


def test_rerunning_an_interrupted_0044_rebuilds_the_broken_index(
    database_url: str, releases: dict[str, str]
) -> None:
    """并发建索引半路失败会留下一个不可用的同名索引，重跑时要删掉重建，不能认作已经建好。"""
    with scratch_database(database_url, "interrupted", template=releases["0041"]) as url:
        cfg = alembic_config(url)
        command.upgrade(cfg, "0043")
        with sync_engine(url).begin() as conn:
            conn.exec_driver_sql("ALTER TABLE chat_logs DROP CONSTRAINT ck_chat_logs_status")
            conn.exec_driver_sql(
                "ALTER TABLE chat_logs ADD CONSTRAINT ck_chat_logs_status"
                " CHECK (status IN ('running', 'success'))"
            )
            rows = Rows(conn)
            kept = rows.add("chat_logs", task_id=1, status="running")["id"]
            rows.add("chat_logs", task_id=1, status="running")
        with pytest.raises(IntegrityError):
            command.upgrade(cfg, "0044")
        assert query(url, INDEX_VALID) == [(False,)]

        with sync_engine(url).begin() as conn:
            conn.exec_driver_sql("DELETE FROM chat_logs WHERE id <> %s", (kept,))
        command.upgrade(cfg, "head")
        assert query(url, INDEX_VALID) == [(True,)]
        with sync_engine(url).connect() as conn, pytest.raises(IntegrityError):
            Rows(conn).add("chat_logs", task_id=1, status="running")


def _listen(url: str) -> psycopg.Connection[Any]:
    dsn = make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)
    conn = psycopg.connect(dsn, autocommit=True)
    conn.execute("LISTEN config_changed")
    return conn


def test_0217_describes_the_new_models_and_tells_running_processes(
    database_url: str, releases: dict[str, str]
) -> None:
    with scratch_database(database_url, "models", template=releases["0203"]) as url:
        cfg = alembic_config(url)
        command.upgrade(cfg, "0216")
        with sync_engine(url).begin() as conn:
            conn.exec_driver_sql("DELETE FROM model_catalog")
            rows = Rows(conn)
            for provider, model, order, default in (
                ("claude", "claude-opus-5-5", 110, True),
                ("claude", "claude-sonnet-5-5", 100, False),
                ("claude", "claude-haiku-5-5", 80, False),
                ("antigravity", "antigravity/claude-opus-5-5", 20, True),
            ):
                rows.add(
                    "model_catalog",
                    provider=provider,
                    model=model,
                    display_name=model,
                    sort_order=order,
                    is_default=default,
                )
            # 节点先报上来的新模型：管理员起的名字留着。
            rows.add(
                "model_catalog",
                provider="claude",
                model="claude-sonnet-5-6",
                display_name="Sonnet (node)",
            )
            moved = {
                str(rows.add("bots", bot_key=key, model=model)["id"])
                for key, model in (
                    ("demo-one", "claude-opus-5-5"),
                    ("demo-two", "antigravity/claude-opus-5-5"),
                )
            }
            rows.add("bots", bot_key="demo-three", model="claude-haiku-5-5")
        with _listen(url) as listener:
            command.upgrade(cfg, "0217")
            # 通知按提交先后送达：收到自己最后发的这一条，前面的就都到了。
            listener.execute("NOTIFY config_changed, 'last'")
            told = []
            for notice in listener.notifies(timeout=10):
                if notice.payload == "last":
                    break
                told.append(json.loads(notice.payload))
        catalog = query(
            url,
            "SELECT model, display_name, is_default, supports_xhigh, supports_max, sort_order"
            " FROM model_catalog WHERE NOT retired",
        )
    # Claude 的新模型支持最高两档，Antigravity 里的同名模型不支持；排序与默认接旧模型的位置。
    assert sorted(catalog) == [
        ("antigravity/claude-opus-5-6", "Claude Opus 5.6 (Antigravity)", True, False, False, 20),
        ("claude-haiku-5-5", "claude-haiku-5-5", False, False, False, 80),
        ("claude-opus-5-6", "Claude Opus 5.6", True, True, True, 110),
        ("claude-sonnet-5-6", "Sonnet (node)", False, True, True, 100),
    ]
    # 换了模型的员工各通知一次，运行中的进程才会马上用上；没换的不通知。
    assert sorted(payload["id"] for payload in told) == sorted(moved)
    assert {payload["table"] for payload in told} == {"bots"}


# 改结构的语句要拿表的排他锁（建索引拿共享锁，挡写）：排在长事务后面时，之后对这张表的读写会
# 全部跟着排队。
LOCKING = re.compile(
    r"\s*(?:ALTER TABLE(?: ONLY)?|LOCK TABLE|CREATE (?:UNIQUE )?INDEX (?!CONCURRENTLY)\S+ ON"
    r"|CREATE TRIGGER \S+ .*? ON) \"?(\w+)",
    re.I | re.S,
)
# 删索引的语句里没有表名：一律算改已有的表。
DROPPING = re.compile(r"\s*DROP INDEX (?!CONCURRENTLY)", re.I)
BOUND = re.compile(r"SET LOCAL lock_timeout = '([1-5])s'$")
CREATING = re.compile(r"\s*CREATE TABLE \"?(\w+)", re.I)
# 已发布、当时漏设的：改的是读写很少的小表。
UNBOUNDED = {"0215", "0216"}


def test_changing_a_table_in_use_never_waits_for_its_lock_forever(
    database_url: str, releases: dict[str, str]
) -> None:
    revisions: dict[str, list[str]] = {}
    current: list[str] = []

    def record(_: Any, __: Any, statement: str, parameters: Any, *___: Any) -> None:
        current.append(statement)
        if statement.startswith("UPDATE alembic_version"):
            found = re.search(r"SET version_num='(\w+)'", statement)
            assert found is not None, statement
            revisions[found[1]] = current.copy()
            current.clear()

    def committed(_: Any) -> None:
        current.append("COMMIT")

    with scratch_database(database_url, "locks", template=releases["0203"]) as url:
        event.listen(Engine, "before_cursor_execute", record)
        event.listen(Engine, "commit", committed)
        try:
            command.upgrade(alembic_config(url), "head")
        finally:
            event.remove(Engine, "before_cursor_execute", record)
            event.remove(Engine, "commit", committed)

    unbounded = set()
    for revision, statements in revisions.items():
        created: set[str] = set()
        bounded = False
        for statement in statements:
            if statement == "COMMIT":
                bounded = False  # 上限只管到提交为止，中途提交过就要重新设
            elif "lock_timeout" in statement:
                bounded = BOUND.match(statement) is not None
            elif match := CREATING.match(statement):
                created.add(match[1])
            elif not bounded and (
                DROPPING.match(statement)
                or ((match := LOCKING.match(statement)) and match[1] not in created)
            ):
                unbounded.add(revision)
    assert {"0204", "0229"} <= revisions.keys()
    assert unbounded == UNBOUNDED, (
        "改已有的表之前先 op.execute(\"SET LOCAL lock_timeout = '5s'\")："
        "拿不到锁就报错回滚、稍后重跑，不让这张表的读写跟着排队"
    )
