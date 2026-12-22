"""长任务卡片状态行：按看的人时区显示的时间、静默、已知长等待、疑似卡住、中断。"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from coreman.core.chat import liveness, redaction
from coreman.core.relay.sse import SseParser, ToolUseStart
from coreman.core.wecom.thinking import ThinkingCollector
from coreman.runtime.worker import stream_writer
from coreman.runtime.worker.stream_writer import StreamWriter

# UTC 2026-11-11 09:20
START = datetime(2026, 11, 11, 9, 20, tzinfo=UTC)


def at(moment: datetime, format_type: str = "time") -> str:
    """飞书按看的人设备时区渲染的时间标签。"""
    ms = int(moment.timestamp()) * 1000
    return f"<local_datetime millisecond='{ms}' format_type='{format_type}'></local_datetime>"


T0 = at(START)


def test_running_line_uses_viewer_local_times() -> None:
    activity = {"at": liveness.iso(START + timedelta(minutes=11)), "label": "运行命令：跑测试"}
    line = liveness.heading(START, activity, START + timedelta(minutes=12))
    last = at(START + timedelta(minutes=11))
    assert line == f"⏳ 进行中 · {T0} 开始 · 最后动作 {last}（运行命令：跑测试）"
    # 不再写死任何时区的钟点。
    assert "17:20" not in line and "09:20" not in line


def test_no_action_yet_only_shows_start() -> None:
    assert liveness.heading(START, {}, START) == f"⏳ 进行中 · {T0} 开始"


def test_quiet_after_threshold() -> None:
    activity = {"at": liveness.iso(START), "label": "思考"}
    now = START + timedelta(seconds=liveness.QUIET_SECONDS)
    assert liveness.heading(START, activity, now) == f"⚠️ {T0} 后没有新动作（思考）"
    assert liveness.heading(START, activity, now - timedelta(seconds=1)).startswith("⏳")


def test_long_ago_shows_date() -> None:
    activity = {"at": liveness.iso(START), "label": "思考"}
    near = liveness.heading(START, activity, START + liveness.DATE_AFTER - timedelta(seconds=1))
    assert near.startswith(f"⚠️ {T0} 后")
    far = liveness.heading(START, activity, START + timedelta(days=1))
    assert far.startswith(f"⚠️ {at(START, 'date_short')} {T0} 后")


def test_times_within_a_minute_give_the_same_line() -> None:
    """截到整分钟：同一分钟里的新事件不让状态行变，不多改卡片。"""
    now = START + timedelta(minutes=2)
    first = {"at": liveness.iso(START + timedelta(seconds=5)), "label": "思考"}
    later = {"at": liveness.iso(START + timedelta(seconds=55)), "label": "思考"}
    assert liveness.heading(START, first, now) == liveness.heading(START, later, now)
    assert T0 in liveness.heading(START, first, now)


def test_label_is_escaped_for_markdown() -> None:
    activity = {"at": liveness.iso(START), "label": "运行命令：rm *.log <at id=all></at>"}
    line = liveness.heading(START, activity, START)
    assert "<at" not in line and "*" not in line
    assert "rm &#42;&#46;log &#60;at id&#61;all&#62;&#60;&#47;at&#62;" in line


def test_known_long_wait_holds_quiet_until_expected_end() -> None:
    activity, line = liveness.tool_activity("Bash", "", "gh run watch 42 --exit-status", START)
    assert line == "**运行命令**：等 GitHub Actions 跑完（通常 5–10 分钟）"
    during = liveness.heading(START, activity, START + timedelta(minutes=9))
    assert during == (
        f"⏳ 进行中 · {T0} 开始 · 最后动作 {T0}（运行命令：等 GitHub Actions 跑完）"
        f" · 通常 5–10 分钟 · 预计 {at(START + timedelta(minutes=10))} 前"
    )
    after = liveness.heading(START, activity, START + timedelta(minutes=10))
    assert after.startswith(f"⚠️ {T0} 后没有新动作")


@pytest.mark.parametrize(
    ("command", "what", "high"),
    [
        ("gh pr checks 12 --watch --interval 30", "等 PR 检查跑完", 600),
        ("kubectl rollout status deploy/app", "等部署滚动完成", 300),
        ("sleep 300 && gh pr view", "等待 5 分钟", 300),
        ("sleep 2m", "等待 2 分钟", 120),
        ("sleep 120; gh run watch 1", "等 GitHub Actions 跑完", 600),
    ],
)
def test_long_wait_rules(command: str, what: str, high: int) -> None:
    wait = liveness.long_wait(command)
    assert wait is not None and wait.what == what and wait.high == high


@pytest.mark.parametrize("command", ["", "sleep 5", "gh pr checks 12", "ls -la"])
def test_not_long_waits(command: str) -> None:
    assert liveness.long_wait(command) is None


def test_human_summary_wins_but_command_echo_does_not() -> None:
    _, line = liveness.tool_activity("Bash", "等 CI 跑完", "gh run watch 1", START)
    assert line == "**运行命令**：等 CI 跑完（通常 5–10 分钟）"
    # Codex 节点拿命令本身当 summary：认得出的长等待改用规则里的说法。
    _, line = liveness.tool_activity(
        "shell", "gh run watch 1", "/bin/bash -lc 'gh run watch 1'", START
    )
    assert line.startswith("**运行命令**：等 GitHub Actions 跑完")
    # 老节点什么都没给：只写工具名。
    activity, line = liveness.tool_activity("Read", "", "", START)
    assert line == "**Read**" and activity["label"] == "读文件"


def test_stuck_and_interrupted_headings() -> None:
    activity = {"at": liveness.iso(START), "label": "运行命令", "stuck": True}
    assert liveness.heading(START, activity, START + timedelta(minutes=20)) == (
        f"⚠️ 疑似卡住：{T0} 后没有任何输出（运行命令）"
    )
    done = liveness.interrupted_activity(activity, liveness.REASON_RELAY_SILENT)
    assert "stuck" not in done
    assert liveness.final_heading(done) == "❌ 已中断：运行节点 2 分钟没有响应"
    assert liveness.final_heading({"at": "x"}) == liveness.DONE_HEADING


def test_interrupt_reasons() -> None:
    assert liveness.interrupt_reason("RelayError", "RelayError: SSE timeout: 120 秒无字节") == (
        liveness.REASON_RELAY_SILENT
    )
    assert liveness.interrupt_reason("RelayError", "RelayError: 连接失败") is None
    assert liveness.interrupt_reason("run_interrupted", None) == liveness.REASON_RELAY_INTERRUPTED
    assert liveness.interrupt_reason("hard_ttl", None) == liveness.REASON_HARD_TTL
    assert liveness.interrupt_reason("user_stop", None) is None


def _chunk(call: dict) -> str:
    delta = {"role": "assistant", "content": "", "tool_calls": [call]}
    return "data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": None}]})


def test_sse_tool_start_carries_summary_and_command() -> None:
    p = SseParser("claude")
    call = {
        "id": "t1",
        "type": "function",
        "function": {"name": "Bash", "arguments": json.dumps({"command": "gh run watch 9"})},
        "x_summary": "等 CI 跑完\n第二行",
    }
    assert p.feed_line(_chunk(call)) == [
        ToolUseStart("Bash", "t1", "等 CI 跑完", "gh run watch 9", "gh run watch 9")
    ]


def test_sse_old_nodes_fall_back_to_arguments() -> None:
    p = SseParser("opencode")
    args = json.dumps({"command": "sleep 300", "description": "等一会"})
    call = {"id": "t2", "function": {"name": "bash", "arguments": args}}
    assert p.feed_line(_chunk(call)) == [
        ToolUseStart("bash", "t2", "等一会", "sleep 300", "sleep 300")
    ]
    # Claude 老节点：参数是空串，只有工具名。
    call = {"id": "t3", "function": {"name": "Bash", "arguments": ""}}
    assert p.feed_line(_chunk(call)) == [ToolUseStart("Bash", "t3")]


@pytest.mark.parametrize(
    ("name", "action"),
    [
        ("run_command", "运行命令"),
        ("read_file", "读文件"),
        ("write_file", "改文件"),
        ("edit_file", "改文件"),
        ("update_steps", "更新计划"),
        ("call_mcp_tool", liveness.OTHER_ACTION),
    ],
)
def test_antigravity_tools_have_readable_actions(name: str, action: str) -> None:
    assert liveness.tool_action(name) == action


def test_thinking_collector_keeps_old_line_without_detail() -> None:
    c = ThinkingCollector(clock=lambda: 0.0)
    c.add_tool_call("Bash")
    c.add_tool_call("Bash", "**运行命令**：等 CI")
    assert c.to_markdown() == "🔧 **Bash**\n🔧 **运行命令**：等 CI"


def _writer(secrets: frozenset[str] = frozenset()) -> StreamWriter:
    ctx = SimpleNamespace(
        clock=lambda: 0.0,
        redact=lambda text: redaction.redact(text, secrets),
        redact_text=lambda text: redaction.redact_text(text, secrets),
    )
    return StreamWriter(ctx)  # type: ignore[arg-type]


def test_writer_tracks_last_action_and_redacts(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [START]
    monkeypatch.setattr(stream_writer, "_now", lambda: now[0])
    w = _writer(frozenset({"tok-secret-123456"}))
    w.add_tool("Bash", "推送 tok-secret-123456", "git push")
    assert "tok-secret-123456" not in w.activity["label"]
    assert "tok-secret-123456" not in w.thinking_md()
    w.add_tool("Bash", "", "gh run watch 3")
    assert "until" in w.activity
    # 节点把工具参数回显成思考：同一个动作，不冲掉「在等什么」。
    w.add_thinking("\n\n工具参数 · Bash\n{}\n")
    assert w.activity["label"] == "运行命令：等 GitHub Actions 跑完"
    w.add_thinking("嗯")
    assert w.activity["label"] == "思考" and "until" not in w.activity
    w.add_text("好")
    assert w.activity["label"] == "写回复"


def test_writer_marks_stuck_once_outside_known_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [START]
    monkeypatch.setattr(stream_writer, "_now", lambda: now[0])
    w = _writer()
    assert not w.check_stuck()  # 还没有任何动作
    w.add_tool("Bash", "", "sleep 3600")
    now[0] = START + timedelta(seconds=liveness.STUCK_SECONDS)
    assert not w.check_stuck()  # 还在预计的一小时等待里
    now[0] = START + timedelta(hours=1)
    assert w.check_stuck()  # 超出预计、也过了卡住阈值
    assert not w.check_stuck()  # 只标一次
    w.add_text("回来了")
    assert "stuck" not in w.activity


def test_a_background_monitor_is_a_known_wait_even_after_the_reply_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """开了 Monitor 等后台结果、接着写一句「我等结果」：期限内不算卡住，也不会被自动停。"""
    now = [START]
    monkeypatch.setattr(stream_writer, "_now", lambda: now[0])
    w = _writer()
    w.add_tool("Monitor", "回归测试结果", "")
    assert "until" in w.activity
    w.add_text("回归还在跑，我等结果。")
    now[0] = START + timedelta(minutes=29)
    assert not w.check_stuck() and not w.stuck_too_long()
    # Monitor 到期之后还是一点动静都没有：照常标疑似卡住，再到时限才自动停。
    now[0] = START + timedelta(minutes=31)
    assert w.check_stuck()
    assert not w.stuck_too_long()
    now[0] = START + timedelta(seconds=liveness.STUCK_STOP_SECONDS)
    assert w.stuck_too_long()


def test_antigravity_command_that_may_go_to_the_background_is_parsed() -> None:
    p = SseParser("antigravity")
    args = json.dumps(
        {"CommandLine": "go test ./...", "WaitMsBeforeAsync": 500, "toolSummary": "跑测试"}
    )
    call = {
        "id": "a1",
        "function": {"name": "run_command", "arguments": args},
        "x_summary": "跑测试",
    }
    [start] = p.feed_line(_chunk(call))
    assert start.command == "go test ./..." and start.background is True
    # 其它工具、不带这个参数的命令照旧。
    call = {"id": "a2", "function": {"name": "run_command", "arguments": '{"CommandLine": "ls"}'}}
    [plain] = p.feed_line(_chunk(call))
    assert plain.command == "ls" and plain.background is False
    assert not liveness.background_command('{"command": "WaitMsBeforeAsync"}')


def test_a_command_waiting_in_the_background_is_a_known_wait_even_after_the_reply_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Antigravity 把命令转到后台、说一句「已开始」后没有事件：十分钟内不算没动静，再久照常提醒。"""
    now = [START]
    monkeypatch.setattr(stream_writer, "_now", lambda: now[0])
    w = _writer()
    w.add_tool("run_command", "跑回归", "go test ./...", background=True)
    assert w.activity["expect"] == liveness.BACKGROUND_COMMAND_WAIT.expect
    w.add_text("回归已在后台开始。")
    now[0] = START + timedelta(minutes=9)
    assert w.quiet_seconds() == 0
    now[0] = START + timedelta(minutes=10)
    assert w.quiet_seconds() >= liveness.QUIET_NOTIFY_SECONDS and not w.check_stuck()
    # 后面写过回复，「停在哪一步」说的仍是那条命令。
    assert w.activity["label"] == "写回复" and w._activity()["step"] == "运行命令：跑回归"
    now[0] = START + timedelta(minutes=15)
    assert w.check_stuck() and not w.stuck_too_long()
    now[0] = START + timedelta(minutes=40)
    assert w.stuck_too_long()
    # 认得出的长等待不受影响，仍按自己的时长算。
    now[0] = START
    w = _writer()
    w.add_tool("run_command", "", "sleep 3600", background=True)
    now[0] = START + timedelta(minutes=59)
    assert w.quiet_seconds() == 0 and not w.check_stuck()
    # 同名工具不带后台参数：不算长等待。
    w = _writer()
    w.add_tool("run_command", "", "ls")
    w.add_text("好")
    now[0] = START + timedelta(minutes=59 + liveness.STUCK_SECONDS // 60)
    assert w.check_stuck()


def test_stuck_too_long_only_after_the_stop_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [START]
    monkeypatch.setattr(stream_writer, "_now", lambda: now[0])
    w = _writer()
    w.add_tool("Bash", "", "make check")
    now[0] = START + timedelta(seconds=liveness.STUCK_SECONDS)
    assert w.check_stuck() and not w.stuck_too_long()
    now[0] = START + timedelta(seconds=liveness.STUCK_STOP_SECONDS - 1)
    assert not w.stuck_too_long()
    now[0] = START + timedelta(seconds=liveness.STUCK_STOP_SECONDS)
    assert w.stuck_too_long()
    w.add_text("回来了")  # 有了新动静就不算
    assert not w.stuck_too_long()
    assert liveness.interrupt_reason("stuck_timeout", None) == liveness.REASON_STUCK


def test_preview_shows_the_last_action_quiet_and_stuck():
    from datetime import UTC, datetime, timedelta

    from coreman.core.chat import liveness

    now = datetime.now(UTC)
    assert liveness.preview({}, now) == ""
    assert liveness.preview({"at": liveness.iso(now)}, now) == ""
    fresh = {"at": liveness.iso(now), "label": "运行命令：跑测试"}
    assert liveness.preview(fresh, now) == "⏳ 运行命令：跑测试"
    old = {**fresh, "at": liveness.iso(now - timedelta(minutes=6))}
    assert liveness.preview(old, now) == "⚠️ 一段时间没有新动作：运行命令：跑测试"
    waiting = {**old, "until": liveness.iso(now + timedelta(minutes=5))}
    assert liveness.preview(waiting, now) == "⏳ 运行命令：跑测试"
    assert liveness.preview({**fresh, "stuck": True}, now) == "⚠️ 疑似卡住：运行命令：跑测试"
    long = {"at": liveness.iso(now), "label": "查" * 100}
    assert len(liveness.preview(long, now)) == len("⏳ ") + liveness.PREVIEW_CHARS
