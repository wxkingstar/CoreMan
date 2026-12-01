import asyncio
import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from coreman.core.cron import precheck
from coreman.core.cron.precheck import PrecheckError, run_precheck, run_precheck_in_thread
from coreman.core.cron.schedule import next_run


def _ctx():
    """收流只需要出站闸门；这里不注入凭据，所以 redact 是恒等的。"""
    return SimpleNamespace(redact=lambda text: text, cipher=None)


# 收流只读机器人平台（回复图片怎么处理）；文字流用不到凭据。
_BOT = SimpleNamespace(platform="feishu")


def dt(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def test_schedule_timezone_and_dst() -> None:
    assert next_run("0 9 * * 1-5", "Asia/Shanghai", dt("2026-09-11T02:00")) == dt(
        "2026-09-14T01:00"
    )
    # 春季 02:30 不存在，跳过；秋季 01:30 只执行第一次。
    assert next_run("30 2 * * *", "America/New_York", dt("2026-03-08T06:00")) == dt(
        "2026-03-09T06:30"
    )
    assert next_run("30 1 * * *", "America/New_York", dt("2026-11-01T04:00")) == dt(
        "2026-11-01T05:30"
    )
    assert next_run("30 1 * * *", "America/New_York", dt("2026-11-01T05:30")) == dt(
        "2026-11-02T06:30"
    )
    assert next_run("30 1 * * *", "America/New_York", dt("2026-11-01T06:00")) == dt(
        "2026-11-02T06:30"
    )


@pytest.mark.parametrize(
    "expression,zone",
    [("* * * * * *", "UTC"), ("0 0 31 2 *", "UTC"), ("@daily", "UTC"), ("* * * * *", "Fake/Zone")],
)
def test_schedule_rejects_invalid(expression: str, zone: str) -> None:
    with pytest.raises(ValueError):
        next_run(expression, zone, dt("2026-09-01"))


def test_precheck_data_flow() -> None:
    script = """import json

def should_trigger(ctx):
    total = 0
    for item in ctx.get("items", []):
        if item["enabled"]:
            total = total + item["count"]
    return {"trigger": total > 2, "prompt_appendix": "Count: " + str(total), "reason": "threshold"}
"""
    result = run_precheck(
        script, {"items": [{"enabled": True, "count": 3}, {"enabled": False, "count": 9}]}
    )
    assert result.trigger and result.prompt_appendix == "Count: 3"
    assert not run_precheck(script, {}).trigger
    assert run_precheck(None, {}).trigger


@pytest.mark.parametrize(
    "script",
    [
        'import os\ndef should_trigger(ctx):\n return {"trigger": True}',
        "def should_trigger(ctx):\n return ctx.__class__.__base__.__subclasses__()",
        'def should_trigger(ctx):\n return eval("1+1")',
        'def should_trigger(ctx):\n return open("/etc/passwd").read()',
        "def should_trigger(ctx):\n while True:\n  pass",
        'def should_trigger(ctx):\n return {"trigger": "yes"}',
        'def should_trigger(ctx):\n return {"trigger": True, "secret": "x"}',
        'def should_trigger(ctx):\n return {"trigger": True, "reason": "x" * 1000000000}',
        "def should_trigger(ctx):\n for x in range(1000000000):\n  pass",
        'def should_trigger(ctx):\n return {"trigger": 2 ** 1000000000 > 1}',
        'def should_trigger(ctx):\n return getattr(ctx, "__class__")',
        '@print("oops")\ndef should_trigger(ctx):\n return {"trigger": True}',
    ],
)
def test_precheck_fail_closed(script: str) -> None:
    with pytest.raises(PrecheckError):
        run_precheck(script, {})


def test_precheck_budget_and_no_context_leak() -> None:
    with pytest.raises(PrecheckError, match="budget"):
        run_precheck(
            "def should_trigger(ctx):\n for x in range(10000):\n  for y in range(10000):\n   pass",
            {},
        )
    with pytest.raises(PrecheckError) as error:
        run_precheck(
            'def should_trigger(ctx):\n return int(ctx["secret"])', {"secret": "never-print-this"}
        )
    assert "never-print-this" not in str(error.value)


@pytest.mark.parametrize("finish", [None, "length"])
async def test_partial_cron_reply_is_not_success(finish):
    from coreman.core.relay.sse import FinishEvent, TextDelta
    from coreman.runtime.worker.cron_handler import CronRunHandler

    async def stream():
        yield TextDelta("partial report")
        if finish:
            yield FinishEvent(finish)

    with pytest.raises(ValueError, match="incomplete_result"):
        await CronRunHandler()._consume(_ctx(), stream(), _BOT)


def test_precheck_rebinding_large_value_is_not_quadratic() -> None:
    # 若对每个表达式结果都整体遍历 + 序列化，这段 18000 步的脚本要跑几十秒。
    script = (
        "def should_trigger(ctx):\n"
        " big = range(10000)\n"
        " for i in range(6000):\n"
        "  x = big\n"
        " return {'trigger': True}\n"
    )
    started = time.monotonic()
    assert run_precheck(script, {}).trigger
    assert time.monotonic() - started < 3


def test_precheck_new_containers_are_still_size_checked() -> None:
    base = "def should_trigger(ctx):\n s = json.dumps(range(9000))\n"
    with pytest.raises(PrecheckError, match="data size limit"):
        run_precheck(base + " pair = [s, s]\n return {'trigger': True}", {})
    with pytest.raises(PrecheckError, match="data size limit"):
        run_precheck(base + " return {'trigger': True, 'reason': json.dumps([s, s])}", {})
    with pytest.raises(PrecheckError, match="integer limit"):
        run_precheck(
            "def should_trigger(ctx):\n x = 3\n for i in range(20):\n  x = x * x\n"
            " return {'trigger': True}",
            {},
        )


async def test_precheck_thread_keeps_event_loop_responsive() -> None:
    script = (
        "def should_trigger(ctx):\n"
        " big = range(10000)\n"
        " for i in range(5000):\n"
        "  s = json.dumps(big)\n"
        " return {'trigger': True}\n"
    )
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    running = asyncio.create_task(ticker())
    try:
        with pytest.raises(PrecheckError, match="budget"):
            await run_precheck_in_thread(script, {}, 0.5)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    # 同步执行时这 0.5 秒里事件循环一跳都走不了。
    assert ticks >= 5


async def test_precheck_abandons_stuck_thread_up_to_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()

    def stuck(script, ctx, timeout_seconds=30, *, stop=None):  # type: ignore[no-untyped-def]
        release.wait(5)
        return precheck.PrecheckResult(True)

    monkeypatch.setattr(precheck, "run_precheck", stuck)
    monkeypatch.setattr(precheck, "MAX_ABANDONED_THREADS", 1)
    monkeypatch.setattr(precheck, "ABANDON_GRACE_SECONDS", 0.05)
    script = "def should_trigger(ctx):\n return {'trigger': True}"
    try:
        with pytest.raises(PrecheckError, match="budget"):
            await run_precheck_in_thread(script, {}, 0.01)
        assert precheck.abandoned_threads() == 1
        with pytest.raises(PrecheckError, match="capacity"):
            await run_precheck_in_thread(script, {}, 0.01)
    finally:
        release.set()
    for _ in range(200):
        if precheck.abandoned_threads() == 0:
            break
        await asyncio.sleep(0.01)
    assert precheck.abandoned_threads() == 0


async def test_oversized_cron_reply_is_truncated_not_failed(monkeypatch) -> None:
    from coreman.core.relay.sse import FinishEvent, TextDelta, UsageEvent
    from coreman.runtime.worker import cron_handler
    from coreman.runtime.worker.cron_handler import CronRunHandler

    monkeypatch.setattr(cron_handler, "RESULT_MAX_CHARS", 10)

    async def stream():
        yield TextDelta("123456")
        yield TextDelta("789abcdef")
        yield TextDelta("never kept")
        yield UsageEvent(5, 7, 0, 0)
        yield FinishEvent("stop")

    reply, usage, _tools, truncated = await CronRunHandler()._consume(_ctx(), stream(), _BOT)
    # 超限之后照样把流收完：终态与用量都在后面。
    assert reply == "123456789a" and truncated and usage is not None and usage.output_tokens == 7

    async def short():
        yield TextDelta("ok")
        yield FinishEvent("stop")

    assert (await CronRunHandler()._consume(_ctx(), short(), _BOT))[::3] == ("ok", False)


async def test_cron_reply_separates_messages_around_tools() -> None:
    from coreman.core.relay.sse import FinishEvent, TextDelta, ToolUseStart
    from coreman.runtime.worker.cron_handler import CronRunHandler

    async def stream():
        yield ToolUseStart("Bash", "t0")
        yield TextDelta("先查库存。")
        yield ToolUseStart("Bash", "t1")
        yield ToolUseStart("Bash", "t2")
        yield TextDelta("库存充足")
        yield TextDelta("。")
        yield FinishEvent("stop")

    reply, _usage, tools, _truncated = await CronRunHandler()._consume(_ctx(), stream(), _BOT)
    assert reply == "先查库存。\n\n库存充足。" and tools == ["Bash"]


def test_bounded_delivery_chunks_cap_parts_and_append_notice() -> None:
    from coreman.core.cron.delivery import bounded_chunks, chunks

    assert bounded_chunks("短内容", 20, 3, "…截断") == chunks("短内容", 20)
    text = "报表数据" * 500
    parts = bounded_chunks(text, 64, 4, "…截断")
    assert len(parts) <= 4 and all(len(p.encode()) <= 64 for p in parts)
    joined = "".join(parts)
    assert joined.endswith("…截断") and text.startswith(joined[: -len("…截断")])
    with pytest.raises(ValueError):
        bounded_chunks(text, 4, 1, "…很长很长的截断提示")


async def test_cron_stream_classification_keeps_relay_reason() -> None:
    from coreman.core.relay.client import IncompleteResultError, RelayError
    from coreman.core.relay.sse import RelayErrorEvent, TextDelta
    from coreman.runtime.worker.cron_handler import CronRunHandler, CronStreamError

    async def relay_error():
        yield TextDelta("部分")
        yield RelayErrorEvent("\n\n[codex error] boom")

    with pytest.raises(CronStreamError) as caught:
        await CronRunHandler()._consume(_ctx(), relay_error(), _BOT)
    assert caught.value.code == "x_relay_error"
    assert caught.value.detail == "[codex error] boom" and caught.value.partial == "部分"

    async def zero_events():
        if False:
            yield TextDelta("")
        raise IncompleteResultError("incomplete_result: SSE 未返回确认终态")

    with pytest.raises(CronStreamError, match="empty_stream"):
        await CronRunHandler()._consume(_ctx(), zero_events(), _BOT)

    async def transport():
        yield TextDelta("x")
        raise RelayError("连接失败: ConnectError")

    with pytest.raises(RelayError, match="连接失败"):
        await CronRunHandler()._consume(_ctx(), transport(), _BOT)


def test_incomplete_marker_only_counts_as_the_last_line() -> None:
    from coreman.core.cron import outcome

    assert outcome.split("日报已生成") == ("日报已生成", None)
    assert outcome.split("没生成。\n\nCRON_INCOMPLETE: 表不存在\n") == ("没生成。", "表不存在")
    assert outcome.split("没生成。\n`CRON_INCOMPLETE：`") == ("没生成。", "未说明原因")
    quoted = "规则是以 CRON_INCOMPLETE: 结尾。\n本次已完成。"
    assert outcome.split(quoted) == (quoted, None)
