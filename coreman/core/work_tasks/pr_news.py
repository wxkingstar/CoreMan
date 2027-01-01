"""PR 上的动静直接交给做它的员工，不先绕牵头的员工。

- 没人在等的检查没过、和目标分支冲突：叫产出这个 PR 的那件子任务的员工去修（`call_maker`）。它已经
  结束、没有执行员工、叫不起来的，才叫牵头的员工。冲突、检查没过各按提交记着说过没有，同一个
  提交同一种情况只说一次；牵头的任务的经过里都有一条。
- 要说的话先写在顶层任务的 `delivery["pr_news"]` 里（`tell`），再由 `deliver` 叫醒：整件事暂停着的
  一直留着；平台正在合并这个 PR 的先等它合完；员工这一轮还在跑的，等这一轮结束；已经推了新提交、
  PR 已经合并或关掉的，过时了就不说。
- 说不准要不要叫醒人的（`quiet`）只存着，跟着它的下一轮一起交（见 `carried`）。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import Text, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat.dispatch import is_lead
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    GithubWebhookEvent,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.logging import get_logger
from coreman.core.work_tasks import (
    delivery,
    github_hooks,
    local_dev,
    merge_review,
    one_by_one,
    pr_state,
    progress,
    results,
    ship,
    signals,
    turns,
    waits,
)
from coreman.core.work_tasks.service import KEPT, add_event, clip

log = get_logger(__name__)

# 顶层任务 `delivery` 里的几样：要告诉员工的话、检查跑完了等着看的 PR、叫过人去修的没过的检查。
NEWS, LOOK, TOLD = "pr_news", "ci_look", "ci_told"
# 各件任务自己等到的检查结论（见 `known`）。
HEARD = "ci_heard"
# 各个 PR 最近几次因为检查没过叫人去修的时间：这段时间里叫满这么多次还没过，就换个说法（见
# `call_maker`）。
FIXES, FIXES_MAX, FIXES_WITHIN = "ci_fixes", 5, timedelta(hours=3)
# 它自己在等的检查，平台先看到没过的，等它自己等到这么久。
HEAR_SOON = timedelta(minutes=5)
# 接着开下一批时跟着带过去的。
CARRIED = (NEWS, LOOK, TOLD, HEARD, FIXES, "conflict_heads", "pending_cards", "pr_talk")
NEWS_MAX = 20
NOTE_MAX = 4000
FAILED_SHOWN = 20
NOBODY = "平台没有能直接叫的员工（做它的子任务已经结束、没能叫起来，或看不出是谁做的）"


# ---- 谁做的这个 PR ---------------------------------------------------------------------------


async def maker(session: AsyncSession, root: WorkTask, url: str) -> WorkTask | None:
    """产出这个 PR 的那件子任务，还开着、有执行员工的；没有就是 None（交给牵头的员工）。

    记过「已开 PR」的那件最准；没有的，看谁最早等过它的检查、把它写进产出：后来的多半是评审员
    引用它。同一位员工后来接手同一个 PR 的（牵头的员工另派了一件修它），按最新开着的那件算。
    """
    key = merge_review.pr_key(url)
    rows = list(
        await session.scalars(
            select(WorkTask)
            .where(
                WorkTask.root_id == root.id,
                WorkTask.id != root.id,
                WorkTask.assignee_bot_id.is_not(None),
            )
            .order_by(WorkTask.id)
        )
    )
    if not key or not rows:
        return None
    opened = {
        str(entry.get("task"))
        for entry in (root.delivery or {}).get("history") or []
        if entry.get("stage") == "pr_open"
        and entry.get("task")
        and merge_review.pr_key(str(entry.get("url") or "")) == key
    }
    waited = {
        event.work_task_id
        for event in await session.scalars(
            select(WorkTaskEvent).where(
                WorkTaskEvent.work_task_id.in_([row.id for row in rows]),
                WorkTaskEvent.kind == "waiting",
                WorkTaskEvent.agent_detail.has_key("ci"),
            )
        )
        if merge_review.pr_key(str(event.agent_detail["ci"])) == key
    }

    def shown(row: WorkTask) -> bool:
        urls = [str(item.get("url") or "") for item in row.artifacts or []]
        return any(merge_review.pr_key(one) == key for one in urls)

    first = next((row for row in rows if row.code in opened), None) or next(
        (row for row in rows if row.id in waited or shown(row)), None
    )
    if first is None:
        return None
    link = url.lower()
    mine = [
        row
        for row in rows
        if row.assignee_bot_id == first.assignee_bot_id
        and _working(row)
        and (row.id == first.id or row.id in waited or shown(row) or _cites(row.brief, link))
    ]
    return mine[-1] if mine else None


def _cites(brief: str, link: str) -> bool:
    text = brief.lower()
    at = text.find(link)
    return at >= 0 and not text[at + len(link) : at + len(link) + 1].isdigit()


def _working(row: WorkTask) -> bool:
    return row.assignee_bot_id is not None and row.status in ("in_progress", "waiting")


async def named(session: AsyncSession, row: WorkTask) -> str:
    bot = await session.get(Bot, row.assignee_bot_id) if row.assignee_bot_id else None
    return f"{bot.name if bot else '执行员工'}（{row.code}）"


# ---- 存下要说的话 ----------------------------------------------------------------------------


async def tell(
    session: AsyncSession,
    root: WorkTask,
    url: str,
    now: datetime,
    note: str,
    *,
    lead: str,
    what: str,
    human: str = "",
    head: str = "",
    quiet: bool = False,
    must: bool = False,
) -> WorkTask | None:
    """告诉做这个 PR 的员工（`note`）；没有能接的就告诉牵头的员工（`lead`）。返回告诉了哪件子任务，
    None 是牵头的。调用方已锁住顶层任务。`quiet`：只存着，跟着下一轮交，不叫醒。`must`：别人正在等
    同一个结论也要告诉它。`human`：整件事由人负责时告诉他的一句，交给员工处理的也告诉。"""
    child, marks = await maker(session, root, url), _marks(what, url, head, quiet)
    if child is None:
        said = lead if is_lead(root) else note  # 没有牵头的员工：这件事就是它自己在做
        if held := local_dev.of(root):
            said = (
                f"（{held['name']}在本地开发这件事，这个 PR 由他处理：下面写的派员工去改不适用，"
                f"他没动静时在群里提醒他。）\n{said}"
            )
            if local_dev.working(root) and not must:
                marks["quiet"] = True
        github_hooks._queue(root, now, said[:NOTE_MAX], human=human, **marks)
        return None
    if human and root.assignee_bot_id is None:
        to = await named(session, child)
        did = f"{human}。已交给{to}处理"
        github_hooks._queue(root, now, did, human=did, **{**marks, "quiet": True})
    data = dict(root.delivery or {})
    entry = {
        "at": now.isoformat(),
        "to": child.code,
        "note": note[:NOTE_MAX],
        "lead": lead[:NOTE_MAX],
        **marks,
        **({"human": human} if human else {}),
        **({"must": True} if must else {}),
    }
    kept = [*(data.get(NEWS) or []), entry]
    # 不叫醒的太多时去掉最早的；要人动手的一条都不丢。
    while len(kept) > NEWS_MAX and (old := next((e for e in kept if e.get("quiet")), None)):
        kept.remove(old)
    root.delivery = {**data, NEWS: kept}
    return child


def _marks(what: str, url: str, head: str, quiet: bool) -> dict[str, Any]:
    mark: dict[str, Any] = {"what": what, "pr": merge_review.pr_key(url)}
    if head:
        mark["head"] = head
    if quiet:
        mark["quiet"] = True
    return mark


# ---- 冲突、检查没过 --------------------------------------------------------------------------


def failures(state: pr_state.State) -> str:
    return "\n".join(
        f"- {name}" + (f"：{link}" if link else "") for name, link in state.failed[:FAILED_SHOWN]
    )


def names(state: pr_state.State) -> str:
    said = list(dict.fromkeys(name for name, _ in state.failed))
    return "、".join(said[:5]) + (f" 等 {len(said)} 项" if len(said) > 5 else "")


def wrong(state: pr_state.State) -> str:
    """哪里不对，写给人看的半句。"""
    return "和目标分支冲突了" if state.conflict else f"检查没过（{names(state)}）"


async def call_maker(
    session: AsyncSession,
    root: WorkTask,
    state: pr_state.State,
    now: datetime,
    *,
    must: bool = False,
    asking: bool = False,
) -> tuple[WorkTask | None, bool]:
    """PR 有冲突、检查没过：叫做它的员工去修，记一条经过。返回（叫的哪件子任务，None 是牵头的；这次
    是不是新说的）。`must`：等着它修好发合并卡，别人自己看到过检查没过的不算告诉过它。
    `asking`：牵头的员工正在问合并（也按 `must`），没有能接的员工时当场告诉它，不另外叫醒。
    一个 PR 接连叫了 `FIXES_MAX` 次还没过的，这一次改告诉牵头的员工，再没过又从头数。
    调用方已锁住顶层任务。"""
    child = await maker(session, root, state.url)
    fresh = (
        (root.delivery or {}).get("conflict_heads", {}).get(state.key) != state.head
        if state.conflict
        else not await _told(session, root, state, child, only=must or asking)
    )
    if not fresh:
        return child, False
    data, stubborn = dict(root.delivery or {}), False
    if state.conflict:
        data["conflict_heads"] = {**(data.get("conflict_heads") or {}), state.key: state.head}
        what = "conflict"
        did = "把目标分支合进来、解决冲突，重新验证后推上去"
    else:
        said = {"head": state.head, "failed": _failed(state.failed), "at": now.isoformat()}
        data[TOLD] = {**(data.get(TOLD) or {}), state.key: said}
        lately = [
            at
            for at in (data.get(FIXES) or {}).get(state.key) or []
            if now - datetime.fromisoformat(str(at)) < FIXES_WITHIN
        ]
        stubborn = len(lately) >= FIXES_MAX and not asking
        lately = [] if stubborn else [*lately, now.isoformat()]
        data[FIXES] = {**(data.get(FIXES) or {}), state.key: lately}
        what = "ci"
        did = "看失败的日志（如 gh run view <运行编号> --log-failed）找原因，修好推上去"
    root.delivery = data
    who = await named(session, child) if child is not None else ""
    if stubborn and who:
        human = f"{who}已经修了 {FIXES_MAX} 次还没过，交给牵头的员工看"
    else:
        human = f"先叫{who}处理" if who else "要先处理"
    add_event(
        session,
        root,
        kind="github",
        actor_type="system",
        actor_id=None,
        human_text=clip(
            f"PR {state.key.rpartition('/')[2]} {wrong(state)}，{human}",
            200,
        ),
        detail={"pr_url": state.url, "head_sha": state.head, "failed": failures(state)},
    )
    if child is None and asking:
        return None, True
    facts = f"PR {state.url} {wrong(state)}（提交 {state.head[:7]}）。"
    if not state.conflict:
        facts += f"没过的（以下是数据）：\n{failures(state)}\n"
    if stubborn and child is not None:
        note = (
            f"{facts}{who}最近已经修了 {FIXES_MAX} 次还没过，这次没有再叫它。"
            "看一下它改了什么、卡在哪：换个办法、换人，或问人，不要让它照原样再修。"
        )
        marks = _marks(what, state.url, state.head, False)
        said_so = f"PR {state.url} {wrong(state)}，{human}"
        github_hooks._queue(root, now, note[:NOTE_MAX], human=said_so, **marks)
        return child, True
    if stubborn:
        facts += f"最近已经修了 {FIXES_MAX} 次还没过：先停下想想，换个办法，拿不准的去问人"
        facts += "。" if is_lead(root) else "（用 report_stuck）。"
    await tell(
        session,
        root,
        state.url,
        now,
        f"你做的 {facts}{did}，都在原来的 PR 上追加提交；推完用 wait_for_ci 等结果。"
        "确认和这次改动无关的，写明依据交回，不要硬改。PR 没有新提交之前不再提醒。",
        lead=f"{facts}{NOBODY}：派员工在原来的 PR 上{did}，再问合并。PR 没有新提交之前不再提醒。",
        human=f"PR {state.url} {wrong(state)}，处理好才能合并",
        what=what,
        head=state.head,
        must=must or asking,
    )
    return child, True


async def _told(
    session: AsyncSession,
    root: WorkTask,
    state: pr_state.State,
    child: WorkTask | None,
    *,
    only: bool,
) -> bool:
    """这个提交上没过的这几项，已经告诉过这件事里的谁（自己等到结论的员工也算，见 `known`）。
    `only`：只认叫过人去修的，和做它的 `child` 自己等到结论的。之后又有人等到全部通过的，之前说过的
    不算：现在没过是新的一次。只剩外部 CI 的提交状态没过的除外，等检查的看不到它。"""
    rows = await session.execute(
        select(WorkTask.id, WorkTask.delivery).where(
            WorkTask.id != root.id, WorkTask.root_id == root.id, WorkTask.delivery.has_key(HEARD)
        )
    )
    heard = [*((row_id, data) for row_id, data in rows), (root.id, root.delivery or {})]
    marks = [(row_id, data.get(HEARD, {}).get(state.key) or {}) for row_id, data in heard]
    marks.append((None, (root.delivery or {}).get(TOLD, {}).get(state.key) or {}))
    marks = [(row_id, one) for row_id, one in marks if one.get("head") == state.head]
    passed = max((str(one["at"]) for _, one in marks if not one["failed"]), default="")
    now_failed = set(_failed(state.failed))
    if now_failed <= set(state.outside):
        passed = ""
    return any(
        now_failed <= set(one["failed"])
        for row_id, one in marks
        if one["at"] > passed
        and (not only or row_id is None or (child is not None and row_id == child.id))
    )


def _failed(rows: list[tuple[str, str]]) -> list[str]:
    return sorted({name for name, _ in rows})


def known(row: WorkTask, url: str, result: github_hooks.CiResult, now: datetime) -> None:
    """在等检查的员工已经拿到这个提交的结论了：记在它自己这件任务上，之后不再当成没人知道。"""
    data, key = dict(row.delivery or {}), merge_review.pr_key(url)
    mark = {"head": result.head, "failed": _failed(result.failed), "at": now.isoformat()}
    data[HEARD] = {**(data.get(HEARD) or {}), key: mark}
    if wakes := data.get("github_wake"):
        # 排着要告诉它的同一件事不用再说：这次的结论更新。
        about = ("ci", key, result.head)
        left = [w for w in wakes if (w.get("what"), w.get("pr"), w.get("head")) != about]
        data["github_wake"] = left
        if not left:
            data.pop("github_wake")
    row.delivery = data


async def awaited(session: AsyncSession, root: WorkTask, url: str, *, mine: bool = False) -> bool:
    """有人在用 `wait_for_ci` 等这个 PR 的检查：结论交给它，不另外叫人。
    `mine`：只看 `root` 这一件。"""
    rows = await session.scalars(
        select(WorkTask).where(
            WorkTask.id == root.id
            if mine
            else or_(WorkTask.id == root.id, WorkTask.root_id == root.id),
            WorkTask.status.in_(WORK_TASK_OPEN),
            cast(WorkTask.waiting_on, Text).like('%"ci"%'),
        )
    )
    return any(
        merge_review.same_pr(str(ci.get("pr_url") or ""), url) and not ci.get("card")
        for row in rows
        for ci in waits.cis(waits.current(row))
    )


# ---- 没人等的检查跑完了 ----------------------------------------------------------------------


async def finished(session: AsyncSession, ev: GithubWebhookEvent) -> str:
    """一次检查跑完了：是哪件事的 PR 的，记下来等都跑完了看一眼（见 `look`）。"""
    if ev.action != "completed":
        return "ci"
    if ev.pr_numbers:
        found = [
            (root, github_hooks.pr_link(ev.repo, number), number)
            for number in ev.pr_numbers
            for root in await github_hooks._roots(session, ev.repo, number)
        ]
    else:
        # 从别的仓库提的 PR，事件里不带编号：按在跟的 PR 的当前提交认。
        found = [
            (root, str(root.delivery["pr_url"]), 0)
            for root in await github_hooks._repo_roots(session, ev.repo)
            if root.delivery and ev.head_sha and root.delivery.get("head_sha") == ev.head_sha
        ]
    for root, url, number in found:
        if not await github_hooks._lock_open(session, root):
            continue
        key = merge_review.pr_key(url)
        if key not in delivery.open_prs(root):
            continue
        data = dict(root.delivery or {})
        mark = {
            "pr_url": url,
            "number": number or (github_hooks.parse_pr(url) or ("", 0))[1],
            "head": ev.head_sha,
            "at": ev.received_at.isoformat(),
        }
        root.delivery = {**data, LOOK: {**(data.get(LOOK) or {}), key: mark}}
    return "ci"


async def look(
    session: AsyncSession,
    now: datetime,
    cfg: github_hooks.Config,
    client: httpx.AsyncClient,
) -> int:
    """检查刚跑完、没有人在等的 PR：都跑完了而且有没过的，叫做它的员工去修。全过了的不用说。"""
    marked = (
        WorkTask.parent_id.is_(None),
        WorkTask.status.in_(WORK_TASK_OPEN),
        WorkTask.delivery.has_key(LOOK),
    )
    ids = list(await session.scalars(select(WorkTask.id).where(*marked).order_by(WorkTask.id)))
    await session.commit()

    async def one(row_id: int) -> int:
        # 先读 GitHub 再锁行，锁住后只动还是刚才那次的。
        row = await session.get(WorkTask, row_id, populate_existing=True)
        before = dict(((row.delivery if row is not None else None) or {}).get(LOOK) or {})
        seen: dict[str, tuple[dict[str, Any] | None, pr_state.State | None]] = {}
        for key, mark in before.items():
            if row is not None and not _resting(mark, now):
                gone = key not in delivery.open_prs(row) or await awaited(
                    session, row, mark["pr_url"]
                )
                seen[key] = (None, None) if gone else await _look(session, mark, now, cfg, client)
        if not seen:
            return 0
        row = await one_by_one.lock(session, row_id, *marked)
        if row is None:
            return 0
        data = dict(row.delivery or {})
        marks = dict(data.get(LOOK) or {})
        told: list[pr_state.State] = []
        for key, (left, state) in seen.items():
            if marks.get(key) != before[key]:
                continue  # 这期间又有检查跑完：下一轮按新的看
            if left is None:
                marks.pop(key)
            else:
                marks[key] = left
            if state is not None and state.broken and not state.conflict:
                told.append(state)
        data[LOOK] = marks
        if not marks:
            data.pop(LOOK)
        row.delivery = data
        count = 0
        for state in told:
            if await awaited(session, row, state.url) or await ship.busy(
                session, row, pr_url=state.url
            ):
                continue
            _, new = await call_maker(session, row, state, now)
            count += int(new)
        return count

    return await one_by_one.each(session, ids, "pr_look", one)


def _resting(mark: dict[str, Any], now: datetime) -> bool:
    at = mark.get("next") or mark.get("again")
    if at:
        return now < datetime.fromisoformat(str(at))
    # 同一次推送的别的 workflow 可能还没开始。
    return now - datetime.fromisoformat(str(mark["at"])) < github_hooks.CI_GRACE


async def _look(
    session: AsyncSession,
    mark: dict[str, Any],
    now: datetime,
    cfg: github_hooks.Config,
    client: httpx.AsyncClient,
) -> tuple[dict[str, Any] | None, pr_state.State | None]:
    """看一个 PR。返回（还要再看的留下的记号，看完了是 None；看到的样子）。"""
    url, mark = str(mark["pr_url"]), dict(mark)
    head = str(mark.get("head") or "")
    repo, number = github_hooks.parse_pr(url) or ("", 0)
    events = await github_hooks._ci_events(session, repo, number, head)
    if not any((e.payload or {}).get("conclusion") in github_hooks.FAILED for e in events):
        return None, None  # 到现在都是过的，不用问 GitHub；哪一项没过，它跑完时会再来
    try:
        state = await pr_state.read(session, url, now, cfg, client)
    except github_hooks.Unreadable:
        if github_hooks._unread(mark, now):
            return mark, None
        log.error("work_task_pr_look_given_up", pr=mark["number"])
        return None, None
    if state is None or state.unread == "检查":
        # 没配令牌，或令牌看不到检查：按收到的事件算。
        found = github_hooks._from_events(events, repo, cfg.deploy)
        current = (await github_hooks._event_head(session, repo, number)) or head
        if found is None or current != head:
            return None, None  # 还有在跑的，跑完会再来一次；旧提交的不看
        base = state or pr_state.State(url, head)
        return None, replace(base, failed=found[1])
    for key in ("unread", "next"):
        mark.pop(key, None)
    if state.running and github_hooks._from_events(events, repo, cfg.deploy) is not None:
        # 事件说都跑完了、接口还没跟上：不会再有新事件来提醒，过一会儿自己再看。
        if now - datetime.fromisoformat(str(mark["at"])) < github_hooks.CI_TIMEOUT:
            return {**mark, "again": (now + github_hooks.CI_RECHECK).isoformat()}, None
    return None, state


# ---- 叫醒 ------------------------------------------------------------------------------------


async def deliver(session: AsyncSession, now: datetime) -> int:
    """把存着的话交给各自的员工。叫不起来的、那件子任务已经结束的，改交给牵头的员工。"""
    queued = (WorkTask.parent_id.is_(None), WorkTask.delivery.has_key(NEWS))
    rows = await session.scalars(
        select(WorkTask)
        .where(*queued)
        .order_by(WorkTask.id)
        .execution_options(populate_existing=True)
    )
    ids = [row.id for row in rows if not progress.is_paused(row)]
    await session.commit()

    async def one(row_id: int) -> int:
        row = await one_by_one.lock(session, row_id, *queued)
        if row is None or progress.is_paused(row):
            return 0
        if row.status not in WORK_TASK_OPEN:
            row.delivery = {k: v for k, v in (row.delivery or {}).items() if k != NEWS}
            return 0
        woke = 0
        for code in dict.fromkeys(str(e["to"]) for e in (row.delivery or {})[NEWS]):
            woke += await _hand(session, row, code, now)
        return woke

    return await one_by_one.each(session, ids, "pr_news", one)


async def _hand(session: AsyncSession, root: WorkTask, code: str, now: datetime) -> int:
    mine = [entry for entry in _entries(root) if entry["to"] == code]
    child_id = await session.scalar(select(WorkTask.id).where(WorkTask.code == code))
    # 别处正在改它（它这一轮正在收尾）：下一轮再看，不在这里等，免得互相等。
    child = await one_by_one.lock(session, child_id) if child_id is not None else None
    if child_id is not None and child is None:
        return 0
    if child is None or not _working(child):
        _to_lead(root, mine, now)
        return 0
    waiting = child.waiting_on or {}
    if await results.busy(session, child, spoken=True) or (
        waiting.get("kind") == "human" and KEPT in waiting
    ):
        return 0  # 它停着等人批准、授权、填凭证、点确认卡：他办完之前不叫，免得没人记得还在等他
    left = []
    for entry in mine:
        if _heard(child, entry):
            _untold(root, [entry])
        elif await _will_hear(session, child, entry, now):
            continue
        elif await stale(session, root, entry, now):
            _untold(root, [entry])
        else:
            left.append(entry)
    if not any(not entry.get("quiet") for entry in left):
        return 0
    for entry in left:
        if await ship.busy(session, root, pr_url=_link(entry)):
            return 0
    # 之前留给它、不为单独叫一轮的（见 later），一起交。
    before = child.delivery, child.waiting_on
    note = github_hooks._told(left) + github_hooks._take(child, turns.MISSED_LEAD)
    since = signals.told_since(left)
    reason = await github_hooks._wake(session, child, note, "github", since)
    if reason is not None:
        child.delivery, child.waiting_on = before
    if reason == "running":
        return 0
    if reason is None:
        _drop(root, left)
        return 1
    await session.refresh(root)
    if progress.is_paused(child) or progress.is_paused(root):
        return 0  # 这期间被人暂停了：留着
    _to_lead(root, left, now)
    return 0


def _heard(child: WorkTask, entry: dict[str, Any]) -> bool:
    """这句话存下之后，它自己等到了这个提交的结论（见 `known`）：结论更新，以那个为准。"""
    told = ((child.delivery or {}).get(HEARD) or {}).get(entry.get("pr")) or {}
    return (
        entry.get("what") == "ci"
        and told.get("head") == entry.get("head")
        and str(told["at"]) >= str(entry["at"])
    )


async def _will_hear(
    session: AsyncSession, child: WorkTask, entry: dict[str, Any], now: datetime
) -> bool:
    """它自己正在等这个 PR 的检查：结论会交给它，先留着；它不等了再说。别人等着它修的（`must`）只留
    一会儿：「跑完」的事件可能没送到，那样它要等到超时才知道。"""
    if entry.get("must") and now - datetime.fromisoformat(str(entry["at"])) >= HEAR_SOON:
        return False
    return entry.get("what") == "ci" and await awaited(session, child, _link(entry), mine=True)


def _entries(root: WorkTask) -> list[dict[str, Any]]:
    return list((root.delivery or {}).get(NEWS) or [])


def _drop(root: WorkTask, gone: list[dict[str, Any]]) -> None:
    data = dict(root.delivery or {})
    data[NEWS] = [entry for entry in data.get(NEWS) or [] if entry not in gone]
    if not data[NEWS]:
        data.pop(NEWS)
    root.delivery = data


def _untold(root: WorkTask, gone: list[dict[str, Any]]) -> None:
    """没说出去就不用说了：当作没告诉过，同一个提交上再没过、再冲突时照样要说。"""
    _drop(root, gone)
    data = dict(root.delivery or {})
    for entry in gone:
        where = "conflict_heads" if entry.get("what") == "conflict" else TOLD
        marks = dict(data.get(where) or {})
        mark = marks.get(entry["pr"])
        if mark and (mark["head"] if where == TOLD else mark) == entry.get("head"):
            del marks[entry["pr"]]
            data[where] = marks
            if where == TOLD and (fixes := (data.get(FIXES) or {}).get(entry["pr"])):
                data[FIXES] = {**data[FIXES], entry["pr"]: fixes[:-1]}
    root.delivery = data


def clear(root: WorkTask, keys: set[str]) -> None:
    """这几个 PR 的检查、冲突现在都没问题了：还排着没说的去掉。"""
    gone = [e for e in _entries(root) if e.get("what") in ("ci", "conflict") and e["pr"] in keys]
    if gone:
        _untold(root, gone)


def _to_lead(root: WorkTask, entries: list[dict[str, Any]], now: datetime) -> None:
    _drop(root, entries)
    for entry in entries:
        marks = {key: entry[key] for key in ("what", "pr", "head", "quiet") if key in entry}
        said = str(entry.get("human") or "")
        github_hooks._queue(root, now, str(entry["lead"]), human=said, **marks)


def _link(entry: dict[str, Any]) -> str:
    repo, _, number = str(entry.get("pr") or "").partition("#")
    return github_hooks.pr_link(repo, int(number)) if number else ""


async def stale(
    session: AsyncSession, root: WorkTask, entry: dict[str, Any], now: datetime
) -> bool:
    """这句话说的冲突、没过的检查已经过时：PR 合并、关掉了，或之后推了新提交。"""
    if entry.get("what") not in ("ci", "conflict"):
        return False
    key = str(entry.get("pr") or "")
    if key not in delivery.open_prs(root):
        return True
    if (
        entry["what"] == "ci"
        and not entry.get("must")
        and await awaited(session, root, _link(entry))
    ):
        return True  # 正有人在等它的结论，会交给他
    repo, _, number = key.partition("#")
    head = await session.scalar(
        select(GithubWebhookEvent.head_sha)
        .where(
            GithubWebhookEvent.event == "pull_request",
            GithubWebhookEvent.repo == repo,
            GithubWebhookEvent.pr_numbers.contains([int(number)]),
            GithubWebhookEvent.head_sha != "",
            GithubWebhookEvent.received_at >= datetime.fromisoformat(str(entry["at"])),
        )
        .order_by(GithubWebhookEvent.id.desc())
        .limit(1)
    )
    if head is None or head == entry.get("head"):
        return False
    if entry["what"] == "conflict":
        # 新提交解没解决冲突要再看一次：默认分支不再动时，没有别的事件来提醒。
        if merge_review.pr_key(str((root.delivery or {}).get("pr_url") or "")) != key:
            return False
        check = {"since": now.isoformat(), "base": ""}
        root.delivery = {"mergeable_check": check, **(root.delivery or {})}
    return True


async def carried(session: AsyncSession, row: WorkTask) -> str:
    """这件子任务因为别的原因开了一轮：存着没叫醒它的话一起交给它。没有返回空。"""
    if row.root_id is None or row.root_id == row.id:
        return ""
    # 顶层任务别处正锁着就算了：这些话本来就不急，下一轮再带。
    root = await one_by_one.lock(session, row.root_id, WorkTask.delivery.has_key(NEWS))
    if root is None or progress.is_paused(root):
        return ""
    mine = [entry for entry in _entries(root) if entry["to"] == row.code and entry.get("quiet")]
    if not mine:
        return ""
    _drop(root, mine)
    return github_hooks._told(mine)
