"""某个仓库的正式发布要先等另一个 PR 上线（例如页面要等接口）：登记一次，所有任务都拦。

一件任务查出了先后，别的任务不知道，照样把主干上的发了上去，线上就会报错。所以登记不记在任务上，按
仓库记：谁问这个仓库的正式发布都不发卡，已经点过同意的平台触发之前也停下。被等的上线了自动解除；平台
看不出来的、情况变了的，由登记的那件任务写明原因解除，它结束了的谁都可以。前面的环境不拦。
研发自己在 GitHub 上发的平台拦不住。
"""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WORK_TASK_OPEN, Bot, ReleaseHold, WorkTask
from coreman.core.logging import get_logger
from coreman.core.work_tasks import delivery, gate, github_hooks, merge_review, watch
from coreman.core.work_tasks.service import add_event, clip, now

log = get_logger(__name__)

WHY_MAX = 120


class Refused(ValueError):
    """不能登记、不能解除：原因写给员工看。"""


def text(hold: ReleaseHold) -> str:
    """要等什么，给人和员工看的一句。"""
    return (
        f"{hold.repo} 的正式发布要先等 {hold.needs_pr} 发到 {hold.needs_env}：{hold.why}"
        f"（{hold.task_code} 登记）"
    )


def refused(found: list[ReleaseHold]) -> str:
    """不发卡的原因，和接着怎么办；没有要等的是空。"""
    if not found:
        return ""
    return (
        "；".join(text(hold) for hold in found)
        + "。用 wait_for 的 events 等它发布，等到了再问；不用等了的，用 hold_release 带 lift 解除"
    )


async def _live(session: AsyncSession, hold: ReleaseHold) -> bool:
    """被等的 PR 是不是已经在线上了；看不出来的算没有。"""
    from coreman.core.work_tasks import awaits  # 它经 ship 引用本模块

    pr = await merge_review.read(hold.needs_pr)
    if pr is None or not pr.merged or not pr.merge_commit:
        return False
    event = {"repo": gate.normalize(hold.needs_pr), "env": hold.needs_env}
    async with httpx.AsyncClient(timeout=github_hooks.TIMEOUT) as client:
        look = awaits.Look(session, now(), github_hooks.config(), client)
        try:
            return await look.live(event, pr.merge_commit) is not None
        except github_hooks.Unreadable:
            return False


async def pending(session: AsyncSession, repo: str) -> list[ReleaseHold]:
    """这个仓库的正式发布现在还在等的；已经等到的顺手解除。"""
    rows = await session.scalars(
        select(ReleaseHold)
        .where(ReleaseHold.repo == repo, ReleaseHold.cleared_at.is_(None))
        .order_by(ReleaseHold.id)
    )
    left = []
    for hold in rows:
        if await _live(session, hold):
            hold.cleared_at, hold.cleared_why = now(), "平台核对：已经上线"
        else:
            left.append(hold)
    return left


def _earlier(cards: list[dict[str, Any]], n: int) -> set[str]:
    """这张卡上排在第 `n` 项前面、点了同意也会发到正式环境的仓库。"""
    releases = (card.get("release") if "pr_url" in card else card for card in cards[:n])
    return {gate.normalize(str(one["repo_url"])) for one in releases if one and watch.to_live(one)}


async def on_card(
    session: AsyncSession, cards: list[dict[str, Any]]
) -> list[tuple[int, list[ReleaseHold]]]:
    """卡上哪几项（第几个）点了同意会发到正式环境、却还在等别的先上线。被等的就在这张卡上、排在它
    前面的不算：依次发布时先发，轮到它时再核对（见 `stop`）。退回旧版本的不拦。"""
    out = []
    for n, card in enumerate(cards):
        release = card.get("release") if "pr_url" in card else card
        if not release or "replaces" in release or not watch.to_live(release):
            continue
        ahead = _earlier(cards, n)
        found = [
            hold
            for hold in await pending(session, gate.normalize(str(release["repo_url"])))
            if gate.normalize(hold.needs_pr) not in ahead
        ]
        if found:
            out.append((n, found))
    return out


async def stop(session: AsyncSession, repo: str, sent: list[dict[str, Any]]) -> str:
    """平台触发正式发布之前再看一次：还在等的写明是什么，没有是空。`sent` 是同一张卡上刚发完的，
    核对过线上版本的就算上线了。"""
    just = {gate.normalize(str(one["repo_url"])) for one in sent if one.get("verified")}
    left = [
        hold for hold in await pending(session, repo) if gate.normalize(hold.needs_pr) not in just
    ]
    return "；".join(text(hold) for hold in left)


async def change(
    session: AsyncSession, row: WorkTask, me: Bot, args: dict[str, Any]
) -> dict[str, Any]:
    """`hold_release`：登记，或带 lift 解除。"""
    repo = gate.normalize(str(args.get("repo") or ""))
    pr_url = str(args.get("needs_pr") or "").strip()
    if repo in ("", gate.DEFAULT):
        raise Refused("repo 要是 GitHub 仓库链接或 <组织>/<仓库>")
    parsed = github_hooks.parse_pr(pr_url)
    if parsed is None:
        raise Refused("needs_pr 要是要先上线的那个 PR 的 GitHub 链接")
    pr_url = github_hooks.pr_link(*parsed)
    root = await delivery.root_of(session, row)
    found = await session.scalar(
        select(ReleaseHold)
        .where(
            ReleaseHold.repo == repo,
            ReleaseHold.needs_pr == pr_url,
            ReleaseHold.cleared_at.is_(None),
        )
        .with_for_update()
    )
    if lift := clip(str(args.get("lift") or ""), WHY_MAX):
        return await _lift(session, root, me, found, lift)
    if found is not None:
        return {"ok": True, "next": f"已经登记过了：{text(found)}"}
    why = clip(str(args.get("why") or ""), WHY_MAX)
    if not why:
        raise Refused(f"why 要写为什么必须先等它、先发了会怎样（≤{WHY_MAX} 字）")
    if gate.normalize(pr_url) == repo:
        raise Refused("同一个仓库里的先后不用登记：按合并的先后就行")
    env = str(args.get("needs_env") or "").strip()
    if not env:
        gated = await gate.lookup(session, pr_url)
        steps = (gated.releases if gated is not None else None) or []
        env = str(steps[-1]["env"]) if steps else ""
    if not env:
        raise Refused("这个 PR 的仓库没登记发布步骤：needs_env 写要等它发到的正式环境名")
    hold = ReleaseHold(
        repo=repo, needs_pr=pr_url, needs_env=env, why=why, task_code=root.code, bot_id=me.id
    )
    if await _live(session, hold):
        return {"ok": True, "next": f"{pr_url} 已经在 {env} 上了，不用登记"}
    session.add(hold)
    _note(session, root, me, f"登记先后：{text(hold)}")
    return {
        "ok": True,
        "next": f"记下了：{text(hold)}。所有任务都先不能发 {repo} 的正式环境，它上线了自动解除；"
        "要知道什么时候等到，用 wait_for 的 events 等它发布",
    }


async def _lift(
    session: AsyncSession, root: WorkTask, me: Bot, hold: ReleaseHold | None, why: str
) -> dict[str, Any]:
    if hold is None:
        raise Refused("没有这一条登记，或已经解除了")
    # 按批接着开的，是同一件事。
    mine = {root.code, *(str(code) for code in root.related_codes or [])}
    owner = await session.scalar(select(WorkTask).where(WorkTask.code == hold.task_code))
    if hold.task_code not in mine and owner is not None and owner.status in WORK_TASK_OPEN:
        raise Refused(
            f"这是 {hold.task_code} 登记的，它还没结束：由它解除。确认不用等了的，去那件事里说明"
        )
    hold.cleared_at, hold.cleared_why = now(), f"{root.code}：{why}"
    _note(session, root, me, f"解除先后：{hold.repo} 不用再等 {hold.needs_pr}，{why}")
    return {"ok": True, "next": f"解除了：{hold.repo} 的正式发布不用再等 {hold.needs_pr}"}


def _note(session: AsyncSession, root: WorkTask, me: Bot, said: str) -> None:
    add_event(
        session,
        root,
        kind="comment",
        actor_type="bot",
        actor_id=str(me.id),
        human_text=clip(said, 300),
    )
