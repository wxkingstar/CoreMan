"""发卡前核对：PR 已经合并、要发的环境已经包含这次的改动，就不再发合并卡、发布卡。

平台照 GitHub 记「已合并」「已上线」，告诉调度员接着推进。查不到（没配令牌、仓库没登记发布
workflow、接口出错、说不清是哪个提交）照常发卡，不拦。
"""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WorkTask
from coreman.core.work_tasks import delivery, gate, github_hooks, merge_review

# 最近这么多次成功的 workflow 里找要发的环境最近一次发布。
RUNS_MAX = 50


def _reached(root: WorkTask, stage: str) -> bool:
    return any(h.get("stage") == stage for h in (root.delivery or {}).get("history") or [])


def _tracked(root: WorkTask | None) -> bool:
    return root is not None and root.goal_kind == "development"


def _merged(session: AsyncSession, root: WorkTask, url: str, sha: str, note: str) -> None:
    delivery.set_merge(root, url, sha)
    if not _reached(root, "merged"):
        delivery.record_system(session, root, "merged", url=url, note=note)


async def merged(session: AsyncSession, top: WorkTask | None, pr_url: str) -> dict[str, Any] | None:
    """PR 已经合并：不发合并卡，记「已合并」，返回给调度员的话；没合并或读不到返回 None。"""
    pr = await merge_review.read(pr_url)
    if pr is None or not pr.merged:
        return None
    if top is not None and _tracked(top):
        _merged(session, top, pr_url, pr.merge_commit, "发合并卡前平台核对：PR 已经合并，没有发卡")
    commit = f"（提交 {pr.merge_commit[:7]}）" if pr.merge_commit else ""
    return {
        "skipped": "merged",
        "next": f"这个 PR 已经合并了{commit}，没有发合并卡，平台已记「已合并」。"
        "要上线就用带 release_repo、release_env 的发布卡问（发卡前平台会核对线上是否已包含）；"
        "不用上线的直接交付。",
    }


def _recorded(root: WorkTask, repo: str, env: str, sha: str) -> tuple[str, str] | None:
    """平台记过这个环境的成功发布，且包含这次合并；旧记录没写包含哪次合并的不认，交给 `_latest`。"""
    entry = delivery.deployed(root, repo, env, sha)
    if entry is None:
        return None
    return str(entry.get("url") or ""), str(entry.get("sha") or "")[:12]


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


async def released(
    session: AsyncSession, top: WorkTask | None, release: dict[str, Any]
) -> dict[str, Any] | None:
    """要发的环境已经包含这件事合并的提交：不发发布卡，返回给调度员的话。
    仓库登记的后面还有环境要发时只告诉他接着做什么，发到最后一个才记「已上线」。"""
    if top is None or not _tracked(top):
        return None
    data = top.delivery or {}
    repo = f"{release['owner']}/{release['repo']}".lower()
    pr_url = str(data.get("pr_url") or "")
    if gate.normalize(pr_url) != repo:
        return None
    sha = delivery.merge_sha(top, repo)
    if not sha:
        pr = await merge_review.read(pr_url)
        sha = pr.merge_commit if pr is not None else ""
    if not sha:
        return None
    env = str(release["env"])
    hit = _recorded(top, repo, env, sha) or await _latest(repo, env, sha)
    if hit is None:
        return None
    url, version = hit
    where = f"（{url}）" if url else ""
    if release.get("next_env"):
        return {
            "skipped": "deployed",
            "next": f"{env} 环境已经包含这次的改动{where}，没有发发布卡："
            f"派评审员在 {env} 环境回归，过了用 release_env={release['next_env']} 的发布卡问",
        }
    note = f"发发布卡前平台核对：{env} 线上已包含这次合并的提交，没有发卡"
    _merged(session, top, pr_url, sha, "发发布卡前平台核对：PR 已经合并")
    after = dict(top.delivery or {})
    if url:
        after["release_url"] = url
    if version:
        after["version"] = version
    top.delivery = after
    delivery.record_system(session, top, "released", url=url, note=note)
    return {
        "skipped": "released",
        "next": f"{env} 线上已经包含这次的改动{where}，没有发发布卡，平台已记「已上线」。"
        "还有别的环境要发的照常问；都上线了就交付。",
    }
