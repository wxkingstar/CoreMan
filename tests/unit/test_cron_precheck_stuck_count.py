"""定时任务预检：卡住的线程同时进出时计数不能错，否则名额只减不还，之后的预检全部被拒。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any

import pytest

from coreman.core.cron import precheck
from coreman.core.cron.precheck import PrecheckError, PrecheckResult, run_precheck_in_thread

# 另一条线程有没有被挡在外面：没挡住时它几毫秒就改完退出；挡住了就等满这么久再放行。
SQUEEZE_SECONDS = 0.2


class Counter(int):
    """数量刚读出、还没写回时，让 `meanwhile` 在这个空当里跑一次。"""

    meanwhile: Callable[[], None]

    def __new__(cls, value: int, meanwhile: Callable[[], None]) -> Counter:
        made = super().__new__(cls, value)
        made.meanwhile = meanwhile
        return made

    def _step(self, value: int) -> int:
        act, self.meanwhile = self.meanwhile, lambda: None
        act()
        return value

    def __add__(self, other: int) -> int:
        return self._step(int(self) + other)

    def __sub__(self, other: int) -> int:
        return self._step(int(self) - other)


class Stuck:
    """几段卡住不返回的预检，各自可以单独放开。"""

    def __init__(self, *names: str) -> None:
        self.gates = {name: threading.Event() for name in names}
        self.threads: dict[str, threading.Thread] = {}
        self.started = threading.Condition()

    def run(self, script: str, *_: Any, **__: Any) -> PrecheckResult:
        if gate := self.gates.get(script):
            with self.started:
                self.threads[script] = threading.current_thread()
                self.started.notify_all()
            gate.wait(10)
        return PrecheckResult(True, script)

    def thread(self, name: str) -> threading.Thread:
        with self.started:
            assert self.started.wait_for(lambda: name in self.threads, 10)
        return self.threads[name]

    def let_go(self, name: str) -> None:
        """放开一段，等它退出；被另一边挡着时不死等。"""
        thread = self.thread(name)
        self.gates[name].set()
        thread.join(SQUEEZE_SECONDS)


@pytest.fixture
def stuck(monkeypatch: pytest.MonkeyPatch) -> Any:
    made = Stuck("first", "second")
    monkeypatch.setattr(precheck, "run_precheck", made.run)
    monkeypatch.setattr(precheck, "ABANDON_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(precheck, "_abandoned_threads", 0)
    yield made
    for gate in made.gates.values():
        gate.set()
    for thread in made.threads.values():
        thread.join(10)


async def _give_up_on(name: str) -> None:
    with pytest.raises(PrecheckError, match="budget"):
        await run_precheck_in_thread(name, {}, 0.01)


async def _all_gone(stuck: Stuck, *names: str) -> None:
    for name in names:
        thread = await asyncio.to_thread(stuck.thread, name)
        await asyncio.to_thread(thread.join, 10)
        assert not thread.is_alive()


async def test_two_stuck_scripts_ending_together_both_give_back_their_place(
    stuck: Stuck, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(precheck, "MAX_ABANDONED_THREADS", 2)
    await _give_up_on("first")
    await _give_up_on("second")
    with pytest.raises(PrecheckError, match="capacity"):
        await run_precheck_in_thread("next", {})

    monkeypatch.setattr(precheck, "_abandoned_threads", Counter(2, lambda: stuck.let_go("second")))
    stuck.gates["first"].set()
    await _all_gone(stuck, "first", "second")

    assert precheck.abandoned_threads() == 0
    # 两个名额都空出来了：再卡住一段，下一段照样能跑。
    stuck.gates["third"] = threading.Event()
    await _give_up_on("third")
    assert (await run_precheck_in_thread("next", {})).prompt_appendix == "next"


async def test_a_script_ending_while_being_given_up_does_not_hold_a_place_forever(
    stuck: Stuck, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(precheck, "MAX_ABANDONED_THREADS", 1)
    monkeypatch.setattr(precheck, "_abandoned_threads", Counter(0, lambda: stuck.let_go("first")))
    await _give_up_on("first")
    await _all_gone(stuck, "first")
    assert precheck.abandoned_threads() == 0
    assert (await run_precheck_in_thread("next", {})).prompt_appendix == "next"


async def test_a_script_that_just_finished_takes_no_place_when_its_run_is_cancelled(
    stuck: Stuck,
) -> None:
    running = asyncio.create_task(run_precheck_in_thread("first", {}))
    thread = await asyncio.to_thread(stuck.thread, "first")
    # 事件循环停在这里等线程退出：结果已经算完、还没送到，这次运行就被取消了。
    stuck.gates["first"].set()
    thread.join(10)
    assert not thread.is_alive()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert precheck.abandoned_threads() == 0
