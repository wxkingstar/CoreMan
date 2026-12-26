"""worker 进程启动时登记的处理器：会入队的每一种任务都有人处理，而且登记在自己的名下。

漏登记的类型认领之后只会记 `unknown_kind` 失败，用户那边没有下文。
"""

from __future__ import annotations

import runpy
from typing import Any

import pytest

from coreman.core.assistants.kinds import COMPILE_KIND, PLATFORM_TURN_KINDS
from coreman.core.db.models import TASK_KINDS
from coreman.runtime.worker import service
from tests.unit.test_assistant_platform_turn_ledger import (
    ENTRY,
    _keyword,
    _module,
    _new_tasks,
    _value,
)

# 已不再入队，也有意没有处理器（见 `kinds.COMPILE_KIND` 的说明）。
RETIRED = {COMPILE_KIND}


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """照 `python -m coreman.runtime.worker` 执行入口，只把服务主循环换掉，取它登记的处理器。"""
    found: dict[str, Any] = {}

    class Service:
        def __init__(self, *, handlers: dict[str, Any]) -> None:
            found.update(handlers)

        async def run(self) -> None:
            return None

    monkeypatch.setattr(service, "WorkerService", Service)
    runpy.run_module("coreman.runtime.worker", run_name="__main__")
    return found


def _enqueued_kinds() -> set[str]:
    """代码里每一处 `NewTask(kind=…)` 的取值，加上经唯一入口入队的平台来源类型。"""
    kinds = {
        str(_value(_module(relative), _keyword(node, "kind"), inside))
        for relative, node, inside in _new_tasks()
        if relative != ENTRY
    }
    return kinds | set(PLATFORM_TURN_KINDS)


def test_every_kind_that_can_be_enqueued_has_a_handler(registered: dict[str, Any]) -> None:
    expected = (set(TASK_KINDS) | _enqueued_kinds()) - RETIRED
    assert {"chat", "credential_resume", "member_write_execute"} <= expected
    assert sorted(expected - set(registered)) == []


def test_each_handler_is_registered_under_its_own_kind(registered: dict[str, Any]) -> None:
    assert {kind: handler.kind for kind, handler in registered.items()} == {
        kind: kind for kind in registered
    }
