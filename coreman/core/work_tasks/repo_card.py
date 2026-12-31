"""合并卡、发布卡上放哪些：读 `ask_human` 的参数，逐个核对能不能问、还用不用问。

一件事有几个 PR 的（几个仓库，或同一个仓库的几个修复）、要发几个仓库的，一张卡问完：第一个写在
pr_url / release_repo 这些参数里，其余每个在 `more` 里写一项。他点一次同意，平台按这个顺序先把 PR
全部合并、再依次发布，同一个仓库的几个 PR 合完只发一次（见 `ship`）。
已经合并、已经在线上的不用再问：平台记下阶段，只把还差的放到卡上，都不差就不发卡。
不能问的抛 ValueError，原因写给员工看，几项的一次列全。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RepoGate, User, WorkTask
from coreman.core.systems_catalog.service import Issuance
from coreman.core.work_tasks import (
    delivery,
    gate,
    holds,
    live_check,
    merge_review,
    ship,
    ship_scope,
)
from coreman.core.work_tasks.merge_review import Links, PullRequest

# 一张卡上最多几项：合并卡一个 PR 一项，发布卡一个仓库一项。
CARD_MAX = 8
# more 里没写的，用第一项的。
SHARED = ("preview_url", "report_url", "release_env")
# release_evidence 最多这么长。
EVIDENCE_MAX = 200
# 平台说线上已经包含、不发卡时附上的出路：平台会看错。
NOT_LIVE = (
    "你查到线上现在跑的版本里其实没有这次改动的，不要改用别的卡问：照样用发布卡再问一次，"
    f"带 release_evidence（怎么查的、看到什么，≤{EVIDENCE_MAX} 字，会写在卡上），平台照常发卡"
)


@dataclass(frozen=True)
class RepoCard:
    """要发的卡：问合并还是发布、每一项的内容和仓库的登记，以及没放到卡上的和原因。"""

    action: str
    cards: list[dict[str, Any]]
    gates: list[RepoGate | None]
    left_out: list[str]

    @property
    def names(self) -> list[str]:
        return merge_review.names(self.cards)

    async def asked(self, session: AsyncSession, top: WorkTask | None) -> gate.Asked | None:
        """问谁（见 `gate.together`）：同一个仓库有几个 PR 的只算一次。"""
        repos = {
            ship.repo_of(card): (merge_review.repo_name(card), found)
            for card, found in zip(self.cards, self.gates, strict=True)
        }
        return await gate.together(
            session,
            top,
            [found for _, found in repos.values()],
            [name for name, _ in repos.values()],
        )


async def read(
    session: AsyncSession, top: WorkTask | None, args: dict[str, Any]
) -> RepoCard | dict[str, Any] | None:
    """在问合并、发布时返回要发的卡；都不用问了返回给调度员的话（skipped）；问别的返回 None。"""
    if str(args.get("release_repo") or "").strip():
        return await _releases(session, top, _parse(args, "release_repo", _release_ask))
    if links := _parse(args, "pr_url", merge_review.links):
        return await _merges(session, top, links)
    return None


def _release_ask(args: dict[str, Any]) -> dict[str, Any] | None:
    ask = ship.release_links(args)
    if ask is not None and args.get("touches_money") is False:
        ask["no_money"] = True
    evidence = " ".join(str(args.get("release_evidence") or "").split())
    if ask is None or not evidence:
        return ask
    if len(evidence) > EVIDENCE_MAX:
        raise ValueError(f"release_evidence 最多 {EVIDENCE_MAX} 字，现在 {len(evidence)} 字")
    return {**ask, "evidence": evidence}


def refuse(names: list[str], reasons: list[str], rest: str = "") -> None:
    """有不能问的（原因不为空）就抛 ValueError；不止一项的写明是哪些，原因一样的写在一起。
    `rest`：其余的能问时补一句怎么办。"""
    said: dict[str, list[str]] = {}
    for name, why in zip(names, reasons, strict=True):
        if why:
            said.setdefault(why, []).append(name)
    if said:
        lines = [f"{'、'.join(of)}：{why}" if len(names) > 1 else why for why, of in said.items()]
        raise ValueError("\n".join([*lines, *([rest] if rest and not all(reasons) else [])]))


def _parse[T](
    args: dict[str, Any], key: str, kind: Callable[[dict[str, Any]], T | None]
) -> list[T]:
    """每一项要问的，第一个在前；不是问合并、发布的返回空。`key`：每一项都要写的参数。"""
    more = args.get("more") or []
    if not isinstance(more, list) or not all(isinstance(one, dict) for one in more):
        raise ValueError(
            "more 是其余的 PR 或仓库，每项是一个对象，写 pr_url 或 release_repo 这些参数"
        )
    if len(more) >= CARD_MAX:
        raise ValueError(f"一张卡最多放 {CARD_MAX} 个，多的另发一张")
    if more and not all(one.get(key) for one in (args, *more)):
        raise ValueError(
            "一张卡上要么都问合并（每项写 pr_url），要么都问发布（每项写 release_repo）"
        )
    shared = {key: args[key] for key in SHARED if args.get(key)}
    found: list[T] = []
    reasons = []
    for given in (
        args,
        *({**shared, **{k: v for k, v in one.items() if v or v is False}} for one in more),
    ):
        try:
            ask = kind(given)
        except ValueError as exc:
            reasons.append(str(exc))
            continue
        reasons.append("")
        if ask is not None:
            found.append(ask)
    refuse([f"第 {n} 个" for n in range(1, len(reasons) + 1)], reasons)
    return found


async def _gates(session: AsyncSession, urls: list[str]) -> list[RepoGate | None]:
    """每一项所在仓库的登记：问谁、发布怎么发都按它来（见 gate、ship）。"""
    return [await gate.lookup(session, url) for url in urls]


def _doing(code: str) -> str:
    return (
        f"{code} 点过同意了，平台正在做这一步，做完会把结果交回你：不用再问，也不要派员工去做"
        if code
        else ""
    )


# ---- 问合并 --------------------------------------------------------------------------------


async def _merges(
    session: AsyncSession, top: WorkTask | None, asks: list[Links]
) -> RepoCard | dict[str, Any]:
    names = merge_review.names([{"pr_url": ask.pr_url} for ask in asks])
    if len({merge_review.pr_key(ask.pr_url) for ask in asks}) < len(asks):
        raise ValueError("同一个 PR 在一张卡上只能放一次")
    gates = await _gates(session, [ask.pr_url for ask in asks])
    if len(asks) > 1 and any(ask.light for ask in asks):
        raise ValueError("轻量通道一张卡只问一个 PR，不能和 more 一起用")
    refuse(names, [_doing(await ship.busy(session, top, pr_url=ask.pr_url)) for ask in asks])
    prs = await asyncio.gather(*(merge_review.read(ask.pr_url) for ask in asks))
    merged = [pr if pr is not None and pr.merged else None for pr in prs]
    for ask, pr in zip(asks, merged, strict=True):
        if top is not None and pr is not None:
            note = "发合并卡前平台核对：PR 已经合并"
            live_check.note_merged(session, top, ask.pr_url, pr.merge_commit, note, pr.merged_at)
    if all(merged):
        which = "这个 PR 已经合并了" if len(asks) == 1 else "这几个 PR 都已经合并了"
        return {
            "skipped": "merged",
            "next": f"{which}{_commits(merged)}，没有发合并卡，平台已记「已合并」。"
            "要上线就用带 release_repo、release_env 的发布卡问（发卡前平台会核对线上是否已包含）；"
            "不用上线的直接交付。" + _hand_note(asks, gates),
        }
    got = await asyncio.gather(
        *(_merge(top, *one) for one in zip(asks, gates, merged, strict=True)),
        return_exceptions=True,
    )
    for one in got:
        if isinstance(one, BaseException) and not isinstance(one, ValueError):
            raise one
    refuse(names, [str(one) if isinstance(one, ValueError) else "" for one in got])
    got = _held(await _wait(session, got))
    on_card = [(one, found) for one, found in zip(got, gates, strict=True) if isinstance(one, dict)]
    into = {(ship.repo_of(card), card.get("into")) for card, _ in on_card}
    if len(into) > len({repo for repo, _ in into}):
        raise ValueError("同一个仓库的几个 PR 合进的不是同一个分支，分开问：合进主干的才能接着发布")
    return RepoCard(
        "merge",
        [card for card, _ in on_card],
        [found for _, found in on_card],
        [f"{name}：{one}" for name, one in zip(names, got, strict=True) if isinstance(one, str)],
    )


async def _wait(session: AsyncSession, got: list[Any]) -> list[Any]:
    """合并完会直接上线、那个仓库却还在等别的先上线的（见 `holds`）：这次只合并。"""
    cards = [one for one in got if isinstance(one, dict)]
    for n, found in await holds.on_card(session, cards):
        release = cards[n].pop("release")
        said = "；".join(holds.text(hold) for hold in found)
        cards[n]["held"] = {**release, "why": "wait", "wait": said}
    return got


def _held(got: list[Any]) -> list[Any]:
    """卡上这次先不发布的（见 `ship.hold_back`）；其中已经合并了的没有要他点的，不放上去。"""
    cards = iter(ship.hold_back([one for one in got if isinstance(one, dict)]))
    out: list[Any] = []
    for one in got:
        card = next(cards) if isinstance(one, dict) else one
        if isinstance(card, dict) and card.get("merged") and (held := card.get("held")):
            card = "PR 已经合并了，没放到卡上：" + (
                f"等 {'、'.join(held['after'])} 发正式时一起发"
                if held["why"] == "with"
                else held["wait"]
                if held["why"] == "wait"
                else "卡上有表结构改动，发布另外用发布卡问"
                if held["why"] == "schema"
                else "卡上有涉及钱、价格的改动，上线另外用发布卡问"
            )
        out.append(card)
    return out


def _commits(prs: list[PullRequest | None]) -> str:
    commits = "、".join(pr.merge_commit[:7] for pr in prs if pr is not None and pr.merge_commit)
    return f"（提交 {commits}）" if commits else ""


def _hand_note(asks: list[Links], gates: list[RepoGate | None]) -> str:
    repos = dict.fromkeys(
        gate.normalize(ask.pr_url)
        for ask, found in zip(asks, gates, strict=True)
        if found is not None and found.by_hand
    )
    return f"\n{'、'.join(repos)} {gate.BY_HAND}" if repos else ""


async def _merge(
    top: WorkTask | None, ask: Links, found: RepoGate | None, merged: PullRequest | None
) -> dict[str, Any] | str:
    """这个 PR 写进卡片的内容；已经合并、也不差发布的不放上去，返回原因。"""
    if merged is None:
        card = await merge_review.facts(ask)
        ship.attach_release(card, found)
        return card
    card = await merge_review.merged_facts(ask, merged)
    ship.attach_release(card, found)
    release, done = card.get("release"), f"PR 已经合并了{_commits([merged])}"
    if card.get("by_hand"):
        return f"{done}，没放到卡上：{gate.BY_HAND}"
    if release is None:
        return f"{done}，没放到卡上：要上线另用发布卡问"
    if await live_check.online(top, release) is None:
        return card
    return f"{done}，{release['env']} 环境也已经包含，没放到卡上" + (
        f"：回归过了用 release_env={release['next_env']} 的发布卡问"
        if release.get("next_env")
        else ""
    )


async def check_acceptance(
    session: AsyncSession, top: WorkTask, card: RepoCard, person: User
) -> None:
    """问合并前卡上每个 PR 都要过了需求方验收；验收之后没有要人再看的变化的，先记到现在的提交上。

    一个 PR 请了几个人验的，都答了、说有问题的都复验过才问：一个人通过不算别人也通过。没请人验它的
    卡不管它。"""
    reasons = []
    # 问的就是需求负责人：他说过、别人说过的问题都由他定。
    decides = str(person.id) in gate.requirement_owners(top)
    for merge in card.cards:
        if merge.get("merged"):
            reasons.append("")
            continue
        head, light = str(merge.get("head") or ""), bool(merge.get("light"))
        key = merge_review.pr_key(str(merge["pr_url"]))
        if not light and (rest := await delivery.unanswered(session, top, [key])):
            reasons.append(
                f"还有验收卡没答：{rest}。都通过了再问合并；不用他看了的，先用 cancel_task 取消那张"
            )
            continue
        if not light and (wrong := await delivery.disputed(session, top, str(merge["pr_url"]))):
            if not decides:
                reasons.append(wrong)
                continue
            # 他点之前要看得到；名单里别的人也能点这张卡，不归他们定（见 `ship.unready`）。
            merge["disputed"] = await delivery.complaints(session, top, str(merge["pr_url"]))
        changed = "" if light else await delivery.carry_acceptance(session, top, merge)
        gap = delivery.acceptance_gap(top, person.id, str(merge["pr_url"]), head, light)
        if not light and (why := delivery.waived(top, str(merge["pr_url"]), head)):
            merge["waived"] = why
        if not light and (passed := delivery.accepted_by(top, str(merge["pr_url"]), head)):
            merge["accepted"] = passed
        reasons.append(gap + (f"（{changed}）" if gap and changed else ""))
    refuse(card.names, reasons, "其余的可以先问合并：把上面这几个从卡上拿掉，不用等它们")


# ---- 问发布 --------------------------------------------------------------------------------


async def _releases(
    session: AsyncSession, top: WorkTask | None, asks: list[dict[str, Any]]
) -> RepoCard | dict[str, Any]:
    names = [str(ask["repo"]) for ask in asks]
    if len({ship.repo_of(ask) for ask in asks}) < len(asks):
        raise ValueError("同一个仓库在一张发布卡上只能放一次")
    gates = await _gates(session, [str(ask["repo_url"]) for ask in asks])
    refuse(names, [gate.BY_HAND if found is not None and found.by_hand else "" for found in gates])
    opened = await live_check.still_open(session, top)
    # 写明了版本的看那里跑着的是不是它；要在平台给没写的填上版本之前看。
    # 带了依据说线上其实没有的，不再看。
    checks = [
        _unchecked
        if ask.get("evidence")
        else live_check.pinned
        if ask.get("tag")
        else live_check.online
        for ask in asks
    ]
    reasons = []
    for ask, found in zip(asks, gates, strict=True):
        try:
            await live_check.note_before(session, top, ask, found)
            ship.attach_step(ask, found, top)
        except ValueError as exc:
            reasons.append(str(exc))
            continue
        doing = await ship.busy(session, top, repo_url=str(ask["repo_url"]), env=str(ask["env"]))
        reasons.append(_doing(doing))
    refuse(names, reasons)
    hits = await asyncio.gather(*(check(top, ask) for check, ask in zip(checks, asks, strict=True)))
    seen = [
        (ask, hit)
        for ask, hit in zip(asks, hits, strict=True)
        if isinstance(hit, live_check.Online)
    ]
    noted: list[str] = []
    live = False
    if top is not None and seen:
        noted, live = await live_check.note_online(session, top, seen, opened)
    told = iter(noted)
    lines = [
        (f"{ask['repo']}：" if len(asks) > 1 else "")
        + (hit if isinstance(hit, str) else next(told))
        for ask, hit in zip(asks, hits, strict=True)
        if hit is not None
    ]
    if len(lines) == len(asks):
        return {
            "skipped": "released" if live else "deployed",
            "next": "\n".join([*lines, NOT_LIVE]),
        }
    on_card = [(ask, found) for ask, found, hit in zip(asks, gates, hits, strict=True) if not hit]
    waits = dict(await holds.on_card(session, [ask for ask, _ in on_card]))
    refuse(
        [str(ask["repo"]) for ask, _ in on_card],
        [holds.refused(waits.get(n, [])) for n in range(len(on_card))],
        "其余的可以先问：把上面这几个拿掉",
    )
    if lines:
        lines.append(NOT_LIVE)
    if after := [str(ask["repo"]) for ask, _ in on_card if ask.get("next_env")]:
        # 同合并卡：别的仓库还在发前面的环境，一步就到正式环境的不跟着上线。
        early = [ask for ask, _ in on_card if ask.get("last") and not ask.get("before")]
        lines += [
            f"{ask['repo']}：没放到卡上，它只有正式环境，等 {'、'.join(after)} 发正式时一起发"
            for ask in early
        ]
        on_card = [(ask, found) for ask, found in on_card if ask not in early]
    elif top is not None:
        on = {ship.repo_of(ask) for ask, _ in on_card}
        lines += [
            f"{card['repo']}：之前先只合并了、等着一起发正式，这张卡没带上：要一起发的，"
            f"取消这张，把它加进 more 排在最后（release_repo={card['repo_url']}、"
            f"release_env={card['env']}）"
            for card in await ship.waits(session, top)
            if ship.repo_of(card) not in on
        ]
    await asyncio.gather(*(ship.note_broken(top, ask) for ask, _ in on_card))
    for ask, found in on_card:
        await ship.note_retest(session, top, ask, found)
    return RepoCard("release", [ask for ask, _ in on_card], [found for _, found in on_card], lines)


async def _unchecked(root: WorkTask | None, release: dict[str, Any]) -> None:
    return None


# ---- 一起上线的改动 ------------------------------------------------------------------------


async def list_changes(
    session: AsyncSession,
    top: WorkTask | None,
    card: RepoCard,
    person: User,
    bot_id: uuid.UUID | None,
    issuance: Issuance | None,
) -> str:
    """在卡上列出这次会一起上线哪些别人的改动、哪几个带表结构改动，他点同意前看得到；返回告诉调度员
    的一句。

    发布卡每个仓库都列；合并卡只列合并完直接上线的（后面还有环境的，到发布卡上再列）。同一个仓库有
    几个 PR 的只列一次，写在第一个下面。
    """
    merging = card.action == "merge"
    releases = [one.get("release") if merging else one for one in card.cards]
    going: dict[str, dict[str, Any]] = {}
    for release in releases:
        if release and (not merging or release.get("last")):
            going.setdefault(ship.repo_of(release), release)
    if not going:
        return ""
    plans = await ship.release_plans(session, list(going.values()), person, bot_id, issuance)
    notes = []
    for (repo, release), plan in zip(going.items(), plans, strict=True):
        held = ship.stopped(top, release)
        if held.get("prs") and not ship_scope.listed(plan):
            # 平台现在查不到，上次停下来就是因为这几个：照样写上，不然他还是没看过。
            plan = {"prs": held["prs"], "count": len(held["prs"]), "incomplete": True}
        if plan is not None:
            release["plan"] = _besides(plan, repo, card.cards) if merging else plan
        # 合并卡自己的 PR 带表结构改动的不会接着发布：这里只看一起上线的别人的。
        mine = set() if merging or top is None else ship.own_prs(top, repo)
        known = set(held.get("tables") or [])
        await ship_scope.note_schema(release, release.get("plan"), mine, known)
        if release.get("last"):
            listed = (release.get("plan") or {}).get("prs") or []
            others = [pr for pr in listed if pr["number"] not in mine]
            await ship_scope.note_untested(session, repo, str(release["env"]), others)
        name = f"{release['repo']}：" if len(card.cards) > 1 else ""
        said = [_note(release["plan"], merging) if plan is not None else "", _more(release)]
        notes += [name + one for one in said if one]
    return "；".join(notes)


def _besides(plan: dict[str, Any], repo: str, cards: list[dict[str, Any]]) -> dict[str, Any]:
    """去掉这张卡问的这个仓库的 PR 自己：已经合并、只差发布的会列在里面。"""
    asked = {merge_review.pr_key(str(one["pr_url"])) for one in cards}
    prs = [pr for pr in plan.get("prs") or [] if f"{repo}#{pr['number']}" not in asked]
    mine = len(plan.get("prs") or []) - len(prs)
    return {**plan, "prs": prs, "count": plan["count"] - mine} if mine else plan


def _note(plan: dict[str, Any], merging: bool) -> str:
    if plan.get("error"):
        return f"平台没查到这次一起上线的 PR（{plan['error']}），卡上写了列不出来"
    if plan.get("unknown"):
        return f"拿不到线上当前版本（{plan['unknown']}），卡上写了列不出来"
    besides = "除这次的改动外" if merging else "这次"
    note = f"卡上已列出{besides}一起上线的 {plan.get('count', 0)} 个 PR"
    if plan.get("rolled_back_count"):
        note += f"；要发的比线上旧，会撤下 {plan['rolled_back_count']} 个 PR，卡上已标明是回滚"
    if gone := plan.get("rolled_back_commits"):
        note += f"；会撤下线上已有的 {gone} 个提交（查不到对应的 PR），卡上已标明"
    return note


def _more(release: dict[str, Any]) -> str:
    """发布时要留意的，也告诉调度员：带表结构改动、主干构建没过。"""
    said = []
    if prs := (release.get("schema") or {}).get("prs"):
        names = "、".join(f"#{pr['number']}" for pr in prs)
        said.append(
            f"卡上写明了 {names} 带表结构改动，"
            + (
                "他点同意后发布时一起执行"
                if release.get("migrate")
                else f"平台发布时不会执行：先派人在 {release['env']} 执行好"
                "（标题和说明只写执行表结构改动这一步），再请他点"
            )
        )
    if broken := release.get("broken"):
        said.append(f"卡上写明了{broken['note']}")
    return "；".join(said)
