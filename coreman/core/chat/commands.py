"""内置命令关键字。"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Literal

RESET_WORDS = ("reset", "new", "clear", "重置", "重置会话", "清空")
STOP_WORDS = ("stop", "停止", "暂停", "停")
HELP_WORDS = ("help", "帮助", "?", "？")
# 群聊旁听：群里 @ 机器人说这些，它在这个群暂时只在被 @ 时说话 / 恢复主动发言。
QUIET_WORDS = ("安静", "别说话", "闭嘴", "quiet", "mute")
UNQUIET_WORDS = ("可以说话了", "unmute")
GATEWAY_COMMANDS = ("reset", "stop")
CANCEL_WORDS = ("取消", "cancel")
# 正在做他交代的事时问这些：平台直接回进度，不进模型。只认整句。
PROGRESS_WORDS = frozenset(
    {
        *("到哪了", "到哪儿了", "到哪里了", "到哪一步了", "做到哪了", "做到哪儿了", "做到哪一步了"),
        *(
            "现在到哪了",
            "现在到哪一步了",
            "现在做到哪了",
            "进度",
            "进度如何",
            "进度怎么样",
            "什么进度",
        ),
        *(
            "现在什么进度",
            "进展如何",
            "进展怎么样",
            "进展怎么样了",
            "怎么样了",
            "还要多久",
            "还需要多久",
        ),
        *(
            "好了吗",
            "好了没",
            "做完了吗",
            "做完了没",
            "完成了吗",
            "还没好吗",
            "还在做吗",
            "还没做完吗",
        ),
        *("progress", "status", "howsitgoing", "howfar", "areyoudone", "doneyet"),
        *("進捗は", "進捗", "どうなった", "まだですか", "終わりましたか"),
    }
)
Command = Literal["reset", "stop", "help", "quiet", "unquiet"]
_KEEP = {"\n", "\r", "\t", " "}


def normalize(text: str) -> str:
    kept = "".join(ch for ch in text if ch in _KEEP or not unicodedata.category(ch).startswith("C"))
    return kept.strip().lower()


def strip_mention(text: str, bot_name: str, others: Iterable[str] = ()) -> str:
    """去掉群里 @机器人 留下的名字，后面的命令匹配才认得出 `@机器人 stop`。

    `others`：消息里 @ 到的人；名字以机器人的名字开头的（小助 / 小助手）不能截掉半个。
    """
    if not bot_name:
        return text
    longer = {n[len(bot_name) :] for n in others if n.startswith(bot_name) and n != bot_name}
    guard = f"(?!{'|'.join(map(re.escape, longer))})" if longer else ""
    return re.sub(rf"@{re.escape(bot_name)}{guard}\s?", "", text)


def command_text(text: str) -> str:
    """命令匹配用的文本。飞书斜杠指令把所选指令作为普通文本「/new」发来：去掉一个前导斜杠。"""
    s = normalize(text)
    return s[1:].strip() if s.startswith("/") else s


def classify_command(text: str) -> Command | None:
    s = command_text(text)
    if not s:
        return None
    if s in RESET_WORDS:
        return "reset"
    if s in HELP_WORDS:
        return "help"
    if s in QUIET_WORDS:
        return "quiet"
    if s in UNQUIET_WORDS:
        return "unquiet"
    if re.sub(r"[^\w一-鿿]", "", s) in STOP_WORDS:
        return "stop"
    return None


def asks_progress(text: str) -> bool:
    """整句就是在问进度；「订单做到哪了」这类是要 AI 去查，不算。"""
    return re.sub(r"[\W_]", "", normalize(text)).rstrip("呀啊呢") in PROGRESS_WORDS


def is_cancel_word(text: str) -> bool:
    """待答交互的取消词：精确匹配（去首尾空白与不可见字符、lower）。

    只认整句「取消 / cancel」：「取消订单」是要 AI 干活，不是要退出这一轮提问。
    """
    return normalize(text).lower() in CANCEL_WORDS
