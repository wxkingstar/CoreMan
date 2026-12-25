"""发卡前核对：PR 已经合并、要发的环境已经包含这次的改动，就不再发合并卡、发布卡。

平台照 GitHub 记「已合并」「已上线」，告诉调度员接着推进。查不到（没配令牌、仓库没登记发布
workflow、接口出错、说不清是哪个提交）照常发卡，不拦。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RepoGate, WorkTask
from coreman.core.work_tasks import delivery, gate, github_hooks, merge_review, ship
from coreman.core.work_tasks.service import now
from coreman.core.work_tasks.ship_steps import Record

# 最近这么多次成功的 workflow 里找要发的环境最近一次发布。
RUNS_MAX = 50


@dataclass(frozen=True)
class Online:
    """要发的环境已经包含这次的改动：运行记录、版本，以及合并的是哪个 PR、哪个提交。"""

    url: str
    version: str
    pr_url: str
    sha: str
    # 平台没记过、现读到的那次合并的时间。
    at: str = ""
    # 版本号；从运行记录看到的只有提交。
    tag: str = ""


def _tracked(root: WorkTask | None) -> bool:
    return root is not None and root.goal_kind == "development"


def note_merged(
    session: AsyncSession, root: WorkTask, url: str, sha: str, note: str, at: str = ""
) -> None:
    """记下这个 PR 已经合并；记过的不重复记（以前没写是哪个 PR 的也算记过）。`at`：合并的时间。"""
    if not _tracked(root):
        return
    if at or delivery.merge_sha(root, gate.normalize(url)) != sha:
        # 记过的，不把合并的时间改成现在：之后看得出哪个在后。
        delivery.set_merge(root, url, sha, at)
    if not delivery.merge_noted(root, url):
        delivery.record_system(session, root, "merged", url=url, note=note)


def note_by_hand(
    session: AsyncSession, root: WorkTask, prs: dict[str, merge_review.PullRequest]
) -> None:
    """平台记着还没合并的 PR 刚读到的样子（链接 → PR）：有人在 GitHub 上合进主干了的补记合并；没合并
    就关掉了、又打开了的也记下。"""
    for url, pr in prs.items():
        if pr.merged and not pr.into:
            note = "平台核对：PR 已经在 GitHub 上合并"
            note_merged(session, root, url, pr.merge_commit, note, pr.merged_at)
        elif not pr.merged:
            delivery.set_closed(root, url, pr.state == "closed")


async def still_open(session: AsyncSession, root: WorkTask | None) -> list[str]:
    """问发布、按批交付前把没记过合并的 PR 都现读一遍：手工合并了的补记，返回还开着的；读不到的当作
    不是。"""
    if root is None or not _tracked(root):
        return []
    urls = [str(entry["url"]) for entry in delivery.unmerged_prs(root).values()]
    prs = await asyncio.gather(*(merge_review.read(url) for url in urls))
    seen = {url: pr for url, pr in zip(urls, prs, strict=True) if pr is not None}
    gone = delivery.closed(root)
    if any(
        pr.merged or (pr.state == "closed") != (merge_review.pr_key(url) in gone)
        for url, pr in seen.items()
    ):
        # 平台自己合并、发布时也在改这一列：锁住重读再写。
        await session.refresh(root, attribute_names=["delivery"], with_for_update=True)
        note_by_hand(session, root, seen)
    return [url for url, pr in seen.items() if pr.state == "open"]


async def online(root: WorkTask | None, release: dict[str, Any]) -> Online | None:
    """要发的环境已经包含这次要发的合并（卡上写的那次，没写的是这个仓库最后一次）；没有、说不清
    返回 None。只看，不记。"""
    if root is None or not _tracked(root):
        return None
    data = root.delivery or {}
    repo, env = gate.normalize(str(release["repo_url"])), str(release["env"])
    pr_url = str(((data.get("merges") or {}).get(repo) or {}).get("pr_url") or "")
    pr_url = pr_url or str(data.get("pr_url") or "")
    if gate.normalize(pr_url) != repo:
        return None
    sha, at = str(release.get("merge_sha") or "") or delivery.merge_sha(root, repo), ""
    if not sha:
        pr = await merge_review.read(pr_url)
        if pr is not None:
            sha, at = pr.merge_commit, pr.merged_at
    if not sha:
        return None
    # 平台记过这个环境的成功发布，且包含这次合并；旧记录没写包含哪次合并的不认，再查一次。
    if entry := delivery.deployed(root, repo, env, sha):
        version, tag = str(entry.get("sha") or "")[:12], str(entry.get("tag") or "")
        hit = Online(str(entry.get("url") or ""), version, pr_url, sha, at, tag)
    else:
        try:
            found = await _latest(repo, env, sha)
        except github_hooks.Unreadable:
            found = None
        if found is None:
            return None
        hit = Online(*found, pr_url, sha, at)
    # 上面两种都是推出来的（记的可能是别的发布，流程跑成功也可能发的是旧分支）：GitHub 的发布记录
    # 明确写着那里跑着的版本不包含这次合并的，照常发卡。
    owner, _, name = repo.partition("/")
    _, covered = await ship.running({"owner": owner, "repo": name, "env": env, "merge_sha": sha})
    return None if covered is False else hit


async def pinned(root: WorkTask | None, release: dict[str, Any]) -> Online | str | None:
    """同 `online`，发布卡上写明了要发哪个版本的用：那里现在跑着的就是它才不用发，别的版本照常问。

    那里已经包含这次合并、写的却是别的版本（出了问题要退回旧的）：在卡上记 `replaces`，点了同意就
    把那里换成写明的版本。它的值是要换掉的那个版本，只认平台在 GitHub 上看到的，看不到的是空（见
    `ship_steps.swapped`）。跑着的就是写明的版本、却没核对到包含这次合并的（多半已经退回去了），
    返回不用发的原因。
    """
    if root is None or not _tracked(root):
        return None
    repo, env = gate.normalize(str(release["repo_url"])), str(release["env"])
    hit, (seen, covered) = await online(root, release), await ship.running(release)
    if hit is None and seen is not None and covered:
        # 有人自己在 GitHub 上发的，平台没记过。
        pr_url, sha = delivery.last_merged(root, repo), str(release["merge_sha"])
        hit = Online(seen.url, seen.sha[:12], pr_url, sha, tag=seen.tag)
    if seen is not None:
        there = seen
    elif hit is not None:
        there = Record(hit.version, hit.tag)
    elif (noted := delivery.latest(root, repo, env)) and noted.get("sha"):
        there = Record(noted["sha"], str(noted.get("tag") or ""))
    else:
        return None  # 不知道那里跑着哪个版本：照常问
    if not there.matches(str(release["tag"])):
        if hit is not None:
            release["replaces"] = there.version if seen is not None else ""
            # 平台没记过的合并，发完也要核对包不包含它。
            release["merge_sha"] = hit.sha
        return None
    if hit is not None and (seen is None or covered or seen.matches(hit.version)):
        return hit
    return (
        f"{env} 环境现在跑着的就是 {release['tag']}，不用再发。平台没核对到它包含这次的改动："
        "要把这次的改动发上去，不填 release_tag 再问"
    )


async def _latest(repo: str, env: str, sha: str) -> tuple[str, str] | None:
    """这个环境最近一次成功的发布包含这个提交：返回 (运行记录, 版本)；不包含或查不到返回 None，
    GitHub 没答上来抛 `github_hooks.Unreadable`。"""
    cfg = github_hooks.config()
    if not cfg.token:
        return None
    async with httpx.AsyncClient(timeout=github_hooks.TIMEOUT) as client:
        data = await github_hooks._get(
            client, cfg.token, f"/repos/{repo}/actions/runs?status=success&per_page={RUNS_MAX}"
        )
        runs = data.get("workflow_runs") if isinstance(data, dict) else None
        for run in runs or []:
            if github_hooks.deploy_env(repo, str(run.get("name") or ""), cfg.deploy) != env:
                continue
            # 手动触发、看不出发的版本：不能说线上包含，照常发卡。
            head = await github_hooks.released_sha(client, cfg.token, repo, env, run)
            if head and await github_hooks._contains(client, cfg.token, repo, sha, head):
                return str(run.get("html_url") or ""), head[:12]
            return None
    return None


def _note_live(session: AsyncSession, root: WorkTask, release: dict[str, Any], hit: Online) -> None:
    """这个环境已经包含、平台却没记过的发布（如有人自己在 GitHub 上发的）：记下来，之后问别的仓库、
    后面的环境时看得到。"""
    repo, env = gate.normalize(str(release["repo_url"])), str(release["env"])
    if delivery.deployed(root, repo, env, hit.sha) is not None:
        return
    entry = {
        "env": env,
        "conclusion": "success",
        "url": hit.url,
        "sha": hit.version,
        "repo": repo,
        "merge_sha": hit.sha,
        "for": hit.sha,
        "at": now().isoformat(),
    }
    text = f"{env} 环境线上已经包含这次合并（版本 {hit.version}）"
    delivery.add_deployment(session, root, entry, text=text)


async def note_before(
    session: AsyncSession, root: WorkTask | None, release: dict[str, Any], found: RepoGate | None
) -> None:
    """问发到后面的环境之前，先看前一个环境是不是已经包含最后一次合并了：要发的是那里现在的版本
    （见 `ship.attach_step`）。环境没登记的抛 ValueError。"""
    step = ship.registered(found, str(release["env"]))
    if root is None or step is None or not step.get("before"):
        return
    before = {"repo_url": release["repo_url"], "env": step["before"]}
    if (hit := await online(root, before)) is not None:
        _note_live(session, root, before, hit)


async def offline(session: AsyncSession, root: WorkTask) -> list[str] | None:
    """合并过 PR、还没确认上线的仓库；一个 PR 都没合并过返回 None。按批交付前看（见 batches）。

    登记了发布步骤的，最后一个环境已经包含这次合并就算上线；没登记的只认记过「已上线」。
    """
    repos = delivery.pending_release(root)
    if repos is None:
        return None
    unsure = []
    for repo in repos:
        found = await session.get(RepoGate, repo)
        steps = found.releases if found is not None else []
        last = {"repo_url": repo, "env": steps[-1]["env"]} if steps else None
        if last is None or await online(root, last) is None:
            unsure.append(repo)
    return unsure


async def note_online(
    session: AsyncSession,
    root: WorkTask,
    seen: list[tuple[dict[str, Any], Online]],
    opened: list[str],
) -> tuple[list[str], bool]:
    """这些环境已经包含这次的改动、不用再发：返回给调度员的话（一个仓库一句）、记没记「已上线」。

    登记的后面还有环境要发的，只写接着做什么；发到最后一个环境、这件事里别的仓库都上线了、也没有
    还开着的 PR（`opened`，见 `still_open`）才记。
    """
    # 包含的是这个仓库最后一次合并才算都上线了：后来合并的可能还没发到前一个环境。
    last: set[str] = set()
    for card, hit in seen:
        repo = gate.normalize(str(card["repo_url"]))
        # 卡上没写是哪次合并的，核对的就是刚读到的最后一次。
        if not card.get("merge_sha") or delivery.merge_sha(root, repo) == hit.sha:
            note = "发发布卡前平台核对：PR 已经合并"
            note_merged(session, root, hit.pr_url, hit.sha, note, hit.at)
            last.add(repo)
        _note_live(session, root, card, hit)
    there = [(card, hit) for card, hit in seen if not card.get("next_env")]
    repos = {gate.normalize(str(card["repo_url"])) for card, _ in there}
    unfinished: list[str] = []
    if there:
        live = repos & last
        unfinished = [url for url in await ship.others(session, root, live) if url in opened]
        unfinished += [
            delivery.last_merged(root, repo) if repo in repos else repo
            for repo in await ship.left(session, root, live)
        ]
    lines = []
    for card, hit in seen:
        env, where = str(card["env"]), f"（{hit.url}）" if hit.url else ""
        if card.get("next_env"):
            rest = f"派评审员在 {env} 环境回归，过了用 release_env={card['next_env']} 的发布卡问"
        elif unfinished:
            rest = f"还有 {'、'.join(unfinished)} 没有上线，接着推进{delivery.BY_BATCH}"
        else:
            rest = (
                "平台已记「已上线」。还有别的环境要发的照常问；"
                "都上线了，派人在正式环境看一次效果，正常就交付"
            )
        lines.append(f"{env} 环境已经包含这次的改动{where}，不用再发：{rest}")
    done = bool(there) and not unfinished
    if done:
        card, hit = there[-1]
        after = dict(root.delivery or {})
        after.update({k: v for k, v in (("release_url", hit.url), ("version", hit.version)) if v})
        root.delivery = after
        note = f"发发布卡前平台核对：{card['env']} 线上已包含这次合并的提交，没有发卡"
        delivery.record_system(session, root, "released", url=hit.url, note=note)
    return lines, done
