"""任务平台的几个循环各跑各的：一步慢了、出错了不拖住别的，停机时都停得下来。"""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any

import pytest

from coreman.core.work_tasks import (
    aftercare,
    attachments,
    due,
    expiry,
    github_hooks,
    ledger,
    nobody,
    nudges,
    patrol,
    pr_watch,
    reach,
    review_pass,
    sources,
    stalled,
    takeover,
    unanswered,
    waiting_digest,
    wakeups,
    watch,
)
from coreman.runtime.scheduler import service as scheduler
from coreman.runtime.scheduler.service import SchedulerService

pytestmark = pytest.mark.usefixtures("runtime_settings", "db_engine")

STEPS = [
    (ledger, "sync"),
    (due, "tick"),
    (due, "remind_asks"),
    (review_pass, "tick"),
    (aftercare, "tick"),
    (unanswered, "tick"),
    (reach, "tick"),
    (patrol, "tick"),
    (watch, "tick"),
    (nudges, "pending_tick"),
    (waiting_digest, "tick"),
    (stalled, "tick"),
    (takeover, "tick"),
    (pr_watch, "tick"),
    (attachments, "sweep"),
    (nobody, "tick"),
    (sources, "tick"),
    (github_hooks, "tick"),
    (wakeups, "tick"),
    (expiry, "tick"),
]


def _name(module: Any, step: str) -> str:
    return f"{module.__name__.rpartition('.')[2]}.{step}"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """每一步都换成只记次数的。"""
    seen: Counter[str] = Counter()

    def fake(name: str) -> Any:
        async def step(*args: Any, **kwargs: Any) -> int:
            seen[name] += 1
            return 0

        return step

    for module, step in STEPS:
        monkeypatch.setattr(module, step, fake(_name(module, step)))
    return seen


async def _running(svc: SchedulerService) -> asyncio.Task[None]:
    return asyncio.create_task(svc.run())


class Log:
    """只记任务平台那几条。进程启动时会重配日志，抓不到，直接换掉它的 logger。"""

    def __init__(self) -> None:
        self.lines: list[dict[str, Any]] = []

    def __getattr__(self, level: str) -> Any:
        def write(event: str, **fields: Any) -> None:
            if event.startswith("work_task"):
                self.lines.append({"event": event, **fields})

        return write


async def _until(what: Any) -> None:
    for _ in range(200):
        if what():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("一直没等到")


def _svc() -> SchedulerService:
    return SchedulerService(port=0, tick_seconds=0.2, cleanup_seconds=5, leader_retry_seconds=0.2)


async def test_a_stuck_step_does_not_hold_up_the_other_loops(
    calls: Counter[str], monkeypatch: pytest.MonkeyPatch
):
    """读群消息卡住、巡检卡住：GitHub 事件和到点叫醒照样一轮一轮跑；停机时都停得下来。"""
    monkeypatch.setattr(scheduler, "WORK_TASKS_SECONDS", 0.05)
    monkeypatch.setattr(scheduler, "WORK_TASK_WAKE_SECONDS", 0.05)
    entered: list[int] = []

    async def stuck(*args: Any, **kwargs: Any) -> int:
        entered.append(1)
        await asyncio.Event().wait()
        return 0

    monkeypatch.setattr(sources, "tick", stuck)
    monkeypatch.setattr(patrol, "tick", stuck)
    svc = _svc()
    runner = await _running(svc)
    try:
        await _until(lambda: len(entered) == 2)
        calls.clear()
        await _until(lambda: calls["github_hooks.tick"] >= 3 and calls["wakeups.tick"] >= 3)
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(runner, 10)
    assert all(job.done() for job in svc._bg)


async def test_a_failing_step_is_logged_and_the_rest_still_run(
    calls: Counter[str], monkeypatch: pytest.MonkeyPatch
):
    async def broken(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("bug")

    monkeypatch.setattr(scheduler, "WORK_TASKS_SECONDS", 0.05)
    monkeypatch.setattr(scheduler, "WORK_TASK_WAKE_SECONDS", 0.05)
    monkeypatch.setattr(ledger, "sync", broken)
    monkeypatch.setattr(patrol, "tick", broken)
    svc = _svc()
    logs = Log()
    monkeypatch.setattr(svc, "_log", logs)
    runner = await _running(svc)
    try:
        await _until(lambda: len(calls) == len(STEPS) - 2)
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(runner, 10)
    failed = {log["step"] for log in logs.lines if log["event"] == "work_task_step_failed"}
    assert failed == {"ledger", "patrol"}


async def test_only_slow_steps_are_logged(calls: Counter[str], monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(scheduler, "WORK_TASK_WAKE_SECONDS", 0.05)
    monkeypatch.setattr(scheduler, "WORK_TASKS_SECONDS", 0.05)
    monkeypatch.setattr(scheduler, "WORK_TASK_SLOW_SECONDS", 0.3)

    async def slow(*args: Any, **kwargs: Any) -> int:
        await asyncio.sleep(0.4)
        return 0

    monkeypatch.setattr(due, "tick", slow)
    svc = _svc()
    logs = Log()
    monkeypatch.setattr(svc, "_log", logs)
    runner = await _running(svc)
    try:
        await _until(lambda: calls["attachments.sweep"] and calls["github_hooks.tick"] >= 5)
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(runner, 10)
    assert {(log["event"], log.get("step")) for log in logs.lines} == {
        ("work_task_step_slow", "due")
    }
    assert logs.lines[0]["seconds"] >= 0.4


async def test_a_standby_scheduler_touches_nothing(
    calls: Counter[str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(scheduler, "WORK_TASK_WAKE_SECONDS", 0.05)
    svc = _svc()

    async def taken() -> bool:
        return False

    monkeypatch.setattr(svc, "_try_lock", taken)
    runner = await _running(svc)
    try:
        await _until(lambda: svc.ready)
        await asyncio.sleep(0.3)
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(runner, 10)
    assert not calls


async def test_every_real_step_runs(monkeypatch: pytest.MonkeyPatch):
    """不换掉任何一步，空库上各跑一轮：参数对得上、都不出错。"""
    monkeypatch.setattr(scheduler, "WORK_TASKS_SECONDS", 0.05)
    monkeypatch.setattr(scheduler, "WORK_TASK_WAKE_SECONDS", 0.05)
    svc = _svc()
    logs = Log()
    monkeypatch.setattr(svc, "_log", logs)
    ran: set[str] = set()
    real = svc._work_task_step

    async def step(name: str, run: Any) -> None:
        await real(name, run)
        ran.add(name)

    monkeypatch.setattr(svc, "_work_task_step", step)
    runner = await _running(svc)
    try:
        await _until(lambda: len(ran) == len(STEPS))
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(runner, 10)
    assert [log for log in logs.lines if log["event"] == "work_task_step_failed"] == []
