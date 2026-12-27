"""驱动回传的每种事件，平台的解析器都取得到里面的内容。

样例由 Go 那边的用例核对，和驱动真正发出来的一致：对话流的在 pkg/openai/testdata/stream_events.json
（stream_events_test.go），后台任务的在 cmd/relay-claude/testdata/background_frames.json
（background_frames_test.go）。平台取不到一个字段只当没有、不报错：缓存用量会全算成普通输入，
图片会被丢掉。
"""

import json
from pathlib import Path
from typing import Any

import pytest

from coreman.core.relay.sse import (
    ActualModelEvent,
    BackgroundEndEvent,
    BackgroundEvent,
    BackgroundTasksEvent,
    FinishEvent,
    ImageDelta,
    LiveJoinedEvent,
    PlanUpdate,
    RateLimitEvent,
    RelayErrorEvent,
    SseParser,
    TextDelta,
    ThinkingDelta,
    ToolUseStart,
    TurnEndEvent,
    UsageEvent,
)

DRIVERS = Path(__file__).parents[2] / "runtime_daemon/drivers"
STREAM = json.loads((DRIVERS / "pkg/openai/testdata/stream_events.json").read_text())
BACKGROUND = json.loads((DRIVERS / "cmd/relay-claude/testdata/background_frames.json").read_text())

STREAM_EVENTS: dict[str, list[Any]] = {
    "text": [TextDelta("The plan is ready.")],
    "thinking": [ThinkingDelta("Check the plan first.")],
    # 说明和操作对象都只在扩展字段里：参数是空的，取错名字就只剩工具名。
    "tool": [ToolUseStart("Read", "call_1", "Read the release plan", target="docs/plan.md")],
    "image": [ImageDelta("chart.png", "image/png", "Orders per day", b"\x89PNG\r\n\x1a\n")],
    "plan": [PlanUpdate((("Read the plan", "completed"), ("Draw the chart", "in_progress")))],
    "finish": [ActualModelEvent("claude-opus-5-6"), FinishEvent("stop")],
    # 总输入 1540，其中 1200 命中缓存、40 写入缓存，按普通输入计费的只有 300。
    "usage": [
        UsageEvent(300, 25, 1200, 40),
        RateLimitEvent({"five_hour": {"used_percentage": 42}}),
    ],
    "error": [RelayErrorEvent("incomplete_result: the CLI exited early")],
}


def parsed(chunk: dict[str, Any]) -> list[Any]:
    return SseParser("claude").feed_line("data: " + json.dumps(chunk))


def test_every_stream_sample_is_expected():
    assert list(STREAM) == list(STREAM_EVENTS)


@pytest.mark.parametrize("name", list(STREAM_EVENTS))
def test_stream_event_is_read_in_full(name):
    assert parsed(STREAM[name]) == STREAM_EVENTS[name]


AT = 1700000000


def running(number: int, progress: str) -> dict[str, Any]:
    return {
        "id": f"t{number}",
        "description": f"task t{number}",
        "kind": "agent",
        "status": "running",
        "started_at": AT,
        "ended_at": None,
        "last_progress": progress,
        "last_progress_at": AT,
    }


def test_background_frames_are_read_in_full():
    tasks = (running(1, "child step"), running(2, "running tests"))
    done = tuple({**task, "status": "completed", "ended_at": AT} for task in tasks)
    assert {name: parsed(frame) for name, frame in BACKGROUND.items()} == {
        "background": [BackgroundEvent(tasks, 4102444800)],
        "background_tasks": [BackgroundTasksEvent(tasks)],
        "live_joined": [LiveJoinedEvent(tasks)],
        "turn_end": [TurnEndEvent(merged=True)],
        "background_end": [BackgroundEndEvent("finished", done)],
    }
