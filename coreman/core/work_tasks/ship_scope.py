"""一次发布会带上什么：发卡时写给放行人看，触发之前再算一次、和卡上写的比（见 ship）。

从他点同意到平台触发，主干上可能又合并了别的 PR。没多出来的照发；多出来的，发到前面的环境照发、
结果里写明；发到最后一个环境的，每个 PR 查它是哪件任务的：没有任务记过（人自己合的）、或那件任务里
放行人已经同意上线（合并后要先复测的，复测也通过了）的照发，其余的和带表结构改动的停下，交回去用发布卡重新问，新卡会列出它们。算不
出来的照发，结果里写明没能核对。沿用上次的同意时按同一条规则比（见 carry）。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from sqlalchemy import ColumnElement, Text, cast, select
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
    """在卡上写明这次发布里哪几个 PR 带表结构改动（`schema`）；没列全发布范围的连这件事自己的 PR
    （`mine`）一起看，写明没能核对全。`known`：上次停下来时已经看到带表结构改动的。退回旧版本的
    只看列出来的：这件事自己的是撤下来的，不会执行。"""
    titles = {pr["number"]: pr for pr in plan["prs"]} if plan and listed(plan) else {}
    look = set(titles) | (set() if whole(plan) or "replaces" in card else mine | known)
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


def _records(data: dict[str, Any], key: str) -> bool:
    """这件事的阶段记录里有这个 PR。发布失败的原因、停下时列的别人的 PR 里提到它的不算。"""
    merges = (data.get("merges") or {}).values()
    urls = [data.get("pr_url"), *(one.get("pr_url") for one in merges)]
    urls += [entry.get("url") for entry in data.get("history") or []]
    return key in {merge_review.pr_key(str(url or "")) for url in urls}


async def _tasks(session: AsyncSession, repo: str, number: int) -> list[WorkTask]:
    """记过这个 PR 的顶层任务，完成了的也算：在跟它、合并过它，产出里贴了它，或在合并卡上问过它。"""
    key = f"{repo}#{number}"
    pattern = re.escape(f"github.com/{repo}/pull/{number}") + r"(?!\d)"

    def has(column: Any) -> ColumnElement[bool]:
        return cast(column, Text).regexp_match(pattern, flags="i")

    pasted = await session.scalars(select(WorkTask).where(has(WorkTask.artifacts)))
    kept = await session.scalars(select(WorkTask).where(has(WorkTask.delivery)))
    asked = await session.execute(
        select(WorkTask, WorkTaskEvent.agent_detail["merge"])
        .join(WorkTaskEvent, WorkTaskEvent.work_task_id == WorkTask.id)
        .where(WorkTaskEvent.kind == "answer", has(WorkTaskEvent.agent_detail["merge"]))
    )
    rows = [
        *pasted,
        *(row for row in kept if _records(row.delivery or {}, key)),
        # 合并卡上也列着一起上线的别人的 PR：问的是它才算。
        *(row for row, merge in asked if key in map(_key, merge_review.each(merge))),
    ]
    found = {root.id: root for row in rows if (root := await delivery.root_of(session, row))}
    return [found[one] for one in sorted(found)]


def _key(card: dict[str, Any]) -> str:
    return merge_review.pr_key(str(card.get("pr_url") or ""))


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


UNTESTED = "合并了，还没在测试环境复测通过"
RETESTING = "合并了，正在等测试环境的复测结论"


async def _not_agreed(
    session: AsyncSession, root: WorkTask, repo: str, env: str, number: int
) -> str:
    """这件任务里放行人还没同意这个 PR 上线（发到 `env`）：写明他同意到哪一步；同意过了返回空。
    只看最近一次；点了同意、后来那张卡取消了，或再问的那张没人点就收掉了的不算。"""
    from coreman.core.work_tasks import retest, ship  # ship 引用本模块

    key, merged = f"{repo}#{number}", _merged_at(root, f"{repo}#{number}")
    rows = await session.execute(
        select(WorkTaskEvent, WorkTask.status)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(delivery.under(root), WorkTaskEvent.kind == "answer")
        .order_by(WorkTaskEvent.id.desc())
    )
    upto, merged_only = "", False
    for event, status in rows:
        detail = event.agent_detail or {}
        asked = set(map(_key, merge_review.each(detail.get("merge") or {})))
        for did, card, agreed in ship.answered(detail):
            if did == "merge":
                if agreed and _key(card) == key:
                    merged_only = True
                continue
            if ship.repo_of(card) != repo or (detail.get("merge") and key not in asked):
                continue
            if not detail.get("merge") and number not in _listed(card):
                if whole(card.get("plan")) or merged is None or merged > event.created_at:
                    continue  # 那次问发布的时候没有它
            # 登记发布步骤以前的卡没写是不是最后一个环境：发到的就是这次这个环境的也算。
            if not card.get("last") and (card.get("next_env") or card.get("env") != env):
                if agreed:
                    upto = upto or f"只同意了发到 {card.get('env')}，没同意上线"
                continue
            if agreed and status != "cancelled" and "replaces" not in card:

                def same(other: dict[str, Any]) -> bool:
                    late = other.get("last") or other.get("env") == env
                    return ship.repo_of(other) == repo and bool(late)

                if not await ship.void(session, event, own=True) and not await ship.withdrawn(
                    session, root, event, "release", same
                ):
                    if card.get("verify") and not await retest.cleared(session, event):
                        doing = await ship.busy(
                            session, root, repo_url=str(card["repo_url"]), env=str(card["env"])
                        )
                        return RETESTING if doing else UNTESTED
                    return ""
            return upto or ("只同意了合并，没同意上线" if merged_only else "放行人没同意它上线")
    return upto or ("只同意了合并，没同意上线" if merged_only else "还没有放行人同意它上线")


def retesting(why: str) -> bool:
    """只差别的任务正在做的复测（见 `_not_agreed`）：等它有了结论再看。"""
    return why.endswith(RETESTING)


def untested(why: str) -> bool:
    """差的是上线前的复测，不管还在不在做。"""
    return why.endswith((RETESTING, UNTESTED))


async def note_untested(
    session: AsyncSession, repo: str, env: str, prs: list[dict[str, Any]]
) -> None:
    """卡上列的别的任务的 PR 里，放行人同意的是复测通过后再上线、现在还没通过的：写明
    （`untested`），点了同意就跟着一起上线了。"""
    by_number = {int(pr["number"]): pr for pr in prs}
    if not by_number:
        return
    any_of = "|".join(map(str, by_number))
    pattern = re.escape(f"github.com/{repo}/pull/") + rf"(?:{any_of})(?!\d)"
    asked = cast(WorkTaskEvent.agent_detail["merge"], Text)
    rows = await session.execute(
        select(WorkTask, WorkTaskEvent.agent_detail["merge"])
        .join(WorkTaskEvent, WorkTaskEvent.work_task_id == WorkTask.id)
        .where(WorkTaskEvent.kind == "answer", asked.regexp_match(pattern, flags="i"))
    )
    seen = set()
    for row, merge in rows:
        root = await delivery.root_of(session, row)
        urls = [str(card.get("pr_url") or "") for card in merge_review.each(merge)]
        for number in numbers(repo, urls) & set(by_number):
            if (root.id, number) in seen:
                continue
            seen.add((root.id, number))
            if untested(await _not_agreed(session, root, repo, env, number)):
                by_number[number]["untested"] = True


def _listed(card: dict[str, Any]) -> set[int]:
    return {int(pr["number"]) for pr in (card.get("plan") or {}).get("prs") or []}


UNSEEN_TABLES = "带表结构改动，卡上没写"


async def refused(
    session: AsyncSession, repo: str, env: str, prs: list[dict[str, Any]], tables: set[int]
) -> dict[int, str]:
    """多出来的这些 PR 里，不能不问就带到最后一个环境（`env`）的（编号 → 哪件任务、为什么）。
    `tables`：带表结构改动、卡上没写的，不管是哪件任务的都要先看过。"""
    out: dict[int, str] = {}
    for number in (int(pr["number"]) for pr in prs):
        url, first, clear = f"https://github.com/{repo}/pull/{number}", "", False
        roots = await _tasks(session, repo, number)
        if number in tables:
            out[number] = f"{roots[0].code} {UNSEEN_TABLES}" if roots else UNSEEN_TABLES
            continue
        for root in roots:
            if await delivery.disputed(session, root, url):
                first, clear = f"{root.code} 里有人说过有问题，还没复验", False
                break
            if root.goal_kind == "development" and delivery.needs_acceptance(root, url, ""):
                why = "还没验收"
            else:
                why = await _not_agreed(session, root, repo, env, number)
            clear = clear or not why
            first = first or (f"{root.code} {why}" if why else "")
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
