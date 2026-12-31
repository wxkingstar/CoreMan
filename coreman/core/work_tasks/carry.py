"""重新问合并、发布时，没有要他再看的变化就沿用上次的同意：不发卡，平台直接接着做。

合并、发布没做成（冲突、检查没过、测试环境还没发完）处理好以后，调度员照常重新问；以前每次都要
放行人再点一次，他看到的和上次一样。现在平台先找他上次的同意，下面几条都满足就沿用：

- 三天内最近一次对它的答复是同意，那张卡后来也没有被取消；他也没有在发布服务那边拒绝、
  或者一直不去确认，上次发布也不是「不知道发没发出去」（见 `ship.void`）；之后也没有为它发过
  新卡、没人点就收掉（他打字说了先不合、先不发，调度员记成完成或取消的，见 `ship.withdrawn`）。
- 合并：同一个 PR，他同意之后只同步了主干、在冲突的文件里解决了冲突、改了测试和文档（见
  `merge_review.delta` 的 people；轻量通道看 diff 变没变）。出现新文件、没有冲突的文件变了的重新
  发卡，写明变了哪几个（`changed`）；解决冲突改了哪几个写进结果。评审报告、需求方验收照常要管到
  当前提交。上次选了「只合并」的，沿用时也只合并：几个 PR 里已经合并了的那几个，没有别的要他点。
  发卡之前他就在 GitHub 上批准了、没在卡上点过的（`exact`）不沿用：他只在 GitHub 上同意过，也只会
  在那里收回，每次都由 early_approval 重新核对。
- 发布：同一个仓库、同一个环境，要发的是同一个版本（没指定版本的，是同一次合并），也不会变成回滚；
  一起上线的改动多出来的，和触发发布之前同一条规则：发到最后一个环境、又有不能不问就上线的，重新
  发卡（见 `ship_scope`），表结构改动、没过的主干构建也得他在卡上看过；他同意之后那里也没有换成
  别的版本（发上去以后又退回了旧版的，再发要他看过）。
  各个环境各算各的：同意发 sand 不能用来发 prod。
- 一张卡上有几项的，每项都要满足上面的，而且是他同一次同意的（上次那张卡上还有别的不要紧）。
- 他现在还在职、还能放行，平台能替他做；同一次同意最多沿用 `CARRY_MAX` 次，再做不成就请他看看。
- 合并：他同意之后没有人在这个 PR 上说过话、要求修改，他也没有收回批准（见
  `early_approval.doubted`）；涉及钱、有表结构改动的，上次得是在卡上点的。

发到第一个环境（后面还有别的环境的）不用另外同意：合并时同意过、不涉及钱和表结构的，合并完直接发
（见 `_straight`）。发正式环境每次都要他在卡上点。

他在群里说过先不合、先不发的平台看不出来：调度员带 `recheck` 照常发卡。
"""

from __future__ import annotations

import copy
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import delivery, gate, merge_review, retest, ship, ship_scope
from coreman.core.work_tasks.service import add_event, name_of, now

CARRY_MAX = 3
KEEP = timedelta(days=3)


@dataclass(frozen=True)
class Given:
    """他上次的同意：谁、在哪张卡上（问题的编号）、选的哪一项、当时卡上的内容。"""

    event_id: int
    code: str
    user: User
    option: str
    card: dict[str, Any]
    # 在合并卡上一起同意发布的：那张合并卡上这个仓库的 PR。
    pr_urls: list[str]
    # 从那以后有什么变化，写进经过。
    since: str = ""
    # 那次是在哪张卡上、什么时候、从哪里点的（见 `ship.queue`）。
    agreed: dict[str, str] = field(default_factory=dict)
    # 合并后直接发第一个环境的：哪几个仓库的哪次合并，每次合并只这样发一回。
    straight: list[str] = field(default_factory=list)

    @property
    def basis(self) -> str:
        """凭什么不用再点。"""
        how = f"在 {self.code} 上同意过" if self.code else "在 GitHub 上合并的"
        return f"{how}，{self.since}"


async def find(
    session: AsyncSession, root: WorkTask, ask: dict[str, Any]
) -> tuple[Given | None, dict[str, Any]]:
    """这张合并卡、发布卡要问的，他上次同意过、现在还算数的那一次；没有就照常发卡。

    第二项是写进问题里的卡片内容：沿用的，写上他那次看过的发布范围（`seen`）；沿用不了的，写上
    他同意之后变了什么（`changed`）。
    """
    action = "merge" if ask.get("merge") else "release"
    cards = copy.deepcopy(merge_review.each(ask[action]))
    given = await _carried(session, root, ask, action, cards)
    if given is None and action == "release":
        given = await _straight(session, root, ask, cards)
    for card in cards:
        card.pop("no_money", None)
    if given is None:
        # 重新发卡：他看的是这张卡上列的，不再按上一次看过的比。
        for card in cards:
            (card.get("release") or card).pop("seen", None)
            if action == "release":
                # 也不沿用「复测通过后再上」：新卡上写的是点同意就直接上线。
                for key in ("verify", "verify_prs"):
                    card.pop(key, None)
    return given, {action: merge_review.together(cards)}


async def _carried(
    session: AsyncSession,
    root: WorkTask,
    ask: dict[str, Any],
    action: str,
    cards: list[dict[str, Any]],
) -> Given | None:
    found = [await _agreed(session, root, card) for card in cards]
    given = found[0]
    if given is None or any(one is None or one.event_id != given.event_id for one in found):
        return None
    changes = [
        (f"{name} " if len(cards) > 1 else "") + (one.since if one else "")
        for one, name in zip(found, merge_review.names(cards), strict=True)
    ]
    user = given.user
    if user.status != "active" or not ship.permitted(root, ask, user.id):
        return None
    if not await ship.able(session, ask, action, user):
        return None
    if await ship.unready(session, root, user.id, ask):
        return None
    used = await session.scalar(
        select(func.count())
        .select_from(WorkTaskEvent)
        .where(
            WorkTaskEvent.kind == "ship",
            WorkTaskEvent.agent_detail["carried"].astext == str(given.event_id),
        )
    )
    if int(used or 0) >= CARRY_MAX:
        return None
    return replace(given, since="，".join(changes))


async def _straight(
    session: AsyncSession, root: WorkTask, ask: dict[str, Any], cards: list[dict[str, Any]]
) -> Given | None:
    """问的是合并后发到第一个环境（后面还有别的环境）：合并的人同意过合并，这次又不涉及钱和表结构、
    不是回滚、主干构建也过了，就直接发，算他的。说不清的、他选过「先不发布」的，照常问。"""
    if root.goal_kind != "development":
        return None
    found: list[Given] = []
    for card in cards:
        given = await _merged_by_him(session, root, card)
        if given is None or (found and found[0].user.id != given.user.id):
            return None
        found.append(given)
    user = found[0].user
    if user.status != "active" or not ship.permitted(root, ask, user.id):
        return None
    if not await ship.able(session, ask, "release", user):
        return None
    marks = [mark for given in found for mark in given.straight]
    envs = "、".join(dict.fromkeys(str(card["env"]) for card in cards))
    return replace(found[0], straight=marks, since=f"不涉及钱和表结构，合并后直接发到 {envs}")


async def _merged_by_him(
    session: AsyncSession, root: WorkTask, card: dict[str, Any]
) -> Given | None:
    repo, env = gate.normalize(str(card["repo_url"])), str(card["env"])
    plan, sha = card.get("plan"), str(card.get("merge_sha") or "")
    schema = card.get("schema") or {"unknown": True}
    if (
        not (sha and card.get("workflow") and card.get("next_env"))
        or any(card.get(key) for key in ("before", "tag", "evidence", "broken"))
        or "replaces" in card
        or schema.get("prs")
        or schema.get("unknown")
        or ship.rolls_back(plan)
        or ship.stopped(root, card)
    ):
        return None

    def same(old: dict[str, Any]) -> bool:
        return gate.normalize(str(old.get("repo_url") or "")) == repo and old.get("env") == env

    mark = f"{repo}@{sha}"
    if await _asked_before(session, root, same) or await _went_straight(session, mark):
        return None
    last = delivery.last_merged(root, repo)
    prs = shipped(root, repo, [last], plan)
    given: Given | None = None
    for url in (str(pr["pr_url"]) for pr in prs):
        old = await approved_merge(session, root, url)
        if old is not None:
            # 他看着「合并并发布」选了只合并的；在 GitHub 上批准的没见过这个选项，不算。
            held_back = old.card.get("release") and old.option != merge_review.SHIP_KEY
            if old.card.get("held") or (held_back and not old.card.get("exact")):
                return None
        elif not card.get("no_money"):
            return None  # 没在合并卡上问过，也没说清涉不涉及钱
        from coreman.core.work_tasks import early_approval  # 它引用本模块

        if await early_approval.money_before(session, root, url):
            return None
        if merge_review.same_pr(url, last):
            given = old or await _merged_on_github(session, url)
    if given is None or await _doubted(session, root, given, prs):
        return None
    return replace(given, straight=[mark])


async def _merged_on_github(session: AsyncSession, url: str) -> Given | None:
    """没在卡上问过、有人自己在 GitHub 上合并的：是谁合的。"""
    from coreman.core.work_tasks import github_hooks  # 它引用本模块

    pr = await merge_review.read(url)
    user = await github_hooks._user_for(session, pr.merged_by) if pr and pr.merged else None
    if pr is None or user is None or not pr.merged_at:
        return None
    clicked = {"code": "", "at": pr.merged_at, "channel": "github"}
    return Given(0, "", user, merge_review.APPROVE["key"], {}, [url], agreed=clicked)


async def _asked_before(
    session: AsyncSession, root: WorkTask, same: Callable[[dict[str, Any]], bool]
) -> bool:
    """这个仓库发到这个环境单独问过、答过了，或那张卡没人点就收掉了：之后都照常问。"""
    details = await session.scalars(
        select(WorkTaskEvent.agent_detail)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(
            delivery.under(root),
            WorkTaskEvent.kind == "answer",
            WorkTaskEvent.agent_detail.has_key("release"),
        )
    )
    if any(same(card) for detail in details for _, card, _ in ship.answered(detail)):
        return True
    return await ship.unclicked(session, root, "release", same)


async def _went_straight(session: AsyncSession, mark: str) -> bool:
    found = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.kind == "ship",
            WorkTaskEvent.agent_detail["straight"].contains([mark]),
        )
        .limit(1)
    )
    return found is not None


async def _agreed(session: AsyncSession, root: WorkTask, card: dict[str, Any]) -> Given | None:
    """他最近一次对这个仓库的同意，写明从那以后有什么变化；没有、或有要他再看的变化返回 None。"""
    merging = (
        await _last(
            session,
            root,
            "merge",
            lambda old: merge_review.same_pr(str(old.get("pr_url") or ""), str(card["pr_url"])),
        )
        if card.get("pr_url")
        else None
    )
    if card.get("pr_url") and not card.get("merged"):
        given = merging
        since = await _same_change(session, root, merging, card) if merging else ""
        if since and merging and await _doubted(session, root, merging, [merging.card]):
            return None
    elif merging is not None and merging.option == merge_review.APPROVE["key"]:
        given, since = merging, "已经合并"
    else:
        # 发布卡；合并卡上已经合并、只差发布的也是问发布。
        release = card.get("release") or card
        repo = gate.normalize(str(release["repo_url"]))
        given = await _last(
            session,
            root,
            "release",
            lambda old: (
                gate.normalize(str(old.get("repo_url") or "")) == repo
                and old.get("env") == release["env"]
            ),
            built=not release.get("broken"),
        )
        same = (
            given is not None
            and await _same_release(session, root, repo, given, release)
            and not _replaced(root, repo, given, release)
        )
        since = "要发的版本没变" if same else ""
        if since and given is not None:
            prs = shipped(root, repo, given.pr_urls, release.get("plan"))
            if await _doubted(session, root, given, prs):
                return None  # 合并之后有人在 PR 上说过话，可能是「先别上线」
    return replace(given, since=since) if given is not None and since else None


async def _last(
    session: AsyncSession,
    root: WorkTask,
    action: str,
    same: Callable[[dict[str, Any]], bool],
    keep: timedelta | None = KEEP,
    *,
    built: bool = False,
) -> Given | None:
    """最近一次对它的答复；那次没同意、已经太久（`keep`，None 是不看多久）、那张卡后来取消了、
    他后来在发布服务那边拒绝了、或之后为它发的卡没人点就收掉了，就是 None。"""
    rows = await session.execute(
        select(WorkTaskEvent, WorkTask.code, WorkTask.status)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(
            delivery.under(root),
            WorkTaskEvent.kind == "answer",
            or_(
                WorkTaskEvent.agent_detail.has_key("merge"),
                WorkTaskEvent.agent_detail.has_key("release"),
            ),
        )
        .order_by(WorkTaskEvent.id.desc())
    )
    for event, code, status in rows:
        detail = event.agent_detail
        for did, card, agreed in ship.answered(detail):
            if did != action or not same(card):
                continue
            if not agreed or status == "cancelled":
                return None
            if keep is not None and now() - event.created_at > keep:
                return None
            if await ship.void(session, event, built=built):
                return None
            if await ship.withdrawn(session, root, event, action, same):
                return None
            user = await session.get(User, uuid.UUID(str(event.actor_id)))
            if user is None:
                return None
            clicked = {
                "code": code,
                "at": event.created_at.isoformat(),
                "channel": str(detail.get("channel") or ""),
            }
            return Given(
                event.id,
                code,
                user,
                str(detail["chosen"]),
                card,
                merged_by(detail, card),
                agreed=clicked,
            )
    return None


async def approved_merge(session: AsyncSession, root: WorkTask, pr_url: str) -> Given | None:
    """这个 PR 最近一次在合并卡上的答复是同意：谁点的、卡上的内容。"""
    return await _last(
        session,
        root,
        "merge",
        lambda old: merge_review.same_pr(str(old.get("pr_url") or ""), pr_url),
        keep=None,
    )


async def approved_release(
    session: AsyncSession, root: WorkTask, repo: str, env: str
) -> Given | None:
    """这个仓库（`<组织>/<仓库>`）发到这个环境，最近一次在发布卡（或选了合并并上线的合并卡）上的
    答复是同意，而且同意的就是最后这次合并；之后又合并了别的 PR 的不算。"""
    given = await _last(
        session,
        root,
        "release",
        lambda old: (
            gate.normalize(str(old.get("repo_url") or "")) == repo and old.get("env") == env
        ),
        keep=None,
    )
    if given is None:
        return None
    card = given.card
    if card.get("tag") or card.get("before"):
        # 指定了版本、发前一个环境验过的版本：之后又合并的本来就不在这次里。
        return given
    merged = ((root.delivery or {}).get("merges") or {}).get(repo) or {}
    if given.pr_urls:
        last = str(merged.get("pr_url") or "")
        same = not last or any(merge_review.same_pr(url, last) for url in given.pr_urls)
    else:
        seen, sha = str(card.get("merge_sha") or ""), delivery.merge_sha(root, repo)
        same = not seen or not sha or seen == sha
    return given if same else None


async def release_envs(session: AsyncSession, root: WorkTask, repo: str) -> list[str]:
    """这件事里用发布卡（或合并并上线）问过发这个仓库的哪些环境，最近问的在前。"""
    rows = await session.scalars(
        select(WorkTaskEvent)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(delivery.under(root), WorkTaskEvent.kind == "answer")
        .order_by(WorkTaskEvent.id.desc())
    )
    envs = [
        str(card.get("env") or "")
        for event in rows
        for action, card, _ in ship.answered(event.agent_detail or {})
        if action == "release" and gate.normalize(str(card.get("repo_url") or "")) == repo
    ]
    return list(dict.fromkeys(env for env in envs if env))


def merged_by(detail: dict[str, Any], release: dict[str, Any]) -> list[str]:
    """在合并卡上一起同意发布的：那张卡上这个仓库的 PR；不是合并卡返回空。"""
    repo = gate.normalize(str(release.get("repo_url") or ""))
    urls = [str(card.get("pr_url") or "") for card in merge_review.each(detail.get("merge") or {})]
    return [url for url in urls if repo and gate.normalize(url) == repo]


async def _same_change(
    session: AsyncSession, root: WorkTask, given: Given, card: dict[str, Any]
) -> str:
    """他同意之后这个 PR 没有要他再看的变化：返回写进经过的一句；有、或看不出来返回空。变了哪些
    文件写在卡上（`changed`）。"""
    old = given.card
    if bool(old.get("light")) != bool(card.get("light")):
        return ""
    if old.get("into") != card.get("into"):
        return ""  # 改了目标分支
    if card.get("money") and not old.get("money"):
        return ""  # 现在说涉及钱、价格，他上次在卡上没看到
    # 一起同意发布的，合并后要发的还得是那个环境；这次改成只合并、发布另外问的，比他同意的少。
    release, was = card.get("release") or {}, old.get("release") or {}
    if was.get("env") != release.get("env") and not card.get("held"):
        return ""
    if release and given.option == merge_review.SHIP_KEY:
        if ship.rolls_back(release.get("plan")):
            return ""  # 合并后发出去会是回滚：每次都请他看过再定
        if not await _same_scope(session, gate.normalize(str(card["pr_url"])), was, release):
            return ""
    if given.agreed.get("channel") not in ship.ON_CARD and await _clicked_only(session, root, card):
        return ""  # 涉及钱、有表结构改动的只认在卡上点的
    if card.get("migrations") and not old.get("migrations"):
        return ""  # 现在看到有表结构改动，他上次在卡上没看到
    if old.get("exact"):
        return ""  # 没在卡上点过：GitHub 上的批准现在还算不算，重新核对（见 early_approval）
    if card.get("light"):
        return "改动没变" if old.get("digest") == card.get("digest") else ""
    before, head = str(old.get("head") or ""), str(card.get("head") or "")
    if not before or not head:
        return ""
    if before == head:
        return "之后没有新提交"
    moved = await merge_review.delta(
        str(card["pr_url"]), before, head, base=str(card.get("base") or ""), people=True
    )
    if not moved.ok:
        card["changed"] = moved.note
        return ""
    if moved.resolved:
        card["resolved"] = list(moved.resolved)
    return f"之后{moved.note}"


async def _clicked_only(session: AsyncSession, root: WorkTask, card: dict[str, Any]) -> bool:
    from coreman.core.work_tasks import early_approval  # 它引用本模块

    return bool(await early_approval.must_click(session, root, card))


async def _doubted(
    session: AsyncSession, root: WorkTask, given: Given, cards: list[dict[str, Any]]
) -> bool:
    """他同意之后有没有人在这几个 PR 上说过话、要求修改（见 `early_approval.doubted`）。"""
    from coreman.core.work_tasks import early_approval  # 它引用本模块

    at = datetime.fromisoformat(given.agreed["at"])
    for card in cards:
        if await early_approval.doubted(session, root, card, given.user, at):
            return True
    return False


def shipped(
    root: WorkTask, repo: str, urls: list[str], plan: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """这次发布带着的、这件事自己的 PR。`urls`：他一起同意合并的；查得到会一起上线哪些的（`plan`），
    只看其中的。"""
    mine = ship.own_prs(root, repo)
    if plan and ship_scope.listed(plan):
        mine &= set(ship_scope.seen(plan)["prs"])
    mine |= ship_scope.numbers(repo, urls)
    return [{"pr_url": f"https://github.com/{repo}/pull/{number}"} for number in sorted(mine)]


async def _same_release(
    session: AsyncSession, root: WorkTask, repo: str, given: Given, card: dict[str, Any]
) -> bool:
    """要发的和他同意时一样：同一个版本（没指定版本的，同一次合并），也没有要他先看过的。"""
    old = given.card
    if str(old.get("tag") or "") != str(card.get("tag") or ""):
        return False
    if not card.get("tag"):
        merged = ((root.delivery or {}).get("merges") or {}).get(repo) or {}
        same = (
            any(merge_review.same_pr(url, str(merged.get("pr_url") or "")) for url in given.pr_urls)
            if given.pr_urls
            else bool(card.get("merge_sha")) and old.get("merge_sha") == card["merge_sha"]
        )
        if not same:
            return False
    if ship.rolls_back(card.get("plan")) or "replaces" in card:
        return False  # 现在发是回滚：每次都请他看过再定
    if not await _same_scope(session, repo, old, card, ship_scope.numbers(repo, given.pr_urls)):
        return False
    if old.get("verify") and not await retest.passed(
        session, root, repo, str(card.get("merge_sha") or "")
    ):
        # 他同意的是合并、复测通过后上线：复测还没做（停在构建这些步骤上）的，这次照样先复测。
        card["verify"], card["verify_prs"] = True, given.pr_urls or old.get("verify_prs")
    return True


async def _same_scope(
    session: AsyncSession,
    repo: str,
    old: dict[str, Any],
    card: dict[str, Any],
    mine: set[int] | None = None,
) -> bool:
    """这次会带上的和他上次看过的比，和触发发布之前同一条规则（见 `ship_scope`）；能沿用的，把他
    上次看过的写进卡里：多带的照样写进结果。`mine`：他一起同意合并的 PR。"""
    seen = old.get("seen") or ship_scope.seen(old.get("plan"))
    written = {pr["number"] for pr in (old.get("schema") or {}).get("prs") or []}
    tables = {pr["number"] for pr in (card.get("schema") or {}).get("prs") or []} - written
    if tables and (card.get("migrate") or tables & {*(seen.get("prs") or []), *(mine or set())}):
        return False  # 这次会执行、或本来就要发的带表结构改动：他没在卡上看过
    if card.get("last"):
        if (broken := card.get("broken")) and broken != old.get("broken"):
            return False
        prs, _ = ship_scope.beyond(card.get("plan") or {}, seen, mine or set(), set())
        refused = await ship_scope.refused(session, repo, str(card.get("env") or ""), prs, tables)
        if not all(ship_scope.retesting(why) for why in refused.values()):
            return False  # 只差别的任务正在做的复测的，触发发布之前会等它
    card["seen"] = {**seen, "prs": sorted({*(seen.get("prs") or []), *mine})} if mine else seen
    return True


def _replaced(root: WorkTask, repo: str, given: Given, card: dict[str, Any]) -> bool:
    """他同意之后那里又发过一次，现在跑着的不是要发的这次合并（例如有人退回了旧版）。"""
    there = delivery.latest(root, repo, str(card["env"]))
    sha = str(card.get("merge_sha") or "") or delivery.merge_sha(root, repo)
    return (
        there is not None
        and there.get("merge_sha") != sha
        and datetime.fromisoformat(there["at"]) > datetime.fromisoformat(given.agreed["at"])
    )


async def proceed(
    session: AsyncSession, row: WorkTask, root: WorkTask, ask: dict[str, Any], given: Given
) -> dict[str, Any]:
    """不发卡，问题子任务直接停在「平台正在做」；返回给调度员的话。"""
    action = "merge" if ask.get("merge") else "release"
    who, basis = name_of(given.user), given.basis
    if action == "merge" and given.card.get("reviewed"):
        # 他是在 GitHub 上正式批准的：动手合并之前照样看他收回了没有。
        ask = {**ask, "merge": {**ask["merge"], "reviewed": True}}
    row.ask, row.assignee_user_id = None, given.user.id
    row.summary = "合并后直接发布" if given.straight else f"沿用 {given.code} 的同意"
    await ship.approve(session, root, given.user, ask, action, carried=basis)
    doing = ship.queue(row, given.user, action, {**ask, "id": None}, given.option, given.agreed)
    resolved = [
        file for card in merge_review.each(ask[action]) for file in card.get("resolved") or []
    ]
    if resolved:
        # 他没看过解决冲突改了什么：写进结果，做完时看得到。
        line = f"沿用上次的同意，之后解决冲突改到了 {'、'.join(resolved)}"
        row.waiting_on = {**(row.waiting_on or {}), "lines": [line]}
    add_event(
        session,
        row,
        kind="ship",
        actor_type="system",
        actor_id=None,
        human_text=f"{who}{basis}：不用再点，{doing}",
        detail={
            **({"straight": given.straight} if given.straight else {"carried": given.event_id}),
            action: ask[action],
        },
    )
    return {
        "skipped": "approved",
        "code": row.code,
        "next": f"{who}{basis}：没有再发卡，{doing}。调用 wait_for 后结束这一轮，"
        "做完会把结果交回你",
    }
