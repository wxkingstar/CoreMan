"""迁移用例的临时库与造数：每个库用完就删，不动共用的测试库。"""

from __future__ import annotations

import re
import uuid
from collections.abc import Collection, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, Engine, bindparam, create_engine, make_url, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

NOW = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def sync_engine(url: str) -> Engine:
    # NullPool：连接用完就断，库随时可以拿去当模板或删掉。
    return create_engine(make_url(url).set(drivername="postgresql+psycopg"), poolclass=NullPool)


@contextmanager
def scratch_database(url: str, suffix: str, *, template: str | None = None) -> Iterator[str]:
    """在 url 所在的服务器上新建一个库，返回它的 URL；template 给出另一个库的 URL 时照它复制。

    库名带上当前测试库的名字：xdist 各 worker 的测试库不同名，临时库也就不会撞。
    """
    base = make_url(url)
    name = f"{base.database}_{suffix}"
    source = make_url(template).database if template else "template0"
    admin = create_engine(
        base.set(drivername="postgresql+psycopg"),
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
    )
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE "{source}"'))
    try:
        yield base.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def query(url: str, sql: str, **params: Any) -> list[tuple[Any, ...]]:
    with sync_engine(url).connect() as conn:
        return [tuple(row) for row in conn.execute(text(sql), params)]


COLUMNS = text(
    "SELECT a.attname AS name, format_type(a.atttypid, NULL) AS type,"
    " a.attnotnull AS not_null, a.atthasdef OR a.attidentity <> '' AS has_default,"
    " f.relname AS parent, f.key AS parent_key, c.def AS choices"
    " FROM pg_attribute a"
    " LEFT JOIN LATERAL (SELECT p.relname, r.attname AS key FROM pg_constraint k"
    "  JOIN pg_class p ON p.oid = k.confrelid"
    "  JOIN pg_attribute r ON r.attrelid = k.confrelid AND r.attnum = k.confkey[1]"
    "  WHERE k.conrelid = a.attrelid AND k.contype = 'f' AND k.conkey = ARRAY[a.attnum]"
    "  LIMIT 1) f ON true"
    " LEFT JOIN LATERAL (SELECT pg_get_constraintdef(k.oid) AS def FROM pg_constraint k"
    "  WHERE k.conrelid = a.attrelid AND k.contype = 'c' AND k.conkey = ARRAY[a.attnum]"
    "  AND pg_get_constraintdef(k.oid) LIKE '%= ANY (ARRAY[%' LIMIT 1) c ON true"
    " WHERE a.attrelid = to_regclass(:table) AND a.attnum > 0 AND NOT a.attisdropped"
    " ORDER BY a.attnum"
)
TABLES = (
    "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
    " AND relname <> 'alembic_version' ORDER BY relname"
)
# 没有外键、但存的确实是那张表主键的列。
SOFT_PARENTS = {"bot_id": "bots", "user_id": "users", "task_id": "tasks"}


class Rows:
    """按库里当前的表结构造行，新旧版本的库都能用。

    用例只写它关心的列；其余必填列按类型补一个值，有取值清单的取清单第一个，必填的外键没给就用
    那张父表最近造的一行，一行都没有就先造一行。
    """

    def __init__(self, conn: Connection) -> None:
        self.conn = conn
        self.made: dict[str, dict[str, Any]] = {}
        self.count = 0
        self._columns: dict[str, dict[str, Any]] = {}

    def columns(self, table: str) -> dict[str, Any]:
        if table not in self._columns:
            found = self.conn.execute(COLUMNS, {"table": table})
            self._columns[table] = {column.name: column for column in found}
        return self._columns[table]

    def tables(self) -> list[str]:
        return list(self.conn.scalars(text(TABLES)))

    def choices(self, table: str) -> dict[str, list[str]]:
        """这张表每个带取值清单的列允许哪些值。"""
        return {
            name: re.findall(r"'([^']*)'::text", column.choices)
            for name, column in self.columns(table).items()
            if column.choices
        }

    def last(self, table: str, key: str = "id") -> Any:
        return (self.made.get(table) or self.add(table))[key]

    def _value(self, table: str, column: Any) -> Any:
        if column.parent:
            return self.last(column.parent, column.parent_key)
        if column.choices:
            return self.choices(table)[column.name][0]
        kind = column.type
        if kind in ("uuid", "bigint") and (parent := SOFT_PARENTS.get(column.name)):
            return self.last(parent)
        if kind.endswith("[]"):
            return []
        if kind.startswith("timestamp"):
            return NOW
        fixed: dict[str, Any] = {
            "uuid": uuid.uuid4(),
            "jsonb": {},
            "boolean": False,
            "date": NOW.date(),
            "bytea": b"x",
            "inet": "192.0.2.1",
        }
        if kind in fixed:
            return fixed[kind]
        if kind in ("numeric", "double precision"):
            return self.count % 100
        if kind in ("integer", "bigint", "smallint"):
            return self.count
        return f"{column.name}_{self.count}"

    def _complete(self, table: str, values: dict[str, Any], *, full: bool = False) -> None:
        """跨列的约束：给了这个值就必须同时有（或没有）另一列。"""
        put = values.setdefault
        if table == "outbox" and values.get("kind") != "notify":
            put("bot_id", self.last("bots"))
        elif table == "announcements":
            scope = values.get("scope", "global")
            if full or scope == "relay":
                put("relay_server_id", self.last("relay_servers") if scope == "relay" else None)
            if full or scope == "bot":
                put("bot_id", self.last("bots") if scope == "bot" else None)
        elif table == "relay_servers":
            put("runtime_node_id", self.last("runtime_nodes"))
        elif table == "cron_jobs" and values.get("schedule_kind") == "once":
            put("run_at", NOW)
        elif table == "api_tasks" and values.get("client_key") is None:
            put("token_id", self.last("personal_access_tokens"))
            put("client_key", None)
        elif table == "assistant_releases" and values.get("skill_id") is None:
            put("system_key", self.last("systems", "key"))
            put("skill_id", None)
        elif table == "bots" and values.get("kind") == "assistant":
            put("platform", "feishu")
            put("owner_id", self.last("users"))
            put("platform_app_id", self.last("platform_apps"))
        elif table == "bots" and full:
            for name in ("owner_id", "platform_app_id", "assistant_state"):
                if name in self.columns(table):
                    put(name, None)
        elif table == "work_tasks" and full and "assignee_user_id" in self.columns(table):
            put("assignee_user_id", None)
        elif table == "jwt_keys" and full:
            put("is_active", False)

    def add(self, table: str, **values: Any) -> dict[str, Any]:
        self.count += 1
        columns = self.columns(table)
        assert columns.keys() >= values.keys(), f"{table} 没有 {values.keys() - columns.keys()}"
        self._complete(table, values)
        for name, column in columns.items():
            if column.not_null and not column.has_default and name not in values:
                values[name] = self._value(table, column)
        names = ", ".join(f'"{name}"' for name in values)
        params = ", ".join(f":{name}" for name in values)
        body = f"({names}) VALUES ({params})" if values else "DEFAULT VALUES"
        sql = text(f'INSERT INTO "{table}" {body} RETURNING *').bindparams(
            *(
                bindparam(name, type_=JSONB(none_as_null=True))
                for name in values
                if columns[name].type == "jsonb"
            )
        )
        self.made[table] = dict(self.conn.execute(sql, values).mappings().one())
        return self.made[table]

    def add_full(self, table: str, **values: Any) -> dict[str, Any]:
        """可空列也都填上（含可空外键）。"""
        self._complete(table, values, full=True)
        for name, column in self.columns(table).items():
            if not column.not_null and name not in values:
                values[name] = self._value(table, column)
        return self.add(table, **values)

    def populate(self, *, skip: Collection[str] = (), repeats: bool = False) -> None:
        """每张表都放上数据：一行只填必填列、一行全填，带取值清单的列再每个取值各一行。

        每行都用自己新造的父行，一对一的表和部分唯一索引才不会互相撞；skip 里的取值不造。
        repeats 再试着在同一批父行下多放一行、原样重复一行，这个版本不许的就跳过：真实的库里会有
        这样的行，之后的迁移新加唯一约束时会撞上。
        """
        for table in self.tables():
            self.made.clear()
            first = self.add(table)
            generated = {name for name, c in self.columns(table).items() if c.has_default}
            twin = {name: value for name, value in first.items() if name not in generated}
            for again in ({}, twin) if repeats else ():
                with suppress(IntegrityError), self.conn.begin_nested():
                    self.add(table, **again)
                    # 推迟到提交才查的约束也要当场查，否则整批造数在提交时失败。
                    self.conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
            self.made.clear()
            self.add_full(table)
            for column, allowed in self.choices(table).items():
                for value in allowed:
                    if value not in skip:
                        self.made.clear()
                        self.add(table, **{column: value})
        self.made.clear()
