"""合并之后、上线之前的复测：一步就到最后环境的仓库（主干构建会先发到测试环境），点了「同意，合并并
上线」后平台等构建好，自动派一位 AI 员工在测试环境复测，通过了接着上线，不再问人（见 `ship`）。

- 派谁：优先出这张卡上评审报告的员工，再是这件事里评审、测试过它的；都没有，叫醒牵头的调度员安排
  （`create_task` 带 `verifies`）。复测是那件合并问题下面的子任务，问题结束时一起取消。
- 结论只认被派的那一位用 `submit_verification` 提交的一次，绑着这次合并的提交；不从正文里猜，也
  放行不了别的东西。
- 没通过、`LIMIT` 没有结论或派不出去：不上线，交回调度员并告诉放行人，这次同意不再沿用。
- 仓库登记里能关掉（没有测试环境的仓库，见 `ship.attach_release`）。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import allowed_to_use
from coreman.core.assistants.records import is_assistant
from coreman.core.db.models import WORK_TASK_OPEN, Bot, User, WorkTask, WorkTaskEvent
from coreman.core.logging import get_logger
from coreman.core.work_tasks import delivery, gate, merge_review, progress, ship_steps, waits
from coreman.core.work_tasks.github_person import Unavailable
from coreman.core.work_tasks.service import (
    TITLE_MAX,
    WorkTaskError,
    add_event,
    clip,
    name_of,
)
from coreman.core.work_tasks.ship_steps import Done, Failed, Later, parse_time

if TYPE_CHECKING:
    from coreman.core.work_tasks.ship import _Job

log = get_logger(__name__)

LIMIT = timedelta(minutes=60)
POLL = 10
# 提交了结论，等它把这一轮收完再往下走，最多等这么久：问题一结束，下面还开着的会被取消。
CLOSING = timedelta(minutes=5)
EVIDENCE_MAX = 200
STUCK_MAX = 120
# 派复测的那条 created 记录里、提交的结论都写在这个键 / 这种记录里。
KEY = "retest"
VERDICT = "retest_verdict"
TRIGGER = "retest"
_CHECK = (
    r"(?:评审|复测|复验|回归|测试(?!环境|数据|用例|代码|脚本|账号)|验证(?!码|逻辑|规则)"
    r"|\b(?:review|test|qa)\b)"
)
CHECKS = re.compile(_CHECK, re.IGNORECASE)
# 开头就是评审、测试的，后面写着「修复后的」也是在验；别的带这些字眼的是在写代码。
CHECKS_FIRST = re.compile(rf"\s*(?:[\[【][^\]】]*[\]】]\s*)?{_CHECK}", re.IGNORECASE)
MAKES = re.compile(r"修|改|加|补|写|开发|实现|优化|新增|\b(?:fix|add|feat)\b", re.IGNORECASE)
HOW = (
    "只测，不改代码、不合并、不发布。先确认测试环境跑的版本包含上面的提交，再把这次改动的用例跑一遍。"
    "结论用 submit_verification 提交：passed 写通过没有，evidence 写怎么测的、看到什么（没通过的"
    "写明哪里没过）。它只对这一次合并算数，通过后平台自动接着上线：没有真的测过、环境打不开或版本不对的，"
    "不能写通过。提交之后再用 submit_result 交付。"
)


def checks(title: str) -> bool:
    """看标题是评审、测试别人写的，不是写代码的：「按评审意见修改」「加测试」「测试环境登不上」都
    不算，免得让他复测自己写的。"""
    return bool(CHECKS.search(title)) and bool(CHECKS_FIRST.match(title) or not MAKES.search(title))


class Refused(Exception):
    """这个结论不能提交、这件事不能派复测：原因写给员工看。"""


@dataclass(frozen=True)
class Assigned:
    """派出去的一次复测：哪件合并问题下面的、测的是哪几个仓库的哪次合并。"""

    child: WorkTask
    question_id: int
    commits: dict[str, str]


def step_of(waiting: dict[str, Any] | None) -> dict[str, Any] | None:
    """平台正停在等复测这一步：返回这一步。"""
    steps = (waiting or {}).get("steps") or []
    on = (waiting or {}).get("kind") == "ship" and steps and steps[0].get("do") == "verify"
    return dict(steps[0]) if on else None


def _commits(waiting: dict[str, Any]) -> dict[str, str]:
    return dict((waiting.get("memo") or {}).get("commits") or {})


async def _latest(
    session: AsyncSession, question_id: int, commits: dict[str, str]
) -> Assigned | None:
    """最近派出去的那一次；之前派的不算数了。"""
    found = (
        await session.execute(
            select(WorkTask, WorkTaskEvent.agent_detail)
            .join(WorkTaskEvent, WorkTaskEvent.work_task_id == WorkTask.id)
            .where(
                WorkTask.parent_id == question_id,
                WorkTaskEvent.kind == "created",
                WorkTaskEvent.agent_detail.has_key(KEY),
            )
            .order_by(WorkTask.id.desc())
            .limit(1)
        )
    ).first()
    if found is None or found[1][KEY].get("commits") != commits:
        return None
    return Assigned(found[0], question_id, commits)


async def verdict(session: AsyncSession, child: WorkTask) -> WorkTaskEvent | None:
    found: WorkTaskEvent | None = await session.scalar(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == child.id, WorkTaskEvent.kind == VERDICT)
        .order_by(WorkTaskEvent.id)
        .limit(1)
    )
    return found


# ---- 平台这边：派出去、等结论 ----------------------------------------------------------------


async def step(job: _Job) -> Later | Done | Failed:
    """看一眼复测到哪了；还没派的派出去。"""
    async with job.factory() as session:
        row = await session.get(WorkTask, job.row_id)
        assert row is not None
        result = await _look(session, job, row)
        await session.commit()
    return await _stopped(job, result) if isinstance(result, Failed) else result


def _env(job: _Job) -> str:
    return "、".join(dict.fromkeys(str(card["env"]) for card in job.step["cards"]))


async def _stopped(job: _Job, result: Failed) -> Failed:
    """复测没通过、没等到结论：写明上线了没有。同一个仓库别的任务先发布的，会把它一起带上去。"""
    live = [str(card["repo"]) for card in job.step["cards"] if await _live(job, card)]
    where = f"{_env(job)}（正式环境）"
    if not live:
        return Failed(f"{result.line}，没有发布到 {where}", result.detail)
    which = "" if len(live) == len(job.step["cards"]) else f"（{'、'.join(live)}）"
    line = f"{result.line}。这次的改动{which}已经随别的发布上了 {where}"
    return Failed(line, {**result.detail, KEY: {**result.detail[KEY], "live": live}})


async def _live(job: _Job, card: dict[str, Any]) -> bool:
    """那个环境现在跑着的版本包含这次合并；看不出来的算没有。"""
    sha = _commits(job.waiting).get(gate.normalize(str(card["repo_url"])))
    get, repo = ship_steps._quiet(job.gh), ship_steps.repo_path(card)
    if not sha:
        return False
    try:
        online = await ship_steps.live(get, repo, str(card["env"]))
        return online is not None and bool(await ship_steps.covers(get, repo, sha, online.sha))
    except Unavailable:
        return False


async def _look(session: AsyncSession, job: _Job, row: WorkTask) -> Later | Done | Failed:
    memo, commits = job.memo, _commits(job.waiting)
    since = parse_time(memo.setdefault("since", job.at.isoformat())) or job.at
    given = await _latest(session, row.id, commits)
    bot = await session.get(Bot, given.child.assignee_bot_id) if given else None
    who = bot.name if bot is not None else "AI 员工"
    if given is not None and (said := await verdict(session, given.child)) is not None:
        # 它提交完还要交付、收尾：先等它这一轮结束。
        if given.child.status in WORK_TASK_OPEN and job.at - said.created_at < CLOSING:
            return Later(5)
        detail = said.agent_detail or {}
        kept = {"by": who, "code": given.child.code, "commits": commits}
        if detail.get("passed") and (wrong := await _disputed(session, job, row)):
            text = f"{who}复测通过（{given.child.code}），但点同意之后{wrong}"
            return _failed(text, {**kept, "passed": False})
        if detail.get("passed"):
            return Done(
                f"{who}在测试环境复测通过（{given.child.code}）：{detail['evidence']}",
                {KEY: {**kept, "passed": True}},
            )
        text = f"{who}在测试环境复测没通过（{given.child.code}）：{detail['evidence']}"
        return _failed(text, {**kept, "passed": False})
    # 换了人从派给他起重新算。
    if job.at - max(since, given.child.created_at if given else since) >= LIMIT:
        text = f"合并后等了 {int(LIMIT.total_seconds() // 60)} 分钟，没有等到测试环境的复测结论"
        return _failed(text, {"commits": commits, "passed": None})
    if given is None and not memo.get("picked"):
        # 平台做到一半时这件可能刚被取消、暂停：锁住再看一眼。由下往上锁，先它再上级，和点卡、
        # 取消同一个顺序（见 handover.lock_below）。
        await session.refresh(row, with_for_update=True)
        if row.parent_id is not None:
            await session.get(WorkTask, row.parent_id, with_for_update=True)
        if not progress.shipping(row) or "paused" in (row.waiting_on or {}):
            return Later(POLL)
        memo["picked"] = True
        given = await _assign(session, job, row, commits)
        bot = await session.get(Bot, given.child.assignee_bot_id) if given else None
        who = bot.name if bot is not None else who
    if given is not None and _working(given.child):
        return Later(
            POLL, f"{who}正在测试环境复测（{given.child.code}），通过后平台接着上线到 {_env(job)}"
        )
    told = given.child.code if given else "none"
    why = (
        f"{who}（{given.child.code}）停下了、没有提交结论"
        if given
        else "平台没找到能派的员工：这件事里没有评审、测试过它而且现在能接的"
    )
    if lead := await holder(session, row):
        text = f"没有等到测试环境的复测结论：整件事现在由{lead}负责，没有 AI 员工能安排（{why}）"
        return _failed(text, {"commits": commits, "passed": None})
    if memo.get("told") != told:
        if given and (stuck := str((given.child.waiting_on or {}).get("human_text") or "")):
            why += f"（{clip(stuck, STUCK_MAX)}）"
        if not await _tell_lead(session, row, why, again=given is not None):
            return Later(POLL)
        memo["told"] = told
    return Later(POLL, f"等牵头的 AI 员工安排测试环境复测，通过后平台接着上线到 {_env(job)}")


def _failed(text: str, tested: dict[str, Any]) -> Failed:
    return Failed(text, {"reask": "verify", KEY: {**tested, "note": text}})


async def holder(session: AsyncSession, row: WorkTask) -> str:
    """整件事已经转交给人负责的，是谁：没有 AI 员工能安排复测、再发卡；还是 AI 牵头的返回空。"""
    lead = await session.get(WorkTask, row.parent_id, populate_existing=True)
    if lead is None or lead.assignee_bot_id is not None or lead.assignee_user_id is None:
        return ""
    return name_of(await session.get(User, lead.assignee_user_id))


async def _disputed(session: AsyncSession, job: _Job, row: WorkTask) -> str:
    """他点了同意之后，有人在验收卡上说这几个 PR 有问题、还没复验：写明是谁；没有是空。"""
    since = parse_time((job.waiting.get("agreed") or {}).get("at"))
    root = await delivery.root_of(session, row)
    for url in job.step.get("prs") or []:
        if wrong := await delivery.disputed(session, root, str(url), since=since):
            return "有人验收说有问题、还没复验：" + wrong.split("。", 1)[0].split("：", 1)[-1]
    return ""


def _working(child: WorkTask) -> bool:
    stopped = child.status == "waiting" and (child.waiting_on or {}).get("kind") == "human"
    return child.status in WORK_TASK_OPEN and not stopped


async def _assign(
    session: AsyncSession, job: _Job, row: WorkTask, commits: dict[str, str]
) -> Assigned | None:
    root = await delivery.root_of(session, row)
    prs = [str(url) for url in job.step.get("prs") or []]
    for bot in await _testers(session, root, prs, [str(u) for u in job.step.get("reports") or []]):
        brief = "\n".join(
            [
                f"下面的改动刚合并进主干、构建已经好了，会发到测试环境。上线到 {_env(job)} 之前，"
                "在测试环境把它复测一遍。",
                *_merged(commits),
                *(["PR：", *(f"- {url}" for url in prs)] if prs else []),
                *(
                    ["评审和测试报告：", *(f"- {url}" for url in reports)]
                    if (reports := job.step.get("reports"))
                    else []
                ),
                "",
                HOW,
            ]
        )
        child = _child(row, title="上线前在测试环境复测", brief=brief)
        try:
            async with session.begin_nested():
                await open_child(
                    session, row, child, bot, commits, actor=None, by="平台", parent=row.code
                )
        except WorkTaskError as exc:
            log.info("work_task_retest_not_started", code=row.code, reason=exc.message)
            continue
        return Assigned(child, row.id, commits)
    return None


def _merged(commits: dict[str, str]) -> list[str]:
    return [
        "合并后的提交：",
        *(f"- {repo}：{sha[:12] or '（读不到提交）'}" for repo, sha in commits.items()),
    ]


def _child(row: WorkTask, *, title: str, brief: str) -> WorkTask:
    return WorkTask(
        title=clip(title, TITLE_MAX),
        summary="",
        brief=brief,
        status="todo",
        source="agent",
        requester_bot_id=row.requester_bot_id,
        requester_name=row.requester_name,
        principal_user_id=row.principal_user_id,
        principal_pinned=row.principal_pinned,
        parent_id=row.id,
        root_id=row.root_id or row.id,
        depth=row.depth + 1,
        review_required=False,
        priority=row.priority,
    )


async def open_child(
    session: AsyncSession,
    question: WorkTask,
    child: WorkTask,
    bot: Bot,
    commits: dict[str, str],
    *,
    actor: Bot | None,
    by: str,
    parent: str,
) -> None:
    """记下这件是哪次合并的复测，叫它开工。"""
    from coreman.core.work_tasks import execute

    child.assignee_bot_id, child.start_mode = bot.id, "auto"
    session.add(child)
    await session.flush()
    add_event(
        session,
        child,
        kind="created",
        actor_type="bot" if actor is not None else "system",
        actor_id=str(actor.id) if actor is not None else None,
        human_text=f"{by}派给{bot.name}复测",
        detail={
            "brief": child.brief,
            "parent": parent,
            KEY: {"question": question.id, "commits": commits},
        },
    )
    await execute.start(
        session,
        child,
        bot=bot,
        trigger="subtask",
        triggered_by={"bot": by, "parent": parent},
        silent=True,
    )


async def reassign(
    session: AsyncSession,
    question: WorkTask,
    child: WorkTask,
    bot: Bot,
    me: Bot,
    *,
    parent: str,
) -> None:
    """调度员派的复测（`create_task` 带 verifies）：之前派的那一次不算数了。"""
    root = await delivery.root_of(session, question)
    if bot.id in await _makers(session, root, list((step_of(question.waiting_on) or {})["prs"])):
        raise Refused(f"「{bot.name}」写过这个 PR，不能自己复测：换一位评审或测试过它的员工")
    commits = _commits(question.waiting_on or {})
    child.brief = "\n".join([child.brief, "", *_merged(commits), "", HOW])
    await open_child(session, question, child, bot, commits, actor=me, by=me.name, parent=parent)


async def _makers(session: AsyncSession, root: WorkTask, prs: list[str]) -> set[uuid.UUID]:
    """交付过这几个 PR 的员工（评审、测试它的不算）。"""
    retests = select(WorkTaskEvent.work_task_id).where(
        WorkTaskEvent.kind == "created", WorkTaskEvent.agent_detail.has_key(KEY)
    )
    rows = await session.scalars(
        select(WorkTask).where(
            delivery.under(root),
            WorkTask.assignee_bot_id.is_not(None),
            WorkTask.id.not_in(retests),
        )
    )
    return {
        row.assignee_bot_id
        for row in rows
        if row.assignee_bot_id is not None
        and not checks(row.title)
        and any(merge_review.same_pr(url, pr) for url in _urls(row) for pr in prs)
    }


def _urls(row: WorkTask) -> set[str]:
    return {str(one.get("url") or "") for one in row.artifacts or []}


async def passed(session: AsyncSession, root: WorkTask, repo: str, sha: str) -> bool:
    """这个仓库的这次合并在上线前复测通过了没有。"""
    if not sha:
        return False
    rows = await session.scalars(
        select(WorkTaskEvent.agent_detail)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(
            delivery.under(root),
            WorkTaskEvent.kind == "ship",
            WorkTaskEvent.agent_detail[KEY]["passed"].as_boolean(),
        )
    )
    return any(row[KEY]["commits"].get(repo) == sha for row in rows)


async def cleared(session: AsyncSession, given: WorkTaskEvent) -> bool:
    """点的这次「合并并上线」（或沿用它再做的），合并后的复测通过了没有。"""
    again = select(WorkTaskEvent.work_task_id).where(
        WorkTaskEvent.kind == "ship", WorkTaskEvent.agent_detail["carried"].astext == str(given.id)
    )
    found = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            or_(
                WorkTaskEvent.work_task_id == given.work_task_id,
                WorkTaskEvent.work_task_id.in_(again),
            ),
            WorkTaskEvent.kind == "ship",
            WorkTaskEvent.agent_detail[KEY]["passed"].as_boolean(),
        )
        .limit(1)
    )
    return found is not None


async def _testers(
    session: AsyncSession, root: WorkTask, prs: list[str], reports: list[str]
) -> list[Bot]:
    """这件事里评审、测试过它的员工，最合适的在前：出过这份报告的，再是测过这几个 PR 的，再是别的
    评审、测试。牵头的和做这几个 PR 的不算；不能接协作的、代表人用不了的也不算。"""
    done = list(
        await session.scalars(
            select(WorkTask)
            .where(
                delivery.under(root),
                WorkTask.assignee_bot_id.is_not(None),
                WorkTask.status == "done",
            )
            .order_by(WorkTask.id.desc())
        )
    )

    def touches(row: WorkTask) -> bool:
        return any(merge_review.same_pr(url, pr) for url in _urls(row) for pr in prs) or any(
            pr in (row.brief or "") for pr in prs
        )

    made = await _makers(session, root, prs)
    ranked: dict[uuid.UUID | None, int] = {}
    for row in done:
        if _urls(row) & set(reports):
            rank = 0
        elif checks(row.title):
            rank = 1 if touches(row) else 2
        else:
            continue
        ranked[row.assignee_bot_id] = min(rank, ranked.get(row.assignee_bot_id, rank))
    out = []
    for bot_id in sorted(ranked, key=lambda one: ranked[one]):
        bot = await session.get(Bot, bot_id)
        if (
            bot is not None
            and bot.id not in made
            and bot.id != root.assignee_bot_id
            and bot.enabled
            and bot.platform == "feishu"
            and not is_assistant(bot)
            and bot.accept_bot_help
            and root.principal_user_id is not None
            and await allowed_to_use(session, bot, root.principal_user_id)
        ):
            out.append(bot)
    return out


async def _tell_lead(session: AsyncSession, row: WorkTask, why: str, *, again: bool) -> bool:
    """派不出去、或派的那位停下了（`again`）：叫牵头的员工安排。它正忙着、停着等人点卡或等额度，叫
    不了时返回 False，过一会儿再来。"""
    from coreman.core.work_tasks import execute, results

    # 前面没加锁读过它：锁住重读，人刚点了暂停、取消的以他为准。重读会丢掉没写回的改动，先写回。
    await session.flush()
    lead = await session.get(WorkTask, row.parent_id, with_for_update=True, populate_existing=True)
    if lead is None or lead.assignee_bot_id is None or lead.status not in WORK_TASK_OPEN:
        return True
    note = (
        f"{row.code}「{row.title}」已经合并、构建好了，上线前要有人在测试环境复测：{why}。"
        + ("停下是因为测试环境的问题的，先派人修好环境，再派复测。" if again else "")
        + f"用 create_task 派一位评审或测试过它的 AI 员工（不能是写这个 PR 的），"
        f"verifies 填 {row.code}，brief 写清测哪些用例；它提交通过后平台自动接着上线，"
        "不用再问人、不用派人去发。"
        f"{int(LIMIT.total_seconds() // 60)} 分钟内没有结论，平台不会上线、把结果交回你。"
    )
    if not (waits.closed_to_others(lead) or progress.is_paused(lead)):
        if results.on_hold(lead) or (
            not execute.busy_lead(lead)
            and (lead.status == "in_progress" or (lead.waiting_on or {}).get("kind") == "queue")
        ):
            return False
        bot = await session.get(Bot, lead.assignee_bot_id)
        try:
            async with session.begin_nested():
                assert bot is not None
                await execute.start(
                    session,
                    lead,
                    bot=bot,
                    trigger=TRIGGER,
                    triggered_by={"child": row.code},
                    note=note,
                    silent=lead.requester_bot_id is not None or progress.group_root(lead),
                    wake=True,
                )
            return True
        except WorkTaskError as exc:
            log.info("work_task_retest_lead_not_woken", code=lead.code, reason=exc.message)
    add_event(
        session,
        lead,
        kind="comment",
        actor_type="system",
        actor_id=None,
        human_text=f"{row.code} 上线前要安排测试环境复测",
        detail={"text": note, "child": row.code},
    )
    return True


# ---- 员工这边：派复测、提交结论 --------------------------------------------------------------


async def question_for(session: AsyncSession, lead: WorkTask, code: str) -> WorkTask:
    """`create_task` 的 verifies：这件事下面、平台正停在等复测的那件合并问题。"""
    row: WorkTask | None = await session.scalar(
        select(WorkTask).where(WorkTask.code == code, WorkTask.parent_id == lead.id)
    )
    if row is None or not progress.shipping(row) or not _ready(row):
        raise Refused(
            f"{code} 现在不在等复测：verifies 只在平台叫你安排复测时用，别的测试照常派、不填它"
        )
    return row


def _ready(row: WorkTask) -> bool:
    return step_of(row.waiting_on) is not None and bool(_commits(row.waiting_on or {}))


async def assigned(session: AsyncSession, row: WorkTask) -> bool:
    """这件任务是不是平台派的（或调度员带 verifies 派的）复测。"""
    found = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.work_task_id == row.id,
            WorkTaskEvent.kind == "created",
            WorkTaskEvent.agent_detail.has_key(KEY),
        )
        .limit(1)
    )
    return found is not None


async def owes_verdict(session: AsyncSession, row: WorkTask) -> bool:
    """复测还作数、却还没提交结论：不能就这样交付。"""
    try:
        await _open(session, row)
    except Refused:
        return False
    return True


async def _open(session: AsyncSession, row: WorkTask) -> Assigned:
    """这件任务现在能不能提交结论；不能的抛 Refused。"""
    if not await assigned(session, row):
        raise Refused("只有平台派的复测能提交结论：普通的评审、测试照常用 submit_result 交付")
    question = await session.get(WorkTask, row.parent_id, populate_existing=True)
    if question is None or not progress.shipping(question) or not _ready(question):
        raise Refused("这次复测已经不作数了（平台没在等它）：不用再测，直接用 submit_result 交付")
    given = await _latest(session, question.id, _commits(question.waiting_on or {}))
    if given is None or given.child.id != row.id:
        raise Refused("这次复测已经另派了别人，结论以他的为准：直接用 submit_result 交付")
    if await verdict(session, row) is not None:
        raise Refused("结论已经提交过，只认第一次的：直接用 submit_result 交付")
    # 派出去以后又被改派的（任务页上能改）：换成写它的人，结论也不算。
    prs = [str(url) for url in (step_of(question.waiting_on) or {}).get("prs") or []]
    if row.assignee_bot_id in await _makers(session, await delivery.root_of(session, row), prs):
        raise Refused("你写过这个 PR，不能自己复测：用 report_stuck 说明，请调度员另派一位")
    return given


async def submit(
    session: AsyncSession, row: WorkTask, me: Bot, passed: bool, evidence: str
) -> dict[str, Any]:
    """记下复测结论，绑着这次合并的提交；平台看到后接着上线，或停下交回。"""
    given = await _open(session, row)
    add_event(
        session,
        row,
        kind=VERDICT,
        actor_type="bot",
        actor_id=str(me.id),
        human_text=f"复测{'通过' if passed else '没通过'}：{evidence}",
        detail={"passed": passed, "evidence": evidence, "commits": given.commits},
    )
    return {
        "ok": True,
        "next": "结论记下了，"
        + ("平台接着上线" if passed else "平台不会上线，交回调度员安排修")
        + "：再用 submit_result 交付（output 写测了哪些用例、各自的结果），结束这一轮",
    }
