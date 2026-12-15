"""TEST_DATABASE_URL 的库名检查：测试会清空它指向的库，库名不像测试库就不能跑。

只看库名，不连数据库。
"""

from __future__ import annotations

import pytest

from tests import conftest


def url_for(database: str) -> str:
    return f"postgresql+asyncpg://coreman:coreman@127.0.0.1:5432/{database}"


@pytest.mark.parametrize(
    "database",
    ["coreman_test", "coreman_dev", "coreman_dev_gw0", "test", "coreman-test", "dev"],
)
def test_database_named_like_a_test_database_is_allowed(database: str) -> None:
    conftest.require_test_database(url_for(database))


@pytest.mark.parametrize(
    "database",
    ["coreman", "postgres", "coreman_prod", "devices", "latest", "coreman_testing"],
)
def test_database_not_named_like_a_test_database_is_refused(database: str) -> None:
    with pytest.raises(pytest.UsageError) as excinfo:
        conftest.require_test_database(url_for(database))
    message = str(excinfo.value)
    assert repr(database) in message
    # 要说清怎么办：换成名字里带 test 或 dev 的库
    assert "test" in message and "dev" in message


def test_only_the_database_name_counts_not_the_rest_of_the_url() -> None:
    """账号、密码、主机名里有 test / dev 不算数。"""
    url = "postgresql+asyncpg://test:dev@test-dev.example.com:5432/coreman?application_name=test"
    with pytest.raises(pytest.UsageError):
        conftest.require_test_database(url)


def test_url_without_a_database_name_is_refused() -> None:
    with pytest.raises(pytest.UsageError):
        conftest.require_test_database("postgresql+asyncpg://coreman:coreman@127.0.0.1:5432")


def test_refusal_names_only_the_database_not_the_credentials() -> None:
    url = "postgresql+asyncpg://owner-account:s3cret-passw0rd@db.example.com:6543/coreman"
    with pytest.raises(pytest.UsageError) as excinfo:
        conftest.require_test_database(url)
    message = str(excinfo.value)
    assert "'coreman'" in message
    for leaked in ("s3cret-passw0rd", "owner-account", "db.example.com", "6543", url):
        assert leaked not in message


def test_session_is_refused_at_startup_before_any_fixture_touches_the_database(
    pytestconfig: pytest.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pytest_configure 就拦：这时还没有夹具建库、清库，并行的 worker 也还没启动。"""
    monkeypatch.setenv("TEST_DATABASE_URL", url_for("coreman"))
    with pytest.raises(pytest.UsageError):
        conftest.pytest_configure(pytestconfig)


def test_session_starts_when_the_database_is_a_test_database_or_unset(
    pytestconfig: pytest.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_DATABASE_URL", url_for("coreman_test"))
    conftest.pytest_configure(pytestconfig)
    monkeypatch.delenv("TEST_DATABASE_URL")
    conftest.pytest_configure(pytestconfig)
