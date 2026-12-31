"""换卡：问人的卡发出去以后内容变了，换成新的一张（`ask_human` 带 `replaces`）。

- 新卡真的问出去了（或平台沿用他之前的同意接着做了）才收旧卡：没发成的，旧卡原样留着。
- 新卡最前面写「代替哪张、改了什么」，和旧卡一样的几条写明没变。
- 旧卡刚发出去（`QUICK` 之内）、问的还是他：在原来那张卡上换内容，不再发一条消息、不再 @ 他。
- 旧卡上的按钮一律作废，点过的同意也不带过来：新卡是一个新问题，要重新点。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WORK_TASK_OPEN, Bot, WorkTask
from coreman.core.work_tasks import cards, progress, results, waits
from coreman.core.work_tasks.service import add_event, clip, now

# 一次最多换掉几张（几张合成一张时）；写改了什么最多几个字。
REPLACES_MAX = 5
NOTE_MAX = 60
# 旧卡发出多久之内在原来那张上换：他多半刚收到提醒，还没答。
QUICK = timedelta(minutes=10)


@dataclass
class Swap:
    """要换掉的几张旧卡。"""

    note: str
    olds: list[WorkTask]
    # 收起来之前各是什么样：状态、问题。
    was: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    new: WorkTask | None = None

    @property
    def codes(self) -> str:
        return "、".join(old.code for old in self.olds)

    async def aside(self, session: AsyncSession) -> None:
        """要问新的了：先把旧卡收起来，后面核对（还有没有没答的、占不占名额）都当它们不在。"""
        if self.was:
            return
        for old in self.olds:
            self.was.append((old.status, dict(old.ask or {})))
            old.status, old.ask = "cancelled", None
        await session.flush()

    def onto(self, new: WorkTask) -> None:
        """新卡建好了：记上代替哪张、改了什么（不查库，新卡还没存）。"""
        self.new = new
        ask: dict[str, Any] = new.ask or {}
        before = [_words(item) for _, held in self.was for item in held.get("items") or []]
        to, at = ask["to_user_id"], now()
        ask["replaces"] = {
            "codes": [old.code for old in self.olds],
            "note": self.note,
            "same": [
                n for n, item in enumerate(ask.get("items") or [], 1) if _words(item) in before
            ],
            # 可以在原来那张上换的：旧问题的任务 id、问题编号。
            "quick": [
                [old.id, held["id"]]
                for old, (_, held) in zip(self.olds, self.was, strict=True)
                if held.get("to_user_id") == to
                and not held.get("noted")
                and at - datetime.fromisoformat(held["created_at"]) < QUICK
            ],
        }

    def put_back(self) -> None:
        """新卡没发：旧卡原样留着（还没收起来的不用动）。"""
        for old, (status, held) in zip(self.olds, self.was, strict=False):
            old.status, old.ask = status, held


def _words(item: dict[str, Any]) -> tuple[Any, ...]:
    """这一条问的是什么、有哪些选项、推荐哪个。"""
    labels = {o["key"]: o["label"] for o in item["options"]}
    return (item["question"], tuple(labels.values()), labels.get(item.get("recommended") or ""))


async def take(session: AsyncSession, row: WorkTask, codes: Any, note: str) -> Swap | None:
    """要换掉哪几张：锁住、核对能不能换；不能换的抛 ValueError。"""
    if not codes:
        if note:
            raise ValueError("replace_note 要和 replaces（旧问题的编号）一起写")
        return None
    if (
        not isinstance(codes, list)
        or len(codes) > REPLACES_MAX
        or not all(isinstance(code, str) for code in codes)
    ):
        raise ValueError(f"replaces 是旧问题编号的列表，最多 {REPLACES_MAX} 个")
    if not note:
        raise ValueError("带 replaces 时要写 replace_note：和旧卡比改了什么，写给看过旧卡的人")
    if len(note) > NOTE_MAX:
        raise ValueError(f"replace_note 最多 {NOTE_MAX} 字，现在 {len(note)} 字")
    # 锁住重读：他可能正好在点。先点的算数，这里就不能再换了。
    olds = list(
        await session.scalars(
            select(WorkTask)
            .where(WorkTask.parent_id == row.id, WorkTask.code.in_(codes))
            .order_by(WorkTask.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    if missing := sorted(set(codes) - {old.code for old in olds}):
        raise ValueError(f"{'、'.join(missing)} 不是你在这件事上问的问题")
    for old in olds:
        if old.status not in WORK_TASK_OPEN:
            raise ValueError(
                f"{old.code} 已经有结果了，不能再换：先用 get_task 看他答了什么，还要问的去掉它再问"
            )
        if progress.shipping(old):
            raise ValueError(f"{old.code} 点过同意了，平台正在做：等结果交回你，不要换")
        ask = old.ask or {}
        if ask.get("kind") != "question" or ask.get("plan"):
            raise ValueError(f"{old.code} 不是用 ask_human 问的问题，不能这样换")
    return Swap(note, olds)


async def finish(session: AsyncSession, row: WorkTask, me: Bot, swap: Swap, base_url: str) -> None:
    """新卡问出去了：旧的几件记成取消、不再等它们，发出去的旧卡写明由哪张代替。"""
    new = swap.new
    assert new is not None
    codes = [old.code for old in swap.olds]
    results.forget(row, codes)
    waits.drop(row, codes=codes)
    line = f"已由 {new.code} 代替，这张不用再答：{swap.note}"
    for old, (_, held) in zip(swap.olds, swap.was, strict=True):
        old.waiting_on, old.closed_at = None, now()
        add_event(
            session,
            old,
            kind="cancelled",
            actor_type="bot",
            actor_id=str(me.id),
            human_text=clip(f"{me.name}换了一张：由 {new.code} 代替，{swap.note}", 200),
            detail={"reason": swap.note, "replaced_by": new.code},
        )
        if base_url:
            await cards.close_replaced(session, old, held["id"], new, line, base_url)
