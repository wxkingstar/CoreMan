"""一次发布会带上什么：发卡时写给放行人看，触发之前再算一次、和卡上写的比（见 ship）。

从他点同意到平台触发，主干上可能又合并了别的 PR。没多出来的照发；多出来的，发到前面的环境照发、
结果里写明；发到最后一个环境的，每个 PR 查它是哪件任务的：没有任务记过（人自己合的）、或那件任务里
放行人已经同意上线的照发，其余的停下，交回去用发布卡重新问，新卡会列出它们。算不出来的照发，结果里
写明没能核对。沿用上次的同意时按同一条规则比（见 carry）。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from sqlalchemy import ColumnElement, Text, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WorkTask, WorkTaskEvent
from coreman.core.work_tasks import delivery, merge_review
from coreman.core.work_tasks.ship_steps import parse_time

# 结果里最多写明这么多个多出来的。
NAMED_MAX = 10


def listed(plan: dict[str, Any] | None) -> bool:
    """查到了这次会一起上线哪些 PR（没列全的也算）。"""
    return bool(plan and "prs" in plan and not plan.get("error") and not plan.get("unknown"))


def whole(plan: dict[str, Any] | None) -> bool:
    """查到了，而且一个不少。"""
    if plan is None or not listed(plan) or plan.get("incomplete"):
        return False
    return len(plan["prs"]) >= int(plan.get("count") or 0) and len(plan.get("others") or []) >= int(
        plan.get("others_count") or 0
    )


def seen(plan: dict[str, Any] | None) -> dict[str, Any]:
    """卡上给人看过的：PR 的编号和看不出是哪个 PR 的提交；卡上没列出来的是空的。"""
    if plan is None or not listed(plan):
        return {}
    return {"prs": [pr["number"] for pr in plan["prs"]], "others": list(plan.get("others") or [])}


def beyond(
    plan: dict[str, Any], shown: dict[str, Any], mine: set[int], commits: set[str]
) -> tuple[list[dict[str, Any]], list[str]]:
    """比卡上看过的多出来的 PR、提交。`mine`、`commits`：这张卡自己的 PR 和合并后的提交，不算多。"""
    known = {*(shown.get("prs") or []), *mine}
    old = {*(shown.get("others") or []), *(sha[:7] for sha in commits)}
    return (
        [pr for pr in plan.get("prs") or [] if pr["number"] not in known],
        [sha for sha in plan.get("others") or [] if sha not in old],
    )


def link(card: dict[str, Any], number: int) -> str:
    return f"https://github.com/{card['owner']}/{card['repo']}/pull/{number}"


def numbers(repo: str, urls: list[str]) -> set[int]:
    """这些 PR 里是这个仓库（`<组织>/<仓库>`）的编号。"""
    keys = (merge_review.pr_key(url).rpartition("#") for url in urls)
    return {int(number) for name, _, number in keys if name == repo}


# ---- 表结构改动 ----------------------------------------------------------------------------


async def migrating(
    card: dict[str, Any], prs: set[int], get: merge_review.Reader | None = None
) -> dict[int, list[str] | None]:
    """每个 PR 新增、改动的迁移文件；读不到的是 None。"""
    order = sorted(prs)
    found = await asyncio.gather(
        *(merge_review.migrations(link(card, number), get=get) for number in order)
    )
    return dict(zip(order, found, strict=True))


async def note_schema(
    card: dict[str, Any], plan: dict[str, Any] | None, mine: set[int], known: set[int]
) -> None:
    """在卡上写明这次发布里哪几个 PR 带表结构改动（`schema`）；没列出发布范围的只看这件事自己的
    PR（`mine`），写明没能核对全。`known`：上次停下来时已经看到带表结构改动的。"""
    titles = {pr["number"]: pr for pr in plan["prs"]} if plan and listed(plan) else {}
    look = (set(titles) or mine) | (set() if whole(plan) else known)
    found = await migrating(card, look)
    found |= {number: [""] for number, files in found.items() if files is None and number in known}
    unknown = not whole(plan) or bool((plan or {}).get("others")) or None in found.values()
    card["schema"] = {
        "prs": [
            {
                "number": number,
                "title": str(titles.get(number, {}).get("title") or ""),
                "url": link(card, number),
            }
            for number, files in found.items()
            if files
        ],
        **({"unknown": True} if unknown else {}),
    }


# ---- 多出来的能不能跟着上线 ------------------------------------------------------------------


async def _tasks(session: AsyncSession, repo: str, number: int) -> list[WorkTask]:
    """记过这个 PR 的顶层任务，完成了的也算：在跟它、合并过它，产出里贴了它，或在合并卡上问过它。"""
    pattern = re.escape(f"{repo}/pull/{number}") + r"(?!\d)"

    def has(column: Any) -> ColumnElement[bool]:
        return cast(column, Text).regexp_match(pattern, flags="i")

    asked = select(WorkTaskEvent.work_task_id).where(
        WorkTaskEvent.kind == "answer", has(WorkTaskEvent.agent_detail["merge"])
    )
    rows = await session.scalars(
        select(WorkTask)
        .where(or_(has(WorkTask.delivery), has(WorkTask.artifacts), WorkTask.id.in_(asked)))
        .order_by(WorkTask.id)
    )
    found: dict[int, WorkTask] = {}
    for row in rows:
        root = await delivery.root_of(session, row)
        found[root.id] = root
    return list(found.values())


def _merged_at(root: WorkTask, key: str) -> Any:
    return next(
        (
            parse_time(entry.get("at"))
            for entry in (root.delivery or {}).get("history") or []
            if entry.get("stage") == "merged"
            and merge_review.pr_key(str(entry.get("url") or "")) == key
        ),
        None,
    )


async def _not_agreed(session: AsyncSession, root: WorkTask, repo: str, number: int) -> str:
    """这件任务里放行人还没同意这个 PR 上线：写明他同意到哪一步；同意过了返回空。只看最近一次。"""
    from coreman.core.work_tasks import ship  # ship 引用本模块

    key, merged = f"{repo}#{number}", _merged_at(root, f"{repo}#{number}")
    rows = await session.scalars(
        select(WorkTaskEvent)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(delivery.under(root), WorkTaskEvent.kind == "answer")
        .order_by(WorkTaskEvent.id.desc())
    )
    upto, merged_only = "", False
    for event in rows:
        detail = event.agent_detail or {}
        asked = {
            merge_review.pr_key(str(card.get("pr_url") or ""))
            for card in merge_review.each(detail.get("merge") or {})
        }
        for did, card, agreed in ship.answered(detail):
            if did == "merge":
                if agreed and merge_review.pr_key(str(card.get("pr_url") or "")) == key:
                    merged_only = True
                continue
            if ship.repo_of(card) != repo or (detail.get("merge") and key not in asked):
                continue
            if not detail.get("merge") and (merged is None or merged > event.created_at):
                continue  # 那次问发布的时候还没合并它
            if not card.get("last"):
                if agreed:
                    upto = upto or f"只同意了发到 {card.get('env')}，没同意上线"
                continue
            if agreed and "replaces" not in card and not await ship.void(session, event):
                return ""
            return upto or ("只同意了合并，没同意上线" if merged_only else "放行人没同意它上线")
    return upto or ("只同意了合并，没同意上线" if merged_only else "还没有放行人同意它上线")


async def refused(
    session: AsyncSession, repo: str, prs: list[dict[str, Any]], tables: set[int]
) -> dict[int, str]:
    """多出来的这些 PR 里，不能不问就带到最后一个环境的（编号 → 哪件任务、为什么）。
    `tables`：带表结构改动、卡上没写的。"""
    out: dict[int, str] = {}
    for number in (int(pr["number"]) for pr in prs):
        url, first, clear = f"https://github.com/{repo}/pull/{number}", "", False
        for root in await _tasks(session, repo, number):
            if await delivery.disputed(session, root, url):
                first, clear = f"{root.code} 里有人说过有问题，还没复验", False
                break
            if root.goal_kind == "development" and delivery.needs_acceptance(root, url, ""):
                why = "还没验收"
            else:
                why = await _not_agreed(session, root, repo, number)
            clear = clear or not why
            first = first or (f"{root.code} {why}" if why else "")
            if number in tables:
                first, clear = f"{root.code} 带表结构改动，卡上没写", False
                break
        if first and not clear:
            out[number] = first
    return out


# ---- 写进结果 ------------------------------------------------------------------------------


def named(card: dict[str, Any], prs: list[dict[str, Any]], others: list[str]) -> list[str]:
    """多出来的写成一个个：`web#12 标题`。"""
    return [
        *(
            f"{card['repo']}#{pr['number']}" + (f" {pr['title']}" if pr["title"] else "")
            for pr in prs
        ),
        *(f"提交 {sha}" for sha in others),
    ]


def told(memo: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """触发之前核对过的（记在 `memo`），写进结果的话和明细。"""
    if not memo.get("checked"):
        return "", {}
    extra = list(memo.get("extra") or [])
    line = ""
    if extra:
        rest = f" 等 {len(extra)} 个" if len(extra) > NAMED_MAX else ""
        line = f"；卡上没列、这次还带了：{'、'.join(extra[:NAMED_MAX])}{rest}"
    if memo.get("unsure"):
        line += "；没能核对这次还带了哪些" if not extra else "；可能还有没列全的"
    detail = {
        **({"extra": extra} if extra else {}),
        **({"extra_unknown": True} if memo.get("unsure") else {}),
    }
    return line, detail
