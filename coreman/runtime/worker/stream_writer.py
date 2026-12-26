"""把处理中的思考与正文按节流写入 task_streams。

每次写都是一个独立的短事务：对话本身在 relay 上跑几十分钟，绝不能让一条长事务
占着连接、也不能让写库失败的回滚牵连已经收到的增量。节流有两道闸——距上次写不足
`min_interval` 不写、内容一个字没变也不写——避免工具刷屏时把 task_streams 写爆。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from coreman.core.bus import streams
from coreman.core.chat import liveness
from coreman.core.db import outage
from coreman.core.relay.sse import paragraph_gap
from coreman.core.wecom.thinking import ThinkingCollector
from coreman.runtime.worker.context import TaskContext


class StreamWriter:
    """一个任务一份的流状态缓冲。

    Attributes:
        thinking: 思考步骤收集器（🤔/💭/🔧/✨ 四类步骤）
        pending_text: 已累计的正文
        boundaries: 工具调用处的正文切分点，网关按它分段推送
        extra_lines: 排队 / 预警一类的提示行，恒排在思考区最前面
        plan: agent 自己的任务清单（最后一份），[{"text", "status"}]
        activity: 卡片状态行的数据（最后动作、已知长等待、疑似卡住），见 core/chat/liveness.py
        interrupted: 收尾时的中断原因；有值时随终态写进 activity，网关把卡片标红
        background: 后台阶段的区块数据（`background_runs.view` 的形状，进入前只有 tasks）；
            随 activity 的 `background` 键写库，网关据此渲染卡片区块与标题
    """

    def __init__(self, ctx: TaskContext, *, min_interval: float = 0.5) -> None:
        self.ctx, self.min_interval = ctx, min_interval
        self.thinking = ThinkingCollector(clock=ctx.clock)
        self.pending_text = ""
        self.boundaries: list[int] = []
        self.extra_lines: list[str] = []
        self.plan: list[dict[str, str]] = []
        self.activity: dict[str, Any] = {}
        # 后台等结果的期限（Monitor 等）：之后写回复、思考会换掉 activity，期限要另外记着。
        self.waiting_until: datetime | None = None
        # 最近一次工具动作的说明：命令转到后台后还会写一句回复，「停在哪一步」要说的是那条命令。
        self.step = ""
        self.interrupted: str | None = None
        self.background: dict[str, Any] | None = None
        self._last_written: tuple[str, str, tuple[int, ...], str, str] | None = None
        self._last_flush = -1e9
        self.delivery: streams.Completion | None = None

    def add_text(self, delta: str) -> None:
        end = len(self.pending_text)
        if self.boundaries and self.boundaries[-1] == end:
            # 工具之后的正文是新一条 assistant 消息，另起一段；切分点挪到空行之后，
            # 下一段从正文开始，分段推送时不带前导空行。
            gap = paragraph_gap(self.pending_text, delta)
            if gap:
                self.pending_text += gap
                self.boundaries = [
                    len(self.pending_text) if b == end else b for b in self.boundaries
                ]
        self.pending_text += delta
        self._touch("写回复")

    def add_thinking(self, text: str) -> None:
        self.thinking.add_generating(text)
        # 节点把工具参数回显成思考（「工具参数 · …」）：那是同一个动作，不能把「在等什么」冲掉。
        if not text.lstrip("\n").startswith(_TOOL_ECHO):
            self._touch("思考")

    def add_tool(
        self, name: str, summary: str = "", command: str = "", *, background: bool = False
    ) -> None:
        activity, line = liveness.tool_activity(
            name,
            self.ctx.redact(summary) or "",
            self.ctx.redact(command) or "",
            _now(),
            background=background,
        )
        self.activity = activity
        self.step = activity["label"]
        until = liveness.parse_time(activity.get("until"))
        if until is not None and (background or liveness.tool_wait(name) is not None):
            self.waiting_until = max(until, self.waiting_until or until)
        self.thinking.add_tool_call(name, line)
        self.boundaries.append(len(self.pending_text))

    def _touch(self, label: str) -> None:
        self.activity = {"at": liveness.iso(_now()), "label": label}

    def check_stuck(self) -> bool:
        """命令行太久没有任何事件、又不在已知长等待里：标一次「疑似卡住」（只提示，不中断）。

        返回 True 表示这次新标上了，调用方要立即写库让卡片看得到。
        """
        now = _now()
        at = liveness.parse_time(self.activity.get("at"))
        if self.activity.get("stuck") or at is None or self._waiting(now):
            return False
        if (now - at).total_seconds() < liveness.STUCK_SECONDS:
            return False
        self.activity = {**self.activity, "stuck": True}
        return True

    def quiet_seconds(self) -> float:
        """离最后动作多久了；还没有动作、或在已知长等待里算 0。"""
        now = _now()
        at = liveness.parse_time(self.activity.get("at"))
        return 0.0 if at is None or self._waiting(now) else (now - at).total_seconds()

    def _waiting(self, now: datetime) -> bool:
        """在已知的长等待里：当前动作的预计结束时间，或者后台在等的结果还没到期。"""
        until = liveness.parse_time(self.activity.get("until"))
        return (until is not None and now < until) or (
            self.waiting_until is not None and now < self.waiting_until
        )

    def stuck_too_long(self) -> bool:
        """已经标了疑似卡住，又一直没有动静到 `STUCK_STOP_SECONDS`：该自动停了。"""
        now = _now()
        at = liveness.parse_time(self.activity.get("at"))
        return bool(
            self.activity.get("stuck")
            and at is not None
            and not self._waiting(now)
            and (now - at).total_seconds() >= liveness.STUCK_STOP_SECONDS
        )

    def set_plan(self, items: tuple[tuple[str, str], ...]) -> None:
        self.plan = [
            {"text": self.ctx.redact(text) or "", "status": status} for text, status in items
        ]

    def set_background(self, value: dict[str, Any] | None) -> None:
        self.background = value

    def _activity(self) -> dict[str, Any]:
        activity = {**self.activity, "step": self.step} if self.step else self.activity
        if self.background is None:
            return activity
        return {**activity, "background": self.background}

    def set_thinking_line(self, text: str) -> None:
        self.extra_lines.append(text)

    def thinking_md(self) -> str:
        md = self.thinking.to_markdown()
        joined = "\n".join([*self.extra_lines, md]) if self.extra_lines else md
        # 思考区照样是给人看的：工具名、参数回显里一样可能带上本轮凭据。
        return self.ctx.redact(joined) or ""

    def visible(self) -> tuple[str, list[int]]:
        """写库与推送用的正文和切分点。

        `pending_text` 自身保留原文（增量是往它后面追加的，改了就接不上），替换只发生在
        出库这一刻；切分点是正文上的下标，必须跟着替换一起挪，否则命中密钥之后每一个
        切分点都会偏移一个占位符的长度。
        """
        redacted = self.ctx.redact_text(self.pending_text)
        return redacted.text, [redacted.shift(i) for i in self.boundaries]

    def snapshot(self) -> tuple[str, str, list[int]]:
        text, boundaries = self.visible()
        return self.thinking_md(), text, boundaries

    async def flush(self, force: bool = False) -> bool:
        """写一次增量；被节流或内容未变时返回 False（不写库）。"""
        text, boundaries = self.visible()
        state = (
            self.thinking_md(),
            text,
            tuple(boundaries),
            repr(self.plan),
            repr(self._activity()),
        )
        now = self.ctx.clock()
        if not force and (
            state == self._last_written or now - self._last_flush < self.min_interval
        ):
            return False

        async def write() -> streams.Completion:
            async with self.ctx.session_factory() as session:
                delivery = await streams.update_state(
                    session,
                    self.ctx.task.id,
                    bot_id=self.ctx.task.bot_id,
                    thinking_md=state[0],
                    pending_text=state[1],
                    segment_boundaries=list(state[2]),
                    plan=self.plan,
                    activity=self._activity(),
                )
                await session.commit()
            return delivery

        # 写的是整份快照，库短暂不可用时等它恢复再写同一份，重写无副作用。
        delivery = await outage.retry(write, what="stream_flush")
        self.delivery = delivery
        self._last_written, self._last_flush = state, now
        return True

    async def complete(
        self, final_text: str, pending_card: dict[str, Any] | None = None
    ) -> streams.Completion:
        """收尾：把最后一版增量与终稿写在同一个事务里，网关只会看到一致的状态。

        返回收尾那一刻的投递状态（`delivery_mode` / `offset`）：网关的 drain / takeover 与
        这次收尾谁先谁后由行锁定夺，调用方据此决定终稿还要不要自己推。
        """

        self.ctx.final_text = final_text

        async def write() -> streams.Completion:
            async with self.ctx.session_factory() as session:
                text, boundaries = self.visible()
                await streams.update(
                    session,
                    self.ctx.task.id,
                    bot_id=self.ctx.task.bot_id,
                    thinking_md=self.thinking_md(),
                    pending_text=text,
                    segment_boundaries=boundaries,
                    plan=self.plan,
                )
                activity = {
                    k: v for k, v in self._activity().items() if k not in ("until", "stuck")
                }
                if self.interrupted:
                    activity["interrupted"] = self.interrupted
                done = await streams.complete(
                    session,
                    self.ctx.task.id,
                    final_text=self.ctx.redact(final_text) or "",
                    pending_card=pending_card,
                    activity=activity,
                    bot_id=self.ctx.task.bot_id,
                )
                await session.commit()
            return done

        # 写的是整份终稿，库短暂不可用时等它恢复再写同一份；已经推过 finish 的流网关不会再推。
        return await outage.settle(write, what="stream_complete")


# 节点把工具参数、工具开始回显成思考的固定前缀（relay 驱动里写死的）。
_TOOL_ECHO = ("工具参数 · ", "工具开始 · ")


def _now() -> datetime:
    return datetime.now(UTC)
