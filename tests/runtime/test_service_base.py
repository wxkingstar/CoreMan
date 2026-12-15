import asyncio
import base64
import json
import os
import signal
from collections.abc import Callable, Coroutine
from typing import Any

import httpx
import pytest

from coreman.core.config import reset_settings_cache
from coreman.runtime.base import HEALTH_PORTS, Service


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@localhost:5432/x")
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://t")
    monkeypatch.setenv("MASTER_KEY", base64.b64encode(b"\x09" * 32).decode())
    monkeypatch.setenv("SESSION_SECRET", "s" * 32)
    reset_settings_cache()


class Probe(Service):
    def __init__(self) -> None:
        super().__init__("worker", port=0, heartbeat_seconds=0.05)
        self.started = False
        self.stopped = False

    async def on_start(self) -> None:
        self.started = True

    async def on_shutdown(self) -> None:
        self.stopped = True


async def _wait_port(svc: Service) -> int:
    for _ in range(100):
        if svc.bound_port:
            return svc.bound_port
        await asyncio.sleep(0.02)
    raise AssertionError("service did not bind")


async def test_health_and_graceful_stop() -> None:
    svc = Probe()
    task = asyncio.create_task(svc.run())
    port = await _wait_port(svc)
    async with httpx.AsyncClient() as c:
        r = await c.get(f"http://127.0.0.1:{port}/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok" and body["service"] == "worker"
        assert body["instance"].startswith("worker:")
        assert (await c.get(f"http://127.0.0.1:{port}/other")).status_code == 404
    assert svc.started
    svc.request_stop("test")
    await asyncio.wait_for(task, timeout=2)
    assert svc.stopped


async def test_sigterm_stops_service() -> None:
    svc = Probe()
    task = asyncio.create_task(svc.run())
    await _wait_port(svc)
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, timeout=2)
    assert svc.stopped


def test_ports_table() -> None:
    assert HEALTH_PORTS == {
        "gateway-wecom": 9101,
        "gateway-feishu": 9102,
        "worker": 9103,
        "scheduler": 9104,
    }


Loop = Callable[["Background"], Coroutine[Any, Any, None]]


class Background(Probe):
    """照各服务的写法：`on_start` 里登记后台协程，`on_shutdown` 里取消并等它们收尾。"""

    def __init__(self, loops: dict[str, Loop]) -> None:
        super().__init__()
        self.loops = loops
        self.bg: list[asyncio.Task[None]] = []

    async def on_start(self) -> None:
        self.bg = [self._spawn_background(name, loop(self)) for name, loop in self.loops.items()]

    async def on_shutdown(self) -> None:
        for job in self.bg:
            job.cancel()
        await asyncio.gather(*self.bg, return_exceptions=True)


async def _until_stopped(svc: Background) -> None:
    await svc._stop.wait()


async def _crash(svc: Background) -> None:
    raise RuntimeError("boom")


async def _return_early(svc: Background) -> None:
    return None


async def _health(svc: Service) -> httpx.Response:
    async with httpx.AsyncClient() as c:
        return await c.get(f"http://127.0.0.1:{svc.bound_port}/health")


async def _unhealthy(svc: Service) -> httpx.Response:
    for _ in range(100):
        r = await _health(svc)
        if r.status_code != 200:
            return r
        await asyncio.sleep(0.02)
    raise AssertionError("/health 一直是 200：后台协程退出没有被发现")


def _exit_logs(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    return [line for line in lines if line["event"] == "background_coroutine_exited"]


async def test_crashed_background_coroutine_is_logged_and_turns_health_503(
    capsys: pytest.CaptureFixture[str],
) -> None:
    svc = Background({"probe-crash": _crash, "probe-idle": _until_stopped})
    task = asyncio.create_task(svc.run())
    await _wait_port(svc)
    try:
        r = await _unhealthy(svc)
        assert r.status_code == 503
        body = r.json()
        assert body["status"] == "degraded"
        # 只列退出的那一条；还在跑的不列。原有字段照旧。
        assert body["background_exited"] == ["probe-crash"]
        assert body["service"] == "worker" and body["instance"] == svc.instance_id
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(task, timeout=2)
    (entry,) = _exit_logs(capsys)
    assert entry["level"] == "error" and entry["coroutine"] == "probe-crash"
    # 带调用栈：看得到是哪个函数、哪种异常。
    assert "Traceback" in entry["exception"] and "in _crash" in entry["exception"]
    assert "RuntimeError: boom" in entry["exception"]


async def test_background_coroutine_returning_before_stop_counts_as_unexpected_exit(
    capsys: pytest.CaptureFixture[str],
) -> None:
    svc = Background({"probe-return": _return_early})
    task = asyncio.create_task(svc.run())
    await _wait_port(svc)
    try:
        r = await _unhealthy(svc)
        assert r.status_code == 503
        assert r.json()["background_exited"] == ["probe-return"]
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(task, timeout=2)
    (entry,) = _exit_logs(capsys)
    assert entry["level"] == "error" and entry["coroutine"] == "probe-return"


async def test_health_body_is_unchanged_while_background_coroutines_run() -> None:
    svc = Background({"probe-idle": _until_stopped})
    task = asyncio.create_task(svc.run())
    await _wait_port(svc)
    try:
        await asyncio.sleep(0.05)
        r = await _health(svc)
        assert r.status_code == 200
        body = r.json()
        assert set(body) == {"status", "service", "instance", "uptime_s", "version"}
        assert body["status"] == "ok"
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(task, timeout=2)


async def test_background_coroutines_ending_during_stop_are_not_unexpected(
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def fail_on_stop(svc: Background) -> None:
        await svc._stop.wait()
        raise RuntimeError("late")

    async def forever(svc: Background) -> None:
        await asyncio.Event().wait()

    # 收到停止信号后：正常返回的、收尾时抛异常的、被 on_shutdown 取消的，都是正常收尾。
    svc = Background({"probe-return": _until_stopped, "probe-fail": fail_on_stop, "probe": forever})
    task = asyncio.create_task(svc.run())
    await _wait_port(svc)
    await asyncio.sleep(0.05)
    svc.request_stop("test")
    await asyncio.wait_for(task, timeout=2)
    assert all(job.done() for job in svc.bg)
    assert json.loads(svc._health_payload())["status"] == "ok"
    assert _exit_logs(capsys) == []


async def test_start_failure_closes_listener_and_removes_signal_handlers():
    class Broken(Probe):
        async def on_start(self):
            raise RuntimeError("startup failed")

    svc = Broken()
    with pytest.raises(RuntimeError, match="startup failed"):
        await svc.run()
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", svc.bound_port)
    assert not svc.stopped
