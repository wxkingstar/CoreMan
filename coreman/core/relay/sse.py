"""运行时 SSE 事件解析。

relay 只发 `: 注释` 与 `data: <json>` 两种帧，以 `data: [DONE]` 收尾；每个 chunk 都带
`finish_reason`（结束前恒为 null），`delta.content` 可能是 `null`/`""`，usage chunk 的
`choices` 是空数组。解析器对任何不认识的行保持沉默（跳过），只把认得的语义吐成事件。
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx

# 事件流只按这三种断行。str.splitlines 和 httpx 的 aiter_lines 还会在 U+2028、U+2029、U+0085 等处
# 断开：它们可以原样出现在 JSON 字符串里，断开后这一条就解析不了、整条丢掉。
_EOL = re.compile(r"\r\n|\n|\r")


def split_lines(text: str) -> list[str]:
    """把整段事件流切成行（不带行尾）。"""
    return _EOL.split(text)


async def aiter_lines(response: httpx.Response) -> AsyncIterator[str]:
    """边收边切行（不带行尾）；最后没有换行的半行也给出来。"""
    parts: list[str] = []
    held = ""
    async for text in response.aiter_text():
        text = held + text
        # 末尾的 \r 可能是被切开的 \r\n：留到下一段再看。
        held = "\r" if text.endswith("\r") else ""
        first, *rest = _EOL.split(text[: len(text) - len(held)])
        parts.append(first)
        for line in rest:
            yield "".join(parts)
            parts = [line]
    if tail := "".join(parts):
        yield tail


# codex 后端没有 x_relay_error，只能靠正文里的这两个标记判定异常。
CODEX_ERROR_MARKERS = ("\n\n[codex error] ", "⚠️ [codex] 进程异常退出")
# opencode 驱动轮内报的错（模型调用失败、额度用尽）同样写在正文里。
OPENCODE_ERROR_MARKERS = ("\n\n[opencode error] ",)
# antigravity 驱动同样把轮内的错（未登录、模型不可用、进程中途退出）写在正文里。
ANTIGRAVITY_ERROR_MARKERS = ("\n\n[antigravity error] ",)
ERROR_MARKERS = {
    "codex": CODEX_ERROR_MARKERS,
    "opencode": OPENCODE_ERROR_MARKERS,
    "antigravity": ANTIGRAVITY_ERROR_MARKERS,
}


@dataclass(frozen=True)
class TextDelta:
    """一段正文增量。"""

    text: str


@dataclass(frozen=True)
class ThinkingDelta:
    """一段思考过程增量。"""

    text: str


@dataclass(frozen=True)
class ImageDelta:
    """一张要给用户看的图片（relay 扩展字段 `delta.images`，按在正文里的位置出现）。"""

    name: str
    mime_type: str
    alt: str
    data: bytes


@dataclass(frozen=True)
class ToolUseStart:
    """一次工具调用开始。

    summary 是节点给的一句话说明（relay 扩展字段 `x_summary`，如 Claude Bash 的 description），
    command 是参数里的命令（用来认出已知的长等待）；老节点两个都可能没有，只显示工具名。
    两者都可能带凭据，展示前由 worker 脱敏。
    target 是这次调用的操作对象（文件路径、命令、检索词），记进工具轨迹；同样未脱敏。
    background 表示命令可能转到后台、命令行等它做完才接着说（Antigravity 的 run_command
    带 `WaitMsBeforeAsync`）：等的那段没有任何事件，不算卡住。
    """

    name: str
    tool_id: str
    summary: str = ""
    command: str = ""
    target: str = ""
    background: bool = False


PLAN_STATUSES = frozenset({"pending", "in_progress", "completed"})
PLAN_MAX_ITEMS = 20
PLAN_TEXT_CHARS = 200


@dataclass(frozen=True)
class PlanUpdate:
    """agent 自己的任务清单（relay 扩展字段 `delta.plan`），每次变化都整份重发，以最后一份为准。

    items 里每项是 `{"text", "status"}`，status 只有 pending / in_progress / completed。
    """

    items: tuple[tuple[str, str], ...]


def _plan(value: Any) -> PlanUpdate | None:
    if not isinstance(value, list):
        return None
    items = []
    for item in value[:PLAN_MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        text, status = str(item.get("text") or "").strip(), item.get("status")
        if text and status in PLAN_STATUSES:
            items.append((text[:PLAN_TEXT_CHARS], str(status)))
    return PlanUpdate(tuple(items)) if items else None


@dataclass(frozen=True)
class AskUserQuestionEvent:
    """AskUserQuestion 工具的完整问卷（arguments 拼完后才产出）。"""

    tool_call_id: str
    questions: list[dict[str, Any]]


@dataclass(frozen=True)
class UsageEvent:
    """一次用量统计；input_tokens 已扣除缓存部分。"""

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int


@dataclass(frozen=True)
class RelayErrorEvent:
    """relay 以正文形式回传的错误（x_relay_error 或 codex 标记）。

    code 是 Codex 自己给的错误类别（relay 扩展字段 `x_codex_error_info`）；没有类别、驱动还没
    升级时是空串。
    """

    text: str
    code: str = ""


@dataclass(frozen=True)
class RateLimitEvent:
    """本轮请求里 CLI 报告的订阅额度（relay 扩展字段 `x_rate_limits`，随 usage chunk 到达）。"""

    data: dict[str, Any]


@dataclass(frozen=True)
class FinishEvent:
    """finish_reason 非空的收尾 chunk。"""

    reason: str


@dataclass(frozen=True)
class RuntimeObservationEvent:
    """Node-attested driver generation, not a provider's user-visible output."""

    seat_id: str
    # 节点确认这一轮结束后会把会话状态镜像到工作目录（`x_runtime.state_mirror`）。
    state_mirror: bool = False


@dataclass(frozen=True)
class ActualModelEvent:
    model: str


MCP_MAX_SERVERS = 50


@dataclass(frozen=True)
class McpStatusEvent:
    """这一轮开始时平台挂的各个 MCP 连上没有（`x_runtime.mcp_servers`），元素是 (名字, 状态)。"""

    servers: tuple[tuple[str, str], ...]

    @property
    def failed(self) -> dict[str, str]:
        return {name: status for name, status in self.servers if status != "connected"}


BACKGROUND_TASK_STATUSES = frozenset({"running", "completed", "stopped", "failed"})
BACKGROUND_END_STATES = frozenset({"finished", "stopped", "expired", "failed"})
BACKGROUND_MAX_TASKS = 50
BACKGROUND_DESCRIPTION_CHARS = 120
BACKGROUND_PROGRESS_CHARS = 80


@dataclass(frozen=True)
class BackgroundEvent:
    """主回合结束、还有后台任务在跑：进程转入后台阶段（`x_runtime.background`）。"""

    tasks: tuple[dict[str, Any], ...]
    deadline: int | None


@dataclass(frozen=True)
class BackgroundTasksEvent:
    """后台任务表变了（`x_runtime.background_tasks`），整份重发。"""

    tasks: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class LiveJoinedEvent:
    """这条消息写进了后台阶段里的进程（`x_runtime.live_joined`），带上此刻的后台任务。"""

    tasks: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class TurnEndEvent:
    """后台观察流里一个回合结束（`x_runtime.turn_end`）。

    `merged`：这一回合并进了本人的新消息，由那条消息的回复负责；`partial`：本人接进来时这一回合
    已经写出的半段，后续内容走新消息的回复。
    """

    merged: bool
    partial: bool = False


@dataclass(frozen=True)
class BackgroundEndEvent:
    """后台阶段结束（`x_runtime.background_end`）。"""

    state: str
    tasks: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class SteeredEvent:
    """中途插进来的一句话已经被模型读到（`x_runtime.steered`），`steer_id` 是插话时给的标识。"""

    steer_id: str


def background_tasks(value: Any) -> tuple[dict[str, Any], ...]:
    """驱动的后台任务快照整理成固定形状；认不出的项丢掉，字段截断。"""
    if not isinstance(value, list):
        return ()
    out: list[dict[str, Any]] = []
    for item in value[:BACKGROUND_MAX_TASKS]:
        if not isinstance(item, dict):
            continue
        task_id = item.get("id")
        status = item.get("status")
        if not isinstance(task_id, str) or not task_id or status not in BACKGROUND_TASK_STATUSES:
            continue
        kind = item.get("kind")
        out.append(
            {
                "id": task_id[:100],
                "description": _line(item.get("description"), BACKGROUND_DESCRIPTION_CHARS),
                "kind": kind if kind in ("agent", "bash") else "agent",
                "status": status,
                "started_at": _seconds(item.get("started_at")),
                "ended_at": _seconds(item.get("ended_at")),
                "last_progress": _line(item.get("last_progress"), BACKGROUND_PROGRESS_CHARS),
                "last_progress_at": _seconds(item.get("last_progress_at")),
            }
        )
    return tuple(out)


def _line(value: Any, limit: int) -> str:
    text = " ".join(str(value).split()) if isinstance(value, str) else ""
    return text[:limit]


def _seconds(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        return None
    return int(value)


def _mcp_servers(value: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, list):
        return ()
    return tuple(
        (item["name"], item["status"])
        for item in value[:MCP_MAX_SERVERS]
        if isinstance(item, dict)
        and all(
            isinstance(item.get(key), str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", item[key])
            for key in ("name", "status")
        )
    )


def _runtime_events(runtime: dict[str, Any]) -> list[Any]:
    out: list[Any] = []
    if servers := _mcp_servers(runtime.get("mcp_servers")):
        out.append(McpStatusEvent(servers))
    steered = runtime.get("steered")
    if isinstance(steered, str) and steered:
        out.append(SteeredEvent(steered))
    background = runtime.get("background")
    if isinstance(background, dict):
        out.append(
            BackgroundEvent(
                background_tasks(background.get("tasks")), _seconds(background.get("deadline"))
            )
        )
    if "background_tasks" in runtime:
        out.append(BackgroundTasksEvent(background_tasks(runtime.get("background_tasks"))))
    joined = runtime.get("live_joined")
    if isinstance(joined, dict):
        out.append(LiveJoinedEvent(background_tasks(joined.get("tasks"))))
    turn_end = runtime.get("turn_end")
    if isinstance(turn_end, dict):
        out.append(TurnEndEvent(turn_end.get("merged") is True, turn_end.get("partial") is True))
    end = runtime.get("background_end")
    if isinstance(end, dict):
        state = end.get("state")
        out.append(
            BackgroundEndEvent(
                state if state in BACKGROUND_END_STATES else "failed",
                background_tasks(end.get("tasks")),
            )
        )
    return out


SseEvent = (
    TextDelta
    | ThinkingDelta
    | ImageDelta
    | ToolUseStart
    | PlanUpdate
    | AskUserQuestionEvent
    | UsageEvent
    | RelayErrorEvent
    | RateLimitEvent
    | FinishEvent
    | RuntimeObservationEvent
    | McpStatusEvent
    | ActualModelEvent
    | BackgroundEvent
    | BackgroundTasksEvent
    | LiveJoinedEvent
    | TurnEndEvent
    | BackgroundEndEvent
    | SteeredEvent
)


@dataclass
class SseParser:
    """按行喂入的 SSE 解析器；一个流一个实例。

    Attributes:
        backend: claude / codex，决定是否检查 codex 错误标记
        done: 是否见过 `data: [DONE]`
        saw_finish: 是否见过非空 finish_reason
        saw_error: 是否产出过 RelayErrorEvent（relay 以正文回传的错误）
        counts: text/thinking/tool/usage 事件计数（用于收尾判空）
    """

    backend: str
    done: bool = False
    saw_finish: bool = False
    saw_error: bool = False
    counts: dict[str, int] = field(
        default_factory=lambda: {"text": 0, "thinking": 0, "tool": 0, "usage": 0}
    )
    _ask_id: str | None = None
    _ask_args: str = ""

    def feed_line(self, line: str) -> list[SseEvent]:
        """喂一行，返回这一行产生的事件（顺序：usage、正文/错误、图片、思考、工具、finish）。"""
        line = line.rstrip("\r\n")
        if not line or line.startswith(":") or not line.startswith("data: "):
            return []
        data = line[6:].strip()
        if data == "[DONE]":
            self.done = True
            return []
        try:
            chunk: Any = json.loads(data)
        except ValueError:
            return []
        if not isinstance(chunk, dict):
            return []
        out: list[SseEvent] = []
        runtime = chunk.get("x_runtime")
        if isinstance(runtime, dict):
            seat = runtime.get("seat_id")
            if isinstance(seat, str) and re.fullmatch(r"default|[a-f0-9]{12}", seat):
                out.append(RuntimeObservationEvent(seat, runtime.get("state_mirror") is True))
            out.extend(_runtime_events(runtime))
        model = chunk.get("x_actual_model")
        if isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,150}", model):
            out.append(ActualModelEvent(model))
        usage = chunk.get("usage")
        if isinstance(usage, dict):
            out.append(self._usage(usage))
        limits = chunk.get("x_rate_limits")
        if isinstance(limits, dict):
            out.append(RateLimitEvent(limits))
        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return out
        choice = choices[0]
        delta = _obj(choice.get("delta"))
        content = delta.get("content")
        if isinstance(content, str) and content:
            if chunk.get("x_relay_error") or any(
                m in content for m in ERROR_MARKERS.get(self.backend, ())
            ):
                self.saw_error = True
                info = chunk.get("x_codex_error_info")
                out.append(RelayErrorEvent(content, info if isinstance(info, str) else ""))
                return out
            self.counts["text"] += 1
            out.append(TextDelta(content))
        for image in delta.get("images") or []:
            if decoded := _image(image):
                out.append(decoded)
        if plan := _plan(delta.get("plan")):
            out.append(plan)
        thinking = delta.get("thinking")
        if isinstance(thinking, str) and thinking:
            self.counts["thinking"] += 1
            out.append(ThinkingDelta(thinking))
        for call in delta.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            fn = _obj(call.get("function"))
            name, args = fn.get("name"), fn.get("arguments")
            if name == "AskUserQuestion":
                self._ask_id, self._ask_args = str(call.get("id") or ""), str(args or "")
            elif name:
                self.counts["tool"] += 1
                out.append(_tool_start(call, str(name), args))
            elif self._ask_id is not None and isinstance(args, str):
                self._ask_args += args
        reason = choice.get("finish_reason")
        if reason:
            self.saw_finish = True
            out.append(FinishEvent(str(reason)))
        return out

    def flush(self) -> list[SseEvent]:
        """流结束时把累积的 AskUserQuestion 吐出来；arguments 不成 JSON 则丢弃。"""
        if self._ask_id is None:
            return []
        ask_id, raw = self._ask_id, self._ask_args
        self._ask_id, self._ask_args = None, ""
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        questions = parsed.get("questions") if isinstance(parsed, dict) else None
        if not isinstance(questions, list):
            return []
        return [AskUserQuestionEvent(ask_id, [q for q in questions if isinstance(q, dict)])]

    def _usage(self, usage: dict[str, Any]) -> UsageEvent:
        self.counts["usage"] += 1
        details = _obj(usage.get("prompt_tokens_details"))
        cached = int(details.get("cached_tokens") or 0)
        creation = int(details.get("cache_creation_tokens") or 0)
        prompt = int(usage.get("prompt_tokens") or 0)
        return UsageEvent(
            max(prompt - cached - creation, 0),
            int(usage.get("completion_tokens") or 0),
            cached,
            creation,
        )


def paragraph_gap(before: str, after: str) -> str:
    """工具调用前后是两条 assistant 消息，relay 却把正文首尾相接地吐出来；接缝处补足空行。

    只补差额：前一段已经以换行收尾、或后一段以换行开头，都算进这两行里。
    """
    if not before.strip():
        return ""
    trailing = len(before) - len(before.rstrip("\n"))
    leading = len(after) - len(after.lstrip("\n"))
    return "\n" * max(0, 2 - trailing - leading)


def _tool_start(call: dict[str, Any], name: str, args: Any) -> ToolUseStart:
    from coreman.core.chat.liveness import (
        COMMAND_CHARS,
        SUMMARY_CHARS,
        background_command,
        first_line,
        tool_detail,
    )
    from coreman.core.chat.tool_trace import raw_target

    description, command = tool_detail(args if isinstance(args, str) else "")
    summary = call.get("x_summary")
    summary = summary.strip() if isinstance(summary, str) and summary.strip() else description
    return ToolUseStart(
        name,
        str(call.get("id") or name),
        first_line(summary, SUMMARY_CHARS),
        command[:COMMAND_CHARS],
        raw_target(call.get("x_target"), args),
        background_command(args if isinstance(args, str) else ""),
    )


def _image(value: Any) -> ImageDelta | None:
    """解不开的图片直接丢弃：base64 不合法或不是图片类型。"""
    image = _obj(value)
    mime, data = image.get("mime_type"), image.get("data")
    if not isinstance(mime, str) or not mime.startswith("image/") or not isinstance(data, str):
        return None
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not raw:
        return None
    return ImageDelta(str(image.get("name") or "image"), mime, str(image.get("alt") or ""), raw)


def _obj(value: Any) -> dict[str, Any]:
    """不是 JSON 对象就当空对象，省得每处都写 isinstance。"""
    return value if isinstance(value, dict) else {}
