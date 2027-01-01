"""平台以点同意的人的 GitHub 身份合并 PR、等主干构建、发布上线：每一步怎么做（引擎见 `ship`）。

每个函数看一眼 GitHub、最多做一个动作就返回：`Later` 过一会儿再来，`Done` 这一步做完了，
`Failed` 做不成、交回调度员。做到哪写在 `memo` 里由引擎落库，进程重启后从那里接着做；这里不碰
数据库。GitHub 暂时用不了抛 `Unavailable`，令牌没有权限抛 `Refused`，都由引擎处理。

- 合并和在 GitHub 页面上点合并是同一套规则：必需检查没过、有冲突、有没解决的评审对话都不合并，
  落后主干的先同步；不是必需的检查，点同意之前就没过的不拦，之后新跑出来没过的才拦。
  几个 PR 一起合并的，先等每个都能合并了再动手（`ready`），免得合了一半停下来。
- 发布流程只认主干上构建好的镜像：合并后等主干构建跑完再触发，跟到跑完，再按发布流程自己写的
  发布记录（GitHub Deployment，task=release）核对线上版本确实包含这次合并。
- 构建机掉线这类失败自动重发；`WORK_TASK_RELEASE_RETRY_ON` 认出的失败（例如在等别人确认）隔一段
  再发一次，最长一天；其余失败写明原因交回。
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

from coreman.core.work_tasks import merge_review
from coreman.core.work_tasks.github_person import Person, Refused, Unavailable
from coreman.core.work_tasks.service import clip

FAILED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
ACTIONS_BOT = "github-actions[bot]"
# 从最近这么多条发布记录里找某次运行写的那条。
RELEASES_MAX = 30
UNKNOWN_WAIT = timedelta(minutes=5)
# 必需检查最多等这么久；不是必需的检查等一会儿就按 GitHub 的规则放行。
CHECKS_WAIT = timedelta(minutes=90)
SOFT_WAIT = timedelta(minutes=30)
# 没有在跑的检查、GitHub 还不让合并：后面的检查可能还没建出来（刚推送、前一个 job 刚跑完），
# 等这么久还是这样才算数。
SETTLE = timedelta(minutes=1)
UPDATES_MAX = 5
# 同步主干是 GitHub 接下后再做的：这么久 PR 还没有新提交才再试一次。
UPDATE_WAIT = timedelta(minutes=2)
MERGE_TRIES = 10
BUILD_START = timedelta(minutes=2)
BUILD_WAIT = timedelta(minutes=90)
RUN_WAIT = timedelta(hours=3)
# 触发发布时断了网：这么久还看不到新的运行就再触发一次；GitHub 说接下了的多等一会儿。
LOST_WAIT = timedelta(minutes=3)
ACCEPTED_WAIT = timedelta(minutes=2)
SENDS_MAX = 5
INFRA_MINUTES = (1, 5, 15)
# 在等别人确认的：他确认完最多再等这么久就发上去。
RETRY_MINUTES = (3, 10, 15)
RETRY_FOR = timedelta(hours=24)
OLDER_MAX = 3
# 构建机、GitHub 自己的问题，和代码无关：重发就行。
INFRA = re.compile(
    r"lost communication with the server|received a shutdown signal|not acquired by Runner"
    r"|encountered an internal error",
    re.IGNORECASE,
)
# 合并请求撞上别人刚合并、GitHub 还在算：过几秒再试。
RACED = re.compile(r"was modified|not mergeable|already in progress", re.IGNORECASE)
NOISE = re.compile(r"^Process completed with exit code \d+\.?$")
# GitHub 自己加的提示，每次运行都有，和在等谁无关。
SYSTEM_NOTE = re.compile(r"\bdeprecat|\bNode\.js \d+|ubuntu-latest", re.IGNORECASE)
TAG_COMMIT = re.compile(r"^([0-9a-f]{7,40})(?:-|$)")

Reader = Callable[[str], Awaitable[Any]]


@dataclass(frozen=True)
class Later:
    """过 `seconds` 秒再来；`text` 非空时换掉进展卡上那一句。"""

    seconds: float
    text: str = ""


@dataclass(frozen=True)
class Done:
    line: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Failed:
    line: str
    detail: dict[str, Any] = field(default_factory=dict)


Result = Later | Done | Failed
CONFLICT = Failed("PR 和主干有冲突，没有合并：先解决冲突", {"conflict": True})


def parse_time(raw: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


def _waited(memo: dict[str, Any], key: str, at: datetime) -> timedelta:
    """从第一次记下 `key` 到现在多久。"""
    start = parse_time(memo.get(key))
    if start is None:
        memo[key] = at.isoformat()
        return timedelta(0)
    return at - start


def repo_path(card: dict[str, Any]) -> str:
    return f"/repos/{card['owner']}/{card['repo']}"


def _reader(gh: Person) -> Reader:
    """给 `merge_review` 用的读函数：读不到返回 None，GitHub 用不了照样抛出去过会儿再来。"""

    async def read(path: str) -> Any:
        try:
            return await gh.get(f"/repos/{path}")
        except Refused:
            return None

    return read


async def contains(gh: Person, repo: str, base: str, head: str) -> bool | None:
    """`head` 包含 `base` 这个提交；读不到返回 None。"""
    return await covers(_quiet(gh), repo, base, head)


async def covers(get: Reader, repo: str, base: str, head: str) -> bool | None:
    """同 `contains`，用 `get` 读。"""
    size = min(len(base), len(head))
    if size >= 7 and base[:size] == head[:size]:
        return True
    data = await get(f"{repo}/compare/{base}...{head}")
    return data.get("status") in ("ahead", "identical") if isinstance(data, dict) else None


async def read(gh: Person, pr_url: str) -> merge_review.PullRequest | None:
    """这个 PR 现在什么样；读不到返回 None。"""
    match = merge_review.PR_URL.match(pr_url)
    if match is None:
        return None
    owner, name, number = match.groups()
    try:
        pr = await gh.get(f"/repos/{owner}/{name}/pulls/{number}")
    except Refused:
        return None
    return merge_review.pull_request(pr) if isinstance(pr, dict) else None


# ---- 合并 ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    name: str
    done: bool
    failed: bool
    at: datetime | None
    url: str


async def _pages(gh: Person, path: str, key: str) -> list[dict[str, Any]]:
    """翻页读完一个列表（`path` 里带着 `per_page=100`，内容在 `key` 下）。"""
    rows: list[dict[str, Any]] = []
    for page in itertools.count(1):
        data = await gh.get(path if page == 1 else f"{path}&page={page}")
        found = (data or {}).get(key) or []
        rows += found
        if len(found) < 100:
            break
    return rows


async def _checks(gh: Person, repo: str, sha: str) -> list[Check] | None:
    """这个提交上的检查，加上外部 CI 报的提交状态；令牌没有 Checks 权限时退回看 Actions 运行，
    都读不到返回 None。"""
    try:
        rows = await _pages(gh, f"{repo}/commits/{sha}/check-runs?per_page=100", "check_runs")
    except Refused:
        try:
            path = f"{repo}/actions/runs?head_sha={sha}&per_page=100"
            rows = await _pages(gh, path, "workflow_runs")
        except Refused:
            return None
    found = [
        Check(
            name=str(row.get("name") or "check"),
            done=row.get("status") == "completed",
            failed=row.get("conclusion") in FAILED,
            at=parse_time(row.get("completed_at") or row.get("updated_at")),
            url=str(row.get("html_url") or ""),
        )
        for row in rows
    ]
    try:
        statuses = await _pages(gh, f"{repo}/commits/{sha}/status?per_page=100", "statuses")
    except Refused:
        return found
    return found + [
        Check(
            name=str(row.get("context") or "status"),
            done=row.get("state") != "pending",
            failed=row.get("state") in ("failure", "error"),
            at=parse_time(row.get("updated_at")),
            url=str(row.get("target_url") or ""),
        )
        for row in statuses
    ]


def _names(checks: list[Check]) -> str:
    names = list(dict.fromkeys(c.name for c in checks))
    return "、".join(names[:5]) + (f" 等 {len(names)} 项" if len(names) > 5 else "")


def _failed_checks(checks: list[Check]) -> dict[str, Any]:
    return {"checks": [{"name": c.name, "url": c.url} for c in checks[:10]]}


async def _pull(
    gh: Person, card: dict[str, Any], memo: dict[str, Any], at: datetime
) -> tuple[str, dict[str, Any], str] | Done | Failed:
    """读 PR。已经合并、关掉了、还是草稿、点同意之后改了代码的直接有结果；其余返回
    （接口路径, PR, 现在的提交）。"""
    match = merge_review.PR_URL.match(str(card.get("pr_url") or ""))
    if match is None:
        return Failed("合并卡上的 PR 链接不对，没有合并")
    owner, name, number = match.groups()
    path = f"/repos/{owner}/{name}/pulls/{number}"
    pr = await gh.get(path)
    if pr.get("merged"):
        commit = str(pr.get("merge_commit_sha") or "")
        return Done(
            "PR 已经合并了" + (f"（提交 {commit[:7]}）" if commit else ""),
            {"commit": commit, "already_merged": True, "merged_at": pr.get("merged_at")},
        )
    memo.pop("unanswered", None)
    if pr.get("state") == "closed":
        return Failed("PR 已经关掉了，没有合并")
    if pr.get("draft"):
        return Failed("PR 还是草稿，没有合并：先在 GitHub 上转成待评审")
    head = str((pr.get("head") or {}).get("sha") or "")
    if memo.get("head") != head:
        moved = await merge_review.check_head(
            card, pr=merge_review.pull_request(pr), get=_reader(gh)
        )
        if moved:
            return Failed(f"没有合并：{moved}", {"needs_review": True})
        # 核对过才记下：核对时 GitHub 断了，恢复后要重新核对。
        memo["head"], memo["head_at"] = head, at.isoformat()
        memo.pop("quiet_at", None)
    return path, pr, head


async def merge(
    gh: Person,
    card: dict[str, Any],
    memo: dict[str, Any],
    at: datetime,
    *,
    who: str,
    agreed_at: datetime,
    check: bool = False,
) -> Result:
    """用他的令牌合并 PR。`agreed_at` 是他点同意的时间；`check`：等到能合并就返回，先不合并。"""
    found = await _pull(gh, card, memo, at)
    if not isinstance(found, tuple):
        return found
    path, pr, head = found
    repo = path.partition("/pulls/")[0]
    state = str(pr.get("mergeable_state") or "")
    if state == "dirty":
        return CONFLICT
    if pr.get("mergeable") is None or state in ("", "unknown"):
        if _waited(memo, "unknown_at", at) > UNKNOWN_WAIT:
            return Failed("GitHub 一直算不出这个 PR 能不能合并，没有合并：到 PR 页面上看一眼")
        return Later(5)
    memo.pop("unknown_at", None)
    if state == "behind":
        return await _update_branch(gh, path, head, memo, at)
    if state == "blocked":
        return await _blocked(gh, repo, head, memo, at)
    note = ""
    if state == "unstable":
        held = await _unstable(gh, repo, pr, head, _waited(memo, "head_at", at), agreed_at)
        if not isinstance(held, str):
            return held
        note = held
    if check:
        return Done()
    return await _merge_now(gh, f"{path}/merge", pr, head, memo, who, note)


async def look(gh: Person, card: dict[str, Any], memo: dict[str, Any], at: datetime) -> Result:
    """经 MCP 系统合并的 PR，合并前先看一眼：有冲突的不合，检查没跑完的等它跑完。

    只看谁来读都一样的：`mergeable_state` 按读的人算，平台的只读令牌看到「不让合并」，MCP 系统
    不一定合不了。其余由它的工具自己核对。同一个仓库刚合并了前一个 PR 时，GitHub 要重新算这一个
    有没有冲突（`mergeable` 是空的）：等它算完，不然工具只会说合不了。
    """
    found = await _pull(gh, card, memo, at)
    if not isinstance(found, tuple):
        return found
    path, pr, head = found
    if pr.get("mergeable") is False:
        return CONFLICT
    if pr.get("mergeable") is None:
        if _waited(memo, "unknown_at", at) < UNKNOWN_WAIT:
            return Later(5)
    else:
        memo.pop("unknown_at", None)
    checks = await _checks(gh, path.partition("/pulls/")[0], head) or []
    running = [c for c in checks if not c.done]
    if running and _waited(memo, "head_at", at) < CHECKS_WAIT:
        return Later(20, "等 PR 的检查跑完，过了就合并")
    return Done()


async def ready(
    cards: list[dict[str, Any]],
    memo: dict[str, Any],
    check: Callable[[dict[str, Any], dict[str, Any]], Awaitable[Result]],
) -> Result:
    """几个 PR 一起合并之前：每个都能合并了才算好，有一个合不了就都先不合，把原因一起交回。

    每个 PR 看到哪了各记各的（`memo[PR]`），合并那一步从这里接着看，不重新等一遍。
    """
    held: list[tuple[str, Later | Failed]] = []
    refused: Refused | None = None
    for card, name in zip(cards, merge_review.names(cards), strict=True):
        mine = memo.setdefault(merge_review.pr_key(str(card["pr_url"])), {})
        try:
            result = await check(card, mine)
        except Refused as exc:
            refused = exc
            continue
        if not isinstance(result, Done):
            held.append((name, result))
    failed = [(name, result) for name, result in held if isinstance(result, Failed)]
    if failed:
        return Failed(
            "；".join(f"{name}：{result.line}" for name, result in failed),
            {"repos": {name: result.detail for name, result in failed}},
        )
    waits = [(name, result) for name, result in held if isinstance(result, Later)]
    if waits:
        return Later(
            min(result.seconds for _, result in waits),
            "；".join(f"{name}：{result.text}" for name, result in waits if result.text),
        )
    if refused is not None:
        raise refused
    return Done()


async def _update_branch(
    gh: Person, path: str, head: str, memo: dict[str, Any], at: datetime
) -> Result:
    """仓库要求分支跟上主干才能合并：把主干同步进 PR，等检查重跑。"""
    asked = parse_time(memo.get("update_at"))
    if memo.get("update_from") == head and asked is not None and at - asked < UPDATE_WAIT:
        return Later(10)
    if int(memo.get("updates") or 0) >= UPDATES_MAX:
        return Failed(f"主干一直有新提交，同步了 {UPDATES_MAX} 次还是落后，没有合并")
    status, data = await gh.call("PUT", f"{path}/update-branch", {"expected_head_sha": head})
    if status == 422 and "conflict" in str((data or {}).get("message") or "").lower():
        return CONFLICT
    memo["updates"] = int(memo.get("updates") or 0) + 1
    memo["update_from"], memo["update_at"] = head, at.isoformat()
    return Later(10, "正在把主干同步进 PR，检查跑过就合并")


async def _blocked(gh: Person, repo: str, head: str, memo: dict[str, Any], at: datetime) -> Result:
    """GitHub 说还不能合并。不去试着合并：有管理员权限的令牌会绕过分支保护。"""
    checks = await _checks(gh, repo, head)
    pending = [c for c in checks or [] if not c.done]
    if checks is None:
        wait = _waited(memo, "head_at", at) < SOFT_WAIT
    elif pending:
        memo.pop("quiet_at", None)
        wait = _waited(memo, "head_at", at) < CHECKS_WAIT
    else:
        wait = _waited(memo, "quiet_at", at) < SETTLE
    if wait:
        return Later(20, "等 PR 的检查跑完，过了就合并")
    if pending:
        return Failed(
            f"PR 的检查一直没跑完（{_names(pending)}），没有合并", _failed_checks(pending)
        )
    failed = [c for c in checks or [] if c.failed]
    if failed:
        return Failed(
            f"GitHub 不让合并，检查没过：{_names(failed)}。修好、检查通过后重新问",
            _failed_checks(failed),
        )
    return Failed(
        "GitHub 不让合并，但看不出是哪项检查：多半是有没解决的评审对话，或缺必需的评审、检查。"
        "到 PR 页面底部看原因，处理好后重新问"
    )


async def _unstable(
    gh: Person,
    repo: str,
    pr: dict[str, Any],
    head: str,
    waited: timedelta,
    agreed_at: datetime,
) -> Later | Failed | str:
    """能合并，但有检查没过或没跑完（都不是必需的）。返回字符串是可以合并，内容写进结果。"""
    checks = await _checks(gh, repo, head) or []
    pending = [c for c in checks if not c.done]
    if pending and waited < SOFT_WAIT:
        return Later(20, "等 PR 的检查跑完就合并")
    fresh = [c for c in checks if c.failed and c.at is not None and c.at > agreed_at]
    if fresh:
        # 主干上同一项也没过：不是这次改动弄坏的。
        base = str((pr.get("base") or {}).get("ref") or "")
        known = await _failing_on(gh, repo, base)
        fresh = [c for c in fresh if c.name not in known]
    if fresh:
        return Failed(
            f"点同意之后新跑的检查没过：{_names(fresh)}，没有合并。修好后重新问",
            _failed_checks(fresh),
        )
    return f"还有检查没跑完（{_names(pending)}，不是必需的）" if pending else ""


async def _failing_on(gh: Person, repo: str, branch: str) -> set[str]:
    try:
        data = await gh.get(f"{repo}/branches/{quote(branch, safe='')}")
    except Refused:
        return set()
    sha = str(((data or {}).get("commit") or {}).get("sha") or "")
    return {c.name for c in await _checks(gh, repo, sha) or [] if c.failed} if sha else set()


def _methods(pr: dict[str, Any]) -> list[str]:
    """仓库允许的合并方式，按 GitHub 页面的顺序；看不到设置时三种都试。"""
    base = (pr.get("base") or {}).get("repo") or {}
    keys = {
        "merge": "allow_merge_commit",
        "squash": "allow_squash_merge",
        "rebase": "allow_rebase_merge",
    }
    return [method for method, key in keys.items() if base.get(key) is not False]


async def _merge_now(
    gh: Person,
    path: str,
    pr: dict[str, Any],
    head: str,
    memo: dict[str, Any],
    who: str,
    note: str,
) -> Result:
    methods = [m for m in _methods(pr) if m not in (memo.get("banned") or [])]
    if not methods:
        return Failed("合并没成功：仓库不允许合并提交、压缩、变基任何一种方式")
    try:
        status, data = await gh.call("PUT", path, {"sha": head, "merge_method": methods[0]})
    except Unavailable as exc:
        if not exc.unsent:
            memo["unanswered"] = True
        raise
    data = data if isinstance(data, dict) else {}
    if status == 200 and data.get("merged"):
        commit = str(data.get("sha") or "")
        return Done(
            f"平台已以{who}的身份合并（提交 {commit[:7]}）" + (f"，{note}" if note else ""),
            {"commit": commit},
        )
    message = " ".join(str(data.get("message") or f"HTTP {status}").split())
    if status == 405 and "not allowed" in message.lower():
        memo["banned"] = [*(memo.get("banned") or []), methods[0]]
        return Later(0)
    memo["tries"] = int(memo.get("tries") or 0) + 1
    if RACED.search(message) and memo["tries"] < MERGE_TRIES:
        return Later(5)
    return Failed(f"合并没成功：{clip(message, 300)}")


# ---- 等主干构建 ----------------------------------------------------------------------------


async def default_branch(gh: Person, repo: str) -> str:
    data = await gh.get(repo)
    return str((data or {}).get("default_branch") or "")


async def build(
    gh: Person, card: dict[str, Any], memo: dict[str, Any], at: datetime, *, sha: str
) -> Result:
    """合并之后主干上的构建都跑完再发布。看不到运行、没有构建的仓库直接往下走。

    构建没过的写进 `note`：发到前面的环境接着发、写明；发到最后一个环境的停下（见 `ship`）。
    """
    repo = repo_path(card)
    waited = _waited(memo, "since", at)
    try:
        memo["branch"] = memo.get("branch") or await default_branch(gh, repo)
        query = urlencode({"branch": memo["branch"], "event": "push", "per_page": 50})
        data = await gh.get(f"{repo}/actions/runs?{query}")
    except Refused:
        return Done()
    runs = (data or {}).get("workflow_runs") or []
    mine = [r for r in runs if r.get("head_sha") == sha]
    if not mine or any(r.get("conclusion") == "cancelled" for r in mine):
        # 别人紧跟着合并时，这次合并的构建可能被顶掉：看最新一次推送的，它也包含这次合并。
        newest = str(runs[0].get("head_sha") or "") if runs else ""
        if not newest or not await contains(gh, repo, sha, newest):
            return Later(10, "已合并，等主干构建") if waited < BUILD_START else Done()
        mine = [r for r in runs if r.get("head_sha") == newest]
    if any(r.get("status") != "completed" for r in mine):
        if waited >= BUILD_WAIT:
            return Failed(
                f"主干构建 {int(BUILD_WAIT.total_seconds() // 60)} 分钟还没跑完，没有发布",
                {"runs": [str(r.get("html_url") or "") for r in mine]},
            )
        return Later(20, "已合并，等主干构建跑完就发布")
    failed = [r for r in mine if r.get("conclusion") in FAILED]
    if not failed:
        return Done()
    if not memo.get("rerun"):
        broken = [r for r in failed if INFRA.search((await reasons(gh, repo, r.get("id"))).text)]
        if broken:
            memo["rerun"] = True
            try:
                for run in broken:
                    await gh.call("POST", f"{repo}/actions/runs/{run['id']}/rerun-failed-jobs")
            except Refused:
                return Done("", {"note": _build_note(failed)})
            return Later(20, "已合并，主干构建的机器掉线了，正在重跑")
    return Done("", {"note": _build_note(failed)})


async def broken(get: Reader, repo: str, sha: str, *, latest: bool) -> str | None:
    """这次合并在主干上的构建有没过的：写明是哪一项、链接；没有返回空，读不到返回 None。
    `latest`：发的是主干最新的，它的构建被后来的合并顶掉时看最新那次（同 `build`）。"""
    branch = str((await get(repo) or {}).get("default_branch") or "")

    async def pushed(**only: str) -> list[dict[str, Any]] | None:
        query = urlencode({"branch": branch, "event": "push", **only, "per_page": 50})
        data = await get(f"{repo}/actions/runs?{query}") if branch else None
        return list(data.get("workflow_runs") or []) if isinstance(data, dict) else None

    found = await pushed(head_sha=sha)
    if found is None:
        return None
    runs = [r for r in found if r.get("head_sha") == sha]
    if latest and (not runs or any(r.get("conclusion") == "cancelled" for r in runs)):
        newer = await pushed() or []
        newest = str(newer[0].get("head_sha") or "") if newer else ""
        if newest and await covers(get, repo, sha, newest):
            runs = [r for r in newer if r.get("head_sha") == newest]
    failed = [r for r in runs if r.get("conclusion") in FAILED]
    return _build_note(failed) if failed else ""


def _build_note(failed: list[dict[str, Any]]) -> str:
    shown = "、".join(f"{r.get('name')}（{r.get('html_url')}）" for r in failed[:3])
    return f"主干构建没过：{shown}"


# ---- 发布 ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Reasons:
    """一次运行为什么没成：`show` 给人看，`text` 是没截断的原文，用来认失败的种类。"""

    show: str
    text: str
    # 不算报错的批注：在等别人确认时，等谁多半写在这里。
    aside: str = ""


async def reasons(gh: Person, repo: str, run_id: Any) -> Reasons:
    try:
        path = f"{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100"
        jobs = await _pages(gh, path, "jobs")
    except Refused:
        return Reasons("", "")
    shown: list[str] = []
    full: list[str] = []
    aside: list[str] = []
    for job in jobs:
        if job.get("conclusion") not in FAILED:
            continue
        steps = [
            str(s.get("name")) for s in job.get("steps") or [] if s.get("conclusion") in FAILED
        ]
        line = str(job.get("name") or "job") + (f"（{'、'.join(steps[:3])}）" if steps else "")
        notes, others = await _annotations(gh, repo, job.get("id"))
        aside += others
        full += [line, *notes]
        shown.append(line + ("：" + "；".join(clip(n, 300) for n in notes[:3]) if notes else ""))
    return Reasons("\n".join(shown[:5]), "\n".join(full), "\n".join(aside))


async def _annotations(gh: Person, repo: str, job_id: Any) -> tuple[list[str], list[str]]:
    """失败的 job 在页面上标出来的报错（和 job 同编号的检查的批注），和其余的提示。"""
    try:
        data = await gh.get(f"{repo}/check-runs/{job_id}/annotations?per_page=50")
    except Refused:
        return [], []
    found: dict[bool, dict[str, None]] = {True: {}, False: {}}
    for row in data if isinstance(data, list) else []:
        failed = row.get("annotation_level") == "failure"
        note = note_of(row)
        if note and (failed or not SYSTEM_NOTE.search(note)):
            found[failed][note] = None
    return list(found[True]), list(found[False])


def note_of(annotation: dict[str, Any]) -> str:
    """一条批注说了什么；只说退出码的没有用，返回空。"""
    note = " ".join(str(annotation.get("message") or "").split())
    return "" if NOISE.match(note) else note


def _held_up(
    memo: dict[str, Any], why: Reasons, patterns: list[re.Pattern[str]], url: str, at: datetime
) -> str:
    """发布在等别人确认：在等什么、等谁都照运行里的原文，记下来给人看（见 `ship_wait`）。"""
    lines = [line for line in why.text.split("\n") if any(p.search(line) for p in patterns)]
    said = [*(lines or why.show.split("\n")), *why.aside.split("\n")]
    full = "；".join(dict.fromkeys(line for line in said if line))
    memo["blocked"] = {
        "since": at.isoformat(),
        **(memo.get("blocked") or {}),
        "text": clip(full, 300),
        "full": clip(full, 4000),
        "url": url,
    }
    return clip(full, 300)


async def _deployments(get: Reader, repo: str, env: str) -> list[dict[str, Any]]:
    """发布流程自己写的发布记录（最新的在前）：GitHub Actions 写入、task=release、环境对得上。"""
    query = urlencode({"environment": env, "task": "release", "per_page": RELEASES_MAX})
    rows = await get(f"{repo}/deployments?{query}")
    return [
        row
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row.get("payload"), dict)
        and row.get("task") == "release"
        and row.get("environment") == env
        and (row.get("creator") or {}).get("login") == ACTIONS_BOT
    ]


async def _succeeded(get: Reader, repo: str, row: dict[str, Any]) -> bool:
    statuses = await get(f"{repo}/deployments/{row.get('id')}/statuses?per_page=100")
    states = [s.get("state") for s in statuses] if isinstance(statuses, list) else []
    # 最新的在前；之后有别的发布时 GitHub 可能把它标成 inactive，成功过就算。
    return "success" in states and states[0] in ("success", "inactive")


@dataclass(frozen=True)
class Record:
    """一次成功发布实际发的版本。"""

    sha: str
    tag: str = ""
    url: str = ""

    @property
    def version(self) -> str:
        return self.tag or self.sha[:12]

    @property
    def detail(self) -> dict[str, Any]:
        return {"url": self.url, "version": self.version, "sha": self.sha, "tag": self.tag}

    def matches(self, tag: str) -> bool | None:
        """`tag` 说的是不是这个版本；有一边只写了提交的比提交，看不出来返回 None。"""
        if tag == self.tag:
            return True
        match = TAG_COMMIT.match(tag)
        if match is None or (self.tag and match.group(1) != tag):
            return False if self.tag else None
        size = min(len(match.group(1)), len(self.sha))
        return match.group(1)[:size] == self.sha[:size] if size >= 7 else None


def _record(row: dict[str, Any], url: str = "") -> Record:
    return Record(str(row.get("sha") or ""), str(row["payload"].get("tag") or ""), url)


async def release_record(
    get: Reader, repo: str, env: str, run_id: Any, attempt: Any
) -> Record | None:
    """这次运行自己写的发布记录：实际发的是哪个提交。

    运行编号和第几次重跑都对得上、状态是成功才认；查不到、对不上、有几条说法不一都返回 None。
    环境 job 自动生成的 Deployment（task=deploy）的提交是触发时的默认分支，不能用。
    """
    found: dict[str, Record] = {}
    for row in await _deployments(get, repo, env):
        payload = row["payload"]
        if payload.get("run_id") != run_id or payload.get("run_attempt") != (attempt or 1):
            continue
        if not await _succeeded(get, repo, row):
            return None
        found[str(row.get("sha") or "")] = _record(row)
    return next(iter(found.values())) if len(found) == 1 else None


async def live(get: Reader, repo: str, env: str) -> Record | None:
    """这个环境最近一次成功发布的版本；没有记录、读不到返回 None。"""
    for row in await _deployments(get, repo, env):
        if await _succeeded(get, repo, row):
            run_id = row["payload"].get("run_id")
            url = f"https://github.com{repo.removeprefix('/repos')}/actions/runs/{run_id}"
            return _record(row, url if run_id else "")
    return None


MERGED_PR = re.compile(r"^Merge pull request #(\d+) from (\S+)")
SQUASHED_PR = re.compile(r"^(.*\S)\s+\(#(\d+)\)$")


def _merged_prs(repo: str, data: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str], bool]:
    """两个版本的比较里，主干上先后合并过的 PR（新的在前）、看不出是哪个 PR 的提交、列全了没有。

    沿着每个提交的第一个父提交往回走：PR 里面自己的提交不算。
    """
    commits = {str(commit.get("sha")): commit for commit in data.get("commits") or []}
    prs: list[dict[str, Any]] = []
    others: list[str] = []
    at = next(reversed(commits), "")
    while at in commits:
        commit = commits[at]
        title, _, body = str((commit.get("commit") or {}).get("message") or "").partition("\n")
        number = ""
        if merged := MERGED_PR.match(title):
            number = merged[1]
            title = next((line.strip() for line in body.splitlines() if line.strip()), merged[2])
        elif squashed := SQUASHED_PR.match(title.strip()):
            title, number = squashed[1], squashed[2]
        if number:
            prs.append(
                {
                    "number": number,
                    "title": title,
                    "merged_by": (commit.get("author") or {}).get("login"),
                    "url": f"https://github.com{repo.removeprefix('/repos')}/pull/{number}",
                }
            )
        else:
            others.append(at[:7])
        parents = commit.get("parents") or []
        at = str(parents[0].get("sha")) if parents else ""
    return prs, others, int(data.get("total_commits") or 0) <= len(commits)


async def going_live(get: Reader, card: dict[str, Any]) -> dict[str, Any]:
    """这次发布会把哪些 PR 带上线：线上的版本到要发的版本之间，主干上合并过的那些。

    没指定版本的，发的是前一个环境现在的版本；这是第一个环境时是主干最新的。答复的样子和发布
    工具的一样（见 `ship.plan_of`）；看不出来的写 `online_unknown`。
    """
    repo, env, tag = repo_path(card), str(card["env"]), str(card.get("tag") or "")
    online = await live(get, repo, env)
    if online is None:
        return {"online_unknown": f"没查到 {env} 的发布记录"}
    match = TAG_COMMIT.match(tag)
    head = match.group(1) if match else tag
    if not tag and card.get("before"):
        before = await live(get, repo, str(card["before"]))
        if before is None:
            return {"online_unknown": f"没查到 {card['before']} 的发布记录"}
        head, tag = before.sha, before.version
    if not head:
        head = str((await get(repo) or {}).get("default_branch") or "")
    data = await get(f"{repo}/compare/{online.sha}...{head}") if head else None
    if not isinstance(data, dict):
        return {"online_unknown": "读不到线上版本之后的改动"}
    status = data.get("status")
    out: dict[str, Any] = {"online": {"tag": online.version}, "target": {"tag": tag or head}}
    if status == "identical":
        return {**out, "same_as_online": True}
    prs, others, whole = _merged_prs(repo, data)
    if status in ("behind", "diverged"):
        # 线上有、要发的版本里没有：发了会撤下。
        back = await get(f"{repo}/compare/{head}...{online.sha}")
        if not isinstance(back, dict):
            return {"online_unknown": "读不到线上版本之后的改动"}
        out["rolled_back_prs"], gone, seen = _merged_prs(repo, back)
        out["rolled_back_commits"], whole = int(back.get("total_commits") or 0), whole and seen
        if out["rolled_back_prs"]:
            others = [*others, *gone]
    return {**out, "prs": prs, "other_commits": others, "incomplete": not whole}


def _quiet(gh: Person) -> Reader:
    async def read(path: str) -> Any:
        try:
            return await gh.get(path)
        except Refused:
            return None

    return read


def runs_migrations(card: dict[str, Any]) -> bool:
    """这次发布要执行表结构改动：卡上写明了、登记了执行时用的参数，他看着点的同意。"""
    return bool(card.get("migrate") and (card.get("schema") or {}).get("prs"))


def _inputs(card: dict[str, Any]) -> dict[str, str]:
    """按登记填输入：{tag} 是要发的版本，{env} 是环境名；填完是空的不传。执行表结构改动用的参数
    只在他同意了执行时才带上。"""
    values = {"tag": str(card.get("tag") or ""), "env": str(card.get("env") or "")}
    filled = {
        key: re.sub(r"\{(tag|env)\}", lambda m: values[m.group(1)], str(value))
        for key, value in {
            **(card.get("inputs") or {}),
            **(card["migrate"] if runs_migrations(card) else {}),
        }.items()
    }
    return {key: value for key, value in filled.items() if value}


async def wanted(gh: Person, card: dict[str, Any], sha: str) -> str:
    """线上要包含哪个提交才算发成。指定了不含这次合并的版本（例如回滚）时不核对这一条。"""
    match = TAG_COMMIT.match(str(card.get("tag") or ""))
    if not sha or match is None:
        return sha
    return sha if await contains(gh, repo_path(card), sha, match.group(1)) is not False else ""


async def swapped(gh: Person, card: dict[str, Any], sha: str) -> Done | Failed | None:
    """要把线上换成写明的版本的（卡上有 `replaces`，见 `live_check.pinned`），触发之前再看一眼那里
    跑着什么：已经是写明的版本就不用发；发卡之后又换过的不动，那多半是修好的新版本。看不到的返回
    None，照发。"""
    repo, env, tag, old = repo_path(card), str(card["env"]), str(card["tag"]), card["replaces"]
    online = await live(_quiet(gh), repo, env)
    if online is None:
        return None
    if online.matches(tag):
        covered = bool(sha) and await contains(gh, repo, sha, online.sha) is True
        return Done(
            f"{env} 现在跑着的就是 {tag}，没有重复发布", {**online.detail, "verified": covered}
        )
    if old and old != online.version:
        return Failed(
            f"发卡之后 {env} 从 {old} 换成了 {online.version}，没有换成 {tag}：先看还要不要换"
        )
    return None


async def _mine(gh: Person, runs: str, logins: list[str]) -> list[dict[str, Any]]:
    """他手动触发的运行，新的在前。触发前记下旧的、触发后找新的都用这一个查询：
    条件不一样会把旧的当成新的。"""
    data = await gh.get(f"{runs}?{urlencode({'event': 'workflow_dispatch', 'per_page': 50})}")
    return [
        run
        for run in (data or {}).get("workflow_runs") or []
        if (run.get("actor") or {}).get("login") in logins
    ]


def unknown(env: str, tool: str = "") -> Failed:
    """不知道发没发出去（`tool`：发布服务那边的原话）。带 `interrupted` 的，这次同意不再沿用
    （见 `ship.void`）：先核对，确认没发成再请他重新点。"""
    return Failed(
        f"平台触发 {env} 的发布时中断了，结果不明：到仓库的 Actions 页面确认，没发成再重新问",
        {"interrupted": True, **({"tool": tool} if tool else {})},
    )


async def dispatch(
    gh: Person,
    card: dict[str, Any],
    memo: dict[str, Any],
    at: datetime,
    *,
    sha: str,
    check: Callable[[], Awaitable[Failed | Later | None]] | None = None,
) -> Result:
    """用他的令牌触发登记的发布流程，拿到运行编号写进 `memo["run"]`（之后由 `track` 跟）。

    触发之前先落库（`sending`，值是这次认领的时间），同一次认领里再进来才真的触发。断了再来时
    时间对不上：当成不知道触发没触发，先找他名下有没有新的运行，不会重复发布。`check`：确定还没
    触发、马上要触发时再核对一次，不能发的返回原因，要再等等的过一会儿再来。
    """
    repo, env, workflow = repo_path(card), str(card["env"]), str(card["workflow"])
    runs = f"{repo}/actions/workflows/{workflow}/runs"
    text = f"平台正在把 {card['repo']} 发布到 {env}"
    sending = memo.pop("sending", None)
    if sending == at.isoformat():
        return await _send(gh, card, memo, at, text)
    if sending:
        # 断在触发前后：从现在起找一会儿，刚触发的运行可能还没列出来。
        memo["tried"] = at.isoformat()
    if "since" not in memo:
        target = await wanted(gh, card, sha)
        # 要换掉的版本本来就包含这次合并的（见 `swapped`）、记录不准他也同意发的，不能当成不用发。
        sure = "replaces" in card or card.get("evidence")
        online = await live(_quiet(gh), repo, env) if target and not sure else None
        if online is not None and await contains(gh, repo, target, online.sha):
            return Done(
                f"{env} 线上已经包含这次合并（版本 {online.version}），没有重复发布",
                {**online.detail, "verified": True},
            )
        logins = await gh.logins()
        try:
            before = await _mine(gh, runs, logins)
        except Refused as exc:
            return await _missing(gh, repo, workflow, exc)
        memo.update(
            wanted=target,
            branch=await default_branch(gh, repo),
            logins=logins,
            seen=[run.get("id") for run in before],
            since=at.isoformat(),
        )
    seen = list(memo.get("seen") or [])
    fresh = [run for run in await _mine(gh, runs, memo["logins"]) if run.get("id") not in seen]
    tried = parse_time(memo.get("tried"))
    if len(fresh) > 1 and tried is not None and card.get("shared"):
        # 这期间他自己也触发过：分不清哪一次是平台发的、发的是哪个环境。
        return unknown(env)
    if fresh and (tried is not None or not card.get("shared")):
        return _follow(memo, at, fresh[0], text)
    if fresh:
        # 好几个环境用同一个流程：看不出他刚才自己触发的这次发的是哪个环境，不当成这次的。
        memo["seen"] = [*seen, *(run.get("id") for run in fresh)]
    if tried is not None:
        if at - tried < (ACCEPTED_WAIT if memo.get("accepted") else LOST_WAIT):
            return Later(5)
        if memo.get("accepted"):
            return Failed(
                f"触发了 {env} 的发布，但一直看不到运行：到仓库的 Actions 页面看一眼",
                {"interrupted": True},
            )
        if int(memo.get("sends") or 0) >= SENDS_MAX:
            return Failed(f"连不上 GitHub，{env} 的发布没触发成功")
        memo.pop("tried")
        # 隔了一会儿再触发（整件事暂停过的可能隔了好几天）：重新核对会带上什么。
        memo.pop("checked", None)
    if check and (stopped := await check()):
        return stopped
    memo["sends"] = int(memo.get("sends") or 0) + 1
    memo["sending"] = at.isoformat()
    return Later(0, text)


async def _send(
    gh: Person, card: dict[str, Any], memo: dict[str, Any], at: datetime, text: str
) -> Result:
    """真的去触发：`sending` 已经落库了。"""
    repo, env, workflow = repo_path(card), str(card["env"]), str(card["workflow"])
    body = {"ref": memo["branch"], "inputs": _inputs(card), "return_run_details": True}
    try:
        status, reply = await gh.call(
            "POST", f"{repo}/actions/workflows/{workflow}/dispatches", body
        )
    except Unavailable as exc:
        if exc.unsent:
            # 肯定没触发：隔一会儿重新核对会带上什么，再触发。
            if int(memo.get("sends") or 0) >= SENDS_MAX:
                return Failed(f"连不上 GitHub，{env} 的发布没触发成功")
            memo.pop("checked", None)
            return Later(LOST_WAIT.total_seconds())
        # 不知道 GitHub 收没收到：先找一会儿，确实没有再触发。
        memo["tried"] = at.isoformat()
        return Later(5)
    reply = reply if isinstance(reply, dict) else {}
    if status == 200 and reply.get("workflow_run_id"):
        found = {"id": reply["workflow_run_id"], "html_url": reply.get("html_url")}
        return _follow(memo, at, found, text)
    if status in (200, 204):
        memo["tried"], memo["accepted"] = at.isoformat(), True
        return Later(5)
    message = clip(" ".join(str(reply.get("message") or f"HTTP {status}").split()), 300)
    return Failed(f"{env} 的发布没触发成功：{message}（检查这个仓库登记的发布流程和输入）")


async def rerun(
    gh: Person, card: dict[str, Any], memo: dict[str, Any], at: datetime
) -> Later | None:
    """等着重发时，有人在 GitHub 上把没成的那次重跑了：接着跟它，不另发一次。"""
    last = memo.get("last")
    if not last or memo.get("tried") or memo.get("sending"):
        return None
    try:
        run = await gh.get(f"{repo_path(card)}/actions/runs/{last['id']}")
    except Refused:
        return None
    if int(run.get("run_attempt") or 1) <= int(last["attempt"]):
        return None
    return _follow(memo, at, run, f"有人重跑了 {card['env']} 的发布，平台在跟那一次")


def _follow(memo: dict[str, Any], at: datetime, run: dict[str, Any], text: str) -> Later:
    memo["run"], memo["run_url"] = run["id"], str(run.get("html_url") or "")
    memo["run_at"] = at.isoformat()
    return Later(10, f"{text}：{memo['run_url']}" if memo["run_url"] else text)


async def _missing(gh: Person, repo: str, workflow: str, refused: Refused) -> Failed:
    """读不到登记的 workflow：他看得到仓库、看不到这个文件是登记写错了，否则是令牌没有权限。"""
    await gh.call("GET", repo)
    try:
        await gh.call("GET", f"{repo}/actions/workflows/{workflow}")
    except Refused as exc:
        if exc.status == 404:
            return Failed(
                f"仓库里没有登记的发布流程 {workflow}，没有发布：请管理员改「仓库放行」里的登记"
            )
    raise refused


async def track(
    gh: Person,
    card: dict[str, Any],
    memo: dict[str, Any],
    at: datetime,
    *,
    who: str,
    retry_on: list[re.Pattern[str]],
    note: str = "",
) -> Result:
    """跟着 `memo["run"]` 这次运行到跑完，核对线上版本；认得出的失败隔一会儿再发一次。

    `note`：主干构建没过时写了什么。这时再发几次也发不出去，直接连同原因交回。
    """
    repo, env = repo_path(card), str(card["env"])
    run = await gh.get(f"{repo}/actions/runs/{memo['run']}")
    url = str(run.get("html_url") or memo.get("run_url") or "")
    memo["run_url"] = url
    if run.get("status") != "completed":
        if _waited(memo, "run_at", at) >= RUN_WAIT:
            return Failed(
                f"{env} 的发布跑了 {int(RUN_WAIT.total_seconds() // 3600)} 小时还没完，"
                "平台不再等：到运行记录里看卡在哪",
                {"url": url, "interrupted": True},
            )
        return Later(20)
    conclusion = str(run.get("conclusion") or "")
    if conclusion == "success":
        return await _verify(gh, repo, card, memo, run, who)
    if conclusion == "cancelled":
        newer = await _newer(gh, repo, card, run)
        if newer is None:
            return Failed(
                f"{env} 的发布被取消了"
                + ("（可能是同一个流程更新的一次顶掉的）" if card.get("shared") else ""),
                {"url": url},
            )
        # 同一个仓库的发布排队时只留最新的一个：跟着顶掉它的那次看结果。
        memo["seen"] = [*(memo.get("seen") or []), memo["run"]]
        return _follow(memo, at, newer, f"{env} 的发布被更新的一次顶掉了，平台在跟那一次")
    why = await reasons(gh, repo, run.get("id"))
    detail = {"url": url, "failed": why.show}
    line = f"{env} 发布没成功" + (f"：{clip(' '.join(why.show.split()), 300)}" if why.show else "")
    broken = int(memo.get("infra") or 0)
    if INFRA.search(why.text) and broken < len(INFRA_MINUTES):
        memo["infra"] = broken + 1
        memo.pop("blocked", None)
        minutes = INFRA_MINUTES[broken]
        return _again(memo, run, minutes, f"构建机掉线，{env} 的发布 {minutes} 分钟后重发")
    if not note and any(p.search(why.text) for p in retry_on):
        tries = int(memo.get("retries") or 0)
        minutes = RETRY_MINUTES[min(tries, len(RETRY_MINUTES) - 1)]
        if _waited(memo, "retry_since", at) < RETRY_FOR:
            memo["retries"] = tries + 1
            said = _held_up(memo, why, retry_on, url, at)
            line = f"{env} 发布被拦住了，在等：{said}" + (f"（{url}）" if url else "")
            return _again(memo, run, minutes, f"{line}。平台 {minutes} 分钟后再发一次")
        return Failed(f"{line}（一天内重发了 {tries} 次都没成）", detail)
    return Failed(line + (f"；{note}" if note else ""), detail)


def _again(memo: dict[str, Any], run: dict[str, Any], minutes: int, text: str) -> Later:
    """过一会儿重新触发。这期间他自己重发了、或有人把这次重跑了（见 `rerun`），就跟着那次。"""
    memo["seen"] = [*(memo.get("seen") or []), memo["run"]]
    memo["last"] = {"id": memo["run"], "attempt": run.get("run_attempt") or 1}
    # 再触发之前重新核对一次会带上什么。
    for key in ("run", "run_url", "run_at", "tried", "accepted", "sends", "mcp", "checked"):
        memo.pop(key, None)
    return Later(minutes * 60, text)


async def _newer(
    gh: Person, repo: str, card: dict[str, Any], run: dict[str, Any]
) -> dict[str, Any] | None:
    """顶掉这次的那一次；同一个流程也发别的环境时看不出是不是，返回 None。"""
    if card.get("shared"):
        return None
    workflow = card.get("workflow") or run.get("workflow_id")
    data = await gh.get(f"{repo}/actions/workflows/{workflow}/runs?per_page=20")
    created = str(run.get("created_at") or "")
    return next(
        (
            r
            for r in (data or {}).get("workflow_runs") or []
            if str(r.get("created_at") or "") > created and r.get("conclusion") != "cancelled"
        ),
        None,
    )


async def _verify(
    gh: Person,
    repo: str,
    card: dict[str, Any],
    memo: dict[str, Any],
    run: dict[str, Any],
    who: str,
) -> Result:
    """发布跑完了：看它自己写的发布记录，核对发上去的版本包含这次合并。"""
    env, target = str(card["env"]), str(memo.get("wanted") or "")
    url = memo["run_url"]
    record = await release_record(_quiet(gh), repo, env, run.get("id"), run.get("run_attempt"))
    if record is None:
        return Done(
            f"平台已以{who}的身份发布到 {env}，流程跑完了，"
            "但没找到对应的发布记录，核对不了线上是哪个版本",
            {"verified": False, "url": url},
        )
    detail = {**record.detail, "url": url}
    done = f"平台已以{who}的身份发布到 {env}（版本 {record.version}）"
    if "replaces" in card and record.matches(str(card["tag"])) is False:
        return Failed(f"发到 {env} 的版本是 {record.version}，不是 {card['tag']}", detail)
    if not target:
        return Done(done, {**detail, "verified": False})
    covered = await contains(gh, repo, target, record.sha)
    if covered:
        return Done(done, {**detail, "verified": True})
    if covered is None:
        return Done(f"{done}，但核对不了包不包含这次合并", {**detail, "verified": False})
    if "replaces" in card:
        return Done(done, {**detail, "verified": False})
    older = int(memo.get("older") or 0)
    if not (card.get("tag") or card.get("before")) and older < OLDER_MAX:
        # 主干构建还没好时，发布流程会拿上一个版本去发：等一会儿再发一次。后面的环境发的是前一个
        # 环境的版本，再发几次也一样。
        memo["older"] = older + 1
        return _again(
            memo, run, 3, f"发到 {env} 的版本 {record.version} 还不包含这次合并，3 分钟后再发一次"
        )
    return Failed(f"发到 {env} 的版本 {record.version} 不包含这次合并（提交 {target[:7]}）", detail)
