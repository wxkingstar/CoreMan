"""OpenCode Go 的额度：官方用量接口，用席位的 API Key 读，不消耗模型额度。

`GET https://opencode.ai/inference/go/v1/usage`（Bearer 为 Go 的 API Key）返回
`{"usage": {"rolling": {...}, "weekly": {...}, "monthly": {...}}}`，每项有 status（ok /
rate-limited）、percent（已用 0–100 的整数）、resetsAt（ISO 8601）；401 是 Key 无效，403 是没有
Go 订阅。rolling 是 5 小时窗口，weekly 是每周（周一 00:00 UTC 重置）；平台每个实例只有这两个窗口，
月额度不上报。与 CLI 版本无关。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx

from .agent import OperationError
from .seats import OPENCODE_PROVIDER, opencode_auth_file

USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
WINDOWS = {"rolling": "five_hour", "weekly": "seven_day"}
MAX_BODY = 64 * 1024


def seat_key(env: dict) -> str:
    """该环境（席位）的 OpenCode Go API Key；没有时为空。"""
    try:
        data = json.loads(opencode_auth_file(env).read_text())
    except (OSError, ValueError):
        return ""
    entry = data.get(OPENCODE_PROVIDER) if isinstance(data, dict) else None
    key = entry.get("key") if isinstance(entry, dict) else None
    return key.strip() if isinstance(key, str) else ""


def opencode_go_limits(env: dict) -> dict:
    key = seat_key(env)
    if not key:
        raise OperationError("该席位没有 OpenCode Go 的 API Key")
    try:
        response = httpx.get(USAGE_URL, headers={"Authorization": f"Bearer {key}"}, timeout=15)
    except httpx.HTTPError:
        raise OperationError("读取 OpenCode Go 额度失败") from None
    if response.status_code == 401:
        raise OperationError("OpenCode Go 的 API Key 无效")
    if response.status_code == 403:
        raise OperationError("这个 API Key 没有 OpenCode Go 订阅")
    if response.status_code != 200 or len(response.content) > MAX_BODY:
        raise OperationError(f"读取 OpenCode Go 额度失败（HTTP {response.status_code}）")
    try:
        usage = response.json().get("usage")
    except (ValueError, AttributeError):
        usage = None
    if not isinstance(usage, dict):
        raise OperationError("OpenCode Go 额度格式不正确")
    return usage_windows(usage)


def usage_windows(usage: dict) -> dict:
    """用量接口的 usage 换成平台的两个窗口。"""
    out: dict = {}
    for meter, name in WINDOWS.items():
        window = usage.get(meter)
        if not isinstance(window, dict):
            continue
        percent = window.get("percent")
        if not isinstance(percent, int | float) or isinstance(percent, bool):
            continue
        resets_at = None
        try:
            moment = datetime.fromisoformat(str(window.get("resetsAt")).replace("Z", "+00:00"))
            if moment.tzinfo is not None:
                resets_at = moment.astimezone(timezone.utc).isoformat()  # noqa: UP017 3.10
        except ValueError:
            pass
        out[name] = {
            "used_percentage": min(100.0, max(0.0, float(percent))),
            "resets_at": resets_at,
        }
    if not out:
        raise OperationError("OpenCode Go 额度窗口缺失")
    return out
