"""数据库短暂不可用（重启、主备切换、网络抖动）时的判别与等待；两个事务互相等（死锁）时的重跑。

设计目标：库连续不可用不超过 `DESIGN_SECONDS`，已经在读流的对话回合照常做完。为此 worker 在
读流与读流期间的写库处等库恢复，最多 `WAIT_SECONDS`；节点发帧重试、消费者租约、控制租约、
看护的失联判定都按这个时限往后放（各自的常量旁有说明）。超过时限的照常失败，并记上
`ERROR_CODE`。

只有「整个事务可以重跑」的操作才能交给 `retry`：一个短事务、写的是全量快照或带去重键。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterator
from types import TracebackType

import asyncpg
from sqlalchemy import exc as sa_exc

from coreman.core.logging import get_logger

log = get_logger(__name__)

# 库连续不可用这么久以内，在途的对话回合不受影响。
DESIGN_SECONDS = 60
# worker 每一处等库恢复的上限：设计目标加上心跳、续期、退避的间隔。
WAIT_SECONDS = 90.0
# 收尾（终态、对话记录、终稿或给用户的说明）的每一处写库最多等这么久：活已经干完，结果只在内存
# 里，值得多等；这期间任务仍在本进程里心跳，不会被看护当成失联收走。
FAIL_RECORD_SECONDS = 300.0
ERROR_CODE = "database_unavailable"
# 两个事务互相等、被数据库挑中退出的那个：另一个已经走完，重跑一遍就行，最多这么多遍。
DEADLOCK_CODE = "database_deadlock"
DEADLOCK_TRIES = 3
# 接口因库不可用回 503 时带的标记头：节点据此知道平台在、只是库暂时不可用（见 runtime_daemon）。
UNAVAILABLE_HEADER = "X-CoreMan-Unavailable"
UNAVAILABLE_VALUE = "database"
RETRY_AFTER_SECONDS = 1
_FIRST_DELAY, _MAX_DELAY = 0.5, 2.0

# 服务端报的连接类错误：08 类连接异常、57P01/57P02 管理员或崩溃关机、57P03 正在启停、
# 53300 连接数满（重启后所有进程同时重连时常见）。
_SERVER_ERRORS = (
    asyncpg.PostgresConnectionError,
    asyncpg.AdminShutdownError,
    asyncpg.CrashShutdownError,
    asyncpg.CannotConnectNowError,
    asyncpg.TooManyConnectionsError,
)
# 事务中途断开、断开的那个异常被里层（保存点）吞掉之后，同一事务再往下用时 SQLAlchemy 报的代号。
_LOST_IN_TRANSACTION = "8s2b"
_DRIVER_DIRS = ("/asyncpg/", "/sqlalchemy/")


def unavailable(exc: BaseException) -> bool:
    """这个异常（或它的成因链上的某一环）是不是「库暂时连不上」。

    沿 `orig`（SQLAlchemy 包装的驱动异常）与 `__cause__`（`raise ... from`）往下找。`OSError` 与
    `TimeoutError`（建连被拒、建连或语句超时）只认从驱动里抛出来的，别处的网络错误不算。
    """
    return any(_connection_error(each) for each in _causes(exc))


def deadlocked(exc: BaseException) -> bool:
    """这个异常是不是「和别的事务互相等，被数据库挑中退出」（40P01）。"""
    return any(isinstance(each, asyncpg.DeadlockDetectedError) for each in _causes(exc))


def _causes(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = getattr(current, "orig", None) or current.__cause__


def _connection_error(exc: BaseException) -> bool:
    if isinstance(exc, sa_exc.DBAPIError) and exc.connection_invalidated:
        return True
    if isinstance(exc, (sa_exc.DisconnectionError, sa_exc.TimeoutError, *_SERVER_ERRORS)):
        # sa_exc.TimeoutError 是连接池借不到连接（都卡在建连上）。
        return True
    if isinstance(exc, sa_exc.PendingRollbackError) and exc.code == _LOST_IN_TRANSACTION:
        return True
    if isinstance(exc, asyncpg.InterfaceError) and "connection is closed" in str(exc):
        return True
    return isinstance(exc, OSError | TimeoutError) and _raised_in_driver(exc.__traceback__)


def _raised_in_driver(tb: TracebackType | None) -> bool:
    while tb is not None:
        if any(part in tb.tb_frame.f_code.co_filename for part in _DRIVER_DIRS):
            return True
        tb = tb.tb_next
    return False


async def retry[T](op: Callable[[], Awaitable[T]], *, what: str, wait: float = WAIT_SECONDS) -> T:
    """跑 `op`；库暂时连不上时退避重跑，直到成功或从第一次失败起过了 `wait` 秒（再抛出）。

    `op` 每次都要自己开会话、自己提交，失败时整个事务回滚，重跑才安全。别的异常原样抛出。
    """
    started: float | None = None
    delay = _FIRST_DELAY
    while True:
        try:
            result = await op()
        except Exception as exc:
            if not unavailable(exc):
                raise
            now = time.monotonic()
            if started is None:
                started = now
                log.warning("db_unavailable_waiting", what=what, error=type(exc).__name__)
            if now - started >= wait:
                log.warning("db_unavailable_gave_up", what=what, waited=round(now - started, 1))
                raise
            await asyncio.sleep(min(delay, wait - (now - started)))
            delay = min(delay * 2, _MAX_DELAY)
            continue
        if started is not None:
            log.info("db_available_again", what=what, waited=round(time.monotonic() - started, 1))
        return result


async def retry_deadlock[T](op: Callable[[], Awaitable[T]], *, what: str) -> T:
    """跑 `op`；撞上死锁就重跑，一共最多 `DEADLOCK_TRIES` 遍。对 `op` 的要求同 `retry`。"""
    for left in reversed(range(DEADLOCK_TRIES)):
        try:
            return await op()
        except Exception as exc:
            if not left or not deadlocked(exc):
                raise
            log.warning("db_deadlock_retry", what=what, left=left)
    raise AssertionError("unreachable")


async def settle[T](op: Callable[[], Awaitable[T]], *, what: str) -> T:
    """一轮收尾时的写库：库暂时连不上就等它恢复（最多 `FAIL_RECORD_SECONDS`），撞上死锁就重跑。

    对 `op` 的要求同 `retry`。提交时断开分不清写没写进去，`op` 重跑时要认得出自己已经写过。
    """
    return await retry_deadlock(lambda: retry(op, what=what, wait=FAIL_RECORD_SECONDS), what=what)
