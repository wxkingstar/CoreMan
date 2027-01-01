"""没人管的事：每件开着的任务，这一刻总得有个着落。只记录、只告警，不替谁补叫。

有着落是下面任何一样：有一轮在跑、在排队，或后台阶段还在跑；平台正在合并、发布、写测试系统；人手里
有一张能点的卡；在等登记过、还会来的事（CI、约好的时间、别的事、额度、节点、审批，或还有着落的
子任务）；已暂停；等人叫开工；人接下在做，或整件事由人负责、有人在本地开发。都不是就是没人管，写明缺在哪。

隔 5 分钟看一次，连着两次都是同一个原因才记一条（刚换状态的那一下不算），写一条告警日志
`work_task_nobody`；同一件事同一个原因 24 小时内只记一次。本来就没法给他发卡的（他没有飞书身份、
没有能发卡的飞书员工）只记、不告警：他在任务页上处理，不是平台漏了。

看得出来的才说没人管：私聊、群里的卡发出去满 7 天出站记录就清掉了，查不到不等于没发，这样的不算。
平台自己做的（合并、发布、等节点恢复）也有个很宽的上限，超过了算没人管。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import tasks
from coreman.core.chat.dispatch import work_session_key
from coreman.core.chat.liveness import parse_time
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    BackgroundRun,
    CredentialRequest,
    InteractionState,
    OutboxItem,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
    WorkTaskFeishuGrant,
    WorkTaskRun,
    WorkTaskSignal,
)
from coreman.core.feishu_docs.confirm import KIND as GROUP_WRITE_KIND
from coreman.core.logging import get_logger
from coreman.core.systems_catalog import work_writes
from coreman.core.work_tasks import (
    cards,
    expiry,
    flow,
    github_hooks,
    local_dev,
    progress,
    reach,
    service,
    signals,
    wakeups,
)
from coreman.core.work_tasks import waits as waits_mod
from coreman.core.work_tasks.service import KEPT, clip

log = get_logger(__name__)

EVERY = timedelta(minutes=5)
AGAIN = timedelta(hours=24)
# 刚动过的：正在换状态，下一步可能还在路上。
FRESH = timedelta(minutes=2)
# 到点、过期之后平台还要一会儿才处理到。
GRACE = timedelta(minutes=10)
# 一轮排了这么久还没人领：员工停用、工作目录没就绪或满员，和没人管一样。
QUEUED_MAX = timedelta(minutes=30)
# 点了写操作确认卡，平台正在逐条执行，做完才交回。
WRITING = timedelta(hours=1)
# 发出去的卡，出站记录留 7 天：再早的查不到，不算没发。
CARD_KEPT = timedelta(days=6)
# 平台自己有时限的（合并最多重试一天、等节点最多 6 小时），远远超过了还停着，就是平台没管到。
SHIP_MAX = timedelta(days=3)
NODE_MAX = timedelta(days=1)

REASONS = {
    "nobody": "没有在跑，也没在等任何事",
    "no_turn": "标着在排队，却没有排着的一轮",
    "turn_lost": "那一轮的处理进程没了动静",
    "queued_long": "排了很久还没开始",
    "asked_inactive": "被问的人已停用",
    "no_card": "在等人，他手里却没有卡",
    "no_channel": "在等人，没法给他发卡，只能他自己去任务页处理",
    "write_card_gone": "写操作确认卡已经不能点了",
    "writes_gone": "在等平台写完测试系统，却没有正在写的一批",
    "credential_gone": "凭证表单已经不能填了",
    "grant_gone": "飞书授权卡已经不能点了",
    "ci_overdue": "等 CI 超过了时限",
    "retry_overdue": "过了说好自动接着做的时间",
    "node_overdue": "等运行节点恢复等了一天以上",
    "ship_overdue": "平台合并、发布做了三天还没结果",
    "approval_overdue": "过了说好复查审批的时间",
    "wake_overdue": "过了约好的叫醒时间",
    "children_done": "等的子任务都有结果或停下了，没人接着安排",
    "children_stuck": "等的子任务都没人管",
}


# 只记、不告警，也不算上级等的都没人管。
QUIET = "no_channel"


@dataclass(frozen=True)
class Left:
    """没人管的一件。"""

    row_id: int
    code: str
    reason: str
    status: str
    waiting: str
    # 最近一次动它是什么时候。
    since: datetime


@dataclass
class Watch:
    """上一次看到谁没人管：任务编号 → （原因，第一次看到的时间）。只在内存里，重启从头数。"""

    seen: dict[int, tuple[str, datetime]] = field(default_factory=dict)
    looked_at: datetime | None = None


async def tick(session: AsyncSession, now: datetime, watch: Watch) -> int:
    """到时候就看一遍，返回新记了几条。"""
    if watch.looked_at is not None and now - watch.looked_at < EVERY:
        return 0
    watch.looked_at = now
    before = watch.seen
    found = await find(session, now)
    watch.seen = {
        left.row_id: (left.reason, before[left.row_id][1])
        if before.get(left.row_id, ("",))[0] == left.reason
        else (left.reason, now)
        for left in found
    }
    twice = [left for left in found if before.get(left.row_id, ("",))[0] == left.reason]
    told = {
        (row_id, reason)
        for row_id, reason in await session.execute(
            select(WorkTaskSignal.work_task_id, WorkTaskSignal.note).where(
                WorkTaskSignal.kind == "stuck",
                WorkTaskSignal.work_task_id.in_([left.row_id for left in twice]),
                WorkTaskSignal.handled_at > now - AGAIN,
            )
        )
    }
    fresh = [left for left in twice if (left.row_id, left.reason) not in told]
    for left in fresh:
        if left.reason != QUIET:
            log.warning(
                "work_task_nobody",
                code=left.code,
                reason=left.reason,
                status=left.status,
                waiting=left.waiting,
            )
        await signals.save(
            session,
            work_task_id=left.row_id,
            kind="stuck",
            source="check",
            occurred_at=watch.seen[left.row_id][1],
            handled_at=now,
            snapshot={
                "status": left.status,
                "waiting": left.waiting,
                "since": left.since.isoformat(),
            },
            note=left.reason,
        )
    await session.commit()
    return len(fresh)


async def find(session: AsyncSession, now: datetime) -> list[Left]:
    """这一刻没人管的，按任务编号排。"""
    rows = list(
        await session.scalars(
            select(WorkTask)
            .where(
                WorkTask.status.in_(WORK_TASK_OPEN),
                WorkTask.origin_ref.is_(None),  # 自动记下的，跟着原处走
                service.parent_open(),
            )
            .order_by(WorkTask.id)
        )
    )
    look = _Look(session, now, rows)
    await look.load()
    out = []
    for row in rows:
        if reason := await look.at(row):
            waiting = str((row.waiting_on or {}).get("kind") or "")
            out.append(Left(row.id, row.code, reason, row.status, waiting, row.updated_at))
    return out


def _on_a_person(row: WorkTask) -> bool:
    """停下等人的一件，人手里有能办的：答了卡、点了确认、填了表单，它还会接着有结果。"""
    waiting = row.waiting_on or {}
    return bool((row.ask or {}).get("to_user_id")) or any(
        waiting.get(key) for key in ("write_card", "credential", "auto")
    )


class _Look:
    """看一遍要用的：开着的任务、它们的上级，和各自的那几轮。"""

    def __init__(self, session: AsyncSession, now: datetime, rows: list[WorkTask]) -> None:
        self.session, self.now = session, now
        self.rows = {row.id: row for row in rows}
        self.under: dict[int, list[WorkTask]] = {}
        for row in rows:
            if row.parent_id is not None:
                self.under.setdefault(row.parent_id, []).append(row)
        # 整件事 → 最近一次暂停后继续的时间。
        self.went_on: dict[int, datetime] = {}
        # 任务 → 自动记在它下面、还开着的求助（见 ledger）：不单独看，原处在跟。
        self.helping: dict[int, set[str]] = {}
        # 任务 → 它跑过的几轮（tasks.id），最新的在最后。
        self.turns: dict[int, list[int]] = {}
        self.open: dict[int, list[Any]] = {}
        self.background: set[tuple[uuid.UUID, str]] = set()
        self.known: dict[int, str] = {}
        self.cards: dict[int, list[str]] | None = None

    async def load(self) -> None:
        roots = {row.root_id for row in self.rows.values() if row.root_id} - set(self.rows)
        self.roots = dict(self.rows)
        for root in await self.session.scalars(select(WorkTask).where(WorkTask.id.in_(roots))):
            self.roots[root.id] = root
        shipping = {row.root_id or row.id for row in self.rows.values() if progress.shipping(row)}
        if shipping:
            for root_id, at in await self.session.execute(
                select(WorkTaskEvent.work_task_id, func.max(WorkTaskEvent.created_at))
                .where(
                    WorkTaskEvent.work_task_id.in_(shipping),
                    WorkTaskEvent.agent_detail["paused"].astext == "false",
                )
                .group_by(WorkTaskEvent.work_task_id)
            ):
                self.went_on[root_id] = at
        for parent_id, code in await self.session.execute(
            select(WorkTask.parent_id, WorkTask.code).where(
                WorkTask.parent_id.in_(self.rows),
                WorkTask.origin_ref.is_not(None),
                WorkTask.status.in_(WORK_TASK_OPEN),
            )
        ):
            self.helping.setdefault(parent_id, set()).add(code)
        for row_id, turn_id in await self.session.execute(
            select(WorkTaskRun.work_task_id, WorkTaskRun.chat_task_id)
            .where(WorkTaskRun.work_task_id.in_(self.rows))
            .order_by(WorkTaskRun.id)
        ):
            self.turns.setdefault(row_id, []).append(turn_id)
        by_key = {
            (row.assignee_bot_id, work_session_key(row.code)): row.id for row in self.rows.values()
        }
        # 多半在任务会话里；在对话里直接找它做的那一轮在别的会话，按运行记录认。
        last = {turns[-1]: row_id for row_id, turns in self.turns.items()}
        for turn in await self.session.execute(
            select(
                Task.id,
                Task.bot_id,
                Task.session_key,
                Task.status,
                Task.run_after,
                Task.claimed_at,
                Task.started_at,
                Task.heartbeat_at,
            ).where(
                Task.status.in_(tasks.OPEN),
                or_(Task.session_key.in_([key for _, key in by_key]), Task.id.in_(last)),
            )
        ):
            row_id = by_key.get((turn.bot_id, turn.session_key)) or last.get(turn.id)
            if row_id is not None:
                self.open.setdefault(row_id, []).append(turn)
        self.background = {
            (bot_id, key)
            for bot_id, key in await self.session.execute(
                select(BackgroundRun.bot_id, BackgroundRun.session_key).where(
                    BackgroundRun.state == "running"
                )
            )
        }

    async def at(self, row: WorkTask) -> str:
        """这件事缺在哪；有着落的返回空串。"""
        if row.id not in self.known:
            self.known[row.id] = ""  # 防万一上下级写成了圈
            self.known[row.id] = await self._at(row)
        return self.known[row.id]

    async def _at(self, row: WorkTask) -> str:
        root = self.roots.get(row.root_id or row.id, row)
        if progress.is_paused(row) or progress.is_paused(root):
            return ""
        if self.now - row.updated_at < FRESH or self._shipping(row):
            return ""
        if (row.assignee_bot_id, work_session_key(row.code)) in self.background:
            return ""
        turns = [self._turn(turn) for turn in self.open.get(row.id, [])]
        if "" in turns:
            return ""
        if service.not_started(row) and not row.ask:
            return ""  # 等人叫它开工、等人来接
        found = [*turns, *await self._waits(row, root)]
        if "" in found:
            return ""
        if found:
            return found[0]
        if row.status == "in_progress" and row.assignee_user_id is not None:
            return ""
        if row.status == "in_progress" and local_dev.working(row):
            return ""  # 有人在本地开发，等他说改好了
        if self._coming(row):
            return ""
        return "no_turn" if (row.waiting_on or {}).get("kind") == "queue" else "nobody"

    # ---- 平台、员工手里 ----

    def _shipping(self, row: WorkTask) -> bool:
        """平台正在合并、发布它，或它下面的一件：有了结果平台交回。"""
        if progress.shipping(row):
            return not self._ship_late(row)
        return any(self._shipping(child) for child in self.under.get(row.id, []))

    def _ship_late(self, row: WorkTask) -> str:
        if progress._on_him(row):
            return ""  # 停下等他填令牌、到发布服务那边确认
        went_on = self.went_on.get(row.root_id or row.id)
        if went_on is not None and self.now - went_on <= SHIP_MAX:
            return ""  # 停着的时间不算
        return self._late((row.waiting_on or {}).get("queued_at"), "ship_overdue", SHIP_MAX)

    def _turn(self, turn: Any) -> str:
        if turn.status == "queued":
            return "queued_long" if self.now - turn.run_after > QUEUED_MAX else ""
        beat = turn.heartbeat_at or turn.started_at or turn.claimed_at
        return "turn_lost" if beat is not None and self.now - beat > GRACE else ""

    def _coming(self, row: WorkTask) -> bool:
        """GitHub 的动静还没交给它、过一会儿会再叫它。"""
        wakes = (row.delivery or {}).get("github_wake") or []
        return any("tries" not in wake or wake.get("next") for wake in github_hooks._loud(wakes))

    # ---- 在等的 ----

    async def _waits(self, row: WorkTask, root: WorkTask) -> list[str]:
        """在等的每一样：等得到的是空串，等不到的写原因。什么都没等是空表。"""
        waiting = row.waiting_on or {}
        kind = waiting.get("kind") if row.status == "waiting" else None
        found: list[str] = []
        if row.ask and row.ask.get("to_user_id"):
            found.append(await self._card(row, root))
        elif kind == "human":
            found.append(await self._person(row, root, waiting))
        if kind == "retry":
            # 等节点的没有定时间：恢复了、换了节点就接着做，一直没恢复的平台会停下来找人。
            if wakeups.waiting_node(row):
                found.append(self._late(waiting.get("at"), "node_overdue", NODE_MAX))
            else:
                found.append(self._late(waiting.get("resume_at"), "retry_overdue"))
        elif kind == "ship":
            found.append(self._ship_late(row))
        elif kind == service.WRITING:
            found.append("" if await work_writes.writing(self.session, row) else "writes_gone")
        elif kind == service.APPROVAL:
            at = (waiting.get(service.APPROVAL) or {}).get("next_at")
            found.append(self._late(at, "approval_overdue"))
        elif kind == "feishu_grant":
            found.append(await self._grant(waiting))
        elif kind in ("task", "ci", "human") and KEPT not in waiting:
            found += await self._registered(row, waiting)
        return found

    async def _registered(self, row: WorkTask, waiting: dict[str, Any]) -> list[str]:
        """登记过、有了结果平台会交回的。"""
        found = []
        for ci in waits_mod.cis(waiting):
            # 等着自动发合并卡的没有时限（见 merge_ready）。
            since = None if ci.get("card") else parse_time(ci.get("since"))
            late = since is not None and self.now - since > github_hooks.CI_TIMEOUT + GRACE
            found.append("ci_overdue" if late else "")
        if waiting.get("events"):
            found.append("")
        if waiting.get("wake_at"):
            found.append(self._late(waiting["wake_at"], "wake_overdue"))
        if codes := waiting.get("codes"):
            pending = [
                child
                for child in self.under.get(row.id, [])
                if child.code in codes and (not flow.settled(child) or _on_a_person(child))
            ]
            if self.helping.get(row.id, set()) & set(codes):
                found.append("")
            elif not pending:
                found.append("children_done")
            else:
                stuck = [await self.at(child) not in ("", QUIET) for child in pending]
                found.append("children_stuck" if all(stuck) else "")
        return found

    def _late(self, raw: Any, reason: str, after: timedelta = GRACE) -> str:
        at = parse_time(raw)
        return reason if at is not None and self.now - at > after else ""

    # ---- 人手里 ----

    async def _card(self, row: WorkTask, root: WorkTask) -> str:
        """问他的那张卡：私聊发的，或画在群里进展卡上的。"""
        ask = row.ask or {}
        user = await self.session.get(User, uuid.UUID(str(ask["to_user_id"])))
        if user is None or user.status != "active":
            return "asked_inactive"
        if not service.rings(ask):
            return ""  # 他自己说要做的：在他手里，进展卡上也不点他的名
        asked = parse_time(ask.get("created_at"))
        if asked is None or self.now - asked > CARD_KEPT:
            return ""
        key = cards._ask_key(row, str(ask.get("id")))
        sent = await self.session.scalar(
            select(OutboxItem.id).where(
                OutboxItem.dedupe_key.in_((key, key + reach.RESENT)),
                OutboxItem.status.in_(("pending", "sending", "sent")),
            )
        )
        if sent is not None or f"ask:{ask.get('id')}" in (await self._drawn(root) or []):
            return ""
        reachable = await feishu_user_id(self.session, user.id) is not None
        if reachable and await cards.sender(self.session, row, to=user.id) is not None:
            return "no_card"
        return QUIET

    async def _drawn(self, root: WorkTask) -> list[str] | None:
        """群里那张进展卡上现在画着哪些要人处理的（见 progress.render）；查不到卡返回空值。"""
        if self.cards is None:
            self.cards = await self._progress_cards()
        return self.cards.get(root.id)

    async def _progress_cards(self) -> dict[int, list[str]]:
        """各件事最新的进展卡。按前缀找键用不上索引，要扫一遍出站表：一次取齐，先只看键，
        挑出最新的几张再读卡片内容。"""
        root_id = func.split_part(OutboxItem.dedupe_key, ":", 2)
        latest = (
            select(func.max(OutboxItem.id))
            .where(
                # 更新、重发的后面还有一段；换下来只剩一句话的（stub）不算。
                OutboxItem.dedupe_key.like("work-task:%:progress%"),
                OutboxItem.dedupe_key.not_like("%:stub:%"),
                OutboxItem.status.in_(("pending", "sending", "sent")),
                root_id.in_([str(root) for root in self.roots]),
            )
            .group_by(root_id)
        )
        rows = await self.session.execute(
            select(root_id, OutboxItem.payload["_progress"]["attn"]).where(
                OutboxItem.id.in_(latest)
            )
        )
        return {int(root): list(attn) for root, attn in rows if attn is not None}

    async def _person(self, row: WorkTask, root: WorkTask, waiting: dict[str, Any]) -> str:
        """停下等人、没有要他答的问题：等他点确认卡、填表单、在对话里回一句。"""
        if (waiting.get("auto") or {}).get("on") == "runtime":
            return ""  # 节点恢复、升级了平台自己接着做
        turns = self.turns.get(row.id, [])
        if waiting.get("write_card"):
            return "" if await self._confirming(turns) else "write_card_gone"
        if waiting.get("credential"):
            return "" if await self._filling(turns) else "credential_gone"
        if row.assignee_bot_id is None or service.bot_subtask(row):
            return ""  # 人自己的事；或员工拆出来的，停下就是有了结果，由上级接着安排
        if progress.group_root(row):
            # 什么时候停下的没有记：查不到进展卡，可能是发得早、出站记录清掉了，不算没发。
            drawn = await self._drawn(root)
            said = f"wait:{clip(str(waiting.get('human_text') or '等你处理'), progress.LINE_MAX)}"
            return "" if drawn is None or said in drawn else "no_card"
        if self.now - row.updated_at > CARD_KEPT:
            return ""
        # 不在群里的：那一轮的回复发到了他的对话里，他看得到；不出声的一轮谁都没告诉。
        silent = await self.session.scalar(
            select(Task.payload["work_silent"].astext).where(Task.id == (turns or [0])[-1])
        )
        return "no_card" if silent == "true" or not turns else ""

    async def _confirming(self, turns: list[int]) -> bool:
        found = await self.session.scalar(
            select(InteractionState.id)
            .where(
                InteractionState.kind.in_((*expiry.SYSTEM_KINDS, GROUP_WRITE_KIND)),
                func.split_part(InteractionState.scope_key, ":", 1).in_([str(t) for t in turns]),
                or_(
                    and_(
                        InteractionState.status == "open",
                        or_(
                            InteractionState.expires_at.is_(None),
                            InteractionState.expires_at > self.now - GRACE,
                        ),
                    ),
                    and_(
                        InteractionState.status == "submitted",
                        InteractionState.updated_at > self.now - WRITING,
                    ),
                ),
            )
            .limit(1)
        )
        return found is not None

    async def _filling(self, turns: list[int]) -> bool:
        found = await self.session.scalar(
            select(CredentialRequest.id)
            .where(
                CredentialRequest.origin_task_id.in_(turns),
                CredentialRequest.status == "open",
                CredentialRequest.expires_at > self.now - GRACE,
            )
            .limit(1)
        )
        return found is not None

    async def _grant(self, waiting: dict[str, Any]) -> str:
        try:
            grant_id = uuid.UUID(str(waiting.get("grant_id")))
        except ValueError:
            return "grant_gone"
        found = await self.session.scalar(
            select(WorkTaskFeishuGrant.id).where(
                WorkTaskFeishuGrant.id == grant_id,
                WorkTaskFeishuGrant.status.in_(("asked", "authorizing")),
                WorkTaskFeishuGrant.expires_at > self.now - GRACE,
            )
        )
        return "" if found is not None else "grant_gone"
