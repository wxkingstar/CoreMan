"""定时执行跑完了，但任务要的结果没有做成（数据源不可用、没有权限、该写的没写）。

执行时的约束提示词要求模型在这种情况下以单独一行 `CRON_INCOMPLETE: 原因` 结尾。平台据此把
这次执行记成「未完成」而不是「成功」，推送里写明原因，并私聊提醒任务创建者。标记行不进推送正文。
"""

from __future__ import annotations

import re

MARKER = "CRON_INCOMPLETE"
REASON_MAX = 200
# 只认回复末尾的那一行：正文里引用到这个词不算。
_TAIL = re.compile(rf"\n?[ \t]*`?{MARKER}`?[ \t]*[:：][ \t]*(?P<reason>[^\n]*)\s*\Z")


def split(reply: str) -> tuple[str, str | None]:
    """(去掉标记行的正文, 未完成的原因)；没有标记时原因为 None。"""
    match = _TAIL.search(reply)
    if match is None:
        return reply, None
    reason = match.group("reason").strip().strip("`").strip() or "未说明原因"
    return reply[: match.start()].rstrip(), reason[:REASON_MAX]
