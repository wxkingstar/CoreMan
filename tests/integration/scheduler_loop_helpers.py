"""跑真的看护进程：先有另一台当着主，再轮到它；只让点名的几条循环转得快。"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, tzinfo
from typing import Any

import asyncpg
import pytest

from coreman.core.bus.notify import asyncpg_dsn
from coreman.core.config import get_settings
from coreman.runtime.scheduler import service
from coreman.runtime.scheduler.service import LOCK_SQL, SchedulerService

# 选主与心跳按构造参数里的节奏走，不归用例加速。
OWN_PACE = frozenset({"scheduler-leader", "scheduler-heartbeat"})
WAIT_SECONDS = 15.0


async def until(check: Callable[[], Awaitable[Any]], what: str) -> Any:
    """轮询到 `check` 给出真值为止，返回那个值。"""
    deadline = asyncio.get_running_loop().time() + WAIT_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        found = await check()
        if found:
            return found
        await asyncio.sleep(0.01)
    raise AssertionError(f"一直没等到：{what}")


class Scheduler:
    """一台跑着的看护进程，以及抢在它前面当着主的那条锁连接。"""

    def __init__(self, svc: SchedulerService, other: asyncpg.Connection, loops: list[str]) -> None:
        self.svc = svc
        self.rounds: Counter[str] = Counter()
        self._other = other
        self._loops = loops

    async def turns(self, count: int = 3) -> None:
        """点名的每条循环再各转完 `count` 轮（至少有一轮是整个在这次调用之后跑的）。"""
        goal = {name: self.rounds[name] + count for name in self._loops}

        async def done() -> bool:
            assert self.healthy(), "有循环自己退出了"
            return all(self.rounds[name] >= target for name, target in goal.items())

        await until(done, f"循环各转 {count} 轮，现在 {dict(self.rounds)}")

    async def lead(self) -> None:
        """原来的主退出，轮到它。"""
        await self._other.close()

        async def leading() -> bool:
            return self.svc.is_leader

        await until(leading, "接手当主")

    async def lose(self) -> None:
        """锁连接被库掐断，锁落到另一台手里。"""
        self._other = await asyncpg.connect(asyncpg_dsn(get_settings().database_url))
        held = self.svc._lock_conn
        assert held is not None
        # 先排上队再掐：锁一放开就归排队的那台，看护自己重连也抢不回来。
        queued = asyncio.create_task(
            self._other.execute(LOCK_SQL.replace("pg_try_advisory_lock", "pg_advisory_lock"))
        )
        watcher = await asyncpg.connect(asyncpg_dsn(get_settings().database_url))
        try:

            async def waiting() -> bool:
                return await watcher.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = $1 AND NOT granted)",
                    self._other.get_server_pid(),
                )

            await until(waiting, "另一台排上队")
            await watcher.execute("SELECT pg_terminate_backend($1)", held.get_server_pid())
            await asyncio.wait_for(queued, WAIT_SECONDS)
        finally:
            queued.cancel()
            await watcher.close()

        async def stepped_down() -> bool:
            return not self.svc.is_leader

        await until(stepped_down, "丢了锁就不再当主")

    async def close(self) -> None:
        if not self._other.is_closed():
            await self._other.close()

    def healthy(self) -> bool:
        return json.loads(self.svc._health_payload())["status"] == "ok"


@asynccontextmanager
async def standby(
    monkeypatch: pytest.MonkeyPatch,
    *loops: str,
    off: str | None = None,
    tick_seconds: float = 60,
) -> AsyncIterator[Scheduler]:
    """起一台还没当上主的看护进程；`loops` 是要转快的循环名（不带 `scheduler-` 前缀）。

    没点名的循环跑完头一轮（那时还不是主）就停在原地，不来搅和用例的数据。`off` 是按配置
    不该转的那条：真转起来了一样快，`turns` 不等它。`tick_seconds` 是当主时多久看一次锁还在不在。
    """
    other = await asyncpg.connect(asyncpg_dsn(get_settings().database_url))
    assert await other.fetchval(LOCK_SQL)
    svc = SchedulerService(port=0, tick_seconds=tick_seconds, leader_retry_seconds=0.02)
    names = [f"scheduler-{name}" for name in loops]
    running = Scheduler(svc, other, names)
    real_sleep = svc._sleep

    async def sleep(seconds: float) -> None:
        task = asyncio.current_task()
        name = task.get_name() if task else ""
        if name in OWN_PACE:
            await real_sleep(seconds)
        elif name in names or name == f"scheduler-{off}":
            running.rounds[name] += 1
            await real_sleep(0.01)
        else:
            await svc._stop.wait()

    monkeypatch.setattr(svc, "_sleep", sleep)
    runner = asyncio.create_task(svc.run())
    try:

        async def ready() -> bool:
            assert not runner.done(), "看护进程自己退出了"
            return svc.ready

        await until(ready, "看护进程就绪")
        yield running
        # 不管用例让哪一步出错，循环都得还在：退出了 /health 会报 503。
        assert running.healthy()
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(runner, 15)
        await running.close()


class Clock:
    """看护自己看的那两只表（墙上时间与事件循环时间），由用例拨；事件循环的计时照旧。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, start: datetime) -> None:
        self.elapsed = 0.0
        clock = self

        class Wall(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> datetime:
                return (start + timedelta(seconds=clock.elapsed)).astimezone(tz)

        monkeypatch.setattr(service, "datetime", Wall)
        monkeypatch.setattr(service, "asyncio", self)

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    def get_running_loop(self) -> Clock:
        return self

    def time(self) -> float:
        return self.elapsed

    def advance(self, seconds: float) -> None:
        self.elapsed += seconds
