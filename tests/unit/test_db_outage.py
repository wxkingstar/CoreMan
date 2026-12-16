"""库短暂不可用的判别与等待（`coreman.core.db.outage`）。经真实连接掐断的用例见
tests/integration/test_db_outage.py。"""

from __future__ import annotations

import asyncpg
import pytest
from sqlalchemy import exc as sa_exc
from structlog.testing import capture_logs

from coreman.core.db import outage


def _raised_at(filename: str, error: BaseException) -> BaseException:
    """在名为 `filename` 的「模块」里抛出 `error`，返回带调用栈的异常。"""
    try:
        exec(compile("raise error", filename, "exec"), {"error": error})  # noqa: S102
    except BaseException as exc:  # noqa: BLE001
        return exc
    raise AssertionError("unreachable")


def _invalidated() -> sa_exc.DBAPIError:
    return sa_exc.DBAPIError("SELECT 1", None, ConnectionResetError(), connection_invalidated=True)


@pytest.mark.parametrize(
    "error",
    [
        _invalidated(),
        sa_exc.DisconnectionError("gone"),
        sa_exc.TimeoutError("QueuePool limit reached"),
        asyncpg.CannotConnectNowError("the database system is starting up"),
        asyncpg.AdminShutdownError("terminating connection due to administrator command"),
        asyncpg.TooManyConnectionsError("sorry, too many clients already"),
        asyncpg.InterfaceError("cannot call Connection.fetch(): connection is closed"),
        _raised_at("/venv/site-packages/asyncpg/connect_utils.py", ConnectionRefusedError()),
        _raised_at("/venv/site-packages/sqlalchemy/pool/base.py", TimeoutError()),
    ],
    ids=lambda error: type(error).__name__,
)
def test_connection_failures_count_as_unavailable(error: BaseException) -> None:
    assert outage.unavailable(error)


def test_a_wrapped_connection_failure_is_found_through_the_cause_chain() -> None:
    try:
        try:
            raise asyncpg.CannotConnectNowError("starting up")
        except asyncpg.CannotConnectNowError as inner:
            raise RuntimeError("could not save") from inner
    except RuntimeError as outer:
        assert outage.unavailable(outer)


@pytest.mark.parametrize(
    "error",
    [
        sa_exc.DBAPIError("SELECT 1", None, ValueError("syntax"), connection_invalidated=False),
        sa_exc.IntegrityError("INSERT", None, ValueError("duplicate key")),
        asyncpg.InterfaceError("cannot perform operation: another operation is in progress"),
        # 别处（例如调用业务系统）的网络错误不算库不可用。
        _raised_at("/app/coreman/core/systems/client.py", ConnectionRefusedError()),
        _raised_at("/app/coreman/core/relay/client.py", TimeoutError()),
        RuntimeError("boom"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_other_errors_are_not_unavailable(error: BaseException) -> None:
    assert not outage.unavailable(error)


@pytest.fixture
def fast_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outage, "_FIRST_DELAY", 0.01)
    monkeypatch.setattr(outage, "_MAX_DELAY", 0.01)


async def test_retry_waits_for_the_database_to_come_back(fast_backoff: None) -> None:
    calls = 0

    async def op() -> str:
        nonlocal calls
        calls += 1
        if calls < 4:
            raise _invalidated()
        return "done"

    with capture_logs() as logs:
        assert await outage.retry(op, what="probe", wait=5) == "done"
    assert calls == 4
    events = [(entry["event"], entry.get("what")) for entry in logs]
    assert events == [("db_unavailable_waiting", "probe"), ("db_available_again", "probe")]


async def test_retry_gives_up_after_the_wait_and_raises_the_last_error(fast_backoff: None) -> None:
    calls = 0

    async def op() -> None:
        nonlocal calls
        calls += 1
        raise _invalidated()

    with capture_logs() as logs, pytest.raises(sa_exc.DBAPIError):
        await outage.retry(op, what="probe", wait=0.05)
    assert calls > 1
    events = [entry["event"] for entry in logs]
    assert events == ["db_unavailable_waiting", "db_unavailable_gave_up"]


async def test_retry_does_not_repeat_other_errors(fast_backoff: None) -> None:
    calls = 0

    async def op() -> None:
        nonlocal calls
        calls += 1
        raise sa_exc.IntegrityError("INSERT", None, ValueError("duplicate key"))

    with pytest.raises(sa_exc.IntegrityError):
        await outage.retry(op, what="probe")
    assert calls == 1
