"""工具轨迹：一轮里 agent 调过哪些工具、各自动了什么。只记工具名和操作对象，不记工具输出。

换到另一种底座时原生会话带不过去，新会话只看得到问答原文，不知道之前实际做过什么。每轮把
轨迹记在对话记录上（`chat_logs.tool_trace`）：生成接续摘要时一并交给摘要模型，额度中断后
续跑的一轮也看得到被打断的那一轮做过什么。

操作对象取自流里工具调用帧已有的内容：驱动直接给的 `x_target`，没有就从参数里按常见的键取
（文件路径、命令、检索词、网址），再没有就用驱动给的一句话说明。先过出站闸门再截短：先截短的话，
被截掉一半的凭据就认不出来了。每条带 `t`：这次调用开始时距这一轮开始的秒数，前后两条相减大致
就是一次调用（含模型思考）用的时间，用来看一轮的时间花在哪。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

# 一轮最多记这么多条，超出时丢最早的：被打断的一轮里，最后做的事最要紧。
MAX_ENTRIES = 200
NAME_CHARS = 80
TARGET_CHARS = 120
# 过闸门之前保留的长度：留足余量，开头 TARGET_CHARS 个字符里出现的凭据都还是完整的。
RAW_CHARS = 2000
# 这一轮挂了本人的飞书 / 企微个人工具时，平台在轨迹开头记的一条（`{"tool": PERSONAL_MARK}`）：
# 调没调、驱动报的工具名认不认得出都记，接续摘要按它挡掉整个会话（见 core/chat/handoff.py）。
# 它不是一次调用：写成一行时不出现。
PERSONAL_MARK = "__personal__"

# 参数里可能是操作对象的键（去掉下划线、转小写后比较），按优先级排。
_KEYS = (
    "filepath",
    "notebookpath",
    "absolutepath",
    "targetfile",
    "command",
    "commandline",
    "cmd",
    "pattern",
    "query",
    "url",
    "path",
)

_ENV_WORDS = "TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIAL"
_QUERY_NAMES = (
    "token|access_token|api_key|apikey|key|secret|password|sig|signature"
    "|x-amz-signature|x-amz-credential"
)
_FLAGS = "password|passwd|pass|token|api-key|apikey|secret|client-secret|access-key"
# 出站闸门只认本轮的凭据字面值；轨迹还会进对话记录、交给外部模型，所以再按常见写法
# 把凭据部分换成 ***。每条 (正则, 替换)；输入已限制在 RAW_CHARS 以内。
# 以字母开头的写法前面不用 `\b`：它把汉字也算作单词字符，紧挨着中文时会匹配不上。
_MASKS: tuple[tuple[re.Pattern[str], str], ...] = (
    # 认证头：Authorization / Proxy-Authorization（可带一个认证方案词）。
    (
        re.compile(r"((?:proxy-)?authorization\s*:\s*)(?:\w+\s+)?[^\s'\"]+", re.I),
        r"\1***",
    ),
    # 其他以 -Token / -Key / -Secret 结尾的头，如 X-Api-Key。
    (re.compile(r"(\b[\w-]*-(?:token|key|secret)\s*:\s*)[^\s'\"]+", re.I), r"\1***"),
    # 命令行参数：--flag=值、--flag 值。
    (re.compile(rf"(--(?:{_FLAGS}))(?:=|\s+)[^\s'\"]+", re.I), r"\1=***"),
    # mysql / mysqldump 的 -p口令（紧跟在 -p 后，可带引号；命令放在 JSON 里时引号前有反斜杠）。
    (
        re.compile(
            r"((?<![A-Za-z0-9_])mysql(?:dump)?\s(?:[^|;&]*?\s)?-p)"
            r"(?:'[^']+(?:'|$)|\\\"(?:(?!\\\").)+(?:\\\"|$)|\"[^\"]+(?:\"|$)|[^\s'\"\\-][^\s'\"]*)",
            re.S,
        ),
        r"\1***",
    ),
    # 环境变量赋值：名字里带口令类的词。
    (
        re.compile(rf"(\b\w*(?:{_ENV_WORDS})\w*=)(?:\"[^\"]*\"|'[^']*'|\S+)", re.I),
        r"\1***",
    ),
    # 网址查询参数。
    (re.compile(rf"([?&](?:{_QUERY_NAMES})=)[^&\s'\"#]+", re.I), r"\1***"),
    # 网址里的 user:password@。
    (
        re.compile(r"((?<![A-Za-z0-9_])[a-z][a-z0-9+.-]*://[^/\s:@]+:)[^/\s@]+@", re.I),
        r"\1***@",
    ),
    # 私钥：从起始行到结尾。
    (re.compile(r"-----BEGIN.*", re.S), "***"),
)


def mask(text: str) -> str:
    """按上面的常见写法把凭据部分换成 ***（出站闸门之外的又一道）。调用方先把长度限制在合理范围。"""
    for pattern, replacement in _MASKS:
        text = pattern.sub(replacement, text)
    return text


def _first_line(text: str) -> str:
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    return line[:RAW_CHARS]


def _text(value: Any) -> str:
    if isinstance(value, list):
        # Codex 的命令可能是参数数组。
        value = " ".join(str(part) for part in value)
    return _first_line(value) if isinstance(value, str) else ""


def _changed_files(value: Any) -> str:
    """Codex 的 file_change：`[{"path", "kind"}]`，取第一个路径并注明还有几个。"""
    if not isinstance(value, list):
        return ""
    paths = [
        item["path"]
        for item in value
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    ]
    if not paths:
        return ""
    more = f" 等 {len(paths)} 个文件" if len(paths) > 1 else ""
    return _first_line(paths[0]) + more


def raw_target(explicit: Any, arguments: Any) -> str:
    """一次工具调用的操作对象（未脱敏、未截到最终长度）；认不出来返回空串。

    Args:
        explicit: 驱动直接给的 `x_target`
        arguments: 工具参数的 JSON 字符串
    """
    if isinstance(explicit, str) and explicit.strip():
        return _first_line(explicit)
    if not isinstance(arguments, str) or not arguments:
        return ""
    try:
        parsed: Any = json.loads(arguments)
    except ValueError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    found = {str(key).replace("_", "").lower(): value for key, value in parsed.items()}
    for key in _KEYS:
        text = _text(found.get(key))
        if text:
            return text
    return _changed_files(found.get("changes"))


def _encodable(text: str) -> str:
    # NUL：PostgreSQL 的 JSONB 不收 \u0000，一条带 NUL 的轨迹会让整行对话记录写不进去。
    return text.encode("utf-8", "replace").decode("utf-8").replace("\x00", "")


def add(
    trace: list[dict[str, Any]],
    *,
    name: str,
    target: str,
    summary: str,
    redact: Callable[[str | None], str | None],
    at: float | None = None,
) -> None:
    """往这一轮的轨迹里记一条。`redact` 是这一轮的出站闸门（`TaskContext.redact`）；
    `at` 是这次调用开始时距这一轮开始的秒数。"""
    # 先去掉无法编码的字符（孤立代理项），否则后面写库、发请求会抛 UnicodeEncodeError。
    name = _encodable(name)
    cleaned = mask((redact(_encodable(target or summary)) or "").strip())
    if len(cleaned) > TARGET_CHARS:
        cleaned = cleaned[: TARGET_CHARS - 1] + "…"
    entry: dict[str, Any] = {"tool": name[:NAME_CHARS], "target": cleaned}
    if at is not None:
        entry["t"] = round(max(at, 0.0), 1)
    trace.append(entry)
    if len(trace) > MAX_ENTRIES:
        del trace[: len(trace) - MAX_ENTRIES]


def render(trace: Any, *, last: int | None = None) -> str:
    """把一轮的轨迹写成一行；没有轨迹（或存的不是预期的结构）返回空串。

    `last` 给了就只写最后这么多次调用，前面注明略去了几次。
    """
    if not isinstance(trace, list):
        return ""
    parts = []
    for item in trace:
        if not isinstance(item, dict) or not isinstance(item.get("tool"), str):
            continue
        if item["tool"] == PERSONAL_MARK:
            continue
        target = item.get("target")
        named = isinstance(target, str) and target
        parts.append(f"{item['tool']}（{target}）" if named else item["tool"])
    if last is not None and len(parts) > last:
        parts = [f"（更早的 {len(parts) - last} 次调用略）", *parts[-last:]]
    return "；".join(parts)
