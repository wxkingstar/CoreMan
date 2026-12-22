"""Process text collection; channel renderers apply display limits."""

from __future__ import annotations

import time
from collections.abc import Callable


def _escape_steps(text: str) -> str:
    """工具输出会原样写进来：行首的 🔧 前加个空格，免得被数成一步（`busy_choice` 按行首认）。"""
    return text.replace("\n🔧", "\n 🔧")


class ThinkingCollector:
    """Preserve process text; each channel applies its own display budget."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.started_at = clock()
        self._lines: list[str] = []
        self._tail: str | None = None

    def _flush(self) -> None:
        if self._tail is not None:
            # 驱动常以空行开头接着写工具参数：去掉开头的空白，免得 💭 单独占一行。
            if self._tail.strip():
                self._lines.append("💭 " + _escape_steps(self._tail.lstrip()))
            self._tail = None

    def add_start(self, content: str) -> None:
        self._flush()
        self._lines.append("🤔 " + content)

    def add_tool_call(self, name: str, line: str = "") -> None:
        """`line` 是写好的整行（不含 🔧，带上「在等什么」）；不给照旧只写工具名。"""
        self._flush()
        self._lines.append("🔧 " + (line or f"**{name}**"))

    def add_generating(self, text: str) -> None:
        self._tail = (self._tail or "") + text

    def add_end(self, content: str, now: float | None = None) -> None:
        self._flush()
        duration = (self.clock() if now is None else now) - self.started_at
        self._lines.append(f"✨ {content}（总耗时{duration:.0f}s）")

    @property
    def step_count(self) -> int:
        return len(self._lines) + int(bool(self._tail and self._tail.strip()))

    def to_markdown(self) -> str:
        pending = (self._tail or "").lstrip()
        lines = [*self._lines, "💭 " + _escape_steps(pending)] if pending else self._lines
        return "\n".join(lines)
