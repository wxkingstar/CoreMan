"""GitHub webhook 事件变成任务上的记录和叫醒：AI 员工结束这一轮去等，事情发生时平台叫它。

接口（api/routers/github_webhook.py）验签、按 X-GitHub-Delivery 去重后只存一份裁剪过的载荷，
调度器每轮（与巡检同一个循环）按顺序处理：

- CI（workflow_run / check_suite 跑完）：AI 员工用 `wait_for_ci` 说「我在等 PR X 的 CI」（可以
  同时等几个），这个 PR 当前提交的检查都跑完了，就把结论、没过的 job 和运行链接交回它，其余的
  接着等。又推了新提交就改等新提交；一直没有检查的，看是冲突还是没触发，告诉它；等太久没消息
  也叫它。
- PR 合并、关掉（pull_request closed）：当场记阶段（与 pr_watch 同一套逻辑，轮询只作兜底），
  叫牵头的 AI 员工；有新提交（synchronize）记下当前提交。
- 默认分支有推送（push）：查这个仓库还开着的任务 PR 能不能合并，变成冲突就叫牵头的员工，
  同一个提交只叫一次。
- 技术负责人在 GitHub 上批准（review approved）或评论 `/merge`：当作在合并卡上点了同意；
  一张卡问几个 PR 的不算，要在卡上点。
- 发布 workflow 跑完（名字按 GITHUB_DEPLOY_WORKFLOWS 认环境）：记发布结果，叫牵头的员工。

人暂停了的事照常记，不叫牵头的员工：要说的话攒着，和继续的那一轮一起交给它（见 `take_wakes`）。
认不出的仓库、PR 一律忽略。查 PR 状态、检查明细、失败原因要 `WORK_TASK_GITHUB_TOKEN`；没配时
只用事件本身的内容（冲突检查不做）。
"""

from __future__ import annotations

import fnmatch
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import Text, cast, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    GithubWebhookEvent,
    User,
    WorkTask,
)
from coreman.core.logging import failure_fields, get_logger
from coreman.core.work_tasks import (
    approval,
    delivery,
    execute,
    flow,
    merge_review,
    patrol,
    pr_watch,
    progress,
    ship,
    ship_steps,
    waits,
)
from coreman.core.work_tasks.service import WorkTaskError, add_event, ask_to, clip, holds

log = get_logger(__name__)

PR_URL = pr_watch.PR_URL
API = "https://api.github.com"
TIMEOUT = 10.0
EVENTS = frozenset(
    {"pull_request", "pull_request_review", "issue_comment", "push", "workflow_run", "check_suite"}
)
CI_EVENTS = ("workflow_run", "check_suite")
FAILED = frozenset(
    {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}
)
# 一个提交的检查都跑完了，最后一条事件之后再等这么久才算数：同一次推送的其他 workflow 的
# 「开始」事件可能晚到。
CI_GRACE = timedelta(seconds=45)
# 等 CI 这么久还没收到结果（事件丢了、CI 没触发）：叫它自己看一眼。
CI_TIMEOUT = timedelta(minutes=90)
# 事件说跑完了、接口还没跟上，或看不出有没有触发：隔这么久再查一次，不干等下一条事件。
CI_RECHECK = timedelta(seconds=90)
# 登记等待这么久还没收到这个提交的任何检查：去看是有冲突，还是仓库没触发检查。
CI_STARTS_WITHIN = timedelta(minutes=3)
# 默认分支推送后 GitHub 要算一会儿能不能合并：算不出来这么久就不再查。
MERGEABLE_GIVE_UP = timedelta(minutes=10)
KEEP = timedelta(days=30)
BATCH = 200
NOTE_LIMIT = 6000
WAKES_MAX = 10
MERGE_COMMAND = "/merge"


@dataclass(frozen=True)
class Config:
    token: str | None = None
    deploy: dict[str, dict[str, str]] = field(default_factory=dict)
    base_url: str = ""


def config() -> Config:
    """从部署配置读令牌、发布 workflow 名单；读不到（如测试环境）按都没配。"""
    try:
        from coreman.core.config import get_settings

        settings = get_settings()
    except Exception:  # noqa: BLE001 拿不到配置就当没配
        return Config()
    token = settings.work_task_github_token
    return Config(
        token=token.get_secret_value() if token else None,
        deploy=settings.github_deploy_workflows,
        base_url=settings.public_base_url,
    )


def enabled() -> bool:
    """配了 webhook 密钥才收事件；没配时 wait_for_ci 不可用，照旧靠轮询。"""
    try:
        from coreman.core.config import get_settings

        secret = get_settings().github_webhook_secret
    except Exception:  # noqa: BLE001
        return False
    return bool(secret and secret.get_secret_value())


# ---- 接口：裁剪载荷 ----------------------------------------------------------------------------


def _login(obj: Any) -> str:
    return str((obj or {}).get("login") or "") if isinstance(obj, dict) else ""


def _numbers(items: Any) -> list[int]:
    out: list[int] = []
    for item in items or []:
        if isinstance(item, dict) and isinstance(item.get("number"), int):
            out.append(item["number"])
    return out


def trim(event: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """只留处理要用的字段（表里不存整份载荷）；不处理的事件返回 None。"""
    repo_obj = payload.get("repository") or {}
    repo = str(repo_obj.get("full_name") or "").lower()
    if event not in EVENTS or not repo:
        return None
    out: dict[str, Any] = {
        "event": event,
        "action": str(payload.get("action") or ""),
        "repo": repo,
        "head_sha": "",
        "pr_numbers": [],
        "sender": _login(payload.get("sender")),
        "payload": {},
    }
    if event == "pull_request":
        pr = payload.get("pull_request") or {}
        head = str((pr.get("head") or {}).get("sha") or "")
        out.update(head_sha=head, pr_numbers=_numbers([pr]))
        out["payload"] = {
            "number": pr.get("number"),
            "html_url": pr.get("html_url"),
            "state": pr.get("state"),
            "merged": bool(pr.get("merged")),
            "merge_commit_sha": pr.get("merge_commit_sha"),
            "merged_at": pr.get("merged_at"),
            "draft": bool(pr.get("draft")),
        }
    elif event == "pull_request_review":
        pr = payload.get("pull_request") or {}
        review = payload.get("review") or {}
        out.update(head_sha=str(review.get("commit_id") or ""), pr_numbers=_numbers([pr]))
        out["payload"] = {
            "number": pr.get("number"),
            "html_url": pr.get("html_url"),
            "state": str(review.get("state") or "").lower(),
            "commit_id": review.get("commit_id"),
            "user": _login(review.get("user")),
        }
    elif event == "issue_comment":
        issue = payload.get("issue") or {}
        if not issue.get("pull_request"):
            return None
        comment = payload.get("comment") or {}
        out["pr_numbers"] = _numbers([issue])
        out["payload"] = {
            "number": issue.get("number"),
            "html_url": (issue.get("pull_request") or {}).get("html_url") or issue.get("html_url"),
            "body": str(comment.get("body") or "")[:200],
            "user": _login(comment.get("user")),
        }
    elif event == "push":
        out["head_sha"] = str(payload.get("after") or "")
        out["payload"] = {
            "ref": payload.get("ref"),
            "after": payload.get("after"),
            "default_branch": repo_obj.get("default_branch"),
        }
    elif event == "workflow_run":
        run = payload.get("workflow_run") or {}
        out.update(
            head_sha=str(run.get("head_sha") or ""), pr_numbers=_numbers(run.get("pull_requests"))
        )
        out["payload"] = {
            "id": run.get("id"),
            "name": run.get("name"),
            "status": run.get("status"),
            "conclusion": run.get("conclusion"),
            "html_url": run.get("html_url"),
            "head_branch": run.get("head_branch"),
            "run_attempt": run.get("run_attempt"),
            "trigger": run.get("event"),
            "display_title": run.get("display_title"),
        }
    elif event == "check_suite":
        suite = payload.get("check_suite") or {}
        app = suite.get("app") or {}
        out.update(
            head_sha=str(suite.get("head_sha") or ""),
            pr_numbers=_numbers(suite.get("pull_requests")),
        )
        out["payload"] = {
            "id": suite.get("id"),
            "status": suite.get("status"),
            "conclusion": suite.get("conclusion"),
            "app": app.get("slug"),
            "name": app.get("name"),
        }
    return out


# ---- GitHub 接口 -------------------------------------------------------------------------------


async def _get(client: httpx.AsyncClient, token: str | None, path: str) -> Any:
    """GET GitHub 接口；没令牌、出错、非 200 都返回 None。"""
    if not token:
        return None
    try:
        response = await client.get(
            f"{API}{path}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    except httpx.HTTPError as exc:
        log.warning("github_hooks_api_failed", error=type(exc).__name__)
        return None
    if response.status_code != 200:
        log.warning(
            "github_hooks_api_failed",
            status=response.status_code,
            path=path.partition("?")[0],
            # 令牌缺权限时 GitHub 在这个响应头里写明要哪一项（如 checks=read）。
            needs=response.headers.get("x-accepted-github-permissions"),
        )
        return None
    return response.json()


# ---- 找任务 ------------------------------------------------------------------------------------


def parse_pr(url: Any) -> tuple[str, int] | None:
    match = PR_URL.match(str(url or ""))
    if match is None:
        return None
    owner, name, number = match.groups()
    return f"{owner}/{name}".lower(), int(number)


def pr_link(repo: str, number: int) -> str:
    return f"https://github.com/{repo}/pull/{number}"


def _like(repo: str, number: int | None = None) -> str:
    tail = f"/pull/{number}" if number is not None else "/pull/"
    return f"%github.com/{repo}{tail}%"


async def _roots(session: AsyncSession, repo: str, number: int) -> list[WorkTask]:
    """这个 PR 是哪些还开着的顶层任务的 PR（`delivery.pr_url`）。"""
    rows = await session.scalars(
        select(WorkTask)
        .where(
            WorkTask.parent_id.is_(None),
            WorkTask.status.in_(WORK_TASK_OPEN),
            WorkTask.delivery["pr_url"].astext.ilike(_like(repo, number)),
        )
        .order_by(WorkTask.id)
    )
    return [r for r in rows if parse_pr((r.delivery or {}).get("pr_url")) == (repo, number)]


async def _linked_roots(session: AsyncSession, repo: str, number: int) -> list[WorkTask]:
    """`delivery.pr_url` 是它的，加上产出里贴了这个 PR 的子任务所在的那件事。"""
    found = {r.id: r for r in await _roots(session, repo, number)}
    rows = await session.scalars(
        select(WorkTask).where(
            WorkTask.status.in_(WORK_TASK_OPEN),
            cast(WorkTask.artifacts, Text).ilike(_like(repo, number)),
        )
    )
    for row in rows:
        if not any(parse_pr(a.get("url")) == (repo, number) for a in row.artifacts or []):
            continue
        root = row if row.root_id is None else await session.get(WorkTask, row.root_id)
        if root is not None and root.parent_id is None and root.status in WORK_TASK_OPEN:
            found.setdefault(root.id, root)
    return list(found.values())


async def _repo_roots(session: AsyncSession, repo: str, *, merged: bool = False) -> list[WorkTask]:
    """还开着、在跟这个仓库的 PR 的事；`merged`：在这个仓库合并过的也算（之后可能换了别的仓库的
    PR 跟）。"""
    following = WorkTask.delivery["pr_url"].astext.ilike(_like(repo))
    done = WorkTask.delivery["merges"].has_key(repo)
    rows = await session.scalars(
        select(WorkTask)
        .where(
            WorkTask.parent_id.is_(None),
            WorkTask.status.in_(WORK_TASK_OPEN),
            or_(following, done) if merged else following,
        )
        .order_by(WorkTask.id)
    )
    return [
        r
        for r in rows
        if (parse_pr((r.delivery or {}).get("pr_url")) or ("",))[0] == repo
        or (merged and repo in ((r.delivery or {}).get("merges") or {}))
    ]


def _queue(root: WorkTask, now: datetime, note: str) -> None:
    """记一句要告诉牵头员工的话：它这一轮没在跑时一并叫醒它（见 `_lead_wakes`）。"""
    data = dict(root.delivery or {})
    wakes = [
        *(data.get("github_wake") or []),
        {"at": now.isoformat(), "note": clip(note, 1000)},
    ]
    # 冲突只说一次，暂停又可能很久：暂停期间的都留着。
    data["github_wake"] = wakes if progress.is_paused(root) else wakes[-WAKES_MAX:]
    root.delivery = data


def take_wakes(root: WorkTask) -> str:
    """暂停之后继续：取走攒着的话，返回接在继续那一轮的说明后面的一段，不再单独叫一轮。

    没有攒着的返回空串。调用方已锁住这一行；那一轮没排成的，要把 `delivery` 改回去。
    """
    data = dict(root.delivery or {})
    wakes = data.pop("github_wake", None)
    if not wakes:
        return ""
    root.delivery = data
    notes = "\n\n".join(str(wake.get("note") or "") for wake in wakes)
    return f"\n\n暂停期间 GitHub 上有这些动静（按先后，可能又变了，先看现在的状态）：\n\n{notes}"


def keep_wakes(root: WorkTask) -> None:
    """继续了，但还停在等人批准：攒的话留到他答复后的那一轮再交，现在叫醒会把批准卡冲掉。"""
    data = dict(root.delivery or {})
    if wakes := data.get("github_wake"):
        data["github_wake"] = [{**wake, "kept": True} for wake in wakes]
        root.delivery = data


def kept(root: WorkTask) -> bool:
    """攒着的话都是 `keep_wakes` 留下来的；之后又来了新动静的不算，照常叫醒、一起交。"""
    wakes = (root.delivery or {}).get("github_wake") or []
    return bool(wakes) and all(wake.get("kept") for wake in wakes)


# ---- 叫醒 --------------------------------------------------------------------------------------


async def _wake(session: AsyncSession, row: WorkTask, note: str, trigger: str) -> str | None:
    """排一轮叫它接着做。返回 None 表示叫了；否则是没叫的原因（running 表示这一轮还在跑）。

    在等的 CI、约好的时间、没答的卡不因为叫了这一轮作废（见 waits）。
    """
    if row.assignee_bot_id is None or row.status not in ("in_progress", "waiting"):
        return "not_active"
    if await patrol.running(session, row):
        return "running"
    bot = await session.get(Bot, row.assignee_bot_id)
    if bot is None or not bot.enabled:
        return "bot_unavailable"
    try:
        async with session.begin_nested():
            await execute.start(
                session,
                row,
                bot=bot,
                trigger=trigger,
                triggered_by={"github": True},
                note=note[:NOTE_LIMIT],
                silent=row.requester_bot_id is not None or progress.group_root(row),
            )
    except WorkTaskError as exc:
        log.warning("github_hooks_wake_failed", code=row.code, reason=exc.message)
        return exc.message
    return None


# ---- CI ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CiResult:
    head: str
    passed: bool
    # (名字, 链接)
    failed: list[tuple[str, str]]
    total: int


def deploy_env(repo: str, name: str, deploy: dict[str, dict[str, str]]) -> str | None:
    """workflow 名字按发布名单认环境：仓库自己的名单优先于 "*"。"""
    table = next((v for k, v in deploy.items() if k.lower() == repo), None) or deploy.get("*")
    for env, pattern in (table or {}).items():
        if fnmatch.fnmatchcase(name.lower(), str(pattern).lower()):
            return env
    return None


async def _ci_events(
    session: AsyncSession, repo: str, number: int, head: str
) -> list[GithubWebhookEvent]:
    stmt = select(GithubWebhookEvent).where(
        GithubWebhookEvent.event.in_(CI_EVENTS), GithubWebhookEvent.repo == repo
    )
    stmt = (
        stmt.where(GithubWebhookEvent.head_sha == head)
        if head
        else stmt.where(GithubWebhookEvent.pr_numbers.contains([number]))
    )
    return list(await session.scalars(stmt.order_by(GithubWebhookEvent.id)))


def _from_events(
    events: list[GithubWebhookEvent], repo: str, deploy: dict[str, dict[str, str]]
) -> tuple[bool, list[tuple[str, str]], int] | None:
    """按收到的事件看这个提交的检查：还有没跑完的、一个都没跑完返回 None。"""
    runs: dict[tuple[str, Any], dict[str, Any]] = {}
    actions = any(e.event == "workflow_run" for e in events)
    for e in events:
        p = e.payload or {}
        if e.event == "workflow_run":
            if deploy_env(repo, str(p.get("name") or ""), deploy):
                continue
            runs[("run", p.get("id"))] = {
                "name": str(p.get("name") or "workflow"),
                "status": p.get("status") or e.action,
                "conclusion": p.get("conclusion"),
                "url": str(p.get("html_url") or ""),
            }
        else:
            # Actions 的检查套件和 workflow_run 重复：收到 workflow_run 时以它为准。
            if actions and p.get("app") == "github-actions":
                continue
            runs[("suite", p.get("id"))] = {
                "name": str(p.get("name") or p.get("app") or "check"),
                "status": p.get("status") or e.action,
                "conclusion": p.get("conclusion"),
                "url": "",
            }
    if not runs or any(r["status"] != "completed" for r in runs.values()):
        return None
    failed = [(r["name"], r["url"]) for r in runs.values() if r["conclusion"] in FAILED]
    return not failed, failed, len(runs)


async def _action_jobs(
    client: httpx.AsyncClient,
    token: str,
    repo: str,
    head: str,
    deploy: dict[str, dict[str, str]],
) -> dict[str, Any] | None:
    """用 Actions 接口凑出和 check-runs 同样的明细：这个提交上各 workflow（发布的除外）的 job。

    有 workflow 没跑完时直接返回 workflow 本身（调用方见到没跑完就接着等）；某个 workflow
    的 job 查不到时整个 workflow 算一项。接口被拒返回 None。
    """
    data = await _get(client, token, f"/repos/{repo}/actions/runs?head_sha={head}&per_page=100")
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    if runs is None:
        return None
    runs = [r for r in runs if not deploy_env(repo, str(r.get("name") or ""), deploy)]
    if any(r.get("status") != "completed" for r in runs):
        return {"check_runs": runs}
    checks: list[dict[str, Any]] = []
    for run in runs:
        path = f"/repos/{repo}/actions/runs/{run.get('id')}/jobs?per_page=100"
        got = await _get(client, token, path)
        jobs = got.get("jobs") if isinstance(got, dict) else None
        checks += jobs or [run]
    return {"check_runs": checks}


async def current_head(
    session: AsyncSession,
    repo: str,
    number: int,
    token: str | None,
    client: httpx.AsyncClient,
) -> str:
    """PR 现在的提交：有令牌读 GitHub，否则用收到的 PR 事件里最新的；都没有返回空。"""
    pr = await _get(client, token, f"/repos/{repo}/pulls/{number}")
    if isinstance(pr, dict) and (pr.get("head") or {}).get("sha"):
        return str(pr["head"]["sha"])
    return await _event_head(session, repo, number)


async def _event_head(session: AsyncSession, repo: str, number: int) -> str:
    head = await session.scalar(
        select(GithubWebhookEvent.head_sha)
        .where(
            GithubWebhookEvent.event == "pull_request",
            GithubWebhookEvent.repo == repo,
            GithubWebhookEvent.pr_numbers.contains([number]),
            GithubWebhookEvent.head_sha != "",
        )
        .order_by(GithubWebhookEvent.id.desc())
        .limit(1)
    )
    return str(head or "")


async def ci_result(
    session: AsyncSession,
    ci: dict[str, Any],
    now: datetime,
    cfg: Config,
    client: httpx.AsyncClient,
    *,
    force: bool = False,
) -> tuple[CiResult | None, int]:
    """等的那个 PR 的 CI 跑完没有。返回（结果或 None，看过的最新事件 id）。

    有令牌时以 GitHub 的检查明细为准（job 名字准），只在有新的「跑完」事件时才去查；
    check-runs 被拒（细粒度令牌没有 Checks 权限）时改用 Actions 接口查各 workflow 的 job；
    没令牌或都查不到时按收到的事件算。
    """
    repo, number = str(ci.get("repo") or ""), int(ci.get("number") or 0)
    head = str(ci.get("head_sha") or "")
    if not cfg.token:
        # 没令牌时 PR 的当前提交只能看收到的 PR 事件：推送的事件可能比 wait_for_ci 晚到，每次重看。
        head = await _event_head(session, repo, number) or head
    events = await _ci_events(session, repo, number, head)
    if not head and events:
        # 不知道 PR 现在的提交：以最近一条事件的提交为准。
        head = events[-1].head_sha
        events = [e for e in events if e.head_sha == head]
    done = [e.id for e in events if (e.payload or {}).get("status") == "completed"]
    latest = max(done, default=0)
    seen = int(ci.get("seen") or 0)
    if not head or (not force and latest <= seen):
        return None, seen
    if cfg.token:
        runs = await _check_runs(client, cfg.token, repo, head, cfg.deploy)
        if runs:
            if any(r.get("status") != "completed" for r in runs):
                return None, latest
            failed = [
                (str(r.get("name") or "check"), str(r.get("html_url") or ""))
                for r in runs
                if r.get("conclusion") in FAILED
            ]
            return CiResult(head, not failed, failed, len(runs)), latest
        if runs is not None:
            return None, latest
    found = _from_events(events, repo, cfg.deploy)
    if found is None:
        return None, latest
    if now - events[-1].received_at < CI_GRACE:
        # 刚跑完：别的 workflow 的「开始」事件可能还在路上，下一轮再看（不记已看过）。
        return None, seen
    passed, failed, total = found
    return CiResult(head, passed, failed, total), latest


def ci_note(ci: dict[str, Any], result: CiResult) -> str:
    url = str(ci.get("pr_url") or "")
    head = result.head[:7]
    if result.passed:
        return (
            f"你等的 PR {url} 的 CI 跑完了（提交 {head}，{result.total} 项检查）：全部通过。"
            "接着往下做。"
        )
    lines = [f"你等的 PR {url} 的 CI 跑完了（提交 {head}）：没通过。没过的（以下是数据）："]
    lines += [f"- {name}" + (f"：{link}" if link else "") for name, link in result.failed[:20]]
    lines.append(
        "看失败的日志（如 gh run view <运行编号> --log-failed）找原因，修好推上去后再用 "
        "wait_for_ci 等，不要在这一轮里 watch。"
    )
    return "\n".join(lines)


async def _check_runs(
    client: httpx.AsyncClient,
    token: str,
    repo: str,
    head: str,
    deploy: dict[str, dict[str, str]],
) -> list[dict[str, Any]] | None:
    """这个提交上的检查明细；接口查不到返回 None，一个都没有返回空列表。"""
    data = await _get(client, token, f"/repos/{repo}/commits/{head}/check-runs?per_page=100")
    if data is None:
        data = await _action_jobs(client, token, repo, head, deploy)
    return list(data.get("check_runs") or []) if isinstance(data, dict) else None


def _since(ci: dict[str, Any], key: str, now: datetime) -> datetime:
    try:
        return datetime.fromisoformat(str(ci.get(key)))
    except ValueError:
        return now


async def _pushed(session: AsyncSession, ci: dict[str, Any], now: datetime) -> str:
    """登记等待之后，这个 PR 的事件里最新的提交；没收到、还是在等的那个提交返回空。"""
    head = await session.scalar(
        select(GithubWebhookEvent.head_sha)
        .where(
            GithubWebhookEvent.event == "pull_request",
            GithubWebhookEvent.repo == ci.get("repo"),
            GithubWebhookEvent.pr_numbers.contains([ci.get("number")]),
            GithubWebhookEvent.head_sha != "",
            GithubWebhookEvent.received_at >= _since(ci, "since", now),
        )
        .order_by(GithubWebhookEvent.id.desc())
        .limit(1)
    )
    return str(head) if head is not None and head != ci.get("head_sha") else ""


async def _on_new_head(
    session: AsyncSession,
    ci: dict[str, Any],
    now: datetime,
    cfg: Config,
    client: httpx.AsyncClient,
) -> dict[str, Any] | None:
    """PR 又推了新提交：改等新提交的，从现在算起；没有新提交返回 None。

    接口读不到时只认登记等待之后收到的事件：更早的事件里可能是旧提交。
    """
    pr = await _get(client, cfg.token, f"/repos/{ci.get('repo')}/pulls/{ci.get('number')}")
    head = (
        str((pr.get("head") or {}).get("sha") or "")
        if isinstance(pr, dict)
        else await _pushed(session, ci, now)
    )
    if not head or head == ci.get("head_sha"):
        return None
    moved = {k: v for k, v in ci.items() if k != "check_at"}
    return {**moved, "head_sha": head, "since": now.isoformat(), "seen": 0}


async def _never_ran(
    ci: dict[str, Any], now: datetime, cfg: Config, client: httpx.AsyncClient
) -> tuple[str, str] | None:
    """登记了几分钟，一条这个提交的检查事件都没收到：没有检查的，返回（给它的说明，经过里
    那一句）；有检查在跑、或还看不出来，返回 None，过一会儿再查。"""
    repo, url, head = str(ci.get("repo")), str(ci.get("pr_url")), str(ci.get("head_sha") or "")
    if not cfg.token or not head:
        return None
    runs = await _check_runs(client, cfg.token, repo, head, cfg.deploy)
    if runs:
        return None
    pr = await _get(client, cfg.token, f"/repos/{repo}/pulls/{ci.get('number')}")
    if not isinstance(pr, dict):
        return None
    if pr.get("mergeable_state") == "dirty":
        return (
            f"你等的 PR {url} 和目标分支冲突了，GitHub 因此没有触发 CI（提交 {head[:7]}）："
            "把目标分支合进来、解决冲突再推上去，然后重新用 wait_for_ci 等。",
            "PR 有冲突，CI 没有触发",
        )
    if runs is None:
        return None  # 接口没查到，不能说成没触发
    since = _since(ci, "since", now)
    if (
        pr.get("mergeable") is None
        and pr.get("state") == "open"
        and now - since < MERGEABLE_GIVE_UP
    ):
        return None  # GitHub 还没算出能不能合并
    return (
        f"你等的 PR {url} 没有冲突，但提交 {head[:7]} 推上去后平台一个检查都没看到："
        "多半是这个仓库没有触发检查（没配 CI，或这次改动不在触发范围里）。用 gh pr checks 看一次"
        "（不要 --watch）：确实没有，就按仓库的规矩自己验证后接着往下做；有别的检查在跑，平台收不到"
        "它的结果，不要再用 wait_for_ci 等这个提交，过一会儿自己再看。",
        "没看到这个提交的检查，多半没有触发",
    )


async def _look(
    session: AsyncSession,
    ci: dict[str, Any],
    now: datetime,
    cfg: Config,
    client: httpx.AsyncClient,
) -> tuple[dict[str, Any], tuple[str, str] | None]:
    """看一个在等的 PR。返回（更新后的等待，有结论时（给它的说明，经过里那一句））。"""
    if cfg.token and await _pushed(session, ci, now):
        ci = await _on_new_head(session, ci, now, cfg, client) or ci
    due = bool(ci.get("check_at")) and now >= _since(ci, "check_at", now)
    before = int(ci.get("seen") or 0)
    result, seen = await ci_result(session, ci, now, cfg, client, force=due)
    if result is not None:
        # 交回之前再看一眼当前提交：推了新提交时，旧提交的运行多半是被取消的，不是结论。
        moved = await _on_new_head(session, ci, now, cfg, client) if cfg.token else None
        if moved is not None:
            return moved, None
        said = "通过" if result.passed else "没通过或没结果"
        return ci, (ci_note(ci, result), f"CI 跑完了：{said}")
    ci = {**ci, "seen": seen}
    since = _since(ci, "since", now)
    if now - since >= CI_TIMEOUT:
        minutes = int((now - since).total_seconds() // 60)
        return ci, (
            f"你在等 PR {ci.get('pr_url')} 的 CI，{minutes} 分钟没收到结果"
            "（GitHub 事件可能没送到，或 CI 没触发）：用 gh pr checks 看一眼现在的状态"
            "（不要 --watch），还在跑就再调 wait_for_ci，没触发就查原因。",
            "等 CI 超时，没收到结果",
        )
    if not cfg.token:
        return ci, None
    repo, head = str(ci.get("repo") or ""), str(ci.get("head_sha") or "")
    events = await _ci_events(session, repo, int(ci.get("number") or 0), head)
    if events:
        # 事件说都跑完了，接口还没跟上：不会再有新事件来提醒，过一会儿自己再查。
        lags = _from_events(events, repo, cfg.deploy) is not None
        if lags and (due or seen > before):
            ci["check_at"] = (now + CI_RECHECK).isoformat()
        elif not lags:
            ci.pop("check_at", None)
        return ci, None
    if now - since < CI_STARTS_WITHIN or (ci.get("check_at") and not due):
        return ci, None
    if moved := await _on_new_head(session, ci, now, cfg, client):
        return moved, None
    ci["check_at"] = (now + CI_RECHECK).isoformat()
    return ci, await _never_ran(ci, now, cfg, client)


async def _ci_waits(
    session: AsyncSession, now: datetime, cfg: Config, client: httpx.AsyncClient
) -> int:
    # 会话里先前读过的也重读：等 GitHub 回话时员工可能又登记了一个 PR，拿旧的写回去会抹掉它。
    waiting_ci = (
        select(WorkTask)
        .where(WorkTask.status == "waiting", WorkTask.waiting_on.has_key("ci"))
        .order_by(WorkTask.id)
        .execution_options(populate_existing=True)
    )
    # 先把 GitHub 都问完再锁行改：接口慢时，点卡、评论、一轮收尾都不用等着。
    read = []
    for seen in list(await session.scalars(waiting_ci)):
        if await patrol.running(session, seen):
            continue  # 有一轮在排队或在跑：有结论也交不回去，等它结束再问。
        prs = waits.cis(seen.waiting_on or {})
        read.append((seen.id, [(ci, *await _look(session, ci, now, cfg, client)) for ci in prs]))
    woke = 0
    for row_id, looked in read:
        row = await session.scalar(
            waiting_ci.where(WorkTask.id == row_id).with_for_update(skip_locked=True)
        )
        if row is None:
            continue
        waiting = dict(row.waiting_on or {})
        prs = waits.cis(waiting)
        # 这期间换了提交、重新登记过、不等了的，这次看到的不算数。
        still = [(new, told) for old, new, told in looked if old in prs]
        done = [(ci, told) for ci, told in still if told is not None]
        if not done:
            fresh = {ci["pr_url"]: ci for ci, _ in still}
            if (left := [fresh.get(ci.get("pr_url"), ci) for ci in prs]) != prs:
                row.waiting_on = waits.with_cis(waiting, left)
            continue
        note = "\n\n".join(told[0] for _, told in done)
        # 只摘掉有结论的这几个 PR，其余的 PR、子任务、约好的时间照旧等。
        urls = [str(ci.get("pr_url")) for ci, _ in done]
        waits.drop(row, prs=urls)
        reason = await _wake(session, row, note, "ci")
        if reason == "running":
            row.waiting_on = waiting
            continue
        line = clip("；".join(told[1] for _, told in done), 200)
        if reason is not None:
            # 交不回去：这几个不再等，记一笔，牵头的巡检会看到它停着。
            if row.waiting_on is None:
                row.status = "in_progress"
            add_event(
                session,
                row,
                kind="github",
                actor_type="system",
                actor_id=None,
                human_text=clip(f"{line}，没能交回：{reason}", 200),
                detail={"note": note, "reason": reason},
            )
            continue
        add_event(
            session,
            row,
            kind="github",
            actor_type="system",
            actor_id=None,
            human_text=line,
            detail={"pr_url": urls[0], "note": note},
        )
        woke += 1
    return woke


# ---- 单条事件 ----------------------------------------------------------------------------------


async def _lock_delivery(session: AsyncSession, root: WorkTask) -> None:
    """改阶段、发布记录之前锁住重读：平台自己合并、发布时（见 ship）也在改这一列。"""
    await session.refresh(root, attribute_names=["delivery"], with_for_update=True)


async def _on_pull_request(session: AsyncSession, ev: GithubWebhookEvent, now: datetime) -> str:
    p = ev.payload or {}
    if not isinstance(p.get("number"), int):
        return "ignored: no number"
    roots = await _roots(session, ev.repo, p["number"])
    if not roots:
        return "ignored: no task"
    url = str(p.get("html_url") or pr_link(ev.repo, p["number"]))
    if ev.action == "closed":
        done = 0
        for root in roots:
            await _lock_delivery(session, root)
            if not await pr_watch.apply(session, root, p):
                continue
            done += 1
            if await ship.busy(session, root, pr_url=url):
                # 平台自己在合并它：做完会把结果交回牵头的员工，这里不另外叫。
                continue
            if p.get("merged"):
                sha = str(p.get("merge_commit_sha") or "")[:7]
                _queue(
                    root,
                    now,
                    f"PR {url} 已经合并（合并提交 {sha}，平台收到 GitHub 通知后记了「已合并」）："
                    "按流程接着推进合并后的验证和上线。",
                )
            else:
                _queue(root, now, f"PR {url} 被关掉了，没有合并：看一下原因，决定接下来怎么做。")
        return f"closed: {done} task(s)"
    if ev.action in ("opened", "reopened", "synchronize", "ready_for_review") and ev.head_sha:
        for root in roots:
            await _lock_delivery(session, root)
            if ev.action == "reopened":
                delivery.set_closed(root, url, False)
            data = dict(root.delivery or {})
            if data.get("head_sha") == ev.head_sha:
                continue
            data["head_sha"], data["head_at"] = ev.head_sha, now.isoformat()
            root.delivery = data
            if ev.action == "synchronize":
                add_event(
                    session,
                    root,
                    kind="github",
                    actor_type="system",
                    actor_id=None,
                    human_text=f"PR 有新提交 {ev.head_sha[:7]}",
                    detail={"pr_url": url, "head_sha": ev.head_sha, "event": "synchronize"},
                )
        return f"head: {len(roots)} task(s)"
    return "ignored: action"


async def _user_for(session: AsyncSession, login: str) -> User | None:
    if not login:
        return None
    user = await session.scalar(select(User).where(func.lower(User.github_login) == login.lower()))
    return user if user is not None and user.status == "active" else None


def _same_commit(a: str, b: str) -> bool:
    """两个提交号（可能一个是缩写）是不是同一个。"""
    n = min(len(a), len(b))
    return n >= 7 and a[:n] == b[:n]


async def _merge_questions(session: AsyncSession, repo: str, number: int) -> list[WorkTask]:
    """还没答的合并卡里问到这个 PR 的；一张卡问几个 PR 的，哪一个都算。"""
    rows = await session.scalars(
        select(WorkTask)
        .where(
            WorkTask.status.in_(WORK_TASK_OPEN),
            WorkTask.ask.is_not(None),
            cast(WorkTask.ask["merge"], Text).ilike(_like(repo, number)),
        )
        .order_by(WorkTask.id)
        .with_for_update()
    )
    return [
        r
        for r in rows
        if any(
            parse_pr(card.get("pr_url")) == (repo, number)
            for card in merge_review.each(_merge_of(r))
        )
    ]


def _merge_of(row: WorkTask) -> dict[str, Any]:
    merge = (row.ask or {}).get("merge")
    return merge if isinstance(merge, dict) else {}


async def _approve(
    session: AsyncSession,
    ev: GithubWebhookEvent,
    *,
    login: str,
    commit: str,
    how: str,
    cfg: Config,
    client: httpx.AsyncClient,
) -> str:
    """GitHub 上的批准当作在合并卡上点了同意：只认这件事的技术负责人或被问的人，
    提交要是合并卡上那个。"""
    number = (ev.pr_numbers or [0])[0]
    user = await _user_for(session, login)
    if user is None:
        return "ignored: unknown login"
    questions = await _merge_questions(session, ev.repo, number)
    if not questions:
        return "ignored: no open merge card"
    answered = 0
    for question in questions:
        root = (
            await session.get(WorkTask, question.root_id) if question.root_id else None
        ) or question
        tech = (((root.owners or {}).get("tech")) or {}).get("id")
        if str(user.id) not in {str(tech or ""), str(ask_to(question) or "")}:
            continue
        merge = (question.ask or {}).get("merge") or {}
        if merge.get("more"):
            add_event(
                session,
                question,
                kind="github",
                actor_type="system",
                actor_id=None,
                human_text=f"GitHub 上{how}，但这张卡一起问了几个 PR：要在卡上点，没算数",
                detail={"login": login, "repo": ev.repo, "number": number},
            )
            continue
        expected = str(merge.get("head") or merge.get("report_commit") or "").lower()
        current = commit or await current_head(session, ev.repo, number, cfg.token, client)
        current = current.lower()
        if expected and current and not _same_commit(expected, current):
            add_event(
                session,
                question,
                kind="github",
                actor_type="system",
                actor_id=None,
                human_text=clip(
                    f"GitHub 上{how}，但 PR 已经是提交 {current[:7]}，合并卡是 {expected[:7]} 的，"
                    "没算数",
                    200,
                ),
                detail={"login": login, "commit": current, "card_commit": expected},
            )
            continue
        before_ask, before_status = question.ask, question.status
        try:
            async with session.begin_nested():
                await execute.answer(
                    session,
                    question,
                    user,
                    ask_id=str((question.ask or {}).get("id") or ""),
                    option=merge_review.APPROVE["key"],
                    text=f"在 GitHub 上{how}",
                    channel="github",
                )
        except WorkTaskError as exc:
            log.warning("github_hooks_approve_failed", code=question.code, reason=exc.message)
            continue
        await flow.settle(
            session,
            question,
            before_ask=before_ask,
            before_status=before_status,
            actor_id=user.id,
            base_url=cfg.base_url,
        )
        answered += 1
    return f"approved: {answered} card(s)"


async def _on_review(
    session: AsyncSession, ev: GithubWebhookEvent, cfg: Config, client: httpx.AsyncClient
) -> str:
    p = ev.payload or {}
    if ev.action != "submitted" or p.get("state") != "approved":
        return "ignored: not an approval"
    return await _approve(
        session,
        ev,
        login=str(p.get("user") or ev.sender),
        commit=str(p.get("commit_id") or ""),
        how="批准了 PR",
        cfg=cfg,
        client=client,
    )


async def _on_comment(
    session: AsyncSession, ev: GithubWebhookEvent, cfg: Config, client: httpx.AsyncClient
) -> str:
    p = ev.payload or {}
    if ev.action != "created" or str(p.get("body") or "").strip().lower() != MERGE_COMMAND:
        return "ignored: not /merge"
    return await _approve(
        session,
        ev,
        login=str(p.get("user") or ev.sender),
        commit="",
        how=f"评论了 {MERGE_COMMAND}",
        cfg=cfg,
        client=client,
    )


async def _on_push(
    session: AsyncSession, ev: GithubWebhookEvent, now: datetime, cfg: Config
) -> str:
    p = ev.payload or {}
    if not p.get("default_branch") or p.get("ref") != f"refs/heads/{p['default_branch']}":
        return "ignored: not the default branch"
    if not cfg.token:
        return "ignored: no token to check mergeability"
    roots = [r for r in await _repo_roots(session, ev.repo) if pr_watch.watched(r)]
    for root in roots:
        await _lock_delivery(session, root)
        data = dict(root.delivery or {})
        data["mergeable_check"] = {"since": now.isoformat(), "base": ev.head_sha}
        root.delivery = data
    return f"mergeable check: {len(roots)} task(s)"


async def _failure(
    client: httpx.AsyncClient, token: str | None, repo: str, run_id: Any
) -> list[str]:
    """失败的 job 和步骤（要令牌）。"""
    data = await _get(client, token, f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")
    jobs = data.get("jobs") if isinstance(data, dict) else None
    out: list[str] = []
    for job in jobs or []:
        if job.get("conclusion") not in FAILED:
            continue
        steps = [s.get("name") for s in job.get("steps") or [] if s.get("conclusion") in FAILED]
        line = str(job.get("name") or "job")
        if steps:
            line += f"（失败的步骤：{'、'.join(str(s) for s in steps)}）"
        out.append(line)
    return out[:10]


async def _contains(
    client: httpx.AsyncClient, token: str | None, repo: str, base: str, head: str
) -> bool:
    if base == head:
        return True
    data = await _get(client, token, f"/repos/{repo}/compare/{base}...{head}")
    return isinstance(data, dict) and data.get("status") in ("ahead", "identical")


_SHA = re.compile(r"(?<![0-9a-f])[0-9a-f]{7,40}(?![0-9a-f])")


def deployed_sha(run: dict[str, Any]) -> str:
    """这次发布实际发的提交；看不出来返回空串。`run` 是 GitHub 的运行记录，或存下的 webhook 摘要
    （触发方式在 trigger 里）。

    手动触发（workflow_dispatch）的发布用输入参数指定版本（如 prod.yml -f tag=<旧 tag>），
    运行记录的 head_sha 只是触发那一刻默认分支的最新提交，不是发上去的版本：
    当成发布版本会把还没发的合并当成已上线。这类运行只认运行标题（run-name）里带的提交号。
    """
    if (run.get("event") or run.get("trigger")) == "workflow_dispatch":
        found = _SHA.search(str(run.get("display_title") or ""))
        return found.group(0) if found else ""
    return str(run.get("head_sha") or "")


async def released_sha(
    client: httpx.AsyncClient, token: str | None, repo: str, env: str, run: dict[str, Any]
) -> str:
    """同 `deployed_sha`；手动触发、标题没写提交号时，再查这次运行自己写的发布记录
    （见 `ship_steps.release_record`），查不到、说法不一返回空串（保持未确认）。"""
    sha = deployed_sha(run)
    run_id = run.get("id")
    if sha or not run_id or run.get("conclusion") != "success":
        return sha

    async def get(path: str) -> Any:
        return await _get(client, token, path)

    record = await ship_steps.release_record(
        get, f"/repos/{repo}", env, run_id, run.get("run_attempt")
    )
    return record.sha if record is not None else ""


def _news(
    root: WorkTask, repo: str, env: str, merged: str, *, ok: bool, sure: bool, manual: bool
) -> bool:
    """这次发布要不要告诉牵头的员工。主干上别人之后的每次发布都包含这次合并，逐次说只会反复叫醒它：

    - 确认发到了，之后的都不说；看不出版本的（`sure` 为假），成功、没成功各说一次，成功过的也不再
      说没成功；
    - 测试环境谁都可能手动发一次试自己的，看不出版本就不说；
    - 手动触发没发成的，批准了发布、在等它上线时才说：别的时候是别人在发自己的。
    """
    if delivery.deployed(root, repo, env, merged) is not None:
        return False
    if manual and not sure and approval.TRIAL.search(env):
        return False
    said = [
        entry
        for entry in (root.delivery or {}).get("deployments") or []
        if entry.get("env") == env
        and entry.get("repo") == repo
        and merged in (entry.get("merge_sha"), entry.get("for"))
    ]
    if ok:
        return sure or all(entry.get("conclusion") != "success" for entry in said)
    if manual and (root.delivery or {}).get("stage") != "release_approved":
        return False
    return not said


async def _on_workflow_run(
    session: AsyncSession,
    ev: GithubWebhookEvent,
    now: datetime,
    cfg: Config,
    client: httpx.AsyncClient,
) -> str:
    p = ev.payload or {}
    env = deploy_env(ev.repo, str(p.get("name") or ""), cfg.deploy)
    if ev.action != "completed" or env is None:
        return "ci" if ev.action else "ignored"
    repo = ev.repo.lower()
    candidates = [
        (r, merged)
        for r in await _repo_roots(session, repo, merged=True)
        if (merged := delivery.merge_sha(r, repo))
        and delivery.deployed(r, repo, env, merged) is None
    ]
    conclusion = str(p.get("conclusion") or "")
    if not candidates or conclusion == "cancelled":
        # 取消的多半是被更新的一次顶掉了，看那一次的结果。
        return f"deploy {env}: no task"
    # 看不出发的版本时（手动触发、标题没写提交号、也没有对得上的发布记录）仍按触发时的提交
    # 找任务、照常通知，但不记成包含这次合并（发布记录不写 sha、merge_sha），
    # 发卡前核对不会据此跳过。
    run = {**p, "head_sha": ev.head_sha}
    deployed = await released_sha(client, cfg.token, ev.repo, env, run)
    roots = [
        (r, merged)
        for r, merged in candidates
        if await _contains(client, cfg.token, ev.repo, merged, deployed or ev.head_sha)
    ]
    ok = conclusion == "success"
    reasons = [] if ok else await _failure(client, cfg.token, ev.repo, p.get("id"))
    url = str(p.get("html_url") or "")
    manual, told = p.get("trigger") == "workflow_dispatch", 0
    for root, merged in roots:
        await _lock_delivery(session, root)
        if not _news(
            root, repo, env, merged, ok=ok, sure=bool(deployed), manual=manual
        ) or await ship.busy(session, root, repo_url=ev.repo, env=env):
            # 说过了；或是平台自己发的，由它跟到跑完、记结果、交回。
            continue
        told += 1
        entry = {
            "env": env,
            "conclusion": conclusion,
            "url": url,
            "sha": deployed,
            # 记下这次发布对的是哪个仓库、哪次合并：一件事先后跟好几个 PR，
            # 发卡前核对只认同一次合并（见 delivery.deployed）。
            "repo": repo,
            "merge_sha": merged if deployed else "",
            # 是为哪次合并记的，看不出版本也写（见 `_news`）。
            "for": merged,
            "workflow": p.get("name"),
            "at": now.isoformat(),
            **({"failed": reasons} if reasons else {}),
        }
        text = f"{env} 环境发布{'成功' if ok else '没成功（' + (conclusion or '未知') + '）'}"
        delivery.add_deployment(session, root, entry, text=text)
        version = (
            f"提交 {deployed[:7]}"
            if deployed
            else "手动触发，平台看不出发的是哪个版本，是否包含这次改动要核对线上版本"
        )
        note = f"平台收到 GitHub 通知：{text}（{version}，运行记录 {url}）。"
        if reasons:
            note += "没过的：" + "；".join(reasons) + "。"
        note += (
            "接着按流程推进（验证或上线）。"
            if ok
            else "看失败原因，派人修好或重跑，不用再派人去查发没发上去。"
            "这次合并之后再没发成不另外通知，发成了会通知你。"
        )
        _queue(root, now, note)
    return f"deploy {env}: {told} task(s)" if told else f"deploy {env}: no task"


async def _process(
    session: AsyncSession,
    ev: GithubWebhookEvent,
    now: datetime,
    cfg: Config,
    client: httpx.AsyncClient,
) -> str:
    if ev.event == "pull_request":
        return await _on_pull_request(session, ev, now)
    if ev.event == "pull_request_review":
        return await _on_review(session, ev, cfg, client)
    if ev.event == "issue_comment":
        return await _on_comment(session, ev, cfg, client)
    if ev.event == "push":
        return await _on_push(session, ev, now, cfg)
    if ev.event == "workflow_run":
        return await _on_workflow_run(session, ev, now, cfg, client)
    # check_suite：只在等 CI 时用到（见 `_ci_waits`）。
    return "ci"


async def _events(
    session: AsyncSession, now: datetime, cfg: Config, client: httpx.AsyncClient
) -> int:
    rows = list(
        await session.scalars(
            select(GithubWebhookEvent)
            .where(GithubWebhookEvent.processed_at.is_(None))
            .order_by(GithubWebhookEvent.id)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
        )
    )
    for ev in rows:
        try:
            async with session.begin_nested():
                outcome = await _process(session, ev, now, cfg, client)
        except Exception as exc:  # noqa: BLE001 一条出错不拖累后面的
            log.warning("github_hooks_event_failed", github_event=ev.event, **failure_fields(exc))
            outcome = f"error: {type(exc).__name__}"
        ev.processed_at, ev.outcome = now, outcome[:200]
    return len(rows)


# ---- 冲突检查与叫醒牵头员工 ----------------------------------------------------------------------


async def _mergeable(
    session: AsyncSession, now: datetime, cfg: Config, client: httpx.AsyncClient
) -> int:
    if not cfg.token:
        return 0
    rows = list(
        await session.scalars(
            select(WorkTask)
            .where(
                WorkTask.parent_id.is_(None),
                WorkTask.status.in_(WORK_TASK_OPEN),
                WorkTask.delivery.has_key("mergeable_check"),
            )
            .order_by(WorkTask.id)
        )
    )
    # 先把 PR 都读回来再锁行改：等 GitHub 时平台可能刚合并完，拿旧的写回去会把它盖掉。
    read = []
    for row in rows:
        before = row.delivery or {}
        parsed = parse_pr(before.get("pr_url"))
        path = f"/repos/{parsed[0]}/pulls/{parsed[1]}" if parsed else ""
        read.append((row, before, await _get(client, cfg.token, path) if path else None))
    found = 0
    for row, before, pr in read:
        await _lock_delivery(session, row)
        data = dict(row.delivery or {})
        check = dict(data.get("mergeable_check") or {})
        if any(data.get(key) != before.get(key) for key in ("mergeable_check", "pr_url", "stage")):
            # 这期间又有推送、换了 PR 或已经合并：下一轮按新的看。
            continue
        try:
            since = datetime.fromisoformat(str(check.get("since")))
        except ValueError:
            since = now
        if not isinstance(pr, dict):
            pr = {}
        state = str(pr.get("mergeable_state") or "")
        if not pr or (pr.get("mergeable") is None and state != "dirty"):
            # 还没算出来（或读不到）：过一会儿再查，太久就算了。
            if now - since >= MERGEABLE_GIVE_UP:
                data.pop("mergeable_check", None)
                row.delivery = data
            continue
        data.pop("mergeable_check", None)
        base, url = str(check.get("base") or ""), str(data.get("pr_url"))
        key, head = merge_review.pr_key(url), str((pr.get("head") or {}).get("sha") or "")
        # 每个 PR 说过冲突的是哪个提交：默认分支再往前走不重复说；推了新提交还冲突、
        # 解决过又冲突了，再说一次。
        told = data.get("conflict_heads") or {}
        if state == "dirty" and pr.get("state") == "open" and told.get(key) != head:
            data["conflict_heads"] = {**told, key: head}
            add_event(
                session,
                row,
                kind="github",
                actor_type="system",
                actor_id=None,
                human_text="PR 和默认分支冲突了，要先解决冲突",
                detail={"pr_url": url, "base": base, "mergeable_state": state},
            )
            row.delivery = data
            _queue(
                row,
                now,
                f"PR {url} 现在和默认分支冲突了（默认分支新提交 {base[:7]}）：先派做这个 PR 的员工"
                "把默认分支合进来、解决冲突并重新验证，再问合并。"
                "PR 没有新提交之前不再提醒这个冲突。",
            )
            found += 1
            continue
        if pr.get("mergeable") and key in told:
            data["conflict_heads"] = {k: v for k, v in told.items() if k != key}
        row.delivery = data
    return found


async def _lead_wakes(session: AsyncSession) -> int:
    rows = list(
        await session.scalars(
            select(WorkTask)
            .where(WorkTask.parent_id.is_(None), WorkTask.delivery.has_key("github_wake"))
            .order_by(WorkTask.id)
            .with_for_update(skip_locked=True)
            # 前面处理事件时读过的也重读：等 GitHub 回话时人可能刚点了暂停。
            .execution_options(populate_existing=True)
        )
    )
    woke = 0
    for row in rows:
        if progress.is_paused(row) or (holds(row) and kept(row)):
            # 人暂停了，或继续后还在等人批准：话留着，和之后那一轮一起交。
            continue
        data = dict(row.delivery or {})
        notes = [str(n.get("note") or "") for n in data.get("github_wake") or []]
        reason = await _wake(session, row, "\n\n".join(notes), "github") if notes else "empty"
        if reason == "running":
            continue
        data = dict(row.delivery or {})
        data.pop("github_wake", None)
        row.delivery = data
        if reason is None:
            woke += 1
    return woke


async def tick(
    session: AsyncSession,
    now: datetime,
    cfg: Config,
    http: httpx.AsyncClient | None = None,
) -> int:
    """处理新收到的事件、检查等 CI 的任务、冲突检查、叫醒牵头员工。返回叫醒和记下的件数。"""
    client = http or httpx.AsyncClient(timeout=TIMEOUT)
    try:
        await _events(session, now, cfg, client)
        count = await _ci_waits(session, now, cfg, client)
        count += await _mergeable(session, now, cfg, client)
        count += await _lead_wakes(session)
    finally:
        if http is None:
            await client.aclose()
    await session.execute(
        delete(GithubWebhookEvent).where(
            GithubWebhookEvent.processed_at.is_not(None),
            GithubWebhookEvent.received_at < now - KEEP,
        )
    )
    return count


# ---- 给 AI 员工的工具 ----------------------------------------------------------------------------


async def wait_ci(
    session: AsyncSession,
    row: WorkTask,
    me_id: uuid.UUID,
    pr_url: str,
    pending_codes: list[str],
    now: datetime,
    http: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """`wait_for_ci`：CI 已经跑完就直接给结果；否则这件事改成等 CI，这一轮结束。

    还有没结果的子任务、在等别的 PR、约好了时间时一起等，哪个先到就先交回哪个。
    """
    parsed = parse_pr(pr_url)
    if parsed is None:
        raise ValueError(
            "pr_url 要是 GitHub PR 链接，如 https://github.com/<组织>/<仓库>/pull/<编号>"
        )
    repo, number = parsed
    cfg = config()
    client = http or httpx.AsyncClient(timeout=TIMEOUT)
    try:
        head = await current_head(session, repo, number, cfg.token, client)
        ci: dict[str, Any] = {
            "pr_url": pr_link(repo, number),
            "repo": repo,
            "number": number,
            "head_sha": head,
            "since": now.isoformat(),
        }
        # 已经跑完的直接给结果：只在有令牌（当前提交读得准）时，免得把上一个提交的结果当成这次的。
        result, seen = (
            await ci_result(session, ci, now, cfg, client, force=True)
            if head and cfg.token
            else (None, 0)
        )
    finally:
        if http is None:
            await client.aclose()
    if result is not None:
        waits.drop(row, prs=[ci["pr_url"]])
        return {
            "ok": True,
            "done": True,
            "passed": result.passed,
            "result": ci_note(ci, result),
            "next": "CI 已经跑完了，照结果接着做，不用等",
        }
    ci["seen"] = seen
    left = waits.current(row)
    others = [c for c in waits.cis(left) if c.get("pr_url") != ci["pr_url"]]
    waiting = {
        **left,
        "codes": pending_codes,
        "wake_on": left.get("wake_on") if left.get("codes") else "any",
    }
    row.waiting_on = waits.shape(waits.with_cis(waiting, [*others, ci]))
    row.status, row.ask = "waiting", row.ask if waits.card(row) else None
    add_event(
        session,
        row,
        kind="waiting",
        actor_type="bot",
        actor_id=str(me_id),
        detail={"ci": ci["pr_url"], "head_sha": head},
    )
    return {
        "ok": True,
        "next": "结束这一轮；CI 跑完平台把结论、没过的 job 和运行链接交回你",
    }
