"""开发类任务以上线为终点：阶段记在顶层任务上，合并、发布前要人拍板，上线要有证据。

阶段：开发 → 开 PR → 测试环境验证 → 需求方验收 → 批准合并 → 已合并 → 批准发布 → 已上线。
做这件事的 AI 员工（牵头的调度员和接子任务的员工）用 `record_stage` 记；验收和批准两步要写明
拍板人：验收核对他在这件事里确实回答过问题（`ask_human`），批准合并、批准发布只认合并卡、发布卡
上点的同意（同一个 PR，或同一个仓库、同一个环境，之后没有改口）。需求方验收在分支环境上做，过了才能
问合并：用验收卡（`ask_human` 带 acceptance）问需求负责人，或报这个问题的人，他点通过平台自动记
（技术负责人答也算数）；没有东西可看的，员工写明理由自己定免验收。小改动走轻量通道（见
`merge_review.light_diff`）时，技术负责人在 diff 卡上点同意同时算验收。
验收按 PR 分开算：每张验收卡写明请他验哪几个 PR（`prs`），算在各自当时的那个提交上；没验完的
只挡自己，验过的先合并、先上线。之后只同步主干、解决冲突、改测试和文档的平台自动沿用（见
`carry_acceptance`），改了代码的才请人复验。
开发类没到「已上线」，牵头的调度员不能交付；一直有人接着报问题的可以按批交付：上线了的这一批
先结束，没做完的和新报的接着开下一批（见 `batches`）。
见 docs/superpowers/specs/2026-12-01-dispatcher-drives-to-done-design.md 二期。
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from coreman.core.db.models import WORK_TASK_OPEN, Bot, User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import gate, merge_review
from coreman.core.work_tasks.service import (
    ACCEPTED,
    OTHER,
    WorkTaskError,
    add_event,
    clip,
    name_of,
    now,
)

STAGES = {
    "developing": "开发",
    "pr_open": "已开 PR",
    "testing": "测试环境验证",
    "accepted": "需求方验收",
    "merge_approved": "批准合并",
    "merged": "已合并",
    "release_approved": "批准发布",
    "released": "已上线",
}
ORDER = list(STAGES)
AFTER_MERGE = ("merged", "release_approved", "released")
APPROVALS = {"merge_approved": "merged", "release_approved": "released"}
URL_MAX = 2000
BRANCH_MAX = 200
NOTE_MAX = 200
# 发布记录最多留最近这么多条。
DEPLOYS_MAX = 20


async def root_of(session: AsyncSession, row: WorkTask) -> WorkTask:
    if row.root_id is None or row.root_id == row.id:
        return row
    root = await session.get(WorkTask, row.root_id)
    return root or row


def batches(root: WorkTask) -> list[int]:
    """这件事和它前面各批的任务 id：按批交付、接着开下一批的，还是同一件事（见 `batches`）。"""
    return [root.id, *((root.delivery or {}).get("earlier") or [])]


def under(root: WorkTask) -> ColumnElement[bool]:
    """这件事下面的任务，前面各批的也算：在那里答过的、点过同意的接着算数。"""
    ids = batches(root)
    return or_(WorkTask.root_id.in_(ids), WorkTask.parent_id.in_(ids))


async def approver(
    session: AsyncSession, root: WorkTask, raw: Any, *, himself: bool = False
) -> User | None:
    """这件事里回答过问题的同事：拍板人只能是他们。

    `himself`：要以他的身份做事的，只认他本人答的；别人替他答的、调度员替他记成完成的不算
    （见 `flow.said_by`）。"""
    try:
        user_id = uuid.UUID(str(raw))
    except ValueError:
        return None
    from coreman.core.work_tasks import flow  # 它引用本模块
    from coreman.core.work_tasks.progress import ASK_PREFIX

    cards = await session.scalars(
        select(WorkTask)
        .where(
            under(root),
            WorkTask.assignee_user_id == user_id,
            WorkTask.status == "done",
            WorkTask.brief.startswith(ASK_PREFIX, autoescape=True),
            # 先定下、只是发给他看的（见 service.is_notice）：他还没回过话。
            WorkTask.ask["notice"].astext.is_distinct_from("true"),
        )
        .order_by(WorkTask.id.desc())
    )
    for card in cards:
        if not himself or await flow.said_by(session, card) == user_id:
            user = await session.get(User, user_id)
            return user if user is not None and user.status == "active" else None
    return None


@dataclass(frozen=True)
class Checked:
    """答过的一张验收卡：问的谁、请他验哪几个 PR 的哪个提交（None = 没分是哪个），他怎么答的。"""

    code: str
    user_id: uuid.UUID | None
    heads: dict[str, str] | None
    # 在卡上选的和写的；选的是空的 = 没点卡，员工照他在群里说的收掉的。
    chosen: str
    text: str
    at: datetime


async def _checked(session: AsyncSession, root: WorkTask) -> list[Checked]:
    """这件事里答过的验收卡，最近答的在前。"""
    answer = aliased(WorkTaskEvent)
    rows = await session.execute(
        select(WorkTask, WorkTaskEvent, answer)
        .join(WorkTaskEvent, WorkTaskEvent.work_task_id == WorkTask.id)
        .outerjoin(answer, and_(answer.work_task_id == WorkTask.id, answer.kind == "answer"))
        .where(
            under(root),
            WorkTask.status == "done",
            WorkTaskEvent.kind == "asked",
            WorkTaskEvent.agent_detail.has_key("acceptance"),
        )
        .order_by(func.coalesce(answer.id, WorkTaskEvent.id).desc())
    )
    found = []
    for row, asked, said in rows:
        card, detail = asked.agent_detail["acceptance"], (said.agent_detail if said else {})
        found.append(
            Checked(
                row.code,
                row.assignee_user_id,
                # 以前发卡只记了是验收卡（True）。
                card.get("heads") or None if isinstance(card, dict) else None,
                str(detail.get("chosen") or ""),
                str(detail.get("text") or ""),
                (said or asked).created_at,
            )
        )
    return found


def _owner(root: WorkTask, role: str) -> str:
    return str(((root.owners or {}).get(role) or {}).get("id") or "")


def acceptor(root: WorkTask) -> str:
    """没写问谁时请谁验收：（主要的那位）需求负责人，没有就技术负责人；都没有返回空。"""
    return _owner(root, "requirement") or _owner(root, "tech")


def accepted(root: WorkTask) -> bool:
    return any(h.get("stage") == "accepted" for h in (root.delivery or {}).get("history") or [])


def _first_pr(root: WorkTask) -> str:
    """这件事记的第一个 PR（记号），没记过是空。"""
    history = (root.delivery or {}).get("history") or []
    opened = [str(h.get("url") or "") for h in history if h.get("stage") == "pr_open"]
    return next((key for url in opened if (key := merge_review.pr_key(url))), "")


def _passes(root: WorkTask, pr_url: str) -> list[tuple[dict[str, Any], str]]:
    """管到这个 PR 的需求方验收（或免验收）和验收时它的提交（空 = 当时没读到），最近的在前。"""
    key, opened, first = merge_review.pr_key(pr_url), "", _first_pr(root)
    found: list[tuple[dict[str, Any], str]] = []
    for entry in (root.delivery or {}).get("history") or []:
        if entry.get("stage") == "pr_open":
            opened = merge_review.pr_key(str(entry.get("url") or ""))
        if entry.get("stage") != "accepted":
            continue
        heads = entry.get("heads")
        if heads is None:
            # 验的时候一个 PR 都没记过（heads 写的是 null），算在之后记的第一个上。以前的记录没有
            # heads，只写了当时在跟的那一个 PR 的提交。
            head = str(entry.get("head") or "")
            heads = {(first if "heads" in entry else opened if head else "") or key: head}
        if key in heads:
            found.insert(0, (entry, str(heads[key] or "")))
    return found


def _same_commit(before: str, head: str) -> bool:
    return head.startswith(before) or before.startswith(head)


def _covered(root: WorkTask, pr_url: str, head: str) -> tuple[dict[str, Any], str] | None:
    """这个 PR 的提交 `head` 按哪次验收算：验的正是它的那一次，没有就是最近的一次。他手上有新旧两张
    卡、后点旧的那张时，最近的一次不是最新的那一版。"""
    found = _passes(root, pr_url)
    exact = (one for one in found if one[1] and _same_commit(one[1], head))
    return next(exact, found[0] if found else None)


def _source(root: WorkTask, entry: dict[str, Any]) -> dict[str, Any]:
    """这条验收最初是哪一条：沿用来的（见 `_carry`）按时间找回被沿用的那次。"""
    at = entry.get("passed_at")
    history = (root.delivery or {}).get("history") or []
    same = (h for h in history if h.get("stage") == "accepted" and at and h.get("at") == at)
    return next(same, entry)


def accepted_by(root: WorkTask, pr_url: str, head: str) -> list[dict[str, str]]:
    """这个 PR 的这个提交（之后没有要人再看的变化的也算）谁在什么时候验收通过，每人写最近一次。"""
    found: dict[str, dict[str, str]] = {}
    for entry, before in _passes(root, pr_url):
        if before and head and not _same_commit(before, head):
            continue
        if entry.get("waived") or not entry.get("approver"):
            continue
        at = str(entry.get("passed_at") or entry["at"])
        found.setdefault(str(entry["approver_id"]), {"who": str(entry["approver"]), "at": at})
    return list(found.values())


def waived(root: WorkTask, pr_url: str, head: str) -> str:
    """这个 PR 的这个提交没有人验收过、是员工自己定的免验收：返回理由；有人验过的是空。"""
    found = [
        entry
        for entry, before in _passes(root, pr_url)
        if not before or not head or _same_commit(before, head)
    ]
    if not found or not all(entry.get("waived") for entry in found):
        return ""
    return str(_source(root, found[0]).get("note") or "") or "没有写"


WAIVE = (
    "他没东西可看的（纯技术改动），你自己定免验收：不填 approver_id，带 waived=true，note 写明理由"
)


def _missing(root: WorkTask, pr_url: str, head: str) -> str:
    """问这个 PR 的合并前还差什么验收，写给员工看；空 = 验收过了。读不到现在的提交时，只看有没有
    验收过这个 PR。"""
    if not accepted(root):
        return (
            "问合并前要先请需求负责人在分支环境验收：用 ask_human 带 acceptance=true 问他"
            "（context 写分支环境链接、要看的功能和用例），他点通过后平台自动记好，再问合并"
        )
    found = _covered(root, pr_url, head)
    if found is None:
        return (
            "需求方验收还没有记到这个 PR：用 ask_human 带 acceptance=true（prs 写它）发一张验收卡，"
            "请报这个问题的人或需求负责人在分支环境验收这一部分（写明多了什么、看哪几条），"
            "通过后再问合并；" + WAIVE
        )
    if not head or _same_commit(found[1], head):
        return ""
    return (
        f"需求方验收的是提交 {found[1][:7]}，PR 现在是 {head[:7]}：再发一张验收卡请他按当前提交复验"
        "（写明这次变了什么、只需复看哪几条，不用先问技术负责人能不能沿用）；" + WAIVE
    )


def settlers(root: WorkTask) -> set[str]:
    """别人说有问题的，由谁拿主意：需求负责人、技术负责人。"""
    settle = {*gate.requirement_owners(root), _owner(root, "tech")} - {""}
    # 群里调度出来、没有负责人的事：发起人、代表人就是拿主意的人。
    return settle or {str(root.requester_user_id), str(root.principal_user_id)}


async def complaints(
    session: AsyncSession, root: WorkTask, pr_url: str, *, since: datetime | None = None
) -> str:
    """有人在验收卡上说这个 PR 有问题，之后他没有复验通过，负责人也没有通过：谁在哪里说了什么，没有
    是空。每个人只看他最近答的那张；别人通过了不算他也通过。`since`：只看这之后答的。"""
    key, first = merge_review.pr_key(pr_url), _first_pr(root)
    settle = settlers(root)
    passes = [entry for entry, _ in _passes(root, pr_url)]
    seen: set[uuid.UUID | None] = set()
    wrong = []
    for card in await _checked(session, root):
        if card.user_id in seen or key not in (card.heads or {first or key: ""}):
            continue
        seen.add(card.user_id)
        if since is not None and card.at <= since:
            continue
        if card.chosen != OTHER or any(
            datetime.fromisoformat(entry.get("passed_at") or entry["at"]) > card.at
            and (
                entry.get("approver_id") == str(card.user_id)
                # 别人替他通过的，只认负责人自己在卡上点的，不认员工手记的；免验收也不算。
                or (entry.get("approver_id") in settle and _source(root, entry).get("by") == "平台")
            )
            for entry in passes
        ):
            continue
        who = name_of(await session.get(User, card.user_id))
        wrong.append(f"{who}在 {card.code} 里写的「{clip(card.text, NOTE_MAX)}」")
    return "；".join(wrong)


async def disputed(
    session: AsyncSession, root: WorkTask, pr_url: str, *, since: datetime | None = None
) -> str:
    """有人说这个 PR 有问题、还没了结（见 `complaints`）：写给员工看，是谁说的、怎么办。"""
    wrong = await complaints(session, root, pr_url, since=since)
    return (
        f"验收时说有问题、还没有复验通过的：{wrong}。改好了再发一张验收卡请他复验"
        "（他后来在群里说过现在可以了的，用 record_stage 记 accepted：approver_id 填他、"
        "note 附原话）；"
        "他没回、说的不是这个 PR、不归这次改的（另开 PR 做），都不能自己记免验收：用 ask_human 带 "
        "acceptance=true 请需求负责人或技术负责人看，context 写明他说了什么、怎么安排，"
        "负责人在卡上点了通过再问合并"
        if wrong
        else ""
    )


def needs_acceptance(root: WorkTask, pr_url: str, head: str) -> bool:
    """这个 PR 的这个提交还没有验收过。"""
    return bool(_missing(root, pr_url, head))


def acceptance_gap(
    root: WorkTask, person_id: uuid.UUID, pr_url: str, head: str, light: bool = False
) -> str:
    """问合并前要先过需求方验收：返回给员工看的缺什么，空 = 可以问。

    问的正是需求负责人时，一张合并卡同时算他验收过（他点同意前会自己在分支环境看）。
    head 是合并卡上 PR 的当前提交，验收之后又改了代码要重新验收。
    轻量通道（`light`）由技术负责人看 diff 一人拍板，不另外验收。
    """
    if root.goal_kind != "development" or light:
        return ""
    if str(person_id) in gate.requirement_owners(root):
        return ""
    return _missing(root, pr_url, head)


async def carry_acceptance(session: AsyncSession, root: WorkTask, merge: dict[str, Any]) -> str:
    """验收之后这个 PR 又有提交、但没有要人再看的：把那次验收记到现在的提交上，不再请人验收。

    哪些不用人再看见 `merge_review.delta`（people）。沿用不了时返回之后改了什么，写给员工看。
    `merge` 是合并卡上的内容（见 `merge_review.facts`）。
    """
    pr_url, head = str(merge["pr_url"]), str(merge.get("head") or "")
    found = _covered(root, pr_url, head)
    if root.goal_kind != "development" or found is None or not head:
        return ""
    if _same_commit(found[1], head):
        return ""
    base, changed = str(merge.get("base") or ""), ""
    for last, before in _passes(root, pr_url):
        if not before:
            continue
        moved = await merge_review.delta(pr_url, before, head, base=base, people=True)
        if moved.ok:
            await _carry(session, root, last, pr_url, before, head, moved.note)
            return ""
        changed = changed or f"验收之后{moved.note}，对比 {moved.compare_url}"
    return changed


async def _carry(
    session: AsyncSession,
    root: WorkTask,
    last: dict[str, Any],
    pr_url: str,
    before: str,
    head: str,
    since: str,
) -> None:
    """把提交 `before` 的那次验收 `last` 记到 `head` 上；`since` 是之后有什么变化。"""
    entry: dict[str, Any] = {
        **{key: last[key] for key in ("approver_id", "approver", "waived") if key in last},
        **_accepted_at(pr_url, head),
        # 他点通过的时间：看得出是在别人说有问题之前还是之后。
        "passed_at": last.get("passed_at") or last.get("at"),
        "note": f"沿用提交 {before[:7]} 的验收，之后{since}",
    }
    # 平台自己合并、发布时也在改这一列：锁住重读再写。阶段不往回改。
    await session.refresh(root, attribute_names=["delivery"], with_for_update=True)
    data = dict(root.delivery or {})
    data["history"] = [*(data.get("history") or []), entry]
    root.delivery = data
    add_event(
        session,
        root,
        kind="stage",
        actor_type="system",
        actor_id=None,
        human_text=f"需求方验收沿用到提交 {head[:7]}：之后{since}",
        detail=entry,
    )


LIGHT_NOTE = "轻量通道：技术负责人看过 diff 同意，代替需求方验收"


def _accepted_at(pr_url: str, head: str) -> dict[str, Any]:
    """平台记的一条验收：只管这一个 PR 的这个提交。"""
    return {"stage": "accepted", "at": now().isoformat(), "by": "平台", **bound({pr_url: head})}


def bound(seen: dict[str, str]) -> dict[str, Any]:
    """验收绑定在哪些 PR 的哪个提交上（PR 链接 → 提交，空的是读不到）。"""
    heads = {merge_review.pr_key(url): head for url, head in seen.items()}
    head = next((head for head in heads.values() if head), "")
    return {"heads": heads, **({"head": head} if head else {})}


async def _known(session: AsyncSession, root: WorkTask) -> dict[str, str]:
    """这件事的 PR（记号 → 链接）：记过的、请人验过的，加上产出里交上来的。"""
    data = root.delivery or {}
    urls = [data.get("pr_url")]
    urls += [h.get("url") for h in data.get("history") or [] if h.get("stage") == "pr_open"]
    urls += [entry["url"] for entry in unmerged_prs(root).values()]
    for artifacts in await session.scalars(
        select(WorkTask.artifacts).where(or_(WorkTask.id == root.id, WorkTask.root_id == root.id))
    ):
        urls += [item.get("url") for item in artifacts or []]
    return {key: str(url) for url in urls if (key := merge_review.pr_key(str(url or "")))}


async def _heads(known: dict[str, str]) -> dict[str, str]:
    """其中还开着的 PR 各自的提交；读不到的记空。"""
    found = await asyncio.gather(*(merge_review.read(url) for url in known.values()))
    return {
        key: pr.head if pr else ""
        for key, pr in zip(known, found, strict=True)
        if pr is None or not (pr.merged or pr.state == "closed")
    }


def _short(keys: Iterable[str]) -> str:
    """几个 PR 的短名：web#12、web#15。"""
    return "、".join(key.rpartition("/")[2] for key in keys)


async def to_accept(
    session: AsyncSession, root: WorkTask, urls: list[str]
) -> dict[str, str] | None:
    """请他验收的是哪几个 PR（`urls`）、各自现在的提交：没写的，只有一个开着时就是它。已经合并、关掉
    了的只是请他看一眼，提交是空的（读不到的也是，见 `_still`）。这件事一个 PR 都没记过返回 None，
    那时的验收不分是哪个 PR。写得不对的抛 ValueError，原因写给员工看。"""
    known = await _known(session, root)
    if strange := [url for url in urls if merge_review.pr_key(url) not in known]:
        raise ValueError(
            f"{'、'.join(strange)} 没记在这件事上：要填 GitHub 的 PR 链接，"
            "还没记过的先用 record_stage 记 pr_open"
        )
    if not known:
        return None
    seen = await _heads(known)
    if urls:
        return {(key := merge_review.pr_key(url)): seen.get(key, "") for url in urls}
    if len(seen) > 1:
        raise ValueError(
            f"这件事开着 {len(seen)} 个 PR（{'、'.join(known[key] for key in seen)}），"
            "写明验收的是哪几个：验收卡写在 prs 里（只放他要看的，别人报的另发一张），"
            "记阶段写在 url 里（一次一个）。验收按 PR 分开算，没验完的只挡自己"
        )
    return seen or dict.fromkeys(known, "")


async def _still(
    session: AsyncSession, root: WorkTask, heads: dict[str, str] | None
) -> dict[str, str] | None:
    """验收算在哪些 PR 的哪个提交上：发卡时没读到提交的，他看的就是现在这一版，再读一次；已经合并、
    关掉了的不算。"""
    if heads is None or all(heads.values()):
        return heads
    known = await _known(session, root)
    unread = {key: known[key] for key, head in heads.items() if not head and key in known}
    return {**{key: head for key, head in heads.items() if head}, **await _heads(unread)}


def _seen(data: dict[str, Any], heads: dict[str, str] | None) -> dict[str, Any]:
    """写进验收记录：看的是哪些 PR 的哪个提交（None = 还没记过 PR），`head` 是在跟的那个 PR 的。"""
    head = (heads or {}).get(merge_review.pr_key(str(data.get("pr_url") or "")))
    return {"heads": heads, **({"head": head} if head else {})}


async def unanswered(
    session: AsyncSession, root: WorkTask, heads: Iterable[str] | None, *, besides: int = 0
) -> str:
    """还没答的验收卡里请人验了这几个 PR 的（记号，None 是全部），写成「T-12-Q3（等张三）」；没有
    是空。没分是哪个 PR 的卡，哪个 PR 都要等它。"""
    wanted = None if heads is None else set(heads)
    rows = await session.scalars(
        select(WorkTask)
        .where(
            WorkTask.root_id == root.id,
            WorkTask.status.in_(WORK_TASK_OPEN),
            WorkTask.ask.has_key("acceptance"),
        )
        .order_by(WorkTask.id)
    )
    return "、".join(
        [
            f"{row.code}（等{name_of(await session.get(User, row.assignee_user_id))}）"
            for row in rows
            if row.id != besides
            and (
                wanted is None
                or not (asked := (row.ask or {})["acceptance"].get("heads"))
                or wanted & set(asked)
            )
        ]
    )


async def waiting_on(
    session: AsyncSession, root: WorkTask, user_id: uuid.UUID, heads: dict[str, str] | None
) -> str:
    """他手上还没答的、问到同样 PR 的验收卡编号；没有是空。"""
    rows = await session.scalars(
        select(WorkTask)
        .where(
            WorkTask.root_id == root.id,
            WorkTask.status.in_(WORK_TASK_OPEN),
            WorkTask.assignee_user_id == user_id,
            WorkTask.ask.has_key("acceptance"),
        )
        .order_by(WorkTask.id)
    )
    return next(
        (r.code for r in rows if _same_prs((r.ask or {})["acceptance"].get("heads"), heads)), ""
    )


async def seen_before(
    session: AsyncSession, root: WorkTask, user_id: uuid.UUID, heads: dict[str, str] | None
) -> str:
    """他最近一次在卡上验过同样 PR 的那张卡的编号；没有是空。没点卡、员工收掉的不算。"""
    for one in await _checked(session, root):
        if one.user_id == user_id and one.chosen and _same_prs(one.heads, heads):
            return one.code
    return ""


def _same_prs(asked: dict[str, str] | None, heads: dict[str, str] | None) -> bool:
    """两张验收卡问的有没有同一个 PR；都没记过 PR 的也算。"""
    return bool(set(asked) & set(heads)) if asked and heads else not asked and not heads


async def accept(
    session: AsyncSession, question: WorkTask, user: User, asked: dict[str, Any]
) -> str:
    """验收卡上点了「验收通过」：平台记需求方验收，算在发卡时各个 PR 的那个提交上（他看的就是
    那一版）。返回交回调度员的说明。"""
    root = await root_of(session, question)
    # 空的是以前的写法：发卡时一个 PR 都没记过。
    heads = await _still(session, root, asked.get("heads") or None)
    # 平台自己合并、发布时也在改这一列：锁住重读再写。
    await session.refresh(root, attribute_names=["delivery"], with_for_update=True)
    data = root.delivery or {}
    stage = str(data.get("stage") or ORDER[0])
    merged = {
        merge_review.pr_key(str(h.get("url") or ""))
        for h in data.get("history") or []
        if h.get("stage") == "merged"
    }
    record_approval(session, root, "accepted", user, _seen(data, heads), how="在验收卡上点了通过")
    said = "平台已经记好需求方验收（accepted），不用再 record_stage"
    if heads == {} or (stage in AFTER_MERGE and set(heads or {}) <= merged):
        # 合并之后才请他看的，或者他点晚了：阶段不往回改。
        root.delivery = {**(root.delivery or {}), "stage": stage}
        return said
    if heads:
        said += f"（验的是 {_short(heads)}）"
    if rest := await unanswered(session, root, heads, besides=question.id):
        return f"{said}。他点的时候还有验收卡没答：{rest}，都通过了再问合并"
    others = heads is not None and set(await _known(session, root)) - set(heads) - merged
    return f"{said}，接着问合并" + ("：别的 PR 没验完的不用等" if others else "")


def _url(value: Any) -> str:
    url = value.strip() if isinstance(value, str) else ""
    if url and not url.startswith(("https://", "http://")):
        raise WorkTaskError(422, "url 要以 https:// 开头")
    return url[:URL_MAX]


def _doubt(cards: list[Checked], heads: dict[str, str] | None) -> str:
    """要记他验收通过，但他最近在验收卡上答的对不上（没点通过，或看的是别的提交）：写明差在哪。"""
    for key, head in (heads or {"": ""}).items():
        card = next((one for one in cards if one.heads is None or key in one.heads), None)
        if card is None or not card.chosen:
            continue
        before = (card.heads or {}).get(key) or ""
        if card.chosen != ACCEPTED["key"]:
            said = f"没有点通过（{clip(card.text, NOTE_MAX) or '选的是该问别人'}）"
        elif before and head and not _same_commit(before, head):
            said = f"验的是提交 {before[:7]}，PR 现在是 {head[:7]}"
        else:
            continue
        return (
            f"他在 {card.code} 里{said}：之后他说过现在这一版可以的，note 附他的原话再记；"
            "没有说过的，再发一张验收卡请他看现在这一版"
        )
    return ""


async def _accepting(
    session: AsyncSession, root: WorkTask, args: dict[str, Any], url: str, note: str
) -> dict[str, Any]:
    """员工手工记的验收：谁验的（或者免验收），算在哪几个 PR 现在的提交上。

    哪几个：url 写的那个 PR；没写的，按他最近答的那张验收卡；都没有的，只有一个开着时就是它。"""
    cards: list[Checked] = []
    named = True
    if not args.get("approver_id") and args.get("waived") is True:
        # 合并之前的事员工能自己拍板：纯技术改动、需求负责人没有东西可看的，自己定免验收。
        if not note:
            raise WorkTaskError(422, "自己定免验收要在 note 写明理由（为什么没有东西可看）")
        by: dict[str, Any] = {"waived": True}
    else:
        who = await approver(session, root, args.get("approver_id"))
        if who is None:
            raise WorkTaskError(
                422,
                "approver_id 要是在这件事里用 ask_human 问过验收、而且回答了的同事："
                "先带分支环境链接和用例发验收卡（acceptance=true），他点通过平台自动记；"
                "纯技术改动没有东西可看的，"
                "可以不填 approver_id、带 waived=true 和 note 自己定免验收",
            )
        cards = [card for card in await _checked(session, root) if card.user_id == who.id]
        need = gate.requirement_owners(root)
        named = not need or str(who.id) in (*need, _owner(root, "tech"))
        if not named and not cards:
            raise WorkTaskError(
                422,
                "验收要由需求负责人、技术负责人，或验收卡（ask_human 带 acceptance=true）"
                "问过的人来点",
            )
        by = {"approver_id": str(who.id), "approver": name_of(who)}
    urls = [url] if merge_review.pr_key(url) else []
    if not urls and cards and cards[0].heads:
        known = await _known(session, root)
        urls = [known[key] for key in cards[0].heads if key in known]
    try:
        heads = await _still(session, root, await to_accept(session, root, urls))
    except ValueError as exc:
        raise WorkTaskError(422, str(exc)) from None
    # 不是负责人的，只算验收卡请他验过的那几个。
    asked = [card.heads for card in cards]
    if not named and (
        unseen := [key for key in heads or {} if not any(c is None or key in c for c in asked)]
    ):
        raise WorkTaskError(422, f"没有用验收卡请他验过 {_short(unseen)}：先发一张给他")
    if by.get("waived"):
        for key in heads or {}:
            link = f"https://github.com/{key.replace('#', '/pull/')}"
            if wrong := await disputed(session, root, link):
                raise WorkTaskError(422, wrong)
    if not note and (doubt := _doubt(cards, heads)):
        raise WorkTaskError(422, doubt)
    return {**by, **_seen(root.delivery or {}, heads)}


# 看着像预发、测试的环境名：没登记发布步骤的仓库，只问过这种环境时不能当成批准了发正式。
BEFORE_LIVE = re.compile(r"test|dev|stag|pre|sand|uat|qa|beta|gray", re.I)


async def _release_env(session: AsyncSession, root: WorkTask, repo: str, given: str) -> str:
    """记批准发布说的是这个仓库的哪个环境：登记了发布步骤的是最后一个（前面的不用记）。"""
    from coreman.core.work_tasks import carry  # carry 引用本模块

    found = await gate.lookup(session, repo)
    names = [str(step["env"]) for step in (found.releases if found else None) or []]
    if names:
        if given and given != names[-1]:
            raise WorkTaskError(
                422, f"{repo} 发到 {names[-1]} 才记批准发布：发到 {given} 的不用记，点了同意就去发"
            )
        return names[-1]
    if given:
        return given
    envs = [
        env for env in await carry.release_envs(session, root, repo) if not BEFORE_LIVE.search(env)
    ]
    if len(envs) > 1:
        raise WorkTaskError(422, f"{repo} 问过 {'、'.join(envs)}：release_env 写明是哪个环境")
    return envs[0] if envs else ""


async def _release_approver(
    session: AsyncSession, root: WorkTask, args: dict[str, Any], url: str
) -> tuple[User, dict[str, Any]]:
    """批准发布只认发布卡（或选了合并并上线的合并卡）上点的同意：同一个仓库、同一个环境，能放行的人
    点的，之后没有改口。返回点的人和写进记录的环境；没有就抛 422。"""
    from coreman.core.work_tasks import carry  # carry 引用本模块

    named = gate.normalize(url)
    fallback = [gate.normalize(str((root.delivery or {}).get("pr_url") or ""))]
    repos = [named] if named else (pending_release(root) or fallback)
    asked_for = [repo for repo in repos if not await _by_hand(session, repo)]
    if repos and not asked_for:
        raise WorkTaskError(422, f"{'、'.join(repos)} {gate.BY_HAND}")
    repos = asked_for
    chosen, envs = [], {}
    for repo in repos:
        env = await _release_env(session, root, repo, str(args.get("release_env") or "").strip())
        given = await carry.approved_release(session, root, repo, env) if env else None
        if given is None or given.user.status != "active":
            where = f"{repo or '这个仓库'} 发到 {env or '正式环境'}"
            raise WorkTaskError(
                422,
                f"没有查到{where}的同意：批准发布只认这个仓库、这个环境的发布卡（或选了合并并上线的"
                "合并卡）上放行人点的，后来改口的、之后又合并了别的 PR 的也不算；他在群里说的、"
                "在别的卡上答的都不算。用 ask_human 带 release_repo、release_env 发发布卡，"
                "他点了同意平台自己去发、自动记好。有人已经自己在 GitHub 上发了的也这样问一次，"
                "平台核对到线上已经包含就直接记已上线、不发卡",
            )
        chosen.append(given.user)
        envs[repo] = env
    asked = str(args.get("approver_id") or "")
    who = next((user for user in chosen if str(user.id) == asked), None)
    if who is None and asked:
        raise WorkTaskError(422, f"approver_id 填错了：发布卡上点同意的是{name_of(chosen[-1])}")
    who = who or chosen[-1]
    only = list(envs.items())
    return who, {"env": only[0][1]} if len(only) == 1 else {"envs": envs}


async def _by_hand(session: AsyncSession, repo: str) -> bool:
    found = await gate.lookup(session, repo)
    return found is not None and found.by_hand


async def _applied(
    session: AsyncSession, root: WorkTask, url: str, note: str
) -> tuple[str, list[str]] | None:
    """记已上线的是合并后手工生效的仓库：返回哪个仓库、这件事里还有哪些没上线；不是返回 None。"""
    from coreman.core.work_tasks import ship  # ship 引用本模块

    repo, pending = gate.normalize(url), pending_release(root) or []
    if not repo and pending and all([await _by_hand(session, one) for one in pending]):
        raise WorkTaskError(422, f"{'、'.join(pending)} {gate.BY_HAND}")
    if not repo or not await _by_hand(session, repo):
        return None
    if repo not in pending:
        raise WorkTaskError(422, f"{repo} 没有合并了、还没记已上线的改动：合并了再记")
    if not note:
        raise WorkTaskError(422, "手工生效的，note 写谁执行的、在哪个环境、怎么核对的")
    rest = [one for one in await ship.left(session, root, {repo}) if one not in applied(root)]
    return repo, [*rest, *(str(one["url"]) for one in open_prs(root).values())]


async def record(
    session: AsyncSession, row: WorkTask, me: Bot, args: dict[str, Any]
) -> dict[str, Any]:
    """记一个阶段。参数问题抛 422（员工改了重交）。"""
    root = await root_of(session, row)
    if root.goal_kind != "development":
        raise WorkTaskError(422, f"{root.code} 不是开发类任务，不用记阶段")
    stage = args.get("stage")
    if stage not in STAGES:
        raise WorkTaskError(422, f"stage 要是 {'、'.join(STAGES)} 之一")
    url = _url(args.get("url"))
    note = clip(str(args.get("note") or "").strip(), NOTE_MAX)
    data: dict[str, Any] = dict(root.delivery or {})
    history = list(data.get("history") or [])
    done = {h.get("stage") for h in history}
    entry: dict[str, Any] = {"stage": stage, "at": now().isoformat(), "by": me.name}
    if stage == "pr_open":
        if not url:
            raise WorkTaskError(422, "已开 PR 要给 url（PR 链接）")
        # 又记一遍的是重新打开了；别的 PR 关没关照旧。
        set_closed(root, url, False)
        data = {**(root.delivery or {}), "pr_url": url}
        if row.id != root.id:
            # 谁开的：检查没过、有冲突时直接找它（见 pr_news）。
            entry["task"] = row.code
    if stage == "accepted":
        entry.update(await _accepting(session, root, args, url, note))
        if entry.get("approver_id"):
            data["accepted_by"] = entry["approver_id"]
    if stage == "merge_approved":
        pr = url or str(data.get("pr_url") or "")
        seen = (
            await merge_review.approval(session, root, str(args.get("approver_id") or ""), pr)
            if pr
            else None
        )
        light = bool(seen and seen.get("light"))
        if "accepted" not in done and not light:
            raise WorkTaskError(
                422,
                "批准合并前要先有需求方验收（accepted）：发验收卡请需求负责人在分支环境验收",
            )
        if seen is None:
            raise WorkTaskError(
                422,
                "批准合并要有人在合并卡上点过「同意合并」：用 ask_human 带 pr_url、preview_url"
                "（分支测试环境）、report_url 和 report_commit（评审报告）问合并"
                "（问谁平台按仓库定），"
                "他看过点了同意再记；卡上的 PR 要是这件事的 PR",
            )
        moved = await merge_review.check_head(seen)
        if moved:
            raise WorkTaskError(422, moved)
        missing = _missing(root, pr, str(seen.get("head") or ""))
        if (
            not light
            and missing
            and str(args.get("approver_id") or "") not in gate.requirement_owners(root)
        ):
            raise WorkTaskError(422, missing)
        if seen.get("preview_url"):
            entry["preview_url"] = seen.get("preview_url")
        if seen.get("report_url"):
            entry["report_url"] = seen.get("report_url")
        entry["head"] = seen.get("head")
        if light:
            entry["lane"] = "light"
            if missing:
                # 轻量通道：技术负责人看过 diff 点的同意同时算验收，先补记一条验收。
                who = await approver(session, root, args.get("approver_id"))
                if who is not None:
                    history.append(
                        {
                            **_accepted_at(pr, str(seen.get("head") or "")),
                            "approver_id": str(who.id),
                            "approver": name_of(who),
                            "note": LIGHT_NOTE,
                        }
                    )
                    data["accepted_by"] = str(who.id)
    if stage in APPROVALS:
        if stage == "release_approved":
            who, where = await _release_approver(session, root, args, url)
            entry.update(where)
        else:
            # 上面核对过：是他在这个 PR 的合并卡上点的。
            who = await session.get(User, uuid.UUID(str(args["approver_id"])))
        if who is None or who.status != "active":
            raise WorkTaskError(422, "approver_id 对应的同事已停用：重新发合并卡、发布卡问")
        entry["approver_id"], entry["approver"] = str(who.id), name_of(who)
        data[f"{stage}_by"] = str(who.id)
    if stage == "merged":
        if "merge_approved" not in done:
            raise WorkTaskError(422, "合并前要先有人批准合并（merge_approved）")
        if not merge_review.pr_key(url) and (opened := open_prs(root)):
            # 记不清是哪个的话，后面就看不出哪个还没合并、哪个仓库还没上线。
            if len(opened) > 1:
                raise WorkTaskError(
                    422, f"开着 {len(opened)} 个 PR（{_short(opened)}）：url 写明合并的是哪个"
                )
            url = str(next(iter(opened.values()))["url"])
    rest: list[str] = []
    if stage == "released":
        by_hand = await _applied(session, root, url, note)
        if by_hand is None and "release_approved" not in done:
            raise WorkTaskError(422, "发布前要先有人批准发布（release_approved）")
        version = clip(str(args.get("version") or "").strip(), 100)
        if by_hand is not None:
            repo, rest = by_hand
            entry["by_hand"] = True
            version = version or merge_sha(root, repo)[:12]
        if not url or not version:
            raise WorkTaskError(422, "已上线要给 url（发布记录）和 version（线上版本号）作为证据")
        if not rest:
            data["release_url"], data["version"] = url, version
        entry["version"] = version
    if url:
        entry["url"] = url
    if note:
        entry["note"] = note
    history.append(entry)
    # 还有别的没上线：只记这个仓库的，整件事停在原来的阶段。
    data["stage"], data["history"] = data.get("stage") if rest else stage, history
    root.delivery = data
    text = f"{gate.normalize(url)} 已手工生效" if rest else f"阶段：{STAGES[stage]}"
    if entry.get("approver"):
        text += f"（{entry['approver']}拍板）"
    if stage == "accepted" and note:
        text += f"，{note}"
    if stage == "released":
        text += f"，线上版本 {entry['version']}"
    add_event(
        session,
        root,
        kind="stage",
        actor_type="bot",
        actor_id=str(me.id),
        human_text=clip(text, 200),
        detail=entry,
    )
    if rest:
        return {
            "ok": True,
            "stage": data["stage"],
            "next": f"记下了。还有 {'、'.join(rest)} 没有上线，接着推进{BY_BATCH}",
        }
    return {"ok": True, "stage": stage}


def record_system(
    session: AsyncSession, root: WorkTask, stage: str, *, url: str = "", note: str = ""
) -> None:
    """平台自己看到的阶段变化（例如 PR 合并了）：不核对拍板人，经过里写明是平台记的。"""
    data: dict[str, Any] = dict(root.delivery or {})
    entry: dict[str, Any] = {"stage": stage, "at": now().isoformat(), "by": "平台"}
    if url:
        entry["url"] = url[:URL_MAX]
    if note:
        entry["note"] = clip(note, NOTE_MAX)
    data["stage"], data["history"] = stage, [*(data.get("history") or []), entry]
    root.delivery = data
    text = f"阶段：{STAGES[stage]}（平台看到的）" + (f"，{note}" if note else "")
    add_event(
        session,
        root,
        kind="stage",
        actor_type="system",
        actor_id=None,
        human_text=text,
        detail=entry,
    )


def record_approval(
    session: AsyncSession,
    root: WorkTask,
    stage: str,
    user: User,
    extra: dict[str, Any],
    how: str = "在卡上点了同意",
) -> None:
    """拍板人在合并卡、发布卡上点了同意，平台接着去合并、发布时由平台记批准这一步。
    `how`：他怎么同意的；沿用上次的同意时写明是哪一次（见 carry）。"""
    data: dict[str, Any] = dict(root.delivery or {})
    entry: dict[str, Any] = {
        "stage": stage,
        "at": now().isoformat(),
        "by": "平台",
        "approver_id": str(user.id),
        "approver": name_of(user),
        **extra,
    }
    data[f"{stage}_by"] = str(user.id)
    data["stage"], data["history"] = stage, [*(data.get("history") or []), entry]
    root.delivery = data
    add_event(
        session,
        root,
        kind="stage",
        actor_type="system",
        actor_id=None,
        human_text=f"阶段：{STAGES[stage]}（{name_of(user)}{how}）",
        detail=entry,
    )


def add_merge(merges: dict[str, Any], pr_url: str, sha: str, at: str = "") -> dict[str, Any]:
    """每个仓库各记各的；同一个仓库先后合并了几个 PR 的，记最后合并的那个：主干上它包含前面的，
    等构建、核对线上版本都按它来。`at` 是合并的时间，不给就是刚合并的。"""
    repo = gate.normalize(pr_url)
    last = merges.get(repo) or {}
    if (
        at
        and last.get("at")
        and not merge_review.same_pr(str(last.get("pr_url") or ""), pr_url)
        and datetime.fromisoformat(at) < datetime.fromisoformat(last["at"])
    ):
        return merges
    return {**merges, repo: {"sha": sha, "pr_url": pr_url, "at": at or now().isoformat()}}


def set_merge(root: WorkTask, pr_url: str, sha: str, at: str = "") -> None:
    """记下这个 PR 合并的提交（见 `add_merge`）。读不到提交也记：不能当作仓库还停在上一次合并。"""
    data = dict(root.delivery or {})
    merges, repo = data.get("merges") or {}, gate.normalize(pr_url)
    if (last := merges.get(repo)) and not last.get("at"):
        # 以前没记合并的时间：用记「已合并」那一条的。
        noted = [
            str(h["at"])
            for h in data.get("history") or []
            if h.get("stage") == "merged"
            and merge_review.same_pr(str(h.get("url") or ""), str(last.get("pr_url") or ""))
        ]
        merges = {**merges, repo: {**last, "at": noted[-1] if noted else ""}}
    data["merges"] = add_merge(merges, pr_url, sha, at)
    if sha and merge_review.same_pr(str(data.get("pr_url") or ""), pr_url):
        data["merge_sha"] = sha
    root.delivery = data


def merge_sha(root: WorkTask, repo: str) -> str:
    """这件事在这个仓库（`<组织>/<仓库>`）最后合并的提交；没有、当时没读到返回空。"""
    data = root.delivery or {}
    if merge := (data.get("merges") or {}).get(repo):
        return str(merge.get("sha") or "")
    # 以前只记最近合并的那一个 PR 的提交，之后可能又换了别的 PR 跟：是哪个仓库的，看平台最近一次
    # 记「已合并」的是哪个 PR。
    seen = [
        str(h["url"])
        for h in data.get("history") or []
        if h.get("stage") == "merged" and h.get("by") == "平台" and h.get("url")
    ]
    last = seen[-1] if seen else str(data.get("pr_url") or "")
    return str(data.get("merge_sha") or "") if gate.normalize(last) == repo else ""


def add_deployment(
    session: AsyncSession, root: WorkTask, entry: dict[str, Any], *, text: str
) -> None:
    """记一次发布的结果：平台自己发的（见 ship）和 GitHub 通知来的（见 github_hooks）共用。"""
    data: dict[str, Any] = dict(root.delivery or {})
    data["deployments"] = [*(data.get("deployments") or []), entry][-DEPLOYS_MAX:]
    root.delivery = data
    add_event(
        session,
        root,
        kind="deploy",
        actor_type="system",
        actor_id=None,
        human_text=clip(text, 200),
        detail=entry,
    )


def latest(root: WorkTask, repo: str, env: str) -> dict[str, Any] | None:
    """这个仓库最近一次成功发到这个环境的记录：那里现在跑着的就是它。看不出发的是哪个版本的
    （没写 sha、merge_sha、tag）不算。"""
    for entry in reversed((root.delivery or {}).get("deployments") or []):
        if (
            entry.get("env") == env
            and entry.get("conclusion") == "success"
            and entry.get("repo") == repo
            and (entry.get("merge_sha") or entry.get("sha") or entry.get("tag"))
        ):
            return dict(entry)
    return None


def deployed(root: WorkTask, repo: str, env: str, sha: str) -> dict[str, Any] | None:
    """这个环境现在跑着的包含这次合并：返回那次发布的记录（同仓库、同一个合并提交）。

    一件事会先后跟好几个 PR（如先买家网站、后运营后台），deployments 里留着前一个 PR 的发布：
    不核对仓库和合并提交，会把买家网站的正式发布当成运营后台这次修复已上线。之后又发了别的版本
    （例如退回了旧版）的，以前发过也不算。
    """
    entry = latest(root, repo, env)
    return entry if entry is not None and sha and entry.get("merge_sha") == sha else None


# 还有没上线的，告诉调度员接着推进时补一句（见 batches）。
BY_BATCH = "；这一批原来要做的都上线了、剩下的是后来新报的，就用 submit_result 带 next_batch 交付"


def released(root: WorkTask) -> bool:
    return (root.delivery or {}).get("stage") == "released"


def _merges(root: WorkTask) -> list[tuple[int, str]]:
    """记过的每次合并：在历史的第几条、合并的哪个 PR（以前没写的算当时在跟的那个）。"""
    opened, found = "", []
    for i, entry in enumerate((root.delivery or {}).get("history") or []):
        url = str(entry.get("url") or "")
        if entry.get("stage") == "pr_open":
            opened = url
        elif entry.get("stage") == "merged":
            found.append((i, url or opened))
    return found


def last_merged(root: WorkTask, repo: str) -> str:
    """这个仓库最后合并的那个 PR 的链接；没记过的写仓库名。"""
    merge = ((root.delivery or {}).get("merges") or {}).get(repo) or {}
    return str(merge.get("pr_url") or repo)


def merged_prs(root: WorkTask) -> set[str]:
    """记过合并的 PR（记号）。"""
    return {merge_review.pr_key(url) for _, url in _merges(root)}


def merge_noted(root: WorkTask, pr_url: str) -> bool:
    """记过这个 PR 合并了。以前没写是哪个、也看不出来的算记过。"""
    return any(not url or merge_review.same_pr(url, pr_url) for _, url in _merges(root))


def pending_release(root: WorkTask) -> list[str] | None:
    """合并过 PR、之后还没记「已上线」的仓库；一个 PR 都没合并过返回 None。"""
    merged = {gate.normalize(url): i for i, url in _merges(root)}
    if not merged:
        return None
    live: dict[str, int] = {}
    for i, entry in enumerate((root.delivery or {}).get("history") or []):
        if entry.get("stage") == "released":
            # 平台是都上线了才记的；员工记的只算发布记录写的那个仓库，看不出是哪个的都算。
            one = "" if entry.get("by") == "平台" else gate.normalize(str(entry.get("url") or ""))
            live.update(dict.fromkeys([one] if one and one in merged else merged, i))
    return [repo for repo, i in merged.items() if i > live.get(repo, -1)]


def applied(root: WorkTask) -> set[str]:
    """合并过、之后都记了「已上线」的仓库。"""
    return {gate.normalize(url) for _, url in _merges(root)} - set(pending_release(root) or [])


def closed(root: WorkTask) -> set[str]:
    """看到没合并就关掉了的 PR（记号）：不等它合并，也不带到下一批。"""
    data = root.delivery or {}
    # 以前只记在跟的那个 PR 关没关。
    old = [merge_review.pr_key(str(data.get("pr_url") or ""))] if data.get("pr_closed") else []
    return {*(data.get("closed") or []), *old}


def set_closed(root: WorkTask, pr_url: str, gone: bool) -> None:
    """记下这个 PR 没合并就关掉了，或者又打开了。"""
    key, data = merge_review.pr_key(pr_url), dict(root.delivery or {})
    data["closed"] = sorted(closed(root) | {key} if gone else closed(root) - {key})
    data.pop("pr_closed", None)
    root.delivery = data


def unmerged_prs(root: WorkTask) -> dict[str, dict[str, Any]]:
    """这件事的 PR 里没记过合并的：记号 → 记它的那条。没记开 PR、只请人验过的（链接写在产出里）
    也算。"""
    found: dict[str, dict[str, Any]] = {}
    for entry in (root.delivery or {}).get("history") or []:
        if entry.get("stage") == "pr_open":
            found[merge_review.pr_key(str(entry.get("url") or ""))] = entry
        elif entry.get("stage") == "accepted":
            for key in entry.get("heads") or {}:
                link = f"https://github.com/{key.replace('#', '/pull/')}"
                opened = {"stage": "pr_open", "at": entry.get("at"), "by": "平台", "url": link}
                found.setdefault(key, opened)
    done = merged_prs(root)
    return {key: entry for key, entry in found.items() if key and key not in done}


def set_branch(root: WorkTask, pr_url: str, branch: str) -> None:
    """记下这个 PR 是从哪个分支开的，写在「已开 PR」那条里，换批时一起带走。记过的不改。"""
    key, data = merge_review.pr_key(pr_url), root.delivery or {}
    history = list(data.get("history") or [])
    for i, entry in enumerate(history):
        if (
            branch
            and entry.get("stage") == "pr_open"
            and not entry.get("branch")
            and merge_review.pr_key(str(entry.get("url") or "")) == key
        ):
            history[i] = {**entry, "branch": branch[:BRANCH_MAX]}
            root.delivery = {**data, "history": history}


def prs(root: WorkTask, task: str = "") -> list[dict[str, Any]]:
    """任务页列的 PR，开着的在前、新的在前；`task`：只要这件子任务开的。"""
    found: dict[str, dict[str, Any]] = {}
    for entry in (root.delivery or {}).get("history") or []:
        url = str(entry.get("url") or "")
        if entry.get("stage") not in ("pr_open", "merged") or not (key := merge_review.pr_key(url)):
            continue
        seen = found.pop(key, {})
        found[key] = {
            "url": url,
            "branch": entry.get("branch") or seen.get("branch", ""),
            "task": entry.get("task") or seen.get("task", ""),
            "at": entry.get("at"),
        }
    merged, gone = merged_prs(root), closed(root)
    out = [
        {
            "name": key.partition("/")[2],
            "url": pr["url"],
            "branch": pr["branch"],
            # 开着、关掉的是登记的时间，合并了的是看到合并的时间。
            "at": pr["at"],
            "state": "merged" if key in merged else "closed" if key in gone else "open",
        }
        for key, pr in reversed(found.items())
        if not task or pr["task"] == task
    ]
    return sorted(out, key=lambda pr: pr["state"] != "open")


def open_prs(root: WorkTask) -> dict[str, dict[str, Any]]:
    """其中没看到关掉的，也就是还要等它合并的。"""
    gone = closed(root)
    return {key: entry for key, entry in unmerged_prs(root).items() if key not in gone}


def unmerged(root: WorkTask) -> dict[str, Any]:
    """开着没合并的 PR，写成下一批的阶段记录：各自的验收一起带过去，接着算数。"""
    opened = open_prs(root)
    if not opened:
        return {}
    passed: dict[int, dict[str, Any]] = {}
    for key, entry in opened.items():
        for seen, head in _passes(root, str(entry["url"])):
            passed.setdefault(id(seen), {**seen, "heads": {}})["heads"][key] = head
    history = sorted([*opened.values(), *passed.values()], key=lambda entry: str(entry["at"]))
    url = str((root.delivery or {}).get("pr_url") or "")
    if merge_review.pr_key(url) not in opened:
        url = str(list(opened.values())[-1]["url"])
    return {"stage": history[-1]["stage"], "history": history, "pr_url": url}


# 卡上的阶段条：八个阶段并成五段，手机上一行放得下。
SEGMENTS = ("开发", "测试", "验收", "批准合并", "上线")
_SEGMENT = {
    "developing": 0,
    "pr_open": 1,
    "testing": 1,
    "accepted": 3,
    "merge_approved": 3,
    "merged": 4,
    "release_approved": 4,
    "released": 5,
}


def segment(root: WorkTask, ask: dict[str, Any] | None = None) -> int:
    """现在走到阶段条的第几段，全走完是段数。正在问人的（`ask`）以问的事为准；上一批已经上线、
    又有 PR 开着的，按开着的那些算，不停在「已上线」。"""
    ask = ask or {}
    if ask.get("acceptance") is not None:
        return 2
    if ask.get("merge"):
        return 3
    if ask.get("release"):
        return 4
    stage = str((root.delivery or {}).get("stage") or "developing")
    if stage == "released" and (left := unmerged(root)):
        stage = str(left["stage"])
    return _SEGMENT.get(stage, 0)
