"""发合并卡之前先看检查和冲突：没过、有冲突的先不请人批，修好、都过了平台自己把卡发出来。

- `hold` 在 `ask_human` 发卡之前调一次：有冲突、检查没过的，叫做它的员工去修（见 pr_news）；还在跑的
  登记下来。都没有的照常发卡；读不到 GitHub 的也照常发，在返回里说明没核对到。
- 登记写在顶层任务的 `delivery["pending_cards"]`：谁请的、当时的全部参数。`tick` 看着这几个 PR，按
  最新的提交核对，都过了就替它再调一次 `ask_human`：同一个入口，验收、沿用上次的同意、一起问发布
  这些都照原来的走。提它的那一轮开始之后，有人在这件事里说过话的，不沿用之前的同意，发卡
  请他点。
- 登记着的时候，原来在等的子任务照旧等：做 PR 的员工没修好就交回、别的子任务做完，都交给提它的员工。
  一直没修好的，过一阵也叫它一次（见 `_stuck`）。
- 牵头的员工又问了其中一个 PR、整件事暂停、结束、PR 都合并或关掉了，登记作废；平台正在合并其中一个
  的，合完再看剩下的。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import Text, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat.dispatch import is_lead
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    GithubWebhookEvent,
    WorkTask,
    WorkTaskRun,
)
from coreman.core.logging import failure_fields, get_logger
from coreman.core.systems_catalog.service import Issuance
from coreman.core.work_tasks import (
    github_hooks,
    local_dev,
    merge_review,
    one_by_one,
    patrol,
    pr_news,
    pr_state,
    pr_talk,
    progress,
    ship,
    waits,
)
from coreman.core.work_tasks.repo_card import RepoCard
from coreman.core.work_tasks.service import KEPT, WorkTaskError, add_event, clip, holds
from coreman.core.work_tasks.service import now as task_now

log = get_logger(__name__)

PENDING = "pending_cards"
# 没有新事件时也隔一会儿看一次（事件可能没送到）；等人修的没那么急。
RECHECK, RECHECK_BROKEN = timedelta(minutes=2), timedelta(minutes=10)
# 同一个提交一直没过、没人在修：这么久之后叫提它的员工看一眼，每个提交只叫一次。
STUCK_AFTER = pr_state.HUNG_AFTER
# 不改「没过不发合并卡」的规矩，又不能一直停在那里：交给人。
WAY_OUT = (
    "确认和这次改动无关、员工修不了的：平台不会为它发合并卡，"
    "用 ask_human 问技术负责人（不带 pr_url），写明没过的是哪几项、依据是什么，"
    "由他定怎么修；他自己在 GitHub 上合并了，平台会看到"
)
# `tick` 替员工发卡时接着用它的连接。
_client: ContextVar[httpx.AsyncClient | None] = ContextVar("merge_ready_client", default=None)


@asynccontextmanager
async def connect() -> AsyncIterator[httpx.AsyncClient]:
    if (client := _client.get()) is not None:
        yield client
        return
    async with httpx.AsyncClient(timeout=github_hooks.TIMEOUT) as client:
        yield client


# ---- 发卡之前 --------------------------------------------------------------------------------


async def hold(
    session: AsyncSession,
    row: WorkTask,
    top: WorkTask,
    me: Bot,
    card: RepoCard,
    args: dict[str, Any],
) -> dict[str, Any]:
    """要发合并卡了：先不发的，返回给员工的话（带 `skipped`）；可以发的只返回要一起告诉它的
    （没核对到什么，写在 `checks` 里），没有就是空的。"""
    asked = [one for one in card.cards if not one.get("merged")]
    if row is not top:
        # 登记、叫人都写在顶层任务上。
        await session.flush()
        await session.refresh(top, with_for_update=True)
    keys = {merge_review.pr_key(str(one["pr_url"])) for one in asked}
    now, cfg = task_now(), github_hooks.config()
    before = [one["heads"] for one in _pending(top) if keys & set(one["prs"])]
    seen = {head: at for heads in before for head, at in heads.items()}
    again = _replace(top, row, keys)
    states: list[pr_state.State] = []
    notes = [
        f"PR #{key.rpartition('#')[2]}：上面还有没交给员工处理的评论或评审意见，先去看一眼再请他点"
        for key in sorted(pr_talk.unheard(top) & keys)
    ]
    if again:
        notes.append(f"之前登记的自动发合并卡（{'、'.join(again)}）作废了，按这一次问的来")
    async with connect() as client:
        for one in asked:
            url = str(one["pr_url"])
            try:
                state = await pr_state.read(session, url, now, cfg, client, _times(seen))
            except github_hooks.Unreadable:
                state = None
            if state is None:
                state = pr_state.State(url, "", unread="检查和冲突")
            states.append(state)
    broken = [state for state in states if state.broken]
    running = [state for state in states if state.running and not state.broken]
    if not broken and not running:
        # 还没交出去的「没过、有冲突」不用再说了。
        pr_news.clear(top, {state.key for state in states if not state.unread})
        return _checks([*notes, *_doubts(states)])
    if progress.is_paused(row) or progress.is_paused(top):
        # 点了暂停、正在收尾的这一轮：不叫人、不登记，等继续了再问。
        said = "；".join(f"{_name(s)} {_wrong(s)}" for s in [*broken, *running])
        return {
            "skipped": "checks",
            "next": f"没有发卡：{said}。这件事暂停着，继续之后再处理；直接结束这一轮",
        }
    lines = []
    for state in broken:
        child, new = await pr_news.call_maker(session, top, state, now, asking=True)
        if child is not None:
            then = f"平台已叫 {await pr_news.named(session, child)} 去修"
        elif held := local_dev.of(top):
            then = f"这是{held['name']}在本地开发的，在群里请他修好推上去"
        else:
            then = f"{pr_news.NOBODY}，派员工" if is_lead(row) else "你自己"
            then += "在原来的 PR 上修好、推上去"
            then += f"（没过的：{pr_news.failures(state)}）" if not state.conflict else ""
        if not state.conflict and (child is None or not new):
            then += f"。{WAY_OUT}"
        lines.append(f"{_name(state)} {pr_news.wrong(state)}：{then}")
    lines += [f"{_name(state)} 的检查还在跑" for state in running]
    waiting = [*broken, *running]
    since = await _since(session, row, now)
    pending = _register(top, row, args, states, waiting, now, seen, since)
    _wait(row, pending, waiting, now, await _children(session, row))
    add_event(
        session,
        row,
        kind="waiting",
        actor_type="system",
        actor_id=None,
        human_text=clip(
            "合并卡先不发："
            + "，".join(f"{_name(state)} {_wrong(state)}" for state in waiting)
            + "；都过了平台自动发",
            200,
        ),
        detail={"prs": [state.url for state in waiting], "card": pending["id"]},
    )
    fine = [_name(s) for s in states if s not in waiting]
    more = (
        f"其余的（{'、'.join(fine)}）没有问题：等不及要先合的，只带它们再问一次，这几个修好后另外再问。"
        if fine
        else ""
    )
    return {
        "skipped": "checks",
        "next": "没有发卡，现在请人批也合并不了。"
        + "；".join(lines)
        + "。变绿后平台会自动发卡，按现在这次的参数，不用再问，也不用派人盯；你结束这一轮。"
        + more
        + "改主意不合并了，用 wait_for 带 drop_ci=true 撤回。",
        **_checks(notes),
    }


def _checks(lines: list[str]) -> dict[str, Any]:
    return {"checks": "\n".join(lines)} if lines else {}


def _name(state: pr_state.State) -> str:
    return "PR #" + state.key.rpartition("#")[2]


def _wrong(state: pr_state.State) -> str:
    return pr_news.wrong(state) if state.broken else "检查还在跑"


def _doubts(states: list[pr_state.State]) -> list[str]:
    """照常发卡，但有话要告诉员工的。"""
    out = []
    for state in states:
        if state.unread:
            out.append(f"{_name(state)}：平台没核对到{state.unread}，你自己确认过了再请他点")
        if state.unseen:
            out.append(
                f"{_name(state)}：平台的令牌没有权限看{state.unseen}，这些过没过没有核对，"
                "你自己到 PR 上看一眼"
            )
        if state.known:
            names = "、".join(state.known)
            out.append(f"{_name(state)}：{names} 没过，但目标分支上同样没过，没有拦")
        if state.hung:
            out.append(f"{_name(state)}：{'、'.join(state.hung)} 跑了太久还没结果，没有再等")
    return out


# ---- 登记 ------------------------------------------------------------------------------------


def _pending(top: WorkTask) -> list[dict[str, Any]]:
    return list((top.delivery or {}).get(PENDING) or [])


def _store(top: WorkTask, left: list[dict[str, Any]]) -> None:
    data = {key: value for key, value in (top.delivery or {}).items() if key != PENDING}
    top.delivery = {**data, PENDING: left} if left else data


def _replace(top: WorkTask, row: WorkTask, keys: set[str]) -> list[str]:
    """又问了其中的 PR：之前登记的作废。返回一起作废的、这次没问到的 PR。"""
    gone = [one for one in _pending(top) if keys & set(one["prs"])]
    if gone:
        _store(top, [one for one in _pending(top) if one not in gone])
        for one in gone:
            _unwait(row, str(one["id"]))
    return sorted({f"#{key.rpartition('#')[2]}" for one in gone for key in set(one["prs"]) - keys})


def _register(
    top: WorkTask,
    row: WorkTask,
    args: dict[str, Any],
    states: list[pr_state.State],
    waiting: list[pr_state.State],
    now: datetime,
    seen: dict[str, str],
    since: datetime,
) -> dict[str, Any]:
    pending: dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "asker": row.id,
        "bot": str(row.assignee_bot_id),
        "args": args,
        "prs": {state.key: state.url for state in states},
        "at": now.isoformat(),
        "since": since.isoformat(),
        "next": (now + _again(waiting)).isoformat(),
        "heads": _heads(states, seen, now),
        "broken": _heads([state for state in states if state.broken], {}, now),
    }
    _store(top, [*_pending(top), pending])
    return pending


async def _since(session: AsyncSession, row: WorkTask, now: datetime) -> datetime:
    """从什么时候起的话它可能还没看到：正在跑的这一轮开始之后说的，排在下一轮才交给它。"""
    started = await session.scalar(
        select(func.max(WorkTaskRun.started_at)).where(
            WorkTaskRun.work_task_id == row.id, WorkTaskRun.ended_at.is_(None)
        )
    )
    return min(started, now) if started is not None else now


def _heads(states: list[pr_state.State], before: dict[str, str], now: datetime) -> dict[str, str]:
    """这几个 PR 现在的提交，各是什么时候第一次看到的。"""
    return {s.head: before.get(s.head) or now.isoformat() for s in states if s.head}


def _times(heads: dict[str, str]) -> dict[str, datetime]:
    return {head: datetime.fromisoformat(at) for head, at in heads.items()}


async def _children(session: AsyncSession, row: WorkTask) -> list[str]:
    """还没结果、有了结果还没交回它的子任务：和 `wait_for_ci` 一样一起等着，有一件有结果就交回。"""
    from coreman.core.work_tasks import agent_tools, flow  # agent_tools 引用本模块

    children = await session.scalars(
        select(WorkTask)
        .where(WorkTask.parent_id == row.id, WorkTask.status != "shadow")
        .order_by(WorkTask.id)
    )
    pending = [child for child in children if not flow.settled(child)]
    ready = await agent_tools._not_handed_back(session, row, pending)
    return [*ready, *(child.code for child in pending)]


def _again(states: list[pr_state.State]) -> timedelta:
    return RECHECK_BROKEN if any(state.broken for state in states) else RECHECK


def _wait(
    row: WorkTask,
    pending: dict[str, Any],
    states: list[pr_state.State],
    now: datetime,
    codes: list[str],
) -> None:
    """这件事改成在等这几个 PR 的检查；它自己用 `wait_for_ci` 等着的照旧交给它。"""
    left = waits.current(row)
    prs = waits.cis(left)
    for state in states:
        if any(merge_review.same_pr(str(ci.get("pr_url") or ""), state.url) for ci in prs):
            continue
        repo, number = github_hooks.parse_pr(state.url) or ("", 0)
        prs.append(
            {
                "pr_url": github_hooks.pr_link(repo, number),
                "repo": repo,
                "number": number,
                "head_sha": state.head,
                "since": now.isoformat(),
                "card": pending["id"],
            }
        )
    left = {**left, "codes": codes, "wake_on": _wakes_on(left, codes)}
    row.waiting_on = waits.shape(waits.with_cis(left, prs)) or None
    row.status, row.ask = "waiting", row.ask if waits.card(row) else None


def _wakes_on(left: dict[str, Any], codes: list[str]) -> str | None:
    """等检查的同时也等着子任务：有一件有结果就交回它。它明确说过要等齐的照旧等齐。"""
    if not codes:
        return None
    return left.get("wake_on") if left.get("codes") else "any"


def _unwait(row: WorkTask, pending_id: str) -> None:
    waits.drop(
        row,
        prs=[
            str(ci.get("pr_url"))
            for ci in waits.cis(waits.current(row))
            if ci.get("card") == pending_id
        ],
    )


async def forget(session: AsyncSession, row: WorkTask) -> None:
    """它说不等检查了（`wait_for` 带 drop_ci）：它登记的自动发卡一起撤回。"""
    top = row if row.root_id in (None, row.id) else await session.get(WorkTask, row.root_id)
    if top is None or not _pending(top):
        return
    if top is not row:
        await session.flush()
        await session.refresh(top, with_for_update=True)
    _store(top, [one for one in _pending(top) if one["asker"] != row.id])


async def forget_all(session: AsyncSession, root: WorkTask) -> None:
    """有人接手在本地开发了：登记的自动发卡都作废，合并由他自己做。调用方已锁住这一行。"""
    for one in _pending(root):
        mine = one["asker"] == root.id
        asker = root if mine else await session.get(WorkTask, one["asker"])
        _void(root, asker, one, task_now(), "")


# ---- 都过了就发卡 ----------------------------------------------------------------------------


async def tick(
    session: AsyncSession,
    now: datetime,
    cfg: github_hooks.Config,
    client: httpx.AsyncClient,
    issuance: Issuance | None = None,
) -> int:
    """看登记过的几张合并卡：都过了的发出去，又没过的叫做它的员工修。返回发了几张。"""
    marked = (WorkTask.parent_id.is_(None), WorkTask.delivery.has_key(PENDING))
    rows = await session.scalars(select(WorkTask).where(*marked).order_by(WorkTask.id))
    found = [(row.id, str(one["id"])) for row in rows for one in _pending(row)]
    await session.commit()
    await _swept(session)
    count = 0
    for root_id, pending_id in found:

        async def one(row_id: int, pending_id: str = pending_id) -> int:
            return await _one(session, row_id, pending_id, now, cfg, client, issuance)

        count += await one_by_one.each(session, [root_id], "merge_ready", one)
    return count


def _of(root: WorkTask | None, pending_id: str) -> dict[str, Any] | None:
    rows = _pending(root) if root is not None else []
    return next((one for one in rows if one["id"] == pending_id), None)


async def _one(
    session: AsyncSession,
    root_id: int,
    pending_id: str,
    now: datetime,
    cfg: github_hooks.Config,
    client: httpx.AsyncClient,
    issuance: Issuance | None,
) -> int:
    # 先不锁着问 GitHub，再锁住核对登记的还是不是这一份。
    root = await session.get(WorkTask, root_id, populate_existing=True)
    before = _of(root, pending_id)
    if root is None or before is None:
        return 0
    asker = await session.get(WorkTask, before["asker"], populate_existing=True)
    over = _over(root, asker, before)
    states: list[pr_state.State | None] = []
    unread = False
    seen = 0
    if over is None and asker is not None:
        if await patrol.running(session, asker) or not _idle(asker):
            return 0  # 它这一轮还没完，或停着等别的：发出去也没人接着等
        seen = await _latest(session, before)
        if now < datetime.fromisoformat(str(before["next"])) and seen <= int(before.get("seen", 0)):
            return 0
        if "unread" in before and now < datetime.fromisoformat(str(before["next"])):
            return 0
        for url in before["prs"].values():
            try:
                state = await pr_state.read(
                    session, str(url), now, cfg, client, _times(before["heads"])
                )
            except github_hooks.Unreadable:
                unread = True
                break
            states.append(state)
    root = await one_by_one.lock(session, root_id)
    if root is None or _of(root, pending_id) != before:
        return 0
    asker = root if before["asker"] == root.id else await one_by_one.lock(session, before["asker"])
    if asker is None and over is None:
        return 0
    over = _over(root, asker, before)
    if over is not None or asker is None:
        _void(root, asker, before, now, over or "")
        return 0
    if await patrol.running(session, asker) or not _idle(asker):
        return 0  # 读 GitHub 的这一会儿又排了一轮、又停着等别的了：之后再看
    pending = {**before, "seen": seen}
    if unread and github_hooks._unread(pending, now):
        _update(root, pending)
        return 0
    known = [state for state in states if state is not None]
    if not unread and known and not any(state.open for state in known):
        _void(root, asker, before, now, "")  # 合并了、关掉了，另有话告诉它
        return 0
    for url in before["prs"].values():
        if await ship.busy(session, root, pr_url=str(url)):
            # 他在别的卡上点过其中一个，平台正在合并：合完再看，剩下的照样替它发。
            _update(root, {**before, "seen": seen, "next": (now + RECHECK).isoformat()})
            return 0
    waiting = [state for state in known if state.open and (state.broken or state.running)]
    if waiting and not unread:
        broken = [state for state in waiting if state.broken]
        pending["heads"] = _heads(known, before["heads"], now)
        pending["broken"] = _heads(broken, before["broken"], now)
        for state in broken:
            child, _ = await pr_news.call_maker(session, root, state, now, must=True)
            await _stuck(session, asker, child, pending, state, now)
        github_hooks._answered(pending)
        _update(root, {**pending, "next": (now + _again(waiting)).isoformat()})
        return 0
    return await _send(session, root, asker, pending, now, cfg, client, issuance)


async def _stuck(
    session: AsyncSession,
    asker: WorkTask,
    child: WorkTask | None,
    pending: dict[str, Any],
    state: pr_state.State,
    now: datetime,
) -> None:
    """同一个提交一直没过、做它的员工也没在动手：叫提它的员工看一眼，不然没有别的事会叫它。"""
    since, told = _times(pending["broken"])[state.head], pending.get("reminded") or []
    if state.head in told or now - since < STUCK_AFTER:
        return
    if child is not None and await patrol.running(session, child):
        return
    pending["reminded"] = [*told, state.head]
    minutes = int((now - since).total_seconds() // 60)
    note = (
        f"你要问的合并还没有发卡：PR {state.url} {pr_news.wrong(state)}，{minutes} 分钟了"
        "没有新提交，也没有员工在动手。看一下停在哪：该派人修的派人在原来的 PR 上修，"
        "变绿后平台照旧自动发卡。"
    )
    github_hooks._queue(asker, now, note + ("" if state.conflict else f"{WAY_OUT}。"))


def _idle(asker: WorkTask) -> bool:
    """它停着，等的是子任务、CI、人：可以替它发卡。等额度、等重试、等批准这些先不动。"""
    waiting = asker.waiting_on or {}
    return (
        not holds(asker)
        and KEPT not in waiting
        and waiting.get("kind") in (None, "human", "task", "ci")
    )


async def _latest(session: AsyncSession, pending: dict[str, Any]) -> int:
    """和这几个 PR 有关的最新一条事件。"""
    prs = [key.rpartition("#") for key in pending["prs"]]
    found = await session.scalar(
        select(func.max(GithubWebhookEvent.id)).where(
            GithubWebhookEvent.event.in_(("pull_request", *github_hooks.CI_EVENTS)),
            or_(
                *(
                    (GithubWebhookEvent.repo == repo)
                    & GithubWebhookEvent.pr_numbers.contains([int(number)])
                    for repo, _, number in prs
                )
            ),
        )
    )
    return int(found or 0)


def _over(root: WorkTask, asker: WorkTask | None, pending: dict[str, Any]) -> str | None:
    """这份登记该作废的原因；还算数返回 None。"""
    if root.status not in WORK_TASK_OPEN:
        return ""
    if progress.is_paused(root) or (asker is not None and progress.is_paused(asker)):
        return "这件事暂停过"
    if asker is not None and asker.assignee_bot_id is None:
        return "提它的那件没有执行员工了"
    if asker is not None and str(asker.assignee_bot_id) != pending["bot"]:
        return "提它的那件换了员工"
    if asker is None or asker.status not in ("in_progress", "waiting"):
        return "提它的那件已经结束"
    return None


def _void(
    root: WorkTask,
    asker: WorkTask | None,
    pending: dict[str, Any],
    now: datetime,
    why: str,
) -> None:
    """作废。暂停着的不碰它在等什么，要说的话和继续的那一轮一起交。"""
    _store(root, [one for one in _pending(root) if one["id"] != pending["id"]])
    if asker is not None and not progress.is_paused(asker):
        _stop_waiting(asker, str(pending["id"]))
    if why:
        prs = "、".join(str(url) for url in pending["prs"].values())
        github_hooks._queue(
            root,
            now,
            f"检查过了平台自动发合并卡的登记作废了（{prs}）：{why}。"
            "还要合并的，重新用 ask_human 问。",
            human=f"原来等检查都过了平台自动发合并卡（{prs}），现在作废了：{why}。"
            "要合并的，交回 AI 员工重新问，或你自己在 GitHub 上合并",
        )


def _stop_waiting(asker: WorkTask, pending_id: str) -> None:
    _unwait(asker, pending_id)
    if asker.waiting_on is None and asker.status == "waiting":
        asker.status = "in_progress"  # 没有别的在等了：巡检、要告诉它的话会接着叫它


async def _swept(session: AsyncSession) -> None:
    """登记作废了、当时没法改它在等什么的（暂停着、换了一批接着做）：现在不等了。"""
    marked = cast(WorkTask.waiting_on, Text).like('%"card":%')
    rows = await session.scalars(select(WorkTask).where(marked).order_by(WorkTask.id))
    ids = [row.id for row in rows if not progress.is_paused(row)]
    await session.commit()

    async def one(row_id: int) -> int:
        row = await one_by_one.lock(session, row_id, marked)
        if row is None or progress.is_paused(row):
            return 0
        root = (
            row
            if row.root_id in (None, row.id)
            else await session.get(WorkTask, row.root_id, populate_existing=True)
        )
        live = {str(each["id"]) for each in _pending(root)} if root is not None else set()
        for ci in waits.cis(waits.current(row)):
            if ci.get("card") and ci["card"] not in live:
                _stop_waiting(row, str(ci["card"]))
        return 0

    await one_by_one.each(session, ids, "merge_ready_swept", one)


def _update(root: WorkTask, pending: dict[str, Any]) -> None:
    _store(root, [pending if one["id"] == pending["id"] else one for one in _pending(root)])


async def _spoken(session: AsyncSession, root: WorkTask, pending: dict[str, Any]) -> bool:
    """提它的那一轮开始之后，有没有人在这件事里说过话。在 PR 上说的，沿用同意、认 GitHub 上的批准
    之前都会看（见 early_approval）。"""
    since = datetime.fromisoformat(str(pending.get("since") or pending["at"]))
    return await pr_talk.said_in_task(session, root, since)


async def _send(
    session: AsyncSession,
    root: WorkTask,
    asker: WorkTask,
    pending: dict[str, Any],
    now: datetime,
    cfg: github_hooks.Config,
    client: httpx.AsyncClient,
    issuance: Issuance | None,
) -> int:
    from coreman.core.work_tasks import agent_tools  # 它引用本模块

    me = await session.get(Bot, asker.assignee_bot_id)
    assert me is not None
    args = pending["args"]
    using = _client.set(client)
    spoken = False
    got: dict[str, Any] = {}
    try:
        if spoken := await _spoken(session, root, pending):
            # 平台不判断是不是「先别合」：不沿用之前的同意，请他看着卡点。
            args = {**args, "recheck": True}
        async with session.begin_nested():
            got = await agent_tools.ask_human(session, asker, me, args, cfg.base_url, issuance)
    except (WorkTaskError, agent_tools.Invalid, agent_tools.AskLimit) as exc:
        refused = exc.message if isinstance(exc, WorkTaskError) else str(exc)
    except Exception as exc:  # noqa: BLE001 平台自己出的错：过一会儿再发
        log.warning("work_task_auto_card_failed", root_id=root.id, **failure_fields(exc))
        await session.refresh(root)
        again = dict(pending)
        if github_hooks._unread(again, now):
            _update(root, again)
            return 0
        refused = "平台出错了"
    else:
        refused = "" if got.get("code") or got.get("skipped") == "checks" else str(got.get("next"))
    finally:
        _client.reset(using)
    if got.get("skipped") == "checks":
        return 0  # 发之前又变了：`hold` 已经按新的重新登记
    if refused:
        await session.refresh(root)
        await session.refresh(asker)
        _void(root, asker, pending, now, "")
        github_hooks._queue(
            asker,
            now,
            f"你之前要问的合并，检查都过了，但自动发卡没发成：{refused}。处理好再用 ask_human 问。"
            + (
                "等检查的时候有人在这件事里说过话：重新问时带 recheck=true，请他看着卡再定。"
                if spoken
                else ""
            ),
        )
        return 0
    code = str(got["code"])
    left = waits.current(asker)
    codes = [*(left.get("codes") or []), code]
    asker.waiting_on = waits.shape({**left, "codes": codes, "wake_on": _wakes_on(left, codes)})
    asker.status = "waiting"
    said = "沿用他之前的同意，平台接着做" if got.get("skipped") else "平台自动发了合并卡"
    add_event(
        session,
        asker,
        kind="github",
        actor_type="system",
        actor_id=None,
        human_text=f"检查都过了，{said}（{code}）",
        detail={"child": code, "prs": list(pending["prs"].values())},
    )
    note = f"你之前要问的合并，检查都过了，{said}（{code}）：不用再问，有结果会交回你。"
    for key in ("left_out", "checks"):
        if got.get(key):
            note += f"\n{got[key]}"
    github_hooks._queue(asker, now, note, quiet=True)
    await progress.refresh(session, asker, base_url=cfg.base_url)
    return 1
