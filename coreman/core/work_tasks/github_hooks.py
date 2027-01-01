"""GitHub webhook 事件变成任务上的记录和叫醒：AI 员工结束这一轮去等，事情发生时平台叫它。

接口（api/routers/github_webhook.py）验签、按 X-GitHub-Delivery 去重后只存一份裁剪过的载荷，
调度器用单独一条循环、每 5 秒按顺序处理一次：

- CI（workflow_run / check_suite 跑完）：AI 员工用 `wait_for_ci` 说「我在等 PR X 的 CI」（可以
  同时等几个），这个 PR 当前提交的检查都跑完了，就把结论、没过的 job 和运行链接交回它，其余的
  接着等。又推了新提交就改等新提交；一直没有检查的，看是冲突还是没触发，告诉它；等太久没消息
  也叫它。没有人在等的，没过就直接叫做这个 PR 的员工去修（见 pr_news）；等着发合并卡的，都过了
  自动发（见 merge_ready）。
- PR 合并、关掉（pull_request closed）：当场记阶段（与 pr_watch 同一套逻辑，轮询只作兜底），
  叫牵头的 AI 员工；一件事登记过几个 PR 的，哪一个都认。有新提交（synchronize）记下当前提交。
- 默认分支有推送（push）：查这个仓库还开着的任务 PR 能不能合并，变成冲突就叫做它的员工，叫不了
  再叫牵头的，同一个提交只叫一次。
- 技术负责人在 GitHub 上批准（review approved）或评论 `/merge`：当作在合并卡上点了同意；
  一张卡问几个 PR 的不算，要在卡上点。其余的评论、评审意见交给做它的员工（见 pr_talk）。
- 发布 workflow 跑完（名字按 GITHUB_DEPLOY_WORKFLOWS 认环境）：记发布结果，叫牵头的员工；没在等它
  的发布成功只存着，跟着下一轮一起交。

人暂停了的事照常记，不叫牵头的员工：要说的话攒着，和继续的那一轮一起交给它（见 `take_wakes`）。
整件事转交给人负责的一样攒着，交回 AI 员工时一起交；检查没过、冲突、有人评论这些没有 AI 员工
处理了，另外私聊告诉他（见 `_tell_holders`）。
叫不起来的（代表人、员工停用了等）隔 1、5、15 分钟再试，还不行就留着，等下次因为别的原因开工时
一起交，并告诉负责的人（见 `_missed`）。

每条事件、每件任务各用一个短事务，读 GitHub 时不锁任务行。GitHub 这次没答上来（限流、出错、网络
不通）的事件过一会儿再处理，不当成「没有」（见 `Unreadable`、`_handle`）。
认不出的仓库、PR 一律忽略。查 PR 状态、检查明细、失败原因要平台的只读令牌（见 github_token）；没配时
只用事件本身的内容（冲突检查不做）。
"""

from __future__ import annotations

import fnmatch
import itertools
import re
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import DateTime, Text, cast, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.chat.dispatch import is_lead
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    GithubWebhookEvent,
    User,
    WorkTask,
)
from coreman.core.logging import failure_fields, get_logger
from coreman.core.systems_catalog.service import Issuance
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    approval,
    cards,
    delivery,
    execute,
    flow,
    github_token,
    handover,
    local_dev,
    merge_review,
    one_by_one,
    patrol,
    pr_watch,
    progress,
    results,
    service,
    ship,
    ship_steps,
    signals,
    turns,
    waits,
)
from coreman.core.work_tasks.github_token import Token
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
# 能不能合并、CI 明细没有新事件时隔这么久才再读一次 GitHub（循环本身 5 秒一轮）。
RECHECK = timedelta(seconds=30)
# 没处理成的事件（GitHub 没答上来、处理时出错）隔多久再来，都试过还不行就放弃。
EVENT_RETRIES = tuple(timedelta(minutes=m) for m in (1, 2, 5, 10, 30))
# 没叫起来的隔多久再叫，都试过还不行就留着等下次开工。
WAKE_RETRIES = tuple(timedelta(minutes=m) for m in (1, 5, 15))
KEEP = timedelta(days=30)
BATCH = 200
NOTE_LIMIT = 6000
WAKES_MAX = 10
# 一条评论、评审意见存多长。
SAID_MAX = 2000
MERGE_COMMAND = "/merge"
# 只说了同意、没说别的；表情不算话。
MARKS = re.compile("👍|✅|🎉|🚀|:\\+1:|\ufe0f")
YES = (
    *("", "lgtm", "looks good", "looks good to me", "approve", "approved", "ok", "+1"),
    *("同意", "同意合并", "批准", "通过", "可以", "可以合", "可以合并", "没问题"),
)
# 发布被取消：等这么久，没有更新的一次才告诉牵头的员工（多半是被新的一次顶掉了）。
CANCEL_GRACE = timedelta(minutes=3)
# PR 当前提交、开着没有会变的动静。
HEAD_ACTIONS = ("opened", "reopened", "synchronize", "ready_for_review")
# 这时看标题、分支名里有没有任务编号（标题可能后来才补上）。
LINK_ACTIONS = (*HEAD_ACTIONS, "edited")
# 一次最多看几项没过的检查的报错，每项写多长。
REASONS_MAX, REASON_MAX = 5, 250
_CHECK_ID = re.compile(r"/job/(\d+)|^https://github\.com/[^/]+/[^/]+/runs/(\d+)")
_reasons: dict[tuple[str, str], str] = {}
# 没处理成的事件在载荷里记第几次、什么时候再来。
RETRY_KEY = "_retry"


@dataclass(frozen=True)
class Config:
    token: Token | None = None
    deploy: dict[str, dict[str, str]] = field(default_factory=dict)
    base_url: str = ""


def config() -> Config:
    """从部署配置读令牌、发布 workflow 名单；读不到（如测试环境）按都没配。"""
    try:
        from coreman.core.config import get_settings

        settings = get_settings()
    except Exception:  # noqa: BLE001 拿不到配置就当没配
        return Config()
    return Config(
        token=github_token.configured(),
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


def _said(obj: dict[str, Any], at: str) -> dict[str, Any]:
    """评论、评审里说了什么、什么时候说的、是不是机器人账号、和仓库什么关系（见 pr_talk）。"""
    return {
        "id": obj.get("id"),
        "body": str(obj.get("body") or "")[:SAID_MAX],
        "user_type": (obj.get("user") or {}).get("type"),
        "association": obj.get("author_association"),
        "at": obj.get(at),
    }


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
            # 按任务编号自动关联用（见 takeover.link）；标题本身不存。
            "codes": local_dev.codes_in(pr.get("title"), (pr.get("head") or {}).get("ref")),
            "branch": str((pr.get("head") or {}).get("ref") or ""),
            "author": _login(pr.get("user")),
            "merged_by": _login(pr.get("merged_by")),
        }
        if was := ((payload.get("changes") or {}).get("base") or {}).get("ref"):
            out["payload"]["base_from"] = was.get("from")  # 改了目标分支，原来是哪个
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
            **_said(review, "submitted_at"),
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
            "user": _login(comment.get("user")),
            **_said(comment, "created_at"),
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
            "path": run.get("path"),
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


class Unreadable(Exception):
    """GitHub 这次没答上来（限流、服务端出错、网络不通）：不等于没有，过一会儿再读。"""


def _unreadable(response: httpx.Response) -> bool:
    if response.status_code == 429 or response.status_code >= 500:
        return True
    # 限流也用 403：和令牌缺权限的 403 要分开。
    return response.status_code == 403 and (
        response.headers.get("x-ratelimit-remaining") == "0"
        or "retry-after" in response.headers
        or "rate limit" in response.text.lower()
    )


async def _get(client: httpx.AsyncClient, token: Token | None, path: str) -> Any:
    """GET GitHub 接口。没令牌、确实没有、令牌没有权限返回 None；没答上来抛 `Unreadable`。"""
    try:
        value = await github_token.value(token, path)
    except github_token.Unavailable as exc:
        raise Unreadable(str(exc)) from exc
    if not value:
        return None
    try:
        response = await client.get(
            f"{API}{path}",
            headers={
                "Authorization": f"Bearer {value}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    except httpx.HTTPError as exc:
        log.warning("github_hooks_api_failed", error=type(exc).__name__)
        raise Unreadable(type(exc).__name__) from exc
    if response.status_code != 200:
        log.warning(
            "github_hooks_api_failed",
            status=response.status_code,
            path=path.partition("?")[0],
            # 令牌缺权限时 GitHub 在这个响应头里写明要哪一项（如 checks=read）。
            needs=response.headers.get("x-accepted-github-permissions"),
        )
        if response.status_code == 401:
            github_token.forget(token, path)
        if _unreadable(response):
            raise Unreadable(f"HTTP {response.status_code}")
        return None
    return response.json()


async def _pages(
    client: httpx.AsyncClient, token: Token | None, path: str, key: str
) -> list[dict[str, Any]] | None:
    """翻页读完一个列表（`path` 里带着 `per_page=100`，内容在 `key` 下）；拒绝时同 `_get` 返回
    None，有一页没答上来抛 `Unreadable`：不能拿看到的一半当全部。"""
    rows: list[dict[str, Any]] = []
    for page in itertools.count(1):
        data = await _get(client, token, path if page == 1 else f"{path}&page={page}")
        if not isinstance(data, dict):
            return None
        found = data.get(key) or []
        rows += found
        if len(found) < 100:
            break
    return rows


async def _peek(client: httpx.AsyncClient, token: Token | None, path: str) -> Any:
    """同 `_get`，没答上来也返回 None：给有别的依据可用、或自己会再读的地方。"""
    try:
        return await _get(client, token, path)
    except Unreadable:
        return None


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
    """这个 PR 是哪些还开着的顶层任务的 PR：在跟的那个，或登记过、还没合并的（一件事可以有几个）。
    只在产出、说明里引用它的不算。"""
    key = f"{repo}#{number}"
    text = cast(WorkTask.delivery, Text)
    rows = await session.scalars(
        select(WorkTask)
        .where(
            WorkTask.parent_id.is_(None),
            WorkTask.status.in_(WORK_TASK_OPEN),
            or_(text.ilike(_like(repo, number)), text.ilike(f"%{key}%")),
        )
        .order_by(WorkTask.id)
    )
    return [
        r
        for r in rows
        if parse_pr((r.delivery or {}).get("pr_url")) == (repo, number)
        or key in delivery.unmerged_prs(r)
    ]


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


def _queue(root: WorkTask, now: datetime, note: str, *, human: str = "", **marks: Any) -> None:
    """记一句要告诉牵头员工的话：它这一轮没在跑时一并叫醒它（见 `_lead_wakes`）。

    `marks`：PR 上的动静另外记下的（见 pr_news），这样的话调用方已经限过长；其中 `quiet` 的不为它
    单独叫醒，跟着下一轮一起交。

    `human`：整件事由人负责、没有 AI 员工可叫时，私聊告诉他的那一句（见 `_tell_holders`）；不写的
    不用他处理，只留着交回 AI 员工时一起交。
    """
    data = dict(root.delivery or {})
    wakes = [
        *(data.get("github_wake") or []),
        {
            "at": now.isoformat(),
            "note": note if marks else clip(note, 1000),
            **marks,
            **({"human": human} if human else {}),
        },
    ]
    # 冲突只说一次，暂停、由人负责、叫不起来又可能很久：这期间的都留着；停下的那一轮的说明、
    # 等到了的事也不能挤掉。
    keep = _saves(root) or any(key in w for w in wakes for key in ("tries", *SAID))
    data["github_wake"] = wakes if keep else wakes[-WAKES_MAX:]
    root.delivery = data


# 不是 GitHub 上的事：暂停时停下的那几轮原来的说明（`turn`，见 `turns.keep`）、另外记下的话
# （`said`，见 `later`）、等到了的事（`await`，见 `awaits`）。
SAID = ("turn", "said", "await")


def _saves(root: WorkTask) -> bool:
    """这时说了也没有 AI 员工听：人暂停着，由人负责着，或刚交回它、还没开工。话都留着。"""
    return progress.is_paused(root) or (
        root.status in WORK_TASK_OPEN and (root.assignee_bot_id is None or root.status == "todo")
    )


def _take(root: WorkTask, lead: str) -> str:
    data = dict(root.delivery or {})
    wakes = data.pop("github_wake", None)
    if not wakes:
        return ""
    root.delivery = data
    if awaited := _awaited(wakes):
        waits.drop(root, events=awaited)
    said, news = _stopped(wakes)
    if news:
        said.append(f"{lead}（按先后，可能又变了，先看现在的状态）：\n\n{_notes(news)}")
    return "".join(f"\n\n{each}" for each in said)


def _awaited(wakes: list[dict[str, Any]]) -> list[str]:
    """暂停期间等到了的（带 `await`，见 awaits）：交给它了才算等到，那时再摘掉。"""
    return [str(wake["await"]) for wake in wakes if wake.get("await")]


def _stopped(wakes: list[dict[str, Any]]) -> tuple[list[str], list[dict[str, Any]]]:
    """分开两种：带着 `SAID` 里任一样的，和 GitHub 上的事。前者有人说的话、子任务的结果，只在这里
    有，不跟着后者省略。"""
    said = [w for w in wakes if any(w.get(key) for key in SAID)]
    return [str(w.get("note") or "") for w in said], [w for w in wakes if w not in said]


def _told(wakes: list[dict[str, Any]]) -> str:
    said, news = _stopped(wakes)
    return "\n\n".join([*said, *([_notes(news)] if news else [])])


def _notes(wakes: list[dict[str, Any]]) -> str:
    """攒着的话按先后接起来；太长时省略最早的，留最新的：最早的多半已经过时。"""
    kept: list[str] = []
    room = NOTE_LIMIT - 100
    for wake in reversed(wakes):
        note = str(wake.get("note") or "")
        room -= len(note) + 2
        if kept and room < 0:
            kept.append(f"（更早的 {len(wakes) - len(kept)} 条太长，没列出来，看任务的经过）")
            break
        kept.append(note)
    return "\n\n".join(reversed(kept))


def take_wakes(root: WorkTask, during: str = "暂停期间") -> str:
    """暂停之后继续、由人负责的交回 AI 员工：取走攒着的话，返回接在那一轮的说明后面的一段，不再
    单独叫一轮。

    没有攒着的返回空串。调用方已锁住这一行；那一轮没排成的，要把 `delivery` 改回去。
    """
    return _take(root, f"{during} GitHub 上有这些动静")


async def with_missed(session: AsyncSession, row: WorkTask, note: str) -> str:
    """因为别的原因开了一轮：留着的话（没能叫起来的、不值得单独叫醒的、还没轮到叫的）接在说明后面
    一起交，不再另叫一轮。只剩本该叫醒它、留到他答复后再交的（见 `keep_wakes`）时不动。"""
    from coreman.core.work_tasks import pr_news  # 它引用本模块

    if told := await pr_news.carried(session, row):
        note += f"\n\n{turns.MISSED_LEAD}（按先后，可能又变了，先看现在的状态）：\n\n{told}"
    wakes = (row.delivery or {}).get("github_wake") or []
    if all(w.get("kept") and "tries" not in w and not w.get("quiet") for w in wakes):
        return note
    await session.flush()
    await session.refresh(row, attribute_names=["delivery"], with_for_update=True)
    return note + _take(row, turns.MISSED_LEAD)


def keep_wakes(root: WorkTask) -> None:
    """继续了，但还停在等人批准：攒的话留到他答复后的那一轮再交，现在叫醒会把批准卡冲掉。"""
    data = dict(root.delivery or {})
    if wakes := data.get("github_wake"):
        data["github_wake"] = [{**wake, "kept": True} for wake in wakes]
        root.delivery = data


def kept(root: WorkTask) -> bool:
    """攒着的话都是 `keep_wakes` 留下来的；之后又来了新动静的不算，照常叫醒、一起交。"""
    wakes = _loud((root.delivery or {}).get("github_wake") or [])
    return bool(wakes) and all(wake.get("kept") for wake in wakes)


def _loud(wakes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """值得为它单独叫醒的。"""
    return [wake for wake in wakes if not wake.get("quiet")]


# ---- 叫醒 --------------------------------------------------------------------------------------


async def _wake(
    session: AsyncSession,
    row: WorkTask,
    note: str,
    trigger: str,
    since: datetime | None = None,
) -> str | None:
    """排一轮叫它接着做，调用方已锁住这一行。返回 None 表示叫了；否则是没叫的原因：running 这一轮
    还在跑，not_active 已经不归它做了，其余是没叫起来（给人看的一句，见 `_missed`）。

    在等的 CI、约好的时间、没答的卡不因为叫了这一轮作废（见 waits）。`since`：事情是什么时候发生的。
    """
    if row.assignee_bot_id is None or row.status not in ("in_progress", "waiting"):
        return "not_active"
    if await patrol.running(session, row):
        return "running"
    bot = await session.get(Bot, row.assignee_bot_id)
    if bot is None or not bot.enabled:
        return "执行员工已停用"
    code = row.code
    try:
        async with session.begin_nested():
            await execute.start(
                session,
                row,
                bot=bot,
                trigger=trigger,
                triggered_by={"github": True},
                note=note,
                silent=row.requester_bot_id is not None or progress.group_root(row),
                said=turns.news(note),
                happened_at=since,
            )
    except WorkTaskError as exc:
        reason = exc.message
        log.warning("github_hooks_wake_failed", code=code, reason=reason)
    except Exception as exc:  # noqa: BLE001 平台自己出的错也隔一会儿再试
        reason = f"平台出错了（{type(exc).__name__}）"
        log.warning("github_hooks_wake_failed", code=code, **failure_fields(exc))
    else:
        return None
    # 保存点回滚让行过期，调用方还要接着用。
    await session.refresh(row)
    return reason


def _wake_due(wake: dict[str, Any], now: datetime) -> bool:
    """还没叫过，或到了再试的时候；都试过了的没有 `next`。"""
    if "tries" not in wake:
        return True
    return bool(wake.get("next")) and datetime.fromisoformat(str(wake["next"])) <= now


def _spent(wake: dict[str, Any]) -> bool:
    return int(wake.get("tries") or 0) > len(WAKE_RETRIES)


async def _missed(
    session: AsyncSession,
    row: WorkTask,
    now: datetime,
    reason: str,
    cfg: Config,
    what: str = "GitHub 上有动静",
) -> None:
    """没叫起来：话都留着，定下一次再叫的时间。头一次、都试过了各在经过里记一条，中间不记；
    都试过了的留到下次因为别的原因开工时一起交（见 `with_missed`），并告诉负责的人。"""
    data = dict(row.delivery or {})
    wakes = [dict(wake) for wake in data.get("github_wake") or []]
    first, told = not any(w.get("tries") for w in wakes), any(_spent(w) for w in wakes)
    for wake in wakes:
        if not _wake_due(wake, now):
            continue
        wake["tries"] = int(wake.get("tries") or 0) + 1
        wake.pop("next", None)
        if not _spent(wake):
            wake["next"] = (now + WAKE_RETRIES[wake["tries"] - 1]).isoformat()
    row.delivery = {**data, "github_wake": wakes}
    gave_up = not told and any(_spent(w) for w in wakes)
    if not first and not gave_up:
        return
    then = "先留着，下次开工时一起交给它" if gave_up else "过一会儿再试"
    line = clip(f"{what}，没能交回执行员工：{reason}；{then}", 200)
    add_event(
        session,
        row,
        kind="github",
        actor_type="system",
        actor_id=None,
        human_text=line,
        detail={"reason": reason, "note": str(wakes[-1].get("note") or "")},
    )
    if gave_up:
        await _tell(session, row, line, str(wakes[-1].get("at") or ""), cfg.base_url)


async def _tell(session: AsyncSession, row: WorkTask, line: str, key: str, base_url: str) -> None:
    """私聊告诉一位负责的人：技术负责人，没有或找不到就代表人、发起人。"""
    bot = await cards.sender(session, row)
    if bot is None:
        return
    tech = ((row.owners or {}).get("tech") or {}).get("id")
    for user_id in (tech, row.principal_user_id, row.requester_user_id):
        user = await session.get(User, uuid.UUID(str(user_id))) if user_id else None
        if user is None or user.status != "active":
            continue
        pid = await feishu_user_id(session, user.id)
        if not pid:
            continue
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key=f"work-task:{row.id}:github:{key}",
            target={"user_id": pid},
            payload={"card": cards.result_card(row, line, base_url)},
        )
        return


# ---- CI ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CiResult:
    head: str
    passed: bool
    # (名字, 链接)
    failed: list[tuple[str, str]]
    total: int
    # 没过的检查标出来的报错，按链接（见 `reasons`）。
    why: dict[str, str] = field(default_factory=dict)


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
                "id": p.get("id"),
                "name": str(p.get("name") or "workflow"),
                "trigger": p.get("trigger"),
                "status": p.get("status") or e.action,
                "conclusion": p.get("conclusion"),
                "url": str(p.get("html_url") or ""),
            }
        else:
            # Actions 的检查套件和 workflow_run 重复：收到 workflow_run 时以它为准。
            if actions and p.get("app") == "github-actions":
                continue
            runs[("suite", p.get("id"))] = {
                "id": p.get("id"),
                "name": str(p.get("name") or p.get("app") or "check"),
                "status": p.get("status") or e.action,
                "conclusion": p.get("conclusion"),
                "url": "",
            }
    if not runs or any(r["status"] != "completed" for r in runs.values()):
        return None
    rows = [r for r in runs.values() if not superseded(r, list(runs.values()))]
    # 同一个 workflow 又触发过一次的看最新一次；检查套件分不清是哪个 workflow 的，都留着。
    rows = _latest(rows, lambda r: (r["name"], r["trigger"] if "trigger" in r else r["id"]))
    failed = [(r["name"], r["url"]) for r in rows if r["conclusion"] in FAILED]
    return not failed, failed, len(rows)


def superseded(row: dict[str, Any], rows: list[dict[str, Any]]) -> bool:
    """这一项被取消了，同一个提交上又有同名更新的一次：看那一次，不算没过。"""
    return row.get("conclusion") == "cancelled" and any(
        other.get("name") == row.get("name") and int(other.get("id") or 0) > int(row.get("id") or 0)
        for other in rows
    )


def _latest(
    rows: list[dict[str, Any]], which: Callable[[dict[str, Any]], Any]
) -> list[dict[str, Any]]:
    """同一项（`which` 相同）有几次的，只留最新的一次。"""
    newest = {which(row): row for row in sorted(rows, key=lambda row: int(row.get("id") or 0))}
    return [row for row in rows if newest[which(row)] is row]


async def newest_checks(
    client: httpx.AsyncClient, token: Token, repo: str, head: str, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """同一项检查在这个提交上又跑过一次的（草稿转成正式、改了标题又触发），只看最新的一次。

    几个 workflow 里可以有同名的 job，别家的过了不能盖掉没过的：名字、workflow、触发方式都一样才算
    同一项。看不出是哪个 workflow 的，按报它的应用算。没答上来抛 `Unreadable`。
    """
    rows = [row for row in rows if not superseded(row, rows)]
    counts = Counter(row.get("name") for row in rows)
    if not any(row.get("conclusion") in FAILED and counts[row.get("name")] > 1 for row in rows):
        return rows
    path = f"/repos/{repo}/actions/runs?head_sha={head}&per_page=100"
    runs = {
        str(run.get("id")): (run.get("workflow_id") or run.get("name"), run.get("event"))
        for run in await _pages(client, token, path, "workflow_runs") or []
    }

    def which(row: dict[str, Any]) -> Any:
        found = _RUN.search(str(row.get("html_url") or ""))
        run = runs.get(found.group(1)) if found else None
        return row.get("name"), run or (row.get("app") or {}).get("slug")

    return _latest(rows, which)


async def _action_jobs(
    client: httpx.AsyncClient,
    token: Token,
    repo: str,
    head: str,
    deploy: dict[str, dict[str, str]],
) -> dict[str, Any] | None:
    """用 Actions 接口凑出和 check-runs 同样的明细：这个提交上各 workflow（发布的除外）的 job。

    有 workflow 没跑完时直接返回 workflow 本身（调用方见到没跑完就接着等）；某个 workflow
    的 job 查不到时整个 workflow 算一项。接口被拒返回 None，没答上来抛 `Unreadable`。
    """
    path = f"/repos/{repo}/actions/runs?head_sha={head}&per_page=100"
    runs = await _pages(client, token, path, "workflow_runs")
    if runs is None:
        return None
    runs = [r for r in runs if not deploy_env(repo, str(r.get("name") or ""), deploy)]
    if any(r.get("status") != "completed" for r in runs):
        return {"check_runs": runs}
    checks: list[dict[str, Any]] = []
    for run in runs:
        path = f"/repos/{repo}/actions/runs/{run.get('id')}/jobs?per_page=100"
        try:
            jobs = await _pages(client, token, path, "jobs")
        except Unreadable:
            jobs = None
        checks += jobs or [run]
    return {"check_runs": checks}


async def current_head(
    session: AsyncSession,
    repo: str,
    number: int,
    token: Token | None,
    client: httpx.AsyncClient,
) -> str:
    """PR 现在的提交：有令牌读 GitHub，否则用收到的 PR 事件里最新的；都没有返回空。
    GitHub 没答上来抛 `Unreadable`。"""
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


def _unread(mark: dict[str, Any], now: datetime) -> bool:
    """GitHub 没答上来：在 `mark` 里记下什么时候再读，隔得越来越久（同 `EVENT_RETRIES`）。
    都试过了返回 False，还要接着读的按最长的那一档。"""
    tries = int(mark.get("unread") or 0)
    after = EVENT_RETRIES[min(tries, len(EVENT_RETRIES) - 1)]
    mark["unread"], mark["next"] = tries + 1, (now + after).isoformat()
    return tries < len(EVENT_RETRIES)


def _resting(mark: dict[str, Any], now: datetime) -> bool:
    """上次没答上来，还没到再读的时候。"""
    return bool(mark.get("next")) and now < datetime.fromisoformat(str(mark["next"]))


def _answered(mark: dict[str, Any]) -> None:
    mark.pop("unread", None)
    mark.pop("next", None)


def _read_lately(mark: dict[str, Any], now: datetime) -> bool:
    """`RECHECK` 之内读过 GitHub 了，或上次没答上来、还没到再读的时候：没有新事件就先不读。"""
    if mark.get("next"):
        return _resting(mark, now)
    return _within(mark.get("read_at"), now)


def _within(at: Any, now: datetime) -> bool:
    return bool(at) and now - datetime.fromisoformat(str(at)) < RECHECK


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

    有令牌时以 GitHub 的检查明细为准（job 名字准），只在有新的「跑完」事件时才去查，没查出结果的
    隔 `RECHECK` 再查（查过的时间记在 `ci` 里，由调用方存回）；
    check-runs 被拒（细粒度令牌没有 Checks 权限）时改用 Actions 接口查各 workflow 的 job；
    没令牌或都查不到时按收到的事件算。GitHub 没答上来、按事件也算不出的不算看过，过一会儿再查
    （见 `_unread`）。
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
    again = False
    if cfg.token:
        if ci.get("read_for", 0) != latest:
            _answered(ci)
        elif not force and _read_lately(ci, now):
            return None, seen
        ci["read_at"], ci["read_for"] = now.isoformat(), latest
        runs = None
        try:
            found_runs = await _check_runs(client, cfg.token, repo, head, cfg.deploy)
            runs = found_runs and await newest_checks(client, cfg.token, repo, head, found_runs)
            _answered(ci)
        except Unreadable:
            again = _unread(ci, now)
            if ci.get("unfinished") == latest:
                # 接口上次说还没跑完，之后也没有新事件：不能反过来按那些事件说跑完了。
                return None, seen
        if runs:
            if any(r.get("status") != "completed" for r in runs):
                ci["unfinished"] = latest
                return None, latest
            failed = [
                (str(r.get("name") or "check"), str(r.get("html_url") or ""))
                for r in runs
                if r.get("conclusion") in FAILED
            ]
            why = await reasons(client, cfg.token, repo, failed)
            return CiResult(head, not failed, failed, len(runs), why), latest
        if runs is not None:
            ci["unfinished"] = latest
            return None, latest
    found = _from_events(events, repo, cfg.deploy)
    if found is None:
        return None, seen if again else latest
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
    lines += failed_lines(result.failed[:20], result.why)
    if result.why:
        lines.append(
            "报错和这次改动无关的（如任务没启动、运行的机器断开），不要改代码：能重跑就重跑，"
            "不能的写明依据交回。"
        )
    lines.append(
        "看失败的日志（如 gh run view <运行编号> --log-failed）找原因，修好推上去后再用 "
        "wait_for_ci 等，不要在这一轮里 watch。"
    )
    return "\n".join(lines)


def failed_lines(failed: list[tuple[str, str]], why: dict[str, str]) -> list[str]:
    """没过的检查一项一行：名字、链接、标出来的报错。"""
    return [
        f"- {name}"
        + (f"：{link}" if link else "")
        + (f"\n  报错：{why[link]}" if why.get(link) else "")
        for name, link in failed
    ]


async def reasons(
    client: httpx.AsyncClient, token: Token | None, repo: str, failed: list[tuple[str, str]]
) -> dict[str, str]:
    """没过的检查（名字、链接）在 GitHub 页面上标出来的报错，按链接；没标、读不到的不在里面。

    只是多给一点线索：令牌没有 Checks 权限、GitHub 没答上来都不影响结论。跑完的检查不会再变，读过的
    记着，同一项不反复读。
    """
    out: dict[str, str] = {}
    for _, link in failed[:REASONS_MAX]:
        # Actions 的 job 和它的检查是同一个编号；别的应用报的检查，链接里直接是检查的编号。
        if (found := _CHECK_ID.search(link)) is None:
            continue
        key = (repo, found.group(1) or found.group(2))
        if key not in _reasons:
            path = f"/repos/{repo}/check-runs/{key[1]}/annotations?per_page=50"
            try:
                rows = await _get(client, token, path)
            except Unreadable:
                break
            if len(_reasons) >= 1000:
                _reasons.clear()
            _reasons[key] = _said_wrong(rows if isinstance(rows, list) else [])
        if _reasons[key]:
            out[link] = _reasons[key]
    return out


def _said_wrong(rows: list[dict[str, Any]]) -> str:
    notes: dict[str, None] = {}
    for row in rows:
        note = ship_steps.note_of(row) if row.get("annotation_level") == "failure" else ""
        # 说的是整个 job、不是某个文件的，路径写的是 `.github`。
        path = str(row.get("path") or "")
        if note and path not in ("", ".github"):
            note = f"{path}:{row.get('start_line')} {note}"
        if note:
            notes[note] = None
    more = f"（另有 {len(notes) - 3} 条）" if len(notes) > 3 else ""
    return clip("；".join(clip(note, 200) for note in list(notes)[:3]), REASON_MAX) + more


async def _check_runs(
    client: httpx.AsyncClient,
    token: Token,
    repo: str,
    head: str,
    deploy: dict[str, dict[str, str]],
) -> list[dict[str, Any]] | None:
    """这个提交上的检查明细；接口被拒、查不到返回 None，一个都没有返回空列表，没答上来抛
    `Unreadable`。"""
    path = f"/repos/{repo}/commits/{head}/check-runs?per_page=100"
    rows = await _pages(client, token, path, "check_runs")
    if rows is None:
        data = await _action_jobs(client, token, repo, head, deploy)
        rows = None if data is None else list(data.get("check_runs") or [])
    return rows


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

    接口读不到（包括没答上来）时只认登记等待之后收到的事件：更早的事件里可能是旧提交。
    """
    pr = await _peek(client, cfg.token, f"/repos/{ci.get('repo')}/pulls/{ci.get('number')}")
    head = (
        str((pr.get("head") or {}).get("sha") or "")
        if isinstance(pr, dict)
        else await _pushed(session, ci, now)
    )
    if not head or head == ci.get("head_sha"):
        return None
    # 看过、读过、什么时候再读这些记的都是旧提交的。
    same = {key: ci.get(key) for key in ("pr_url", "repo", "number")}
    return {**same, "head_sha": head, "since": now.isoformat(), "seen": 0}


async def _never_ran(
    ci: dict[str, Any], now: datetime, cfg: Config, client: httpx.AsyncClient
) -> tuple[str, str] | None:
    """登记了几分钟，一条这个提交的检查事件都没收到：没有检查的，返回（给它的说明，经过里
    那一句）；有检查在跑、或还看不出来，返回 None，过一会儿再查。GitHub 没答上来抛
    `Unreadable`：不能当成没有检查。"""
    repo, url, head = str(ci.get("repo")), str(ci.get("pr_url")), str(ci.get("head_sha") or "")
    if not cfg.token or not head:
        return None
    runs = await _check_runs(client, cfg.token, repo, head, cfg.deploy)
    if runs:
        return None
    pr = await _get(client, cfg.token, f"/repos/{repo}/pulls/{ci.get('number')}")
    if not isinstance(pr, dict) or (pr.get("head") or {}).get("sha") not in (None, head):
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
) -> tuple[dict[str, Any], tuple[str, str] | None, CiResult | None]:
    """看一个在等的 PR。返回（更新后的等待，要交回时（给它的说明，经过里那一句），检查的结论）。
    等太久、没触发检查的也交回，但没有结论。

    GitHub 没答上来的，什么时候再读记在这个 PR 自己的等待里：不下结论，也不耽误别的 PR。
    """
    ci = dict(ci)
    if cfg.token and not _within(ci.get("head_at"), now) and await _pushed(session, ci, now):
        ci["head_at"] = now.isoformat()
        ci = await _on_new_head(session, ci, now, cfg, client) or ci
    resting = _resting(ci, now)
    due = bool(ci.get("check_at")) and now >= _since(ci, "check_at", now) and not resting
    before = int(ci.get("seen") or 0)
    result, seen = await ci_result(session, ci, now, cfg, client, force=due)
    if result is not None:
        # 交回之前再看一眼当前提交：推了新提交时，旧提交的运行多半是被取消的，不是结论。
        moved = await _on_new_head(session, ci, now, cfg, client) if cfg.token else None
        if moved is not None:
            return moved, None, None
        said = "通过" if result.passed else "没通过或没结果"
        ci["head_sha"] = result.head
        return ci, (ci_note(ci, result), f"CI 跑完了：{said}"), result
    ci["seen"] = seen
    if note := _overdue_ci(ci, now):
        return ci, (note, "等 CI 超时，没收到结果"), None
    if not cfg.token:
        return ci, None, None
    repo, head = str(ci.get("repo") or ""), str(ci.get("head_sha") or "")
    events = await _ci_events(session, repo, int(ci.get("number") or 0), head)
    if events:
        # 事件说都跑完了，接口还没跟上：不会再有新事件来提醒，过一会儿自己再查。
        lags = _from_events(events, repo, cfg.deploy) is not None
        if lags and (due or seen > before):
            ci["check_at"] = (now + CI_RECHECK).isoformat()
        elif not lags:
            ci.pop("check_at", None)
        return ci, None, None
    if (
        now - _since(ci, "since", now) < CI_STARTS_WITHIN
        or resting
        or (ci.get("check_at") and not due)
    ):
        return ci, None, None
    ci["check_at"] = (now + CI_RECHECK).isoformat()
    if _resting(ci, now):
        return ci, None, None  # 刚才就没答上来
    if moved := await _on_new_head(session, ci, now, cfg, client):
        return moved, None, None
    try:
        return ci, await _never_ran(ci, now, cfg, client), None
    except Unreadable:
        _unread(ci, now)
        return ci, None, None


async def _ci_waits(
    session: AsyncSession, now: datetime, cfg: Config, client: httpx.AsyncClient
) -> int:
    from coreman.core.work_tasks import pr_news  # 它引用本模块

    waiting_ci = (WorkTask.status == "waiting", WorkTask.waiting_on.has_key("ci"))
    ids = list(await session.scalars(select(WorkTask.id).where(*waiting_ci).order_by(WorkTask.id)))
    await session.commit()

    async def one(row_id: int) -> int:
        # 先不锁着把 GitHub 都问完，再锁住核对等的还是不是这几个：接口慢时点卡、评论都不用等着。
        row = await session.get(WorkTask, row_id, populate_existing=True)
        if row is None or await patrol.running(session, row):
            # 有一轮在排队或在跑，有结论也交不回去：等它结束再问。
            return 0
        looked = [
            (ci, *await _look(session, ci, now, cfg, client))
            for ci in waits.cis(row.waiting_on or {})
            if not ci.get("card")  # 等着自动发合并卡的，见 merge_ready
        ]
        row = await one_by_one.lock(session, row_id, *waiting_ci)
        if row is None:
            return 0
        waiting = dict(row.waiting_on or {})
        prs = waits.cis(waiting)
        # 这期间换了提交、重新登记过、不等了的，这次看到的不算数。
        still = [(new, told, result) for old, new, told, result in looked if old in prs]
        fresh = {ci["pr_url"]: ci for ci, _, _ in still}
        if (left := [fresh.get(ci.get("pr_url"), ci) for ci in prs]) != prs:
            row.waiting_on = waits.with_cis(waiting, left)
        done = [(ci, told) for ci, told, _ in still if told is not None]
        if not done:
            return 0
        note = "\n\n".join(told[0] for _, told in done)
        # 只摘掉有结论的这几个 PR，其余的 PR、子任务、约好的时间照旧等。
        urls = [str(ci.get("pr_url")) for ci, _ in done]
        waits.drop(row, prs=urls)
        since = await signals.ci_done(session, [ci for ci, _, result in still if result])
        reason = await _wake(session, row, note[:NOTE_LIMIT], "ci", since)
        if reason == "running":
            row.waiting_on = waiting
            return 0
        for ci, _, result in still:
            if result is not None:
                pr_news.known(row, str(ci.get("pr_url")), result, now)
        line = clip("；".join(told[1] for _, told in done), 120)
        if reason is not None:
            # 交不回去：这几个不再等，话留着过一会儿再交；其余的照旧等。
            why = "没有执行员工" if reason == "not_active" else reason
            if row.waiting_on is None and is_lead(row) and row.parent_id is None:
                row.status = "in_progress"  # 牵头的停在进行中，巡检会接着叫它
            elif row.waiting_on is None:
                # 停下等人：谁补一句话、点开工都能叫起它；标成进行中就没有入口了。
                owner = service.stuck_owner(row)
                row.waiting_on = {
                    "kind": "human",
                    "user_id": str(owner) if owner else None,
                    "human_text": clip(f"CI 有结果了，没能交回：{why}", service.STUCK_TEXT_MAX),
                }
            for _, told in done:
                _queue(row, now, told[0])
            await _missed(session, row, now, why, cfg, line)
            return 0
        add_event(
            session,
            row,
            kind="github",
            actor_type="system",
            actor_id=None,
            human_text=line,
            detail={"pr_url": urls[0], "note": note},
        )
        return 1

    return await one_by_one.each(session, ids, "ci", one)


def _overdue_ci(ci: dict[str, Any], now: datetime) -> str:
    """等了太久没结果：叫它自己看一眼的话；还没到时候返回空串。"""
    since = _since(ci, "since", now)
    if now - since < CI_TIMEOUT:
        return ""
    minutes = int((now - since).total_seconds() // 60)
    return (
        f"你在等 PR {ci.get('pr_url')} 的 CI，{minutes} 分钟没收到结果"
        "（GitHub 事件可能没送到，或 CI 没触发）：用 gh pr checks 看一眼现在的状态"
        "（不要 --watch），还在跑就再调 wait_for_ci，没触发就查原因。"
    )


# ---- 单条事件 ----------------------------------------------------------------------------------


async def _lock_open(session: AsyncSession, root: WorkTask) -> bool:
    """改之前锁住整行重读：平台自己合并、发布（见 ship）、别的循环也在改它。返回还开着没有。"""
    await session.refresh(root, with_for_update=True)
    return root.status in WORK_TASK_OPEN


async def on_closed(
    session: AsyncSession, root: WorkTask, pr: dict[str, Any], url: str, now: datetime
) -> bool:
    """这个 PR 合并了或关掉了：记下来，并排上要告诉牵头员工的话。webhook 和轮询（pr_watch）共用，
    调用方已锁住这一行。返回记没记：不是这件事的、记过的都不重复。"""
    if not await pr_watch.apply(session, root, pr, url):
        return False
    if await ship.busy(session, root, pr_url=url):
        # 平台自己在合并它：做完会把结果交回牵头的员工，这里不另外叫。
        return True
    if local_dev.working(root):
        # 他在本地做，合并、换 PR 都是他自己的安排：只记着，等他说改好了再接着推进。
        what = "已经合并" if pr.get("merged") else "被关掉了，没有合并"
        name = local_dev.of(root)["name"]
        _queue(root, now, f"PR {url} {what}（{name}在本地开发）。", quiet=True)
        return True
    if pr.get("merged"):
        sha = str(pr.get("merge_commit_sha") or "")[:7]
        _queue(
            root,
            now,
            f"PR {url} 已经合并（合并提交 {sha}，平台在 GitHub 上看到后记了「已合并」）："
            "按流程接着推进合并后的验证和上线。",
        )
    else:
        _queue(root, now, f"PR {url} 被关掉了，没有合并：看一下原因，决定接下来怎么做。")
    return True


async def _superseded(session: AsyncSession, ev: GithubWebhookEvent, number: int) -> bool:
    """这条是出过错又重来的，而同一个 PR 后来的开关、新提交已经处理过了：不能拿旧的盖掉。"""
    if RETRY_KEY not in (ev.payload or {}):
        return False
    found = await session.scalar(
        select(GithubWebhookEvent.id)
        .where(
            GithubWebhookEvent.id > ev.id,
            GithubWebhookEvent.event == "pull_request",
            GithubWebhookEvent.repo == ev.repo,
            GithubWebhookEvent.pr_numbers.contains([number]),
            GithubWebhookEvent.action.in_(("closed", *HEAD_ACTIONS)),
            GithubWebhookEvent.processed_at.is_not(None),
        )
        .limit(1)
    )
    return found is not None


async def _on_pull_request(session: AsyncSession, ev: GithubWebhookEvent, now: datetime) -> str:
    p = ev.payload or {}
    number = p.get("number")
    if not isinstance(number, int):
        return "ignored: no number"
    merged, linked = bool(p.get("merged")), []
    # 关掉没合并的不关联：之后改标题也一样。
    if merged or (ev.action in LINK_ACTIONS and p.get("state") != "closed"):
        from coreman.core.work_tasks import takeover  # 它引用本模块

        author = str(p.get("author") or "")
        link = str(p.get("html_url") or pr_link(ev.repo, number))
        codes, how = list(p.get("codes") or []), {}
        if not codes and ev.action == "opened":
            codes = await takeover.guess(session, author, link)
            how = {"how": "没写任务编号，他正在本地开发的只有这一件、仓库也对得上"}
        linked = await takeover.link(
            session,
            codes,
            author,
            link,
            ev.head_sha,
            branch=str(p.get("branch") or ""),
            merged=merged,
            **how,
        )
        await session.flush()
    roots = await _roots(session, ev.repo, number)
    if not roots:
        return "ignored: no task"
    if not p.get("merged") and await _superseded(session, ev, number):
        return "ignored: newer event"
    url = str(p.get("html_url") or pr_link(ev.repo, number))
    for root in roots:
        if await _lock_open(session, root):
            delivery.set_branch(root, url, str(p.get("branch") or ""))
    await session.flush()  # 下面会重读这几行
    if ev.action == "closed" or (merged and linked):  # 合并之后才在标题里补上编号的，当场记已合并
        done = 0
        for root in roots:
            if await _lock_open(session, root) and await on_closed(
                session, root, p, url, ev.received_at
            ):
                done += 1
        return f"closed: {done} task(s)"
    if ev.action in HEAD_ACTIONS and ev.head_sha:
        for root in roots:
            if not await _lock_open(session, root):
                continue
            if ev.action == "reopened":
                delivery.set_closed(root, url, False)
            data = dict(root.delivery or {})
            if (
                parse_pr(data.get("pr_url")) != (ev.repo, number)
                or data.get("head_sha") == ev.head_sha
            ):
                # 当前提交只记在跟的那个 PR 的。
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


async def note_branch(session: AsyncSession, root: WorkTask, url: str) -> None:
    """刚登记的 PR：开 PR 的事件多半已经收到过，从里面找分支名；没收到的等轮询补（见 pr_watch）。"""
    repo, number = parse_pr(url) or ("", 0)
    branch = await session.scalar(
        select(GithubWebhookEvent.payload["branch"].astext)
        .where(
            GithubWebhookEvent.event == "pull_request",
            GithubWebhookEvent.repo == repo,
            GithubWebhookEvent.pr_numbers.contains([number]),
            GithubWebhookEvent.payload.has_key("branch"),
        )
        .order_by(GithubWebhookEvent.id.desc())
        .limit(1)
    )
    delivery.set_branch(root, url, branch or "")


async def _user_for(session: AsyncSession, login: str) -> User | None:
    if not login:
        return None
    user = await session.scalar(select(User).where(func.lower(User.github_login) == login.lower()))
    return user if user is not None and user.status == "active" else None


def _same_commit(a: str, b: str) -> bool:
    """两个提交号（可能一个是缩写）是不是同一个。"""
    n = min(len(a), len(b))
    return n >= 7 and a[:n] == b[:n]


async def _merge_questions(
    session: AsyncSession, repo: str, number: int, *, lock: bool
) -> list[WorkTask]:
    """还没答的合并卡里问到这个 PR 的；一张卡问几个 PR 的，哪一个都算。"""
    stmt = (
        select(WorkTask)
        .where(
            WorkTask.status.in_(WORK_TASK_OPEN),
            WorkTask.ask.is_not(None),
            cast(WorkTask.ask["merge"], Text).ilike(_like(repo, number)),
        )
        # 由下往上锁，见 handover.lock_below。
        .order_by(WorkTask.id.desc())
        .execution_options(populate_existing=True)
    )
    found = (await session.scalars(stmt.with_for_update() if lock else stmt)).all()
    return [
        r
        for r in reversed(found)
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
    提交要是合并卡上那个，而且卡要在他批准之前就发出了：之后才发、换的新卡他还没看过，那时已有的
    批准算不算在发卡时核对过（见 early_approval）。涉及钱、有表结构改动的，批准时还写了话的，只认
    在卡上点。"""
    from coreman.core.work_tasks import early_approval  # 它引用本模块

    number = (ev.pr_numbers or [0])[0]
    user = await _user_for(session, login)
    if user is None:
        return "ignored: unknown login"
    if not await _merge_questions(session, ev.repo, number, lock=False):
        return "ignored: no open merge card"
    # 先读 PR 现在的提交，再锁合并卡：等 GitHub 时不能占着它。
    current = commit or await current_head(session, ev.repo, number, cfg.token, client)
    current = current.lower()
    at = ship_steps.parse_time((ev.payload or {}).get("at")) or ev.received_at
    questions = await _merge_questions(session, ev.repo, number, lock=True)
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
        sent = ship_steps.parse_time((question.ask or {}).get("created_at"))
        if sent is not None and sent > at:
            add_event(
                session,
                question,
                kind="github",
                actor_type="system",
                actor_id=None,
                human_text=f"GitHub 上{how}，但这张合并卡是之后才发的，没算数",
                detail={"login": login, "repo": ev.repo, "number": number},
            )
            continue
        why = await early_approval.must_click(session, root, merge)
        if not why and not just_yes((ev.payload or {}).get("body")):
            why = "还写了话，平台不判断是不是先别合"
        merge = {**merge, "reviewed": ev.event == "pull_request_review"}
        if not why and await early_approval.doubted(session, root, merge, user, at, read=False):
            why = "之后有人在 PR 上说过话、要求修改，或收回了批准"
        if why:
            line = f"GitHub 上{how}，但{why}：要在卡上点，没算数"
            add_event(
                session,
                question,
                kind="github",
                actor_type="system",
                actor_id=None,
                human_text=line,
                detail={"login": login, "repo": ev.repo, "number": number},
            )
            if ship.permitted(root, question.ask or {}, user.id):
                await _ask_to_click(session, question, user, line, cfg.base_url)
            continue
        expected = str(merge.get("head") or merge.get("report_commit") or "").lower()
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
        question.ask = {**(question.ask or {}), "merge": merge}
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
            await session.refresh(question)
            question.ask = before_ask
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


async def _ask_to_click(
    session: AsyncSession, question: WorkTask, user: User, line: str, base_url: str
) -> None:
    """他以为批准过了，这件事其实还在等他点卡：私聊告诉他，每人每张卡只说一次。"""
    bot = await cards.sender(session, question, to=user.id)
    pid = await feishu_user_id(session, user.id)
    if bot is None or not pid:
        return
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task:{question.id}:click:{(question.ask or {}).get('id')}:{user.id}",
        target={"user_id": pid},
        payload={"card": cards.result_card(question, line, base_url)},
    )


async def _on_review(
    session: AsyncSession, ev: GithubWebhookEvent, cfg: Config, client: httpx.AsyncClient
) -> str:
    p = ev.payload or {}
    if ev.action == "submitted" and p.get("state") in ("changes_requested", "commented"):
        from coreman.core.work_tasks import pr_talk  # 它引用本模块

        return await pr_talk.heard(session, ev)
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


def merge_command(body: Any) -> bool:
    """这条评论就是合并口令，不是在说别的。"""
    return str(body or "").strip().lower() == MERGE_COMMAND


def just_yes(body: Any) -> bool:
    """没写什么，或只说了同意：不是在说别的。"""
    said = MARKS.sub("", str(body or "").lower()).strip(" \t\r\n.,!~。，！")
    return merge_command(body) or said in YES


async def _on_comment(
    session: AsyncSession, ev: GithubWebhookEvent, cfg: Config, client: httpx.AsyncClient
) -> str:
    p = ev.payload or {}
    if ev.action != "created":
        return "ignored: not a new comment"
    if not merge_command(p.get("body")):
        from coreman.core.work_tasks import pr_talk  # 它引用本模块

        return await pr_talk.heard(session, ev)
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
        if not await _lock_open(session, root):
            continue
        data = dict(root.delivery or {})
        data["mergeable_check"] = {"since": now.isoformat(), "base": ev.head_sha}
        root.delivery = data
    return f"mergeable check: {len(roots)} task(s)"


async def _failure(
    client: httpx.AsyncClient, token: Token | None, repo: str, run_id: Any
) -> list[str]:
    """失败的 job 和步骤（要令牌）。"""
    path = f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"
    try:
        jobs = await _pages(client, token, path, "jobs")
    except Unreadable:
        jobs = None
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
    client: httpx.AsyncClient, token: Token | None, repo: str, base: str, head: str
) -> bool:
    if base == head:
        return True
    data = await _get(client, token, f"/repos/{repo}/compare/{base}...{head}")
    return isinstance(data, dict) and data.get("status") in ("ahead", "identical")


# 检查链接里的运行编号。
_RUN = re.compile(r"/actions/runs/(\d+)")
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
    client: httpx.AsyncClient, token: Token | None, repo: str, env: str, run: dict[str, Any]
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
    root: WorkTask,
    repo: str,
    env: str,
    merged: str,
    *,
    ok: bool,
    sure: bool,
    manual: bool,
    cancelled: bool = False,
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
    # 说过被取消的，之后真没成功还要说一次。
    return not said if cancelled else all(e.get("conclusion") == "cancelled" for e in said)


async def _expected(session: AsyncSession, root: WorkTask, env: str) -> bool:
    """这个环境发布成功要不要为它单独叫醒牵头的员工：批准了发布、正问着能不能发的要；明明在等
    别的（子任务、CI、人的答复、`wait_for` 的 events），或整件事已经上线的不用。看不出在等什么的，
    照旧叫。登记过等这次发布的，由 awaits 叫醒，这句跟着那一轮一起交。"""
    stage = (root.delivery or {}).get("stage")
    if stage in ("release_approved", "released"):
        return bool(stage == "release_approved")
    waiting = waits.current(root)
    others = waiting.get("codes") or waits.cis(waiting) or waiting.get("events")
    if not others and waiting.get("kind") != "human":
        return True
    asks = await session.scalars(
        select(WorkTask.ask).where(
            WorkTask.code.in_(waiting.get("codes") or []), WorkTask.ask.is_not(None)
        )
    )
    for ask in (root.ask or {}, *asks):
        ask = ask or {}  # 答过的存的是空
        cards = merge_review.each(ask.get("release") or {})
        cards += [card.get("release") or {} for card in merge_review.each(ask.get("merge") or {})]
        if any(card.get("env") == env for card in cards):
            return True
    return False


async def _replaced(
    session: AsyncSession, ev: GithubWebhookEvent, env: str, cfg: Config
) -> dict[str, Any] | None:
    """同一个仓库的这个环境，后面更新的一次发布（在排队、在跑、跑完了都算）；没有返回 None。"""

    def order(p: dict[str, Any]) -> tuple[int, int]:
        return int(p.get("id") or 0), int(p.get("run_attempt") or 0)

    rows = await session.execute(
        select(GithubWebhookEvent.payload, GithubWebhookEvent.head_sha).where(
            GithubWebhookEvent.event == "workflow_run",
            GithubWebhookEvent.repo == ev.repo,
            GithubWebhookEvent.received_at > ev.received_at - timedelta(days=1),
        )
    )
    newer = [
        {**p, "head_sha": head}
        for p, head in rows
        if deploy_env(ev.repo, str(p.get("name") or ""), cfg.deploy) == env
        and order(p) > order(ev.payload)
    ]
    return max(newer, key=order, default=None)


class _Later(Exception):
    """这条事件过一会儿再看，不是没处理成。"""

    def __init__(self, at: datetime) -> None:
        super().__init__(at.isoformat())
        self.at = at


async def _on_workflow_run(
    session: AsyncSession,
    ev: GithubWebhookEvent,
    now: datetime,
    cfg: Config,
    client: httpx.AsyncClient,
) -> str:
    from coreman.core.work_tasks import pr_news  # 它引用本模块

    p = ev.payload or {}
    env = deploy_env(ev.repo, str(p.get("name") or ""), cfg.deploy)
    if ev.action != "completed" or env is None:
        if ev.action and env is None:
            return await pr_news.finished(session, ev)
        return "ci" if ev.action else "ignored"
    repo = ev.repo.lower()
    candidates = [
        (r, merged)
        for r in await _repo_roots(session, repo, merged=True)
        if (merged := delivery.merge_sha(r, repo))
        and delivery.deployed(r, repo, env, merged) is None
    ]
    conclusion = str(p.get("conclusion") or "")
    if not candidates:
        return f"deploy {env}: no task"
    cancelled = conclusion == "cancelled"
    if cancelled and (newer_run := await _replaced(session, ev, env, cfg)):
        # 被更新的一次顶掉了，看那一次的结果。那一次发的是不带这次合并的旧版（退回）的不算：
        # 它跑完也不会说到这件事，没人知道改动没发上去。看不出发的是哪个版本的，当作顶掉了。
        going = deployed_sha(newer_run) if cfg.token else ""
        candidates = [
            (r, merged)
            for r, merged in candidates
            if going and not await _contains(client, cfg.token, ev.repo, merged, going)
        ]
        if not candidates:
            return f"deploy {env}: newer run"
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
    url = str(p.get("html_url") or "")
    manual, told = p.get("trigger") == "workflow_dispatch", 0
    how = {"ok": ok, "sure": bool(deployed), "manual": manual, "cancelled": cancelled}
    if cancelled and now < (at := ev.received_at + CANCEL_GRACE):
        if any(_news(root, repo, env, merged, **how) for root, merged in roots):
            raise _Later(at)
        return f"deploy {env}: no task"
    reasons = [] if ok or cancelled else await _failure(client, cfg.token, ev.repo, p.get("id"))
    for root, merged in roots:
        # 由下往上锁，见 handover.lock_below。
        asked = await _release_questions(session, root, repo, env) if ok and deployed else []
        if (
            not await _lock_open(session, root)
            or not _news(root, repo, env, merged, **how)
            or await ship.busy(session, root, repo_url=ev.repo, env=env)
        ):
            # 说过了；或是平台自己发的，由它跟到跑完、记结果、交回。
            continue
        newer = delivery.latest(root, repo, env) if ok else None
        if newer and (ship_steps.parse_time(newer.get("at")) or now) > ev.received_at:
            # 隔了一会儿才处理成，这期间又发过别的版本（如退回旧版）：现在跑着的不是它。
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
            "at": ev.received_at.isoformat(),
            **({"failed": reasons} if reasons else {}),
        }
        text = f"{env} 环境发布{'成功' if ok else '没成功（' + (conclusion or '未知') + '）'}"
        if cancelled:
            text = f"{env} 环境的发布被取消了，之后没有更新的一次"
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
            else "这次改动没有发上去：看是谁、为什么取消的，还要发就重新发。"
            if cancelled
            else "看失败原因，派人修好或重跑，不用再派人去查发没发上去。"
            "这次合并之后再没发成不另外通知，发成了会通知你。"
        )
        # 没人在等的发布成功只记下来，跟着下一轮一起交；收掉了发布卡的，结果随那张卡交回。
        quiet = ok and not await _expected(session, root, env)
        for question in asked:
            quiet = await _close_released(session, root, question, cfg.base_url) or quiet
        if local_dev.working(root):
            # 他自己在合并、部署：没成功的告诉他，牵头的员工等他说改好了。
            quiet = True
            if not ok:
                from coreman.core.work_tasks import takeover  # 它引用本模块

                why = f"没过的：{'；'.join(reasons)}。" if reasons else ""
                said = f"{repo} {text}。{why}运行记录：{url}"
                await takeover.tell(session, root, said, f"deploy:{url}", cfg.base_url)
        marks: dict[str, Any] = {"quiet": True} if quiet else {}
        _queue(root, ev.received_at, note, **marks)
    return f"deploy {env}: {told} task(s)" if told else f"deploy {env}: no task"


async def _release_questions(
    session: AsyncSession, root: WorkTask, repo: str, env: str
) -> list[WorkTask]:
    """这件事里问把这个仓库发到这个环境、还没点的发布卡；有人正在点的不等，由他点的那次处理。"""
    rows = await session.scalars(
        select(WorkTask)
        .where(
            WorkTask.root_id == root.id,
            WorkTask.status.in_(WORK_TASK_OPEN),
            WorkTask.ask.has_key("release"),
        )
        .order_by(WorkTask.id.desc())
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    return [
        row
        for row in rows
        if any(
            ship.repo_of(card) == repo and card.get("env") == env
            for card in merge_review.each((row.ask or {})["release"])
        )
    ]


async def _close_released(
    session: AsyncSession, root: WorkTask, row: WorkTask, base_url: str
) -> bool:
    """别的发布已经把这张卡问的都带上去了：收掉，不用人再点，接下来做什么照常交回牵头的员工。还差
    一个仓库没到的、要换成写明的版本的、写了依据说线上其实没有的，留着等他点。"""
    from coreman.core.work_tasks import flow, live_check  # 它们引用本模块

    before = row.ask or {}
    seen = []
    for card in merge_review.each(before["release"]):
        repo = ship.repo_of(card)
        sha = str(card.get("merge_sha") or "") or delivery.merge_sha(root, repo)
        there = delivery.deployed(root, repo, str(card["env"]), sha)
        if there is None or card.get("evidence") or "replaces" in card:
            return False
        hit = live_check.Online(
            str(there.get("url") or ""),
            str(there.get("sha") or "")[:12],
            delivery.last_merged(root, repo),
            sha,
            tag=str(there.get("tag") or ""),
        )
        seen.append((card, hit))
    lines, _ = await live_check.note_online(
        session, root, seen, await live_check.still_open(session, root)
    )
    envs = "、".join(dict.fromkeys(str(card["env"]) for card, _ in seen))
    line = f"别的发布已经把这次的改动带到 {envs} 了，不用再点"
    status = row.status
    row.status, row.ask, row.waiting_on, row.closed_at = "done", None, None, utcnow()
    row.summary = line
    add_event(
        session,
        row,
        kind="ship",
        actor_type="system",
        actor_id=None,
        human_text=line,
        detail={"action": "release", "ok": True, "result": line, "next": "\n".join(lines)},
    )
    await flow.settle(
        session, row, before_ask=before, before_status=status, actor_id=None, base_url=base_url
    )
    return True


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
    # check_suite：等 CI 时用到（见 `_ci_waits`），没人等的记下来看一眼。
    from coreman.core.work_tasks import pr_news  # 它引用本模块

    return await pr_news.finished(session, ev)


async def _events(
    session: AsyncSession, now: datetime, cfg: Config, client: httpx.AsyncClient
) -> int:
    """处理还没处理的事件，每条一个事务。返回看了几条。"""
    again = GithubWebhookEvent.payload[RETRY_KEY]["at"].astext
    ids = list(
        await session.scalars(
            select(GithubWebhookEvent.id)
            .where(
                GithubWebhookEvent.processed_at.is_(None),
                or_(again.is_(None), cast(again, DateTime(timezone=True)) <= now),
            )
            .order_by(GithubWebhookEvent.id)
            .limit(BATCH)
        )
    )
    await session.commit()

    async def one(event_id: int) -> int:
        await _handle(session, event_id, now, cfg, client)
        return 1

    return await one_by_one.each(session, ids, "events", one)


async def _handle(
    session: AsyncSession, event_id: int, now: datetime, cfg: Config, client: httpx.AsyncClient
) -> None:
    ev = await session.scalar(
        select(GithubWebhookEvent)
        .where(GithubWebhookEvent.id == event_id, GithubWebhookEvent.processed_at.is_(None))
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if ev is None:
        return
    try:
        async with session.begin_nested():
            outcome = await _process(session, ev, now, cfg, client)
    except _Later as exc:
        tries = int(((ev.payload or {}).get(RETRY_KEY) or {}).get("n") or 0)
        ev.payload = {**(ev.payload or {}), RETRY_KEY: {"n": tries, "at": exc.at.isoformat()}}
        return
    except Exception as exc:  # noqa: BLE001 一条出错不拖累后面的
        payload = dict(ev.payload or {})
        tries = int((payload.get(RETRY_KEY) or {}).get("n") or 0)
        if not isinstance(exc, Unreadable):
            log.warning("github_hooks_event_failed", github_event=ev.event, **failure_fields(exc))
        if tries < len(EVENT_RETRIES):
            at = now + EVENT_RETRIES[tries]
            ev.payload = {**payload, RETRY_KEY: {"n": tries + 1, "at": at.isoformat()}}
            return
        log.error(
            "github_hooks_event_given_up",
            github_event=ev.event,
            event_id=ev.id,
            repo=ev.repo,
            tries=tries + 1,
            error=type(exc).__name__,
        )
        outcome = f"error: {type(exc).__name__}"
    ev.processed_at, ev.outcome = utcnow(), outcome[:200]


# ---- 冲突检查与叫醒牵头员工 ----------------------------------------------------------------------


async def _mergeable(
    session: AsyncSession, now: datetime, cfg: Config, client: httpx.AsyncClient
) -> int:
    if not cfg.token:
        return 0
    from coreman.core.work_tasks import pr_news, pr_state  # 它们引用本模块

    checking = (
        WorkTask.parent_id.is_(None),
        WorkTask.status.in_(WORK_TASK_OPEN),
        WorkTask.delivery.has_key("mergeable_check"),
    )
    ids = [
        row_id
        for row_id, check in await session.execute(
            select(WorkTask.id, WorkTask.delivery["mergeable_check"])
            .where(*checking)
            .order_by(WorkTask.id)
        )
        if not _read_lately(check or {}, now)
    ]
    await session.commit()

    async def one(row_id: int) -> int:
        # 先读 PR 再锁行改：等 GitHub 时平台可能刚合并完，拿旧的写回去会把它盖掉。
        row = await session.get(WorkTask, row_id, populate_existing=True)
        before = (row.delivery if row is not None else None) or {}
        await session.commit()
        parsed = parse_pr(before.get("pr_url"))
        path = f"/repos/{parsed[0]}/pulls/{parsed[1]}" if parsed else ""
        unread = False
        try:
            pr = await _get(client, cfg.token, path) if path else None
        except Unreadable:
            pr, unread = None, True
        row = await one_by_one.lock(session, row_id, *checking)
        if row is None:
            return 0
        data = dict(row.delivery or {})
        check = dict(data.get("mergeable_check") or {})
        if any(data.get(key) != before.get(key) for key in ("mergeable_check", "pr_url", "stage")):
            # 这期间又有推送、换了 PR 或已经合并：下一轮按新的看。
            return 0
        if unread:
            # 没答上来的这段不算进「还没算出来」的时限，过一会儿再读。
            if _unread(check, now):
                data["mergeable_check"] = {**check, "since": now.isoformat()}
            else:
                data.pop("mergeable_check", None)
                log.error("github_hooks_mergeable_given_up", code=row.code)
            row.delivery = data
            return 0
        _answered(check)
        try:
            since = datetime.fromisoformat(str(check.get("since")))
        except ValueError:
            since = now
        if not isinstance(pr, dict):
            pr = {}
        state = str(pr.get("mergeable_state") or "")
        if not pr or (pr.get("mergeable") is None and state != "dirty"):
            # 还没算出来（或没有这个 PR）：过一会儿再查，太久就算了。
            if now - since >= MERGEABLE_GIVE_UP:
                data.pop("mergeable_check", None)
            else:
                data["mergeable_check"] = {**check, "read_at": now.isoformat()}
            row.delivery = data
            return 0
        data.pop("mergeable_check", None)
        url = str(data.get("pr_url"))
        key, head = merge_review.pr_key(url), str((pr.get("head") or {}).get("sha") or "")
        # 每个 PR 说过冲突的是哪个提交：默认分支再往前走不重复说；推了新提交还冲突、
        # 解决过又冲突了，再说一次。
        told = data.get("conflict_heads") or {}
        if state == "dirty" and pr.get("state") == "open" and told.get(key) != head:
            if await ship.busy(session, row, pr_url=url):
                # 平台正在合并它：合不上会自己交回，先不说，合完还开着再看。
                data["mergeable_check"] = {**check, "read_at": now.isoformat()}
                row.delivery = data
                return 0
            row.delivery = data
            state_now = pr_state.State(url, head, conflict=True)
            _, new = await pr_news.call_maker(session, row, state_now, now)
            return int(new)
        if pr.get("mergeable") and key in told:
            data["conflict_heads"] = {k: v for k, v in told.items() if k != key}
        row.delivery = data
        return 0

    return await one_by_one.each(session, ids, "mergeable", one)


def _wakeable(row: WorkTask, now: datetime) -> bool:
    if _saves(row) or results.on_a_click(row) or (holds(row) and kept(row)):
        # 人暂停了、停着等人点卡，或继续后还在等人批准：话留着，和之后那一轮一起交。
        return False
    if row.status in ("todo", "review"):
        return False  # 改派了还没开工、交付了在等验收：开工、退回重做时和那一轮一起交
    wakes = (row.delivery or {}).get("github_wake") or []
    if wakes and not _loud(wakes):
        return row.status not in WORK_TASK_OPEN  # 已经结束的：没有下一轮了，去掉
    return not wakes or any(_wake_due(wake, now) for wake in _loud(wakes))


async def _lead_wakes(session: AsyncSession, now: datetime, cfg: Config) -> int:
    queued = WorkTask.delivery.has_key("github_wake")
    rows = await session.scalars(
        select(WorkTask)
        .where(queued)
        .order_by(WorkTask.id)
        .execution_options(populate_existing=True)
    )
    ids = [row.id for row in rows if _wakeable(row, now)]
    await session.commit()

    async def one(row_id: int) -> int:
        # 锁住重读再看：这期间人可能刚点了暂停，别的循环可能刚把它叫起来。
        row = await one_by_one.lock(session, row_id, queued)
        if row is None or not _wakeable(row, now):
            return 0
        wakes = (row.delivery or {}).get("github_wake")
        since = signals.told_since(wakes or [])
        reason = await _wake(session, row, _told(wakes), "github", since) if wakes else "empty"
        if reason == "running":
            return 0
        if reason not in (None, "not_active", "empty"):
            await _missed(session, row, now, str(reason), cfg)
            return 0
        data = dict(row.delivery or {})
        if awaited := _awaited(data.pop("github_wake", None) or []):
            waits.drop(row, events=awaited)
        row.delivery = data
        return int(reason is None)

    return await one_by_one.each(session, ids, "wake", one)


async def _tell_holders(session: AsyncSession, now: datetime, base_url: str) -> None:
    """整件事由人负责着，没有 AI 员工可叫：攒着的这些里要人知道的，私聊告诉他一次。话仍留着，交回
    AI 员工时一起交。暂停着的等继续了再说；换了人负责的，告诉新的那位。"""
    if not base_url:
        return
    held = (
        WorkTask.assignee_bot_id.is_(None),
        WorkTask.assignee_user_id.is_not(None),
        WorkTask.status.in_(service.HELD),
        WorkTask.delivery.has_key("github_wake"),
    )
    ids = list(await session.scalars(select(WorkTask.id).where(*held).order_by(WorkTask.id)))
    await session.commit()

    async def one(row_id: int) -> int:
        row = await one_by_one.lock(session, row_id, *held)
        if row is None or progress.is_paused(row):
            return 0
        who, data = str(row.assignee_user_id), dict(row.delivery or {})
        wakes = data["github_wake"]
        new = [wake for wake in wakes if wake.get("holder") != who and wake.get("human")]
        if not new:
            return 0
        said = "\n".join(dict.fromkeys(clip(wake["human"], 600) for wake in new))
        await handover.tell_news(session, row, said, f"{who}:{new[-1]['at']}", base_url)
        told = [{**wake, "holder": who} if wake in new else wake for wake in wakes]
        row.delivery = {**data, "github_wake": told}
        return 0

    await one_by_one.each(session, ids, "tell_holders", one)


async def tick(
    session: AsyncSession,
    now: datetime,
    cfg: Config,
    http: httpx.AsyncClient | None = None,
    base_url: str = "",
    issuance: Issuance | None = None,
) -> int:
    """处理新收到的事件、检查等 CI 和等别的事（见 awaits）的任务、冲突检查、叫醒牵头员工。
    返回叫醒和记下的件数。

    每条事件、每件任务处理完各自提交，`session` 里不要带着没提交的改动进来。
    """
    # 它们引用本模块
    from coreman.core.work_tasks import awaits, merge_ready, pr_news, pr_talk

    client = http or httpx.AsyncClient(timeout=TIMEOUT)
    cfg = replace(cfg, base_url=base_url or cfg.base_url)
    try:
        handled = await _events(session, now, cfg, client)
        count = await pr_news.look(session, now, cfg, client)
        count += await pr_talk.tick(session, now, cfg, client)
        count += await _ci_waits(session, now, cfg, client)
        count += await _mergeable(session, now, cfg, client)
        count += await merge_ready.tick(session, now, cfg, client, issuance)
        # 等的事有了结果的，把上面几步攒下要告诉它的一起带上，只叫一轮。
        count += await awaits.tick(session, now, cfg, client)
        count += await pr_news.deliver(session, now)
        count += await _lead_wakes(session, now, cfg)
        await _tell_holders(session, now, cfg.base_url)
    finally:
        if http is None:
            await client.aclose()
    if handled:
        await session.execute(
            delete(GithubWebhookEvent).where(
                GithubWebhookEvent.processed_at.is_not(None),
                GithubWebhookEvent.received_at < now - KEEP,
            )
        )
        await session.commit()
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
        try:
            head = await current_head(session, repo, number, cfg.token, client)
        except Unreadable:
            head = await _event_head(session, repo, number)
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
        from coreman.core.work_tasks import pr_news  # 它引用本模块

        waits.drop(row, prs=[ci["pr_url"]])
        pr_news.known(row, ci["pr_url"], result, now)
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
