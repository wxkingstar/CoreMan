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

# 最近这么多次成功的 workflow 里找要发的环境最近一次发布。
RUNS_MAX = 50


@dataclass(frozen=True)
class Online:
    """要发的环境已经包含这次的改动：运行记录、版本，以及合并的是哪个 PR、哪个提交。"""

    url: str
    version: str
    pr_url: str
    sha: str


def _tracked(root: WorkTask | None) -> bool:
    return root is not None and root.goal_kind == "development"


def note_merged(
    session: AsyncSession, root: WorkTask, url: str, sha: str, note: str, at: str = ""
) -> None:
    """记下这个 PR 已经合并；记过的不重复记（以前没写是哪个 PR 的也算记过）。`at`：合并的时间。"""
    if not _tracked(root):
        return
    delivery.set_merge(root, url, sha, at)
    if not any(
        h.get("stage") == "merged" and (not h.get("url") or merge_review.same_pr(h["url"], url))
        for h in (root.delivery or {}).get("history") or []
    ):
        delivery.record_system(session, root, "merged", url=url, note=note)


async def online(root: WorkTask | None, release: dict[str, Any]) -> Online | None:
    """要发的环境已经包含这件事在这个仓库合并的提交；没有、说不清返回 None。只看，不记。"""
    if root is None or not _tracked(root):
        return None
    data = root.delivery or {}
    repo, env = gate.normalize(str(release["repo_url"])), str(release["env"])
    pr_url = str(((data.get("merges") or {}).get(repo) or {}).get("pr_url") or "")
    pr_url = pr_url or str(data.get("pr_url") or "")
    if gate.normalize(pr_url) != repo:
        return None
    sha = delivery.merge_sha(root, repo)
    if not sha:
        pr = await merge_review.read(pr_url)
        sha = pr.merge_commit if pr is not None else ""
    if not sha:
        return None
    # 平台记过这个环境的成功发布，且包含这次合并；旧记录没写包含哪次合并的不认，再查一次。
    if entry := delivery.deployed(root, repo, env, sha):
        return Online(str(entry.get("url") or ""), str(entry.get("sha") or "")[:12], pr_url, sha)
    found = await _latest(repo, env, sha)
    return Online(*found, pr_url, sha) if found is not None else None


async def _latest(repo: str, env: str, sha: str) -> tuple[str, str] | None:
    """这个环境最近一次成功的发布包含这个提交：返回 (运行记录, 版本)；不包含或查不到返回 None。"""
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


async def _still_open(root: WorkTask, repo: str) -> list[str]:
    """这件事在这个仓库里还开着没合并的 PR；读不到的当作不是。"""
    urls = ship.other_prs(root, repo)
    prs = await asyncio.gather(*(merge_review.read(url) for url in urls))
    return [url for url, pr in zip(urls, prs, strict=True) if pr is not None and pr.state == "open"]


async def note_online(
    session: AsyncSession, root: WorkTask, seen: list[tuple[dict[str, Any], Online]]
) -> tuple[list[str], bool]:
    """这些环境已经包含这次的改动、不用再发：返回给调度员的话（一个仓库一句）、记没记「已上线」。

    登记的后面还有环境要发的，只写接着做什么；发到最后一个环境、这件事里别的仓库都上线了、同一个
    仓库也没有还开着的 PR 才记。
    """
    there = [(card, hit) for card, hit in seen if not card.get("next_env")]
    live = {gate.normalize(str(card["repo_url"])): None for card, _ in there}
    unfinished = [url for repo in live for url in await _still_open(root, repo)]
    unfinished += await ship.left(session, root, set(live)) if there else []
    lines = []
    for card, hit in seen:
        env, where = str(card["env"]), f"（{hit.url}）" if hit.url else ""
        if card.get("next_env"):
            rest = f"派评审员在 {env} 环境回归，过了用 release_env={card['next_env']} 的发布卡问"
        elif unfinished:
            rest = f"还有 {'、'.join(unfinished)} 没有上线，接着推进{delivery.BY_BATCH}"
        else:
            rest = "平台已记「已上线」。还有别的环境要发的照常问；都上线了就交付"
        lines.append(f"{env} 环境已经包含这次的改动{where}，不用再发：{rest}")
        note_merged(session, root, hit.pr_url, hit.sha, "发发布卡前平台核对：PR 已经合并")
    done = bool(there) and not unfinished
    if done:
        card, hit = there[-1]
        after = dict(root.delivery or {})
        after.update({k: v for k, v in (("release_url", hit.url), ("version", hit.version)) if v})
        root.delivery = after
        note = f"发发布卡前平台核对：{card['env']} 线上已包含这次合并的提交，没有发卡"
        delivery.record_system(session, root, "released", url=hit.url, note=note)
    return lines, done
