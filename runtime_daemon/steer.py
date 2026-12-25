"""中途插话（驱动的 POST /steer）：给会话正在跑的那一轮补一句话。放行哪些后端与请求体的检查。"""

from __future__ import annotations

import re

from . import live

PATH = ("POST", "/steer")
PROVIDERS = frozenset({"claude", "codex", "antigravity"})
STEER_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
MAX_TEXT_CHARS = 100_000
PARTS = ("text", "image_url", "file_url")
# 驱动等 CLI 答复最多 10 秒。
TIMEOUT = 20.0


def validate(data: object) -> dict:
    """检查请求体，返回原样转发的内容（只留驱动认的字段）。"""
    if not isinstance(data, dict):
        raise ValueError("请求体必须是对象")
    sid, steer_id = data.get("session_id"), data.get("steer_id")
    if not isinstance(sid, str) or not live.SESSION_ID.fullmatch(sid):
        raise ValueError("会话标识无效")
    if not isinstance(steer_id, str) or not STEER_ID.fullmatch(steer_id):
        raise ValueError("插话标识无效")
    if "content" in data:
        return {"session_id": sid, "steer_id": steer_id, "content": _parts(data["content"])}
    text = data.get("text")
    if not isinstance(text, str) or not text or len(text) > MAX_TEXT_CHARS:
        raise ValueError("插话内容无效")
    return {"session_id": sid, "steer_id": steer_id, "text": text}


def _parts(content: object) -> list:
    """带图片、文件的一条：和一轮对话的消息内容同一种写法。"""
    if not isinstance(content, list) or not content:
        raise ValueError("插话内容无效")
    for part in content:
        if not isinstance(part, dict) or part.get("type") not in PARTS:
            raise ValueError("插话内容无效")
    return content
