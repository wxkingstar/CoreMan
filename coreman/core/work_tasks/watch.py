"""线上验收：面向外部用户的仓库上线以后，盯一段正式环境的日志和数据，再请需求负责人确认收尾。

- 哪些仓库要做，在「仓库放行」里打开（`RepoGate.watch_live`），没打开、没登记的不做。
- 发到正式环境的卡上写明上线后盯什么（`plan`），或这次为什么不做（只影响后台、还没有流量）。
- 上线后由牵头的调度员用 `create_task` 带 `watch` 派一位 AI 员工去看，只读不改。够不够按真实访问的
  次数算，不按时长；一次看不够就约好时间再看（`wait_for` 的 wake_at，见 `tick`），最长 `LIMIT`。
- 结论用 `submit_watch` 交。正常、没看够的发收尾确认卡给需求负责人：就是这件子任务的验收卡，没人回时
  正常的照样自动通过（见 `review_pass`），没看够的一直等人。有异常的不发，直接交回调度员去处理。
- 牵头的任务交付前要么有一次线上验收，要么写明为什么不做（见 `owed`）；按批交付的，没看完的跟到
  下一批，各看各的，不挡后面的事。
- 一次看几个仓库的只派一件。

看的计划、结论记在那件子任务的 `delivery["watch"]` 里。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, RepoGate, WorkTask, WorkTaskEvent
from coreman.core.logging import get_logger
from coreman.core.work_tasks import delivery, gate, one_by_one, progress, waits
from coreman.core.work_tasks.service import WATCH, WorkTaskError, clip, now, reviewer_of
from coreman.core.work_tasks.ship_steps import parse_time

log = get_logger(__name__)

LIMIT = timedelta(days=3)
TRIGGER = "watch"
# 计划里每一项、结论里每一项的字数，和不做的理由。
FIELD_MAX = 120
ACTUAL_MAX = 200
VISITS_MAX = 1_000_000
FIELDS = {
    "look": "看什么日志、数据",
    "before": "上线前的数值",
    "normal": "正常范围",
    "rollback": "出现什么情况退回",
}
SKIPS = {
    "backstage": "这次只影响后台",
    "no_traffic": "新功能还没有流量，未验收",
}
OK, ABNORMAL, SHORT = "ok", "abnormal", "short"
VERDICTS = {OK: "正常", ABNORMAL: "有异常", SHORT: "没看够、没查全"}

PLAN_SCHEMA: dict[str, Any] = {
    "look": {"type": "string", "description": FIELDS["look"]},
    "before": {"type": "string", "description": FIELDS["before"]},
    "normal": {"type": "string", "description": FIELDS["normal"]},
    "visits": {"type": "integer", "description": "要看到多少次真实访问才算看够"},
    "rollback": {"type": "string", "description": FIELDS["rollback"]},
}
SKIP_SCHEMA: dict[str, Any] = {
    "skip": {"type": "string", "enum": list(SKIPS)},
    "reason": {"type": "string", "description": "写了 skip 时：为什么"},
}

HOW = (
    "只读：查日志、查数据、打开正式页面看，不改代码、不改数据、不发布，正常时不打扰人。\n"
    "1. 先看现有功能有没有新增报错，再看这次的改动走通没有。\n"
    "2. 够不够看真实访问的次数，不看过了多久。没看够的用 wait_for 写 wake_at 约下次再看的时间"
    "（按平时的访问量估），然后结束这一轮，到点平台叫你；不要在一轮里反复查。\n"
    f"3. 看够了，或到了最长 {LIMIT.days} 天还不够，用 submit_watch 交结论，"
    "再用 submit_result 交付。发现异常不等看够，马上交。\n"
    "4. 查不到日志、没有权限的，用 report_stuck 说明缺什么，不要当成正常。"
)


class Refused(ValueError):
    """不合格：原因写给员工看。"""


def of(row: WorkTask) -> dict[str, Any]:
    """这件是不是线上验收：是的话返回它的计划、结论，不是返回空。"""
    return dict((row.delivery or {}).get(WATCH) or {})


def _put(row: WorkTask, watched: dict[str, Any]) -> None:
    row.delivery = {**(row.delivery or {}), WATCH: watched}


def waiting(row: WorkTask) -> bool:
    """停着等约好的时间再看：没人在干活，不占 AI 员工的名额，也不用为它复盘。"""
    return bool(
        of(row)
        and row.status == "waiting"
        and (row.waiting_on or {}).get("kind") == "task"
        and (row.waiting_on or {}).get("wake_at")
    )


def deadline(row: WorkTask) -> datetime:
    since = parse_time(of(row).get("since")) or row.created_at
    return since + LIMIT


# ---- 计划 ----------------------------------------------------------------------------------


def _line(raw: Any, limit: int, label: str) -> str:
    text = " ".join(str(raw or "").split())
    if not text or len(text) > limit:
        raise Refused(f"{label}要 1～{limit} 字，写具体")
    return text


def skipped(raw: dict[str, Any]) -> dict[str, Any]:
    """这次不做线上验收：为什么。"""
    if raw.get("skip") not in SKIPS:
        raise Refused(f"skip 只能是 {'、'.join(f'{k}（{v}）' for k, v in SKIPS.items())}")
    return {
        "skip": raw["skip"],
        "reason": _line(raw.get("reason"), FIELD_MAX, "不做的理由 reason "),
    }


def plan(raw: Any, given: dict[str, Any] | None = None) -> dict[str, Any]:
    """上线后盯什么。没写的用 `given`（发布卡上写过的）补。"""
    if not isinstance(raw, dict):
        raise Refused("watch 要是一个对象")
    merged = {**(given or {}), **{k: v for k, v in raw.items() if v not in (None, "")}}
    out: dict[str, Any] = {
        key: _line(merged.get(key), FIELD_MAX, f"watch.{key}（{label}）")
        for key, label in FIELDS.items()
    }
    visits = merged.get("visits")
    if isinstance(visits, bool) or not isinstance(visits, int) or not 1 <= visits <= VISITS_MAX:
        raise Refused("watch.visits 要写看到多少次真实访问才算看够：先查平时的访问量再定")
    return {**out, "visits": visits}


async def _on(session: AsyncSession, repo: str) -> RepoGate | None:
    """打开了线上验收的仓库的登记；没打开、没登记的返回 None（默认那一条不管这个）。"""
    found = await session.get(RepoGate, repo)
    return found if found is not None and found.watch_live else None


async def on_card(session: AsyncSession, action: str, cards: list[dict[str, Any]]) -> list[str]:
    """这张卡点了同意会发到正式环境、又打开了线上验收的仓库。退回旧版本的不算。"""
    repos = []
    for card in cards:
        release = card.get("release") if action == "merge" else card
        if not release or "replaces" in release or not to_live(release):
            continue
        repo = gate.normalize(str(release["repo_url"]))
        if await _on(session, repo) is not None:
            repos.append(repo)
    return list(dict.fromkeys(repos))


def to_live(release: dict[str, Any]) -> bool:
    """这次发的是不是正式环境：登记了发布步骤的是最后一个，没登记的看环境名。"""
    if release.get("workflow"):
        return bool(release.get("last"))
    return not delivery.BEFORE_LIVE.search(str(release.get("env") or ""))


def for_card(raw: Any, repos: list[str]) -> dict[str, Any] | None:
    """发布卡上要写的（计划，或为什么不做）；没有要做线上验收的仓库返回 None。"""
    if not repos:
        return None
    if not isinstance(raw, dict) or not raw:
        raise Refused(
            f"{'、'.join(repos)} 上线后要做线上验收：带 watch 写明盯什么（look、before、normal、"
            "visits、rollback，先查好平时的访问量和现在的数值），卡上会给放行人看；这次只影响后台、"
            "或还没有流量（开关关着、站点没开放）的，写 skip 和 reason"
        )
    said = skipped(raw) if raw.get("skip") else plan(raw)
    return {**said, "repos": repos}


async def _on_last_card(session: AsyncSession, root: WorkTask, repo: str) -> dict[str, Any]:
    """这个仓库最近一张发正式环境的卡上写的；没有返回空。"""
    found = await session.scalars(
        select(WorkTaskEvent.agent_detail)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(
            WorkTask.root_id == root.id,
            WorkTaskEvent.kind == "asked",
            WorkTaskEvent.agent_detail.has_key(WATCH),
        )
        .order_by(WorkTaskEvent.id.desc())
    )
    said = (detail[WATCH] for detail in found)
    return next((dict(one) for one in said if repo in one.get("repos", [])), {})


# ---- 哪些要看 ------------------------------------------------------------------------------


def _live_at(root: WorkTask, repo: str, found: RepoGate) -> datetime | None:
    """这件事在这个仓库最后一次合并什么时候上的线；没合并过、还没记上线的返回 None。"""
    if steps := found.releases or []:
        env = str(steps[-1]["env"])
        entry = delivery.deployed(root, repo, env, delivery.merge_sha(root, repo))
        if entry is not None:
            return parse_time(entry.get("at"))
    if repo in (delivery.pending_release(root) or []):
        return None
    history = (root.delivery or {}).get("history") or []
    at = [str(h["at"]) for h in history if h.get("stage") == "released"]
    return parse_time(at[-1]) if at else None


async def _live(session: AsyncSession, root: WorkTask) -> dict[str, datetime]:
    """这一批里已经上线、打开了线上验收的仓库，和各自上线的时间。"""
    out = {}
    for repo in sorted({key.rpartition("#")[0] for key in delivery.merged_prs(root)} - {""}):
        found = await _on(session, repo)
        if found is not None and (at := _live_at(root, repo, found)) is not None:
            out[repo] = at
    return out


def _covers(
    watched: dict[str, Any], row: WorkTask, root: WorkTask, repo: str, at: datetime
) -> bool:
    """这一次看的包不包含 `at` 上线的那个版本，结论能不能用。"""
    if repo not in watched["repos"] or watched["batch"] != root.code:
        return False
    if row.status == "cancelled" or watched.get("verdict") == ABNORMAL or watched.get("problem"):
        return False
    told = parse_time(watched.get("told_at"))
    return told is None or told >= at


async def _watches(session: AsyncSession, root: WorkTask) -> list[WorkTask]:
    rows = await session.scalars(
        select(WorkTask)
        .where(WorkTask.root_id == root.id, WorkTask.delivery.has_key(WATCH))
        .order_by(WorkTask.id)
    )
    return list(rows)


async def owed(
    session: AsyncSession, root: WorkTask, raw: Any = None
) -> tuple[list[str], list[dict[str, Any]]]:
    """交付前还差线上验收的仓库，和写明了不做的（卡上写过的，或交付时写的 `raw`）。

    上线之后又发了新版本的，之前的结论不算。"""
    live = await _live(session, root)
    if raw and not live:
        raise Refused("这一批没有要做线上验收的仓库，不用写 watch_skip")
    said = skipped(raw) if isinstance(raw, dict) and raw else None
    watches = await _watches(session, root) if live else []
    left, skips = [], []
    for repo, at in live.items():
        if any(_covers(of(row), row, root, repo, at) for row in watches):
            continue
        skip = said or await _on_last_card(session, root, repo)
        if skip.get("skip"):
            skips.append({"skip": skip["skip"], "reason": skip["reason"], "repo": repo})
        else:
            left.append(repo)
    return left, skips


OWED = (
    "上线后要做线上验收，还没有结果：用 create_task 带 watch 派一位能查线上日志、数据的 AI 员工去看"
    "（发布卡上写过计划的，watch 写 {} 就行），一件管所有仓库，看完需求负责人确认收尾；"
    "这次只影响后台、或还没有流量（先派人确认现有功能没有新增报错）的，"
    "带 watch_skip 写 skip 和 reason 再交付"
)


def owed_text(repos: list[str], *, batch: bool) -> str:
    return (
        f"{'、'.join(repos)} "
        + OWED
        + ("。派出去就能按批交付，它会跟到下一批接着看" if batch else "")
    )


def skip_note(skips: list[dict[str, Any]]) -> str:
    """交付结果里补的一句：哪种情况没做线上验收。"""
    said = {
        "backstage": f"（{SKIPS['backstage']}，没做线上验收）",
        "no_traffic": f"（{SKIPS['no_traffic']}）",
    }
    return "".join(said[kind] for kind in dict.fromkeys(str(one["skip"]) for one in skips))


async def confirmed(session: AsyncSession, root: WorkTask) -> bool:
    """这一批上线后的收尾，已经由验收这件事的同一个人确认过：不用再请他验收一次。"""
    live = await _live(session, root)
    if not live:
        return False
    done = [
        row
        for row in await _watches(session, root)
        if row.status == "done" and row.reviewer_user_id == reviewer_of(root)
    ]
    return all(
        any(of(row).get("verdict") and _covers(of(row), row, root, repo, at) for row in done)
        for repo, at in live.items()
    )


# ---- 派出去、交结论 --------------------------------------------------------------------------


async def begin(session: AsyncSession, root: WorkTask, child: WorkTask, raw: Any) -> None:
    """`create_task` 带 watch：这件子任务是线上验收，写好计划、看哪几个仓库、谁来确认收尾。"""
    live = await _live(session, root)
    if not live:
        raise Refused(
            "没有已经上线、又要做线上验收的仓库：还没记「已上线」的先记好；仓库没打开线上验收的不用带"
            " watch，派人打开正式页面看一次就行"
        )
    given: dict[str, Any] = {}
    for repo in live:
        given = given or await _on_last_card(session, root, repo)
    keep = {k: v for k, v in given.items() if k in PLAN_SCHEMA}
    at = now()
    _put(
        child,
        {
            "plan": plan(raw, keep),
            "repos": list(live),
            "batch": root.code,
            "since": at.isoformat(),
        },
    )
    chosen = of(child)["plan"]
    child.review_required = True
    if owner := delivery.acceptor(root):
        child.reviewer_user_id = uuid.UUID(owner)
    child.brief = "\n".join(
        [
            child.brief,
            "",
            f"看这几个仓库刚上线的改动：{'、'.join(live)}",
            *(f"- {label}：{chosen[key]}" for key, label in FIELDS.items()),
            f"- 要看到的真实访问：{chosen['visits']} 次",
            f"- 最晚 {(at + LIMIT).isoformat(timespec='minutes')} 交结论",
            "",
            HOW,
        ]
    )


def submit(row: WorkTask, args: dict[str, Any]) -> dict[str, Any]:
    """`submit_watch`：交结论。没交付之前可以改。"""
    watched = of(row)
    if not watched:
        raise Refused("这件不是线上验收，直接用 submit_result 交付")
    verdict = args.get("verdict")
    if verdict not in VERDICTS:
        raise Refused(f"verdict 只能是 {'、'.join(f'{k}（{v}）' for k, v in VERDICTS.items())}")
    unchecked = clip(" ".join(str(args.get("unchecked") or "").split()), FIELD_MAX)
    if verdict == OK and unchecked:
        raise Refused("还有没查到的不能写 ok：接着看，或到最长时间了写 short")
    if verdict == SHORT and not unchecked:
        raise Refused("short 要在 unchecked 写明没查到什么、还差多少访问")
    told = {
        "verdict": verdict,
        "expected": _line(args.get("expected"), FIELD_MAX, "expected（预期）"),
        "actual": _line(args.get("actual"), ACTUAL_MAX, "actual（实际看到多少次访问、什么数值）"),
        "unchecked": unchecked,
        "told_at": now().isoformat(),
    }
    _put(row, {**watched, **told})
    # 有异常的不请人确认收尾：交回牵头的调度员去处理。
    row.review_required = verdict != ABNORMAL
    then = (
        "有异常的直接交回牵头的调度员处理"
        if verdict == ABNORMAL
        else "平台把收尾确认卡发给需求负责人"
    )
    return {"ok": True, "next": f"现在用 submit_result 交付：{then}"}


def owes_verdict(row: WorkTask) -> bool:
    return bool(of(row)) and not of(row).get("verdict")


def again(row: WorkTask) -> None:
    """需求负责人说再盯一段：原来的结论不算了，从现在起重新算最长时间。"""
    watched = {k: v for k, v in of(row).items() if k not in _TOLD}
    _put(row, {**watched, "since": now().isoformat()})


_TOLD = ("verdict", "expected", "actual", "unchecked", "told_at")


def problem(row: WorkTask) -> None:
    """需求负责人说有问题：这次线上验收不算过，由调度员接着处理。"""
    _put(row, {**of(row), "problem": True})


# ---- 到点叫它再看 ----------------------------------------------------------------------------


async def tick(session: AsyncSession, now_: datetime) -> int:
    """约好的时间到了，叫做线上验收的员工再看一次；返回叫了几件。牵头的由巡检叫（见 patrol）。"""
    from coreman.core.work_tasks import execute

    due = (WorkTask.status == "waiting", WorkTask.delivery.has_key(WATCH))
    ids = list(
        await session.scalars(
            select(WorkTask.id)
            .where(*due, WorkTask.waiting_on.has_key("wake_at"))
            .order_by(WorkTask.id)
        )
    )
    await session.commit()

    async def one(row_id: int) -> int:
        row = await one_by_one.lock(session, row_id, *due)
        at = parse_time((row.waiting_on or {}).get("wake_at")) if row is not None else None
        if row is None or not waiting(row) or at is None or at > now_:
            return 0
        bot = await session.get(Bot, row.assignee_bot_id)
        root = await delivery.root_of(session, row)
        if bot is None or progress.is_paused(root):
            return 0
        code = row.code
        try:
            async with session.begin_nested():
                waits.drop(row, wake_at=True)
                await execute.start(
                    session,
                    row,
                    bot=bot,
                    trigger=TRIGGER,
                    triggered_by={"watch": True},
                    note=_note(row, now_),
                    silent=True,
                )
        except WorkTaskError as exc:
            log.warning("work_task_watch_failed", code=code, reason=exc.message)
            return 0
        return 1

    return await one_by_one.each(session, ids, "watch", one)


def _note(row: WorkTask, now_: datetime) -> str:
    need = f"要看到 {of(row)['plan']['visits']} 次真实访问"
    if now_ >= deadline(row):
        return (
            f"到了你定的时间，这次线上验收也到最长时间了（{need}）：看最后一次，"
            "用 submit_watch 交结论再交付。还不够的写 short，写明实际看到多少。"
        )
    return (
        f"到了你定的时间，再看一次线上（{need}）：看够了、或发现异常就用 submit_watch "
        "交结论再交付；还不够的，用 wait_for 写 wake_at 约下次。"
    )
