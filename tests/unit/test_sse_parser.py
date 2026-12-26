import json

import structlog
from structlog.testing import capture_logs

from coreman.core.relay.sse import (
    ActualModelEvent,
    AskUserQuestionEvent,
    FinishEvent,
    McpStatusEvent,
    PlanUpdate,
    RateLimitEvent,
    RelayErrorEvent,
    RuntimeObservationEvent,
    SseParser,
    SteeredEvent,
    TextDelta,
    ThinkingDelta,
    ToolUseStart,
    UsageEvent,
)
from coreman.runtime.worker.mcp_status import log_mcp_status


def test_observed_model_is_separate_from_compatibility_model():
    parser = SseParser("codex")
    assert parser.feed_line('data: {"model":"requested","choices":[]}') == []
    assert parser.feed_line('data: {"x_actual_model":"gpt-6.1-sol","choices":[]}') == [
        ActualModelEvent("gpt-6.1-sol")
    ]
    assert parser.feed_line('data: {"x_actual_model":"<synthetic>","choices":[]}') == []
    assert not any(parser.counts.values())


def test_node_seat_attestation_is_not_a_model_response():
    parser = SseParser("codex")
    assert parser.feed_line('data: {"x_runtime":{"seat_id":"default"},"choices":[]}') == [
        RuntimeObservationEvent("default")
    ]
    assert not parser.saw_finish and not parser.saw_error
    assert (
        parser.feed_line('data: {"x_runtime":{"seat_id":"../../credentials"},"choices":[]}') == []
    )


def chunk(
    delta: dict | None = None,
    *,
    finish: str | None = None,
    usage: dict | None = None,
    extra: dict | None = None,
) -> str:
    body: dict = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    body["choices"] = (
        []
        if usage is not None and delta is None
        else [{"index": 0, "delta": delta or {"role": "", "content": ""}, "finish_reason": finish}]
    )
    if usage is not None:
        body["usage"] = usage
    body.update(extra or {})
    return "data: " + json.dumps(body, ensure_ascii=False)


def test_text_thinking_tool_usage_finish() -> None:
    p = SseParser("claude")
    assert p.feed_line(": ping") == [] and p.feed_line("") == [] and p.feed_line("garbage") == []
    assert p.feed_line("data: {not json") == []
    assert p.feed_line(chunk({"role": "assistant", "content": "你好"})) == [TextDelta("你好")]
    assert p.feed_line(chunk({"role": "assistant", "content": None, "thinking": "想"})) == [
        ThinkingDelta("想")
    ]
    assert p.feed_line(
        chunk(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "t1", "type": "function", "function": {"name": "Bash", "arguments": ""}}
                ],
            }
        )
    ) == [ToolUseStart("Bash", "t1")]
    assert p.feed_line(chunk({"role": "", "content": ""}, finish="stop")) == [FinishEvent("stop")]
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 20,
        "total_tokens": 1020,
        "prompt_tokens_details": {"cached_tokens": 800, "cache_creation_tokens": 100},
    }
    assert p.feed_line(chunk(None, usage=usage)) == [UsageEvent(100, 20, 800, 100)]
    assert p.feed_line("data: [DONE]") == [] and p.done and p.saw_finish
    assert p.counts == {"text": 1, "thinking": 1, "tool": 1, "usage": 1}
    assert p.flush() == []


def test_rate_limits_ride_on_the_usage_chunk() -> None:
    p = SseParser("claude")
    usage = {"prompt_tokens": 10, "completion_tokens": 2}
    limits = {"five_hour": {"used_percentage": 25, "resets_at": 7}, "observed_at": "t"}
    assert p.feed_line(chunk(None, usage=usage, extra={"x_rate_limits": limits})) == [
        UsageEvent(10, 2, 0, 0),
        RateLimitEvent(limits),
    ]
    assert p.counts["usage"] == 1
    assert p.feed_line(chunk(None, usage=usage, extra={"x_rate_limits": "bad"})) == [
        UsageEvent(10, 2, 0, 0)
    ]


def test_usage_without_details_and_negative_clamp() -> None:
    p = SseParser("claude")
    assert p.feed_line(chunk(None, usage={"prompt_tokens": 5, "completion_tokens": 1})) == [
        UsageEvent(5, 1, 0, 0)
    ]
    assert p.feed_line(
        chunk(
            None,
            usage={
                "prompt_tokens": 5,
                "completion_tokens": 1,
                "prompt_tokens_details": {"cached_tokens": 9},
            },
        )
    ) == [UsageEvent(0, 1, 9, 0)]


def test_usage_reads_x_context_tokens_only_when_positive_integer() -> None:
    p = SseParser("claude")
    usage = {"prompt_tokens": 30000, "completion_tokens": 20, "x_context_tokens": 8000}
    assert p.feed_line(chunk(None, usage=usage)) == [UsageEvent(30000, 20, 0, 0, 8000)]
    for bad in (0, -1, "8000", None, True, 8000.5):
        parser = SseParser("claude")
        assert parser.feed_line(
            chunk(
                None,
                usage={"prompt_tokens": 5, "completion_tokens": 1, "x_context_tokens": bad},
            )
        ) == [UsageEvent(5, 1, 0, 0)]


def test_relay_error_and_codex_markers() -> None:
    p = SseParser("claude")
    ev = p.feed_line(
        chunk(
            {"role": "assistant", "content": "⚠️ crashed", "thinking": "x"},
            extra={"x_relay_error": True},
        )
    )
    assert ev == [RelayErrorEvent("⚠️ crashed")]  # 带标记的 chunk 只产出错误事件
    c = SseParser("codex")
    assert c.feed_line(chunk({"role": "assistant", "content": "\n\n[codex error] boom"})) == [
        RelayErrorEvent("\n\n[codex error] boom")
    ]
    assert c.feed_line(chunk({"role": "assistant", "content": "⚠️ [codex] 进程异常退出: x"})) == [
        RelayErrorEvent("⚠️ [codex] 进程异常退出: x")
    ]
    assert c.feed_line(chunk({"role": "assistant", "content": "正常"})) == [TextDelta("正常")]
    assert SseParser("claude").feed_line(
        chunk({"role": "assistant", "content": "\n\n[codex error] x"})
    ) == [TextDelta("\n\n[codex error] x")]


def test_ask_user_question_accumulates_and_flushes() -> None:
    p = SseParser("claude")
    args = json.dumps(
        {
            "questions": [
                {
                    "question": "用哪个？",
                    "header": "h",
                    "options": [{"label": "A", "description": ""}],
                    "multiSelect": False,
                }
            ]
        }
    )
    first = chunk(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "t9",
                    "type": "function",
                    "function": {"name": "AskUserQuestion", "arguments": args[:10]},
                }
            ],
        }
    )
    rest = chunk(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "t9", "type": "function", "function": {"arguments": args[10:]}}],
        }
    )
    assert p.feed_line(first) == [] and p.feed_line(rest) == []
    assert p.feed_line(chunk(None, finish="stop")) == [FinishEvent("stop")]
    assert p.feed_line("data: [DONE]") == []
    (ev,) = p.flush()
    assert isinstance(ev, AskUserQuestionEvent) and ev.tool_call_id == "t9"
    assert ev.questions[0]["question"] == "用哪个？"
    assert p.flush() == []


def test_ask_user_bad_json_flushes_nothing() -> None:
    p = SseParser("claude")
    p.feed_line(
        chunk(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "t",
                        "type": "function",
                        "function": {"name": "AskUserQuestion", "arguments": "{bad"},
                    }
                ],
            }
        )
    )
    assert p.flush() == []


def test_paragraph_gap_only_tops_up_missing_newlines() -> None:
    from coreman.core.relay.sse import paragraph_gap

    assert paragraph_gap("", "正文") == "" and paragraph_gap(" \n", "正文") == ""
    assert paragraph_gap("拉取中。", "已拉完。") == "\n\n"
    assert paragraph_gap("拉取中。\n", "已拉完。") == "\n"
    assert paragraph_gap("拉取中。", "\n已拉完。") == "\n"
    assert paragraph_gap("拉取中。\n\n", "已拉完。") == ""


def test_plan_delta_keeps_known_statuses_only() -> None:
    p = SseParser("codex")
    plan = [
        {"text": "读取订单", "status": "completed"},
        {"text": "汇总", "status": "in_progress"},
        {"text": "", "status": "pending"},
        {"text": "未知", "status": "blocked"},
        "garbage",
    ]
    assert p.feed_line(chunk({"role": "assistant", "content": None, "plan": plan})) == [
        PlanUpdate((("读取订单", "completed"), ("汇总", "in_progress")))
    ]
    assert p.feed_line(chunk({"role": "assistant", "content": None, "plan": []})) == []


def test_node_says_whether_the_turn_will_be_mirrored() -> None:
    parser = SseParser("claude")
    line = 'data: {"x_runtime":{"seat_id":"default","state_mirror":true},"choices":[]}'
    assert parser.feed_line(line) == [RuntimeObservationEvent("default", True)]
    # 只认字面的 true；没带就是没有。
    for value in ("yes", 1, False):
        runtime = {"seat_id": "default", "state_mirror": value}
        line = "data: " + json.dumps({"x_runtime": runtime, "choices": []})
        assert parser.feed_line(line) == [RuntimeObservationEvent("default", False)]
    assert parser.feed_line('data: {"x_runtime":{"seat_id":"default"},"choices":[]}') == [
        RuntimeObservationEvent("default")
    ]


def test_mcp_connection_results_are_read_and_malformed_entries_dropped():
    parser = SseParser("claude")
    servers = [
        {"name": "coreman_feishu_personal", "status": "failed"},
        {"name": "coreman_systems", "status": "connected"},
        {"name": "bad name", "status": "failed"},
        {"name": "coreman_feishu_docs"},
        "x",
    ]
    frame = {"x_runtime": {"mcp_servers": servers}, "choices": []}
    (event,) = parser.feed_line("data: " + json.dumps(frame))
    assert event == McpStatusEvent(
        (("coreman_feishu_personal", "failed"), ("coreman_systems", "connected"))
    )
    assert event.failed == {"coreman_feishu_personal": "failed"}
    assert not any(parser.counts.values())
    for junk in ("x", [], {"name": "a"}):
        line = "data: " + json.dumps({"x_runtime": {"mcp_servers": junk}, "choices": []})
        assert parser.feed_line(line) == []


def test_only_unconnected_mcp_servers_are_logged_as_warnings():
    with capture_logs() as logs:
        log_mcp_status(structlog.get_logger(), McpStatusEvent((("a", "connected"),)))
        log_mcp_status(
            structlog.get_logger(), McpStatusEvent((("a", "connected"), ("b", "pending")))
        )
    assert [(entry["event"], entry["log_level"]) for entry in logs] == [
        ("mcp_connected", "info"),
        ("mcp_not_connected", "warning"),
    ]
    assert logs[1]["failed"] == {"b": "pending"}


def test_steered_message_is_reported_when_the_model_read_it() -> None:
    parser = SseParser("codex")
    line = 'data: {"x_runtime":{"steered":"42"},"choices":[]}'
    assert parser.feed_line(line) == [SteeredEvent("42")]
    assert parser.feed_line('data: {"x_runtime":{"steered":42},"choices":[]}') == []
