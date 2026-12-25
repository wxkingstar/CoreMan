"""所有者私聊里要留给自己那一轮的话：不并进、也不插进别的一轮。

平台自己截下的命令（停用、上下班、跳过冷启动、看板、不开缺口）进了模型就没人处理；「现在处理 F012」
「开通 G003」那一轮要附上对应的说明，并进别的轮次就丢了。
"""

from __future__ import annotations

from coreman.core.assistants import digest, gaps

STOP = frozenset({"停用助理", "/停用助理"})
SHIFT_ON = frozenset({"上班", "/上班"})
SHIFT_OFF = frozenset({"下班", "/下班"})
# 只在冷启动进行中才截下；其余时候是一句普通的话。
SKIP = frozenset({"跳过", "/跳过"})
BOARD = frozenset({"看板", "/看板", "有什么事"})
_WORDS = STOP | SHIFT_ON | SHIFT_OFF | SKIP | BOARD


def keeps_own_turn(text: str) -> bool:
    clean = text.strip()
    return clean in _WORDS or any(
        seq(clean) is not None for seq in (gaps.decline_seq, gaps.open_seq, digest.now_seq)
    )
