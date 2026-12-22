"""长任务卡片的「死活」信号：开始时间、最后动作、已知的长等待、静默、疑似卡住与中断。

数据全部来自平台自己看得到的事件（worker 收到的 SSE 帧、收尸与恢复的终态），运行中不调用
模型、不定时刷新卡片：网关每轮推送时按 `task_streams.activity` 算出状态行，和上次推上去的
不一样才改卡片（时间只精确到分钟，所以一个任务通常每分钟最多改一次，静默时只多改一两次）。

`activity` 的形状（缺省都可以没有）::

    {"at": ISO 时间, "label": "运行命令：等 CI 跑完",
     "until": ISO 时间, "expect": "通常 5–10 分钟",   # 已知长等待：预计结束前不报静默
     "step": "运行命令：等 CI 跑完",                    # 最近一次工具动作：之后写回复、思考也留着
     "stuck": true,                                   # worker 判定命令行长时间没有任何输出
     "interrupted": "运行节点 2 分钟没有响应"}          # 终态：卡片标红并在群里 @ 提问人

状态行是飞书卡片的 markdown：时间写成 `<local_datetime>`，由飞书客户端按看的人设备时区显示
（同一张卡，北京的人看到北京时间，美国的人看到美国当地时间）；动作说明转义后再放进去。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from coreman.core.i18n.messages import msg

# 这么久没有新动作，状态行改成 ⚠️（已知长等待在预计结束前不算）。
QUIET_SECONDS = 5 * 60
# 这么久没有新动作、又不在已知长等待里：另发一条消息提醒提问人（见 `quiet_notice`），每轮一次。
QUIET_NOTIFY_SECONDS = 10 * 60
# 命令行这么久一个事件都没有、又不在已知长等待里：状态行标「疑似卡住」，只提示不中断。
STUCK_SECONDS = 15 * 60
# 一个事件都没有、又不在已知长等待里这么久：平台判断卡住了，自动停掉这一轮并说明原因。
# 前台命令（如 Claude 的 Bash）本身最长 10 分钟，这么久没动静基本是真卡住。
STUCK_STOP_SECONDS = 40 * 60
# 状态行里动作说明的长度上限：面板标题在手机上一行放不下太长的字。
LABEL_CHARS = 36
# 消息列表预览里动作说明的长度上限（预览只显示一行）。
PREVIEW_CHARS = 40
SUMMARY_CHARS = 80
COMMAND_CHARS = 400
# 离现在这么久就带上日期。服务端不知道看的人在哪个时区，判断不了是不是「同一天」，按时间差算。
DATE_AFTER = timedelta(hours=12)

DONE_HEADING = "🤔 思考过程"
INTERRUPTED_PREFIX = "❌ 已中断："

# 中断原因：和已有的终态一一对应。
REASON_WORKER_LOST = "处理进程失联"
REASON_RELAY_SILENT = "运行节点 2 分钟没有响应"
REASON_RELAY_INTERRUPTED = "运行节点连接中断"
REASON_HARD_TTL = "超过单次最长运行时间"
REASON_RECOVERED = "处理没有正常结束"
REASON_STUCK = f"{STUCK_STOP_SECONDS // 60} 分钟没有任何动静，已自动停止"

# 不认识的工具的动作名。
OTHER_ACTION = "调用工具"
# 工具名 → 人话动作；不认识的工具统一叫「调用工具」，状态行不露内部工具名。
_TOOL_ACTIONS = {
    "bash": "运行命令",
    "shell": "运行命令",
    "run_command": "运行命令",
    "read": "读文件",
    "read_file": "读文件",
    "write": "改文件",
    "write_file": "改文件",
    "edit": "改文件",
    "edit_file": "改文件",
    "multiedit": "改文件",
    "file_change": "改文件",
    "apply_patch": "改文件",
    "notebookedit": "改文件",
    "grep": "搜索",
    "glob": "搜索",
    "list": "搜索",
    "websearch": "查网页",
    "web_search": "查网页",
    "webfetch": "查网页",
    "task": "派子任务",
    "agent": "派子任务",
    "todowrite": "更新计划",
    "update_plan": "更新计划",
    "update_steps": "更新计划",
}


def tool_action(name: str) -> str:
    return _TOOL_ACTIONS.get(name.lower(), OTHER_ACTION)


@dataclass(frozen=True)
class LongWait:
    """一条已知的长等待：说明、通常要多久（秒）。"""

    what: str
    low: int
    high: int

    @property
    def expect(self) -> str:
        if self.low == self.high:
            return f"约 {_minutes(self.high)}"
        return f"通常 {self.low // 60}–{_minutes(self.high)}"


def _minutes(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} 秒"
    minutes = round(seconds / 60)
    return f"{minutes} 分钟"


_SLEEP = re.compile(r"\bsleep\s+([0-9]{1,6})(s|m|h)?\b")
_RULES: tuple[tuple[re.Pattern[str], LongWait], ...] = (
    (re.compile(r"\bgh\s+run\s+watch\b"), LongWait("等 GitHub Actions 跑完", 300, 600)),
    (re.compile(r"\bgh\s+pr\s+checks\b[^\n|;&]*--watch\b"), LongWait("等 PR 检查跑完", 300, 600)),
    (re.compile(r"\bkubectl\s+rollout\s+status\b"), LongWait("等部署滚动完成", 60, 300)),
)
# sleep 太短不算长等待：一分钟内本来就不会报静默。
_SLEEP_MIN_SECONDS = 60
_SLEEP_MAX_SECONDS = 6 * 3600


# 让命令行在后台等结果的工具：开了之后可能很久都没有新事件，在它的期限内不算卡住。
# Monitor 默认 30 分钟到期；TaskOutput / BashOutput 最多等 10 分钟。
_TOOL_WAITS = {
    "monitor": LongWait("等后台监控的结果", 60, 30 * 60),
    "taskoutput": LongWait("等后台任务的输出", 30, 10 * 60),
    "bashoutput": LongWait("等后台命令的输出", 30, 10 * 60),
}


def tool_wait(name: str) -> LongWait | None:
    return _TOOL_WAITS.get(name.lower())


# Antigravity 的 run_command 超过 WaitMsBeforeAsync 还没跑完就转到后台，命令行等它做完再接着说
# （agy 1.5.20 实测：说完「已开始」之后整段没有事件，命令结束才续上）。这个参数几乎每条命令都带，
# 看不出哪条真要跑很久，所以只当 10 分钟的等待：再久就和别的命令一样提醒、标疑似卡住、到点停。
# 认得出的长等待（`_RULES`、sleep）仍按各自的时长算。
BACKGROUND_COMMAND_WAIT = LongWait("等后台命令跑完", 60, 10 * 60)


def background_command(arguments: str) -> bool:
    """工具参数里带 `WaitMsBeforeAsync`：命令可能转到后台、命令行等它做完（Antigravity）。"""
    if "WaitMsBeforeAsync" not in arguments:
        return False
    try:
        parsed: Any = json.loads(arguments)
    except ValueError:
        return False
    return isinstance(parsed, dict) and "WaitMsBeforeAsync" in parsed


def long_wait(command: str) -> LongWait | None:
    """按关键词认出已知的长等待；认不出返回 None。多条命令连在一起时取最长的那个。"""
    if not command:
        return None
    found: list[LongWait] = [wait for pattern, wait in _RULES if pattern.search(command)]
    for match in _SLEEP.finditer(command):
        seconds = int(match.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[match.group(2) or ""]
        if _SLEEP_MIN_SECONDS <= seconds <= _SLEEP_MAX_SECONDS:
            found.append(LongWait(f"等待 {_minutes(seconds)}", seconds, seconds))
    return max(found, key=lambda wait: wait.high, default=None)


def tool_detail(arguments: str) -> tuple[str, str]:
    """老节点没有 summary 时从工具参数里取：(说明, 命令)。Codex / OpenCode 的参数里本来就有。"""
    if not arguments:
        return "", ""
    try:
        parsed: Any = json.loads(arguments)
    except ValueError:
        return "", ""
    if not isinstance(parsed, dict):
        return "", ""
    # Antigravity 的 run_command 把命令放在 CommandLine。
    command = parsed.get("command") or parsed.get("CommandLine")
    if isinstance(command, list):
        command = " ".join(str(part) for part in command)
    description = parsed.get("description")
    return (
        str(description).strip() if isinstance(description, str) else "",
        str(command).strip() if isinstance(command, str) else "",
    )


def first_line(text: str, limit: int) -> str:
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    return clip(line, limit)


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def clock(at: datetime, now: datetime) -> str:
    """绝对时间，按看的人设备时区显示：离现在不到 12 小时只写 时:分，再久带上日期。"""
    # 截到整分钟：同一分钟里的事件算出同一个状态行，不多改卡片。
    millisecond = int(at.timestamp()) // 60 * 60_000
    shown = _local_datetime(millisecond, "time")
    if abs(now - at) < DATE_AFTER:
        return shown
    return f"{_local_datetime(millisecond, 'date_short')} {shown}"


def _local_datetime(millisecond: int, format_type: str) -> str:
    return (
        f"<local_datetime millisecond='{millisecond}' format_type='{format_type}'></local_datetime>"
    )


def escape_markdown(text: str) -> str:
    """ASCII 标点一律写成 HTML 实体：命令、文件名里的 * _ < [ 等不被当成 markdown 或标签。"""
    return "".join(_entity(c) if c.isascii() and not c.isalnum() and c != " " else c for c in text)


def _entity(char: str) -> str:
    return f"&#{ord(char)};"


def tool_activity(
    name: str, summary: str, command: str, now: datetime, *, background: bool = False
) -> tuple[dict[str, Any], str]:
    """一次工具开始的 activity 与思考区那一行（不含 🔧）。

    说明优先用节点给的 summary，其次命令首行；都没有就只写动作（老节点）。
    `background`：命令可能转到后台、命令行等它做完（见 `background_command`）。
    """
    action = tool_action(name)
    wait = (
        long_wait(command) or tool_wait(name) or (BACKGROUND_COMMAND_WAIT if background else None)
    )
    # Codex 没有人写的说明，节点拿命令本身充当 summary：认得出的长等待用规则里的说法更好懂。
    if summary and wait and summary.rstrip("…") in command:
        summary = ""
    detail = summary or (wait.what if wait else "") or first_line(command, SUMMARY_CHARS)
    activity: dict[str, Any] = {
        "at": iso(now),
        "label": f"{action}：{detail}" if detail else action,
    }
    line = f"**{action}**：{detail}" if detail else f"**{name}**"
    if wait is not None:
        activity["until"] = iso(now + timedelta(seconds=wait.high))
        activity["expect"] = wait.expect
        line += f"（{wait.expect}）"
    return activity, line


def heading(running_since: datetime | None, activity: dict[str, Any], now: datetime) -> str:
    """运行中的状态行（markdown）。"""
    at = parse_time(activity.get("at"))
    label = escape_markdown(clip(str(activity.get("label") or ""), LABEL_CHARS))
    suffix = f"（{label}）" if label else ""
    if at is not None and activity.get("stuck"):
        return f"⚠️ 疑似卡住：{clock(at, now)} 后没有任何输出{suffix}"
    until = parse_time(activity.get("until"))
    waiting = until is not None and now < until
    if at is not None and not waiting and (now - at).total_seconds() >= QUIET_SECONDS:
        return f"⚠️ {clock(at, now)} 后没有新动作{suffix}"
    parts = ["⏳ 进行中"]
    if running_since is not None:
        parts.append(f"{clock(running_since, now)} 开始")
    if at is not None:
        parts.append(f"最后动作 {clock(at, now)}{suffix}")
    if waiting and until is not None:
        expect = str(activity.get("expect") or "")
        parts.append(f"{expect} · 预计 {clock(until, now)} 前" if expect else "")
    return " · ".join(part for part in parts if part)


def preview(activity: dict[str, Any] | None, now: datetime) -> str:
    """运行中这条回复在消息列表里的预览（纯文本）：最后动作、静默或疑似卡住。

    还没有动作时返回空串，保留飞书流式期间默认的「[生成中...]」。
    """
    activity = activity or {}
    at = parse_time(activity.get("at"))
    label = clip(str(activity.get("label") or "").strip(), PREVIEW_CHARS)
    if at is None or not label:
        return ""
    if activity.get("stuck"):
        return f"⚠️ 疑似卡住：{label}"
    until = parse_time(activity.get("until"))
    waiting = until is not None and now < until
    if not waiting and (now - at).total_seconds() >= QUIET_SECONDS:
        return f"⚠️ 一段时间没有新动作：{label}"
    return f"⏳ {label}"


def final_heading(activity: dict[str, Any]) -> str:
    reason = activity.get("interrupted")
    if isinstance(reason, str) and reason:
        return INTERRUPTED_PREFIX + reason
    background = activity.get("background")
    if isinstance(background, dict) and background.get("state"):
        # 进了后台阶段的一轮：标题跟着后台的状态走（已开工 / 全部完成 / 停止），不用 ✅。
        from coreman.core.chat import background_runs

        tasks = [t for t in background.get("tasks") or [] if isinstance(t, dict)]
        return background_runs.heading(str(background["state"]), tasks)
    return DONE_HEADING


def status_heading(
    *,
    running_since: datetime | None,
    activity: dict[str, Any] | None,
    complete: bool,
    now: datetime,
) -> str:
    activity = activity or {}
    return final_heading(activity) if complete else heading(running_since, activity, now)


def interrupt_reason(error_code: str | None, error_message: str | None) -> str | None:
    """worker 自己收尾时，哪些失败算「中断」（卡片标红、@ 提问人）。"""
    if error_code == "run_interrupted":
        return REASON_RELAY_INTERRUPTED
    if error_code == "hard_ttl":
        return REASON_HARD_TTL
    if error_code == "stuck_timeout":
        return REASON_STUCK
    if error_code == "RelayError" and "秒无字节" in (error_message or ""):
        return REASON_RELAY_SILENT
    return None


def interrupted_activity(activity: dict[str, Any] | None, reason: str) -> dict[str, Any]:
    """收尸、恢复这类平台替任务收尾的路径：保留最后动作，记下中断原因。"""
    kept = {k: v for k, v in (activity or {}).items() if k not in ("until", "stuck")}
    return {**kept, "interrupted": reason}


def interrupt_closing(
    what: str,
    locale: str = "zh",
    *,
    resumable: bool,
    kept: str | None = None,
    **params: object,
) -> str:
    """一轮被打断时给用户的收尾说明，各处同一个句式：发生了什么 + 已完成的内容在哪 + 下一步。

    `what`、`kept` 是文案键。`resumable`：运行时这一轮有过输出，会话里记着做到了哪，回复
    「继续」接得上；一点输出都没有的，会话里可能连这条消息都没有，只能请对方重新发送。
    """
    text = msg(what, locale, **params)
    if not resumable:
        return text + msg("interrupt_resend", locale)
    if kept:
        text += msg(kept, locale)
    return text + msg("interrupt_continue", locale)


def interrupt_notice(reason: str) -> str:
    """群里 @ 提问人的那一句：只提醒，内容在哪、下一步怎么做以卡片上的收尾说明为准。"""
    return msg("interrupt_group_notice", reason=reason)
