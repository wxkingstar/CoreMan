"""一个 PR 现在能不能问合并：有没有冲突，检查过没过、跑完没有。

只看和这个 PR 有关的检查：发布的 workflow 不算（名字按 GITHUB_DEPLOY_WORKFLOWS 认），同一项又跑过
一次的只看最新一次，目标分支上同名的检查也没过的不算（改动之前就失败的不挡合并）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import GithubWebhookEvent
from coreman.core.work_tasks import github_hooks, merge_review

# 刚推上去、刚转成正式评审：这么久之内新的检查可能还没建出来，不能当成都过了、当成没有检查。
SETTLE = github_hooks.CI_GRACE
STARTS_WITHIN = github_hooks.CI_STARTS_WITHIN
# 一项检查跑了这么久还没完，多半不会有结果了：不再等它。
HUNG_AFTER = github_hooks.CI_TIMEOUT


@dataclass(frozen=True)
class Check:
    name: str
    done: bool
    failed: bool
    url: str
    since: datetime | None
    # 外部 CI 报的提交状态：`wait_for_ci` 看不到这种。
    outside: bool = False


@dataclass(frozen=True)
class State:
    url: str
    head: str
    open: bool = True
    merged: bool = False
    conflict: bool = False
    # 没过的（名字、链接）、还在跑的、跑了太久不再等的、目标分支上也没过因而不算的。
    failed: list[tuple[str, str]] = field(default_factory=list)
    running: list[str] = field(default_factory=list)
    hung: list[str] = field(default_factory=list)
    known: list[str] = field(default_factory=list)
    # 没过的里面，外部 CI 报的提交状态。
    outside: list[str] = field(default_factory=list)
    # 冲突、检查里有没核对到的：写明是什么。
    unread: str = ""
    # 令牌没有权限看、一直核对不到的：写明是什么。
    unseen: str = ""

    @property
    def key(self) -> str:
        return merge_review.pr_key(self.url)

    @property
    def broken(self) -> bool:
        """要人动手才能往下走：有冲突，或检查都跑完了、有没过的。"""
        return self.conflict or bool(self.failed and not self.running)


def _time(row: dict[str, Any], *keys: str) -> datetime | None:
    for key in keys:
        try:
            return datetime.fromisoformat(str(row[key]))
        except (KeyError, ValueError):
            continue
    return None


async def _deploy_runs(
    client: httpx.AsyncClient, cfg: github_hooks.Config, repo: str, head: str
) -> set[str]:
    """这个提交上发布的那些运行，写成检查链接里的样子（`/runs/<编号>/`）。"""
    if not cfg.deploy:
        return set()
    path = f"/repos/{repo}/actions/runs?head_sha={head}&per_page=100"
    data = await github_hooks._get(client, cfg.token, path)
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    return {
        f"/actions/runs/{run.get('id')}/"
        for run in runs or []
        if github_hooks.deploy_env(repo, str(run.get("name") or ""), cfg.deploy)
    }


async def _checks(
    client: httpx.AsyncClient, cfg: github_hooks.Config, repo: str, head: str
) -> tuple[list[Check], str] | None:
    """这个提交上的检查和外部 CI 报的提交状态，和令牌没有权限看的是什么；读不到检查的返回 None。"""
    token = cfg.token or ""
    data = await github_hooks._get(
        client, token, f"/repos/{repo}/commits/{head}/check-runs?per_page=100"
    )
    unseen = []
    if data is None:
        # 只看得到 GitHub Actions 的，别的应用报的检查看不到。
        unseen.append("GitHub Actions 以外的检查")
        data = await github_hooks._action_jobs(client, token, repo, head, cfg.deploy)
    if not isinstance(data, dict):
        return None
    rows = list(data.get("check_runs") or [])
    rows = await github_hooks.newest_checks(client, token, repo, head, rows)
    found = [
        Check(
            name=str(row.get("name") or "check"),
            done=row.get("status") == "completed",
            failed=row.get("conclusion") in github_hooks.FAILED,
            url=str(row.get("html_url") or ""),
            since=_time(row, "started_at", "run_started_at", "created_at"),
        )
        for row in rows
    ]
    data = await github_hooks._get(
        client, token, f"/repos/{repo}/commits/{head}/status?per_page=100"
    )
    if data is None:
        unseen.append("外部 CI 报的提交状态")
    found += [
        Check(
            name=str(row.get("context") or "status"),
            done=row.get("state") != "pending",
            failed=row.get("state") in ("failure", "error"),
            url=str(row.get("target_url") or ""),
            since=_time(row, "created_at", "updated_at"),
            outside=True,
        )
        for row in (data.get("statuses") if isinstance(data, dict) else None) or []
        if not github_hooks.deploy_env(repo, str(row.get("context") or ""), cfg.deploy)
    ]
    if any(c.failed or not c.done for c in found):
        deploys = await _deploy_runs(client, cfg, repo, head)
        found = [c for c in found if not any(run in f"{c.url}/" for run in deploys)]
    return found, "、".join(unseen)


async def _failing_on(
    client: httpx.AsyncClient, cfg: github_hooks.Config, repo: str, branch: str
) -> set[str]:
    """分支最新的提交上没过的检查。"""
    path = f"/repos/{repo}/branches/{quote(branch, safe='')}"
    data = await github_hooks._get(client, cfg.token, path)
    sha = str(((data or {}).get("commit") or {}).get("sha") or "")
    read = await _checks(client, cfg, repo, sha) if sha else None
    return {c.name for c in (read[0] if read else []) if c.failed}


async def _touched(session: AsyncSession, repo: str, number: int, head: str) -> datetime | None:
    """这个 PR 最近一次开出来、推了这个提交、转成正式评审的时间；没收到事件返回 None。"""
    at: datetime | None = await session.scalar(
        select(GithubWebhookEvent.received_at)
        .where(
            GithubWebhookEvent.event == "pull_request",
            GithubWebhookEvent.repo == repo,
            GithubWebhookEvent.pr_numbers.contains([number]),
            GithubWebhookEvent.head_sha == head,
            GithubWebhookEvent.action.in_(github_hooks.HEAD_ACTIONS),
        )
        .order_by(GithubWebhookEvent.id.desc())
        .limit(1)
    )
    return at


async def read(
    session: AsyncSession,
    url: str,
    now: datetime,
    cfg: github_hooks.Config,
    client: httpx.AsyncClient,
    seen: dict[str, datetime] | None = None,
) -> State | None:
    """读 GitHub 看这个 PR 现在什么样；没配令牌、令牌看不到返回 None，没答上来抛 `Unreadable`。

    `seen`：第一次看到各个提交的时间。有的检查一直排着队、没写什么时候开始，从那时起算它等了多久。
    """
    parsed = github_hooks.parse_pr(url)
    if parsed is None or not cfg.token:
        return None
    repo, number = parsed
    pr = await github_hooks._get(client, cfg.token, f"/repos/{repo}/pulls/{number}")
    head = str((pr.get("head") or {}).get("sha") or "") if isinstance(pr, dict) else ""
    if not head:
        return None
    if pr.get("merged") or pr.get("state") == "closed":
        return State(url, head, open=False, merged=bool(pr.get("merged")))
    if pr.get("mergeable_state") == "dirty" or pr.get("mergeable") is False:
        return State(url, head, conflict=True)
    found = await _checks(client, cfg, repo, head)
    if found is None:
        return State(url, head, unread="检查")
    checks, unseen = found
    touched = await _touched(session, repo, number, head)
    fresh = now - touched if touched is not None else timedelta.max
    running = [c for c in checks if not c.done]
    first = (seen or {}).get(head) or touched or now
    hung = [c for c in running if now - (c.since or first) > HUNG_AFTER]
    waiting = [c.name for c in running if c not in hung]
    if not waiting and fresh < (SETTLE if checks else STARTS_WITHIN):
        waiting = ["刚推上去，检查还没都开始"]
    failed = [c for c in checks if c.failed]
    known: set[str] = set()
    if failed and not waiting:
        base = str((pr.get("base") or {}).get("ref") or "")
        known = await _failing_on(client, cfg, repo, base) if base else set()
    return State(
        url,
        head,
        failed=[(c.name, c.url) for c in failed if c.name not in known],
        running=waiting,
        hung=[c.name for c in hung],
        known=sorted({c.name for c in failed if c.name in known}),
        outside=[c.name for c in failed if c.outside],
        unread="" if pr.get("mergeable") is not None else "有没有冲突（GitHub 还没算出来）",
        unseen=unseen,
    )
