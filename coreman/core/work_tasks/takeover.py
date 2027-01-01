"""本地开发的三个动作：接手（`take`）、这一轮改好了（`ready`）、交回 AI 员工（`give_back`），
和按任务编号自动关联他开的 PR（`link`；没写编号的见 `guess`）。

webhook 报的是事实（开了 PR、合并了、部署到哪），接手和改好了只有他自己知道，由命令行说。
接手后平台停掉正在改这件事代码的子任务，收回还没点的合并卡、发布卡；别的子任务照旧，由牵头的员工看
要不要停。部署成功了他还没说改好的，私聊问一次（见 `tick`）。状态见 `local_dev`。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.chat.dispatch import is_lead
from coreman.core.db.models import WORK_TASK_OPEN, User, WorkTask
from coreman.core.work_tasks import (
    cards,
    cascade,
    delivery,
    github_hooks,
    local_dev,
    merge_ready,
    merge_review,
    one_by_one,
    pr_news,
    pr_watch,
    progress,
    service,
    stop,
    waits,
)
from coreman.core.work_tasks.service import (
    ZONE,
    WorkTaskError,
    add_event,
    clip,
    human_event,
    name_of,
    now,
)

NOTE_MAX = 4000
PRS_MAX = 10
# 部署成功这么久了还没说改好，问他一次；只在白天问。
ASK_AFTER = timedelta(hours=2)
ASK_HOURS = range(10, 20)


def _check(row: WorkTask, user: User) -> None:
    if row.parent_id is not None or row.origin_ref:
        raise WorkTaskError(409, f"{row.code} 是一件事里的一步：请对整件事操作")
    if not service.may_push(row, row, user):
        raise WorkTaskError(403, "只有能管这件事的人，或它的需求、技术负责人能这样做")


def _pushing(row: WorkTask) -> bool:
    """牵头的员工在推进、叫得动：交付了在等验收、还没开工的不算。"""
    return row.status in ("in_progress", "waiting")


async def _developing(session: AsyncSession, root: WorkTask) -> list[WorkTask]:
    """正在改这件事代码的子任务（开过这件事的 PR、还没合并的），和还没点的合并卡、发布卡。"""
    found: dict[int, WorkTask] = {}
    for entry in delivery.open_prs(root).values():
        child = await pr_news.maker(session, root, str(entry["url"]))
        if child is not None:
            found[child.id] = child
    for child in await cascade.open_descendants(session, root):
        ask = child.ask or {}
        if (ask.get("merge") or ask.get("release")) and not progress.shipping(child):
            found[child.id] = child
    return list(found.values())


async def take(session: AsyncSession, row: WorkTask, user: User, base_url: str) -> None:
    """他在本地做这件事的开发。调用方先停回合的锁、再由下往上锁任务（见 stop、handover）。"""
    _check(row, user)
    if row.status not in WORK_TASK_OPEN:
        raise WorkTaskError(409, "任务已结束，先重开再操作")
    if row.assignee_bot_id is None:
        raise WorkTaskError(
            409,
            f"{row.code} 现在不是 AI 员工在做，不用接手：直接改，PR 标题写上 {row.code} 会自动关联",
        )
    if not is_lead(row):
        raise WorkTaskError(
            409,
            f"{row.code} 是 AI 员工直接在做的，没有人牵头：要自己做，用"
            f" coreman tasks assign {row.code} <你的登录名> --mode whole 把整件事转给自己",
        )
    if progress.is_paused(row):
        raise WorkTaskError(409, f"{row.code} 暂停着：先点「继续推进」再接手")
    if not _pushing(row):
        raise WorkTaskError(409, f"{row.code} 还没开工或已经交付在等验收，现在不能接手开发")
    held = local_dev.of(row)
    if held and held["user_id"] != str(user.id):
        raise WorkTaskError(409, f"{row.code} 已经由{held['name']}在本地开发，先和他说一声")
    if held and held["state"] == local_dev.WORKING:
        return  # 重复接手
    # 平台正在合并、已经触发发布的停不下来：等它做完再接手。
    await stop.refuse_shipping_below(session, row)
    found = await _developing(session, row)
    done = await cascade.close_descendants(
        session,
        row,
        actor_type="human",
        actor_id=str(user.id),
        base_url=base_url,
        because=f"{name_of(user)}接手在本地开发 {row.code}",
        only=found,
    )
    waits.drop(row, codes=done.closed)
    await merge_ready.forget_all(session, row)
    if row.waiting_on is None and row.status == "waiting":
        row.status = "in_progress"  # 等的都停了
    local_dev.put(
        row,
        {
            "user_id": str(user.id),
            "name": name_of(user),
            "at": now().isoformat(),
            "state": local_dev.WORKING,
        },
    )
    human_event(
        session,
        row,
        user,
        "local_take",
        f"{name_of(user)}接手在本地开发，验收、复测和答复仍由 AI 员工推进",
        {"stopped": done.closed},
    )
    left = [
        f"{c.code} {c.title}"
        for c in await cascade.open_descendants(session, row)
        if c.assignee_bot_id is not None
    ]
    note = f"{name_of(user)}接手在本地做这件事的开发了。"
    if done.closed:
        note += f"平台已经停掉：{'、'.join(done.closed)}。"
    if left:
        note += (
            f"还没结束的子任务：{'；'.join(left)}。其中还会改代码的现在用 cancel_task 停掉，"
            "查资料、核对、测试的照旧。"
        )
    github_hooks._queue(row, now(), note + "在群里简短说一声由他在本地开发。", said=local_dev.KEY)


def _mine(row: WorkTask, user: User) -> dict[str, Any]:
    held = local_dev.of(row)
    if not held:
        raise WorkTaskError(409, f"{row.code} 没有人在本地开发：先用 coreman tasks take {row.code}")
    if held["user_id"] != str(user.id) and not service.can_manage(row, user):
        raise WorkTaskError(403, f"{row.code} 由{held['name']}在本地开发")
    return held


def pr_urls(raw: list[str]) -> list[str]:
    """他报的 PR 链接，去掉重复的；有不是 PR 链接的就退回。"""
    for url in raw:
        if not merge_review.pr_key(url):
            raise WorkTaskError(422, f"{clip(url, 100)} 不是 GitHub PR 链接")
    return list({merge_review.pr_key(url): url for url in raw}.values())


async def ready(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    text: str,
    prs: list[tuple[str, merge_review.PullRequest | None]],
) -> None:
    """这一轮改好了：叫牵头的员工安排复测、验收。`prs`：没写编号、没能自动关联的 PR，和读到的
    样子（读不到是 None，合没合并之后由平台核对）。"""
    _check(row, user)
    held = _mine(row, user)
    if not _pushing(row):
        raise WorkTaskError(409, f"{row.code} 现在没有在推进，没法安排测试：先重开或叫它开工")
    for url, pr in prs:
        if merge_review.pr_key(url) not in _known(row):
            _open(session, row, url, user, pr.head if pr else "", "他说改好了时报的")
        if pr is not None:
            delivery.set_branch(row, url, pr.branch)
            seen = {
                "merged": pr.merged,
                "state": pr.state,
                "merge_commit_sha": pr.merge_commit,
                "merged_at": pr.merged_at,
                "merged_by": pr.merged_by,
            }
            await pr_watch.apply(session, row, seen, url)
    at = now().isoformat()
    local_dev.put(row, {**held, "at": at, "state": local_dev.READY})
    text = text.strip()
    said = f"：{text}" if text else ""
    human_event(
        session,
        row,
        user,
        "local_ready",
        clip(f"{name_of(user)}说本地这一轮改好了{said}", 200),
        {"text": text, "prs": [url for url, _ in prs]},
    )
    github_hooks._queue(
        row,
        now(),
        f"{name_of(user)}说本地这一轮改好了{said}\n\n{_facts(row)}"
        "先核对要测的环境上已经有这些改动，再安排复测、请需求负责人验收；"
        "已经测过、验过又没变的不重复做。",
        said=local_dev.KEY,
    )


async def give_back(session: AsyncSession, row: WorkTask, user: User, text: str) -> None:
    """交回 AI 员工接着做。"""
    _check(row, user)
    _mine(row, user)
    local_dev.put(row, None)
    text = text.strip()
    said = f"：{text}" if text else ""
    human_event(
        session,
        row,
        user,
        "local_return",
        clip(f"{name_of(user)}把开发交回 AI 员工{said}", 200),
        {"text": text},
    )
    github_hooks._queue(
        row,
        now(),
        f"{name_of(user)}不在本地做了，开发交回你安排{said}\n\n{_facts(row)}"
        "本地开发的限制到此为止：剩下的照常派员工做，没合并的 PR 在原来的分支上接着改。",
        said=local_dev.KEY,
    )


def _facts(row: WorkTask) -> str:
    """平台看到的 PR 和部署，写给牵头的员工。"""
    lines = [f"- 没合并：{entry['url']}" for entry in delivery.open_prs(row).values()]
    data = row.delivery or {}
    for repo, merge in (data.get("merges") or {}).items():
        envs = dict.fromkeys(
            str(one.get("env"))
            for one in data.get("deployments") or []
            if delivery.deployed(row, repo, str(one.get("env")), str(merge.get("sha") or ""))
        )
        where = f"，已部署到 {'、'.join(envs)}" if envs else "，还没看到部署"
        lines.append(f"- 已合并：{merge.get('pr_url') or repo}{where}")
    if not lines:
        return "平台还没看到这件事的 PR：先问他改在哪。\n"
    return "平台看到的（每个仓库只列最后合并的一个）：\n" + "\n".join(lines) + "\n"


# ---- PR 自动关联 ------------------------------------------------------------------------------


def _known(root: WorkTask) -> set[str]:
    return {
        merge_review.pr_key(str(entry.get("url") or ""))
        for entry in (root.delivery or {}).get("history") or []
        if entry.get("stage") == "pr_open"
    }


def _open(session: AsyncSession, root: WorkTask, url: str, user: User, head: str, how: str) -> None:
    """记「已开 PR」，和员工用 record_stage 记的一样，之后的合并、部署都跟得上。"""
    at = now().isoformat()
    entry = {"stage": "pr_open", "at": at, "by": "平台", "url": url, "author": name_of(user)}
    delivery.set_closed(root, url, False)
    data = dict(root.delivery or {})
    data["stage"], data["pr_url"] = "pr_open", url
    data["history"] = [*(data.get("history") or []), entry]
    data["head_sha"], data["head_at"] = head, at
    root.delivery = data
    number = merge_review.pr_key(url).rpartition("#")[2]
    add_event(
        session,
        root,
        kind="stage",
        actor_type="system",
        actor_id=None,
        human_text=f"阶段：已开 PR（{name_of(user)}的 #{number}，{how}）",
        detail=entry,
    )


async def _ai_at_work(session: AsyncSession, root: WorkTask) -> bool:
    """有 AI 员工可能正在改代码：它用的也许就是这个人的 GitHub 账号，开的 PR 由它自己登记。"""
    found = await session.scalar(
        select(WorkTask.id)
        .where(
            WorkTask.root_id == root.id,
            WorkTask.id != root.id,
            WorkTask.assignee_bot_id.is_not(None),
            WorkTask.status.in_(("in_progress", "waiting")),
        )
        .limit(1)
    )
    return found is not None or (not is_lead(root) and root.assignee_bot_id is not None)


def held_by(user_id: uuid.UUID) -> tuple[ColumnElement[bool], ...]:
    """他接到本地做、还没结束的事。"""
    return (
        WorkTask.parent_id.is_(None),
        WorkTask.status.in_(WORK_TASK_OPEN),
        WorkTask.delivery[local_dev.KEY]["user_id"].astext == str(user_id),
    )


async def _about(session: AsyncSession, root: WorkTask, repo: str) -> bool:
    """这件事是不是在这个仓库里做：有它的 PR，或者任务、子任务的说明里写了这个仓库。"""
    if any(key.startswith(f"{repo}#") for key in _known(root)):
        return True
    rows = await session.execute(
        select(WorkTask.title, WorkTask.summary, WorkTask.brief).where(WorkTask.root_id == root.id)
    )
    name = re.compile(rf"(?<![\w.-]){re.escape(repo.partition('/')[2])}(?![\w-])", re.IGNORECASE)
    return any(name.search(text or "") for row in rows for text in row)


async def guess(session: AsyncSession, author: str, url: str) -> list[str]:
    """刚开的 PR 没写编号：作者手上正好只接着一件事、也是这个仓库的，就是那件的编号；拿不准的
    不猜，返回空。"""
    user = await github_hooks._user_for(session, author)
    repo = merge_review.pr_key(url).partition("#")[0]
    if user is None or not repo:
        return []
    rows = list(await session.scalars(select(WorkTask).where(*held_by(user.id))))
    doing = [row for row in rows if local_dev.working(row)]
    if len(doing) != 1 or not await _about(session, doing[0], repo):
        return []
    return [str(doing[0].code)]


async def link(
    session: AsyncSession,
    codes: list[str],
    author: str,
    url: str,
    head: str,
    *,
    branch: str = "",
    merged: bool,
    how: str = "标题或分支写了任务编号",
) -> list[WorkTask]:
    """PR 的标题或分支名写了任务编号（子任务的算它所属的那件）：关联到这些还没结束的事上，返回新
    关联的。作者要能对应到平台成员，而且本来就能推进那件事。

    没人在本地开发、又有 AI 员工在做的，刚开的 PR 先不关联（见 `_ai_at_work`）；合并了还没人登记
    的照样关联。"""
    user = await github_hooks._user_for(session, author) if codes else None
    if user is None:
        return []
    tops = select(WorkTask.root_id).where(WorkTask.code.in_(codes))
    ids = list(
        await session.scalars(
            select(WorkTask.id)
            .where(
                WorkTask.id.in_(tops),
                WorkTask.parent_id.is_(None),
                WorkTask.origin_ref.is_(None),
                WorkTask.status.in_(WORK_TASK_OPEN),
            )
            .order_by(WorkTask.id)
        )
    )
    linked = []
    for root_id in ids:
        root = await session.get(WorkTask, root_id)
        if root is None or not await github_hooks._lock_open(session, root):
            continue
        ours = root.goal_kind == "development" or root.assignee_user_id is not None
        if (
            not ours
            or not service.may_push(root, root, user)
            or merge_review.pr_key(url) in _known(root)
            or (
                not merged
                and local_dev.holder(root) != user.id
                and await _ai_at_work(session, root)
            )
        ):
            continue
        _open(session, root, url, user, head, how)
        delivery.set_branch(root, url, branch)
        if not merged:
            github_hooks._queue(
                root,
                now(),
                f"{name_of(user)}的 PR {url} 已经关联到这件事（{how}），平台记了「已开 PR」。",
                quiet=True,
            )
        linked.append(root)
    return linked


# ---- 告诉他 -----------------------------------------------------------------------------------


async def tell(session: AsyncSession, root: WorkTask, said: str, key: str, base_url: str) -> bool:
    """私聊告诉在本地开发的人；同一个 `key` 只说一次。返回发了没有。"""
    user_id = local_dev.holder(root)
    if not base_url or user_id is None:
        return False
    bot = await cards.sender(session, root, to=user_id)
    pid = await feishu_user_id(session, user_id)
    if bot is None or not pid:
        return False
    made = await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task:{root.id}:local:{key}",
        target={"user_id": pid},
        payload={"card": cards.result_card(root, said, base_url)},
    )
    return made is not None


def _deployed_at(root: WorkTask) -> datetime | None:
    """接手之后最近一次部署成功的时间。"""
    since = str(local_dev.of(root).get("at") or "")
    times = [
        str(one.get("at") or "")
        for one in (root.delivery or {}).get("deployments") or []
        if one.get("conclusion") == "success" and str(one.get("at") or "") > since
    ]
    return datetime.fromisoformat(max(times)) if times else None


def _due(root: WorkTask, at: datetime) -> bool:
    if not local_dev.working(root) or local_dev.of(root).get("asked") or not _pushing(root):
        return False
    seen = _deployed_at(root)
    return seen is not None and at - seen >= ASK_AFTER


async def tick(session: AsyncSession, at: datetime, base_url: str) -> int:
    """部署了却没说改好的，问一次。返回问了几个。"""
    if at.astimezone(ZONE).hour not in ASK_HOURS:
        return 0
    held = (WorkTask.status.in_(WORK_TASK_OPEN), WorkTask.delivery.has_key(local_dev.KEY))
    rows = await session.scalars(
        select(WorkTask)
        .where(*held)
        .order_by(WorkTask.id)
        .execution_options(populate_existing=True)
    )
    ids = [row.id for row in rows if _due(row, at)]
    await session.commit()

    async def one(row_id: int) -> int:
        row = await one_by_one.lock(session, row_id, *held)
        if row is None or not _due(row, at):
            return 0
        mine = local_dev.of(row)
        said = (
            "你在本地开发的这件事已经部署了，还没说改好。改好了就在任务页点「改好了」，"
            f"或运行 coreman tasks ready {row.code}，AI 员工会接着安排复测和验收；"
            "还在改就不用管，不会再问。"
        )
        sent = await tell(session, row, said, f"ask:{mine['at']}", base_url)
        local_dev.put(row, {**mine, "asked": True})
        return int(sent)

    return await one_by_one.each(session, ids, "local_dev", one)
