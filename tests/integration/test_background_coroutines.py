"""四个运行时进程的后台协程都经基类登记：意外退出让 `/health` 变 503 并点名；全部在跑时照旧。"""

import asyncio
import json
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.config import reset_settings_cache
from coreman.runtime.base import Service
from coreman.runtime.gateway_feishu.service import GatewayFeishuService
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from coreman.runtime.scheduler.service import SchedulerService
from coreman.runtime.worker.service import WorkerService

pytestmark = pytest.mark.usefixtures("runtime_settings")


class Fatal(BaseException):
    """循环体自己的 `except Exception` 接不住的错：用来让一条本来打不死的循环退出。"""


async def _health(svc: Service) -> tuple[int, dict[str, Any]]:
    async with httpx.AsyncClient() as c:
        r = await c.get(f"http://127.0.0.1:{svc.bound_port}/health")
    return r.status_code, r.json()


async def _started(svc: Any) -> asyncio.Task[None]:
    runner = asyncio.create_task(svc.run())
    for _ in range(200):
        if svc.ready and svc.bound_port:
            return runner
        await asyncio.sleep(0.05)
    raise AssertionError(f"{svc.name} 未就绪")


async def _exited(svc: Service) -> tuple[int, dict[str, Any]]:
    """等到 `/health` 不再是 200。"""
    for _ in range(200):
        status, body = await _health(svc)
        if status != 200:
            return status, body
        await asyncio.sleep(0.05)
    raise AssertionError(f"{svc.name} 的 /health 一直是 200：后台协程退出没有被发现")


def _scheduler() -> SchedulerService:
    return SchedulerService(port=0, tick_seconds=0.2, cleanup_seconds=0.5, leader_retry_seconds=0.2)


class _ClosedMidQuery:
    """咨询锁连接在两次往返之间断了：asyncpg 报的是 InterfaceError，不是 PostgresError。"""

    def is_closed(self) -> bool:
        return False

    async def fetchval(self, _sql: str) -> object:
        raise asyncpg.InterfaceError("cannot perform operation: connection is closed")

    async def close(self, timeout: float | None = None) -> None:  # noqa: ASYNC109
        return None


# ---- scheduler ----------------------------------------------------------


async def test_scheduler_stays_healthy_when_optional_loops_are_switched_off(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 通讯录同步关掉、规则备份没配：这两条循环不起作用，但不是意外退出。
    monkeypatch.setenv("CONTACT_SYNC_INTERVAL_HOURS", "0")
    monkeypatch.delenv("RULES_BACKUP_REPO", raising=False)
    monkeypatch.delenv("RULES_BACKUP_TOKEN", raising=False)
    reset_settings_cache()
    svc = _scheduler()
    runner = await _started(svc)
    try:
        for _ in range(100):
            if svc.is_leader:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
        status, body = await _health(svc)
        assert (status, body["status"]) == (200, "ok")
        assert "background_exited" not in body
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(runner, 10)
    # 正常停止：二十多条循环陆续结束，一条都不算意外退出。
    assert all(job.done() for job in svc._bg)
    assert json.loads(svc._health_payload())["status"] == "ok"


async def test_scheduler_leader_loop_dying_of_a_program_error_turns_health_503(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken() -> bool:
        raise TypeError("bug")

    svc = _scheduler()
    monkeypatch.setattr(svc, "_try_lock", broken)
    runner = await _started(svc)
    try:
        status, body = await _exited(svc)
        assert (status, body["status"]) == (503, "degraded")
        assert body["background_exited"] == ["scheduler-leader"]
        assert not svc.is_leader
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(runner, 10)


async def test_scheduler_retries_the_lock_when_the_connection_drops_mid_query(
    db_engine: AsyncEngine,
) -> None:
    svc = _scheduler()
    svc._lock_conn = _ClosedMidQuery()  # type: ignore[assignment]
    runner = await _started(svc)
    try:
        for _ in range(100):
            if svc.is_leader:
                break
            await asyncio.sleep(0.05)
        # 丢掉坏连接、重连、抢到锁；选主循环还在。
        assert svc.is_leader
        assert (await _health(svc))[0] == 200
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(runner, 10)


async def test_scheduler_keepalive_treats_a_closed_connection_as_a_lost_lock() -> None:
    svc = _scheduler()
    try:
        svc._lock_conn = _ClosedMidQuery()  # type: ignore[assignment]
        # 让出去重新竞争，而不是让异常把选主循环带走。
        assert await svc._lock_alive() is False
    finally:
        await svc._engine.dispose()


# ---- worker / 网关 --------------------------------------------------------


def _break_channel(svc: Any, channel: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """让消费这个通知通道的那条循环在下一次等待时出错退出，其余通道照常。"""
    wait = svc._listener.wait

    async def broken(name: str, timeout: float = 1.0) -> list[dict[str, Any]]:  # noqa: ASYNC109
        if name == channel:
            raise RuntimeError("boom")
        return await wait(name, timeout=timeout)  # type: ignore[no-any-return]

    monkeypatch.setattr(svc._listener, "wait", broken)


async def test_worker_loop_exit_turns_health_503(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = WorkerService(port=0, handlers={})
    _break_channel(svc, "config_changed", monkeypatch)
    runner = await _started(svc)
    try:
        status, body = await _exited(svc)
        assert (status, body["status"]) == (503, "degraded")
        assert body["background_exited"] == ["worker-config"]
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(runner, 10)


async def test_wecom_gateway_loop_exit_turns_health_503(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = GatewayWecomService(
        port=0, lease_interval=0.2, heartbeat_seconds=0.3, poll_interval=0.2, stop_grace_seconds=10
    )
    _break_channel(svc, "config_changed", monkeypatch)
    runner = await _started(svc)
    try:
        status, body = await _exited(svc)
        assert (status, body["status"]) == (503, "degraded")
        assert body["background_exited"] == ["gateway-config"]
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(runner, 10)


async def test_feishu_gateway_loop_exit_turns_health_503(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken() -> None:
        raise Fatal

    svc = GatewayFeishuService(port=0, interval=30)
    monkeypatch.setattr(svc, "reconcile", broken)
    runner = await _started(svc)
    try:
        status, body = await _exited(svc)
        assert (status, body["status"]) == (503, "degraded")
        assert body["background_exited"] == ["gateway-reconcile"]
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(runner, 10)
