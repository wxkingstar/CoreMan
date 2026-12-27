"""迁移容器执行 `alembic upgrade head` 时，库地址只来自环境变量 DATABASE_URL。"""

import io

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from tests.conftest import ROOT

# 代替 alembic.ini 里写的默认库：连不上，没读到环境变量时不会误连开发机上的库。
UNREACHABLE = "postgresql+asyncpg://nobody@127.0.0.1:1/nothing"


def test_migrations_run_on_the_database_named_by_the_environment(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", migrated_database)
    output = io.StringIO()
    cfg = Config(str(ROOT / "alembic.ini"), stdout=output)
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", UNREACHABLE)
    try:
        command.upgrade(cfg, "head")
        command.current(cfg)
    except OSError as exc:
        pytest.fail(f"没有连环境变量给的库：{exc}")
    # 那个库里记着最新的迁移号，说明读写的确实是它。
    head = ScriptDirectory.from_config(cfg).get_current_head()
    assert output.getvalue().split() == [head, "(head)"]
