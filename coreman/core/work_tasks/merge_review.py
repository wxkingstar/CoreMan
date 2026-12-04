"""合并 PR 前要人审：问的时候必须给 PR 的 GitHub 链接、分支测试环境的 URL 和评审报告
（链接加报告对应的提交），卡片上三个按钮直接打开；平台自己读 PR 的标题和当前提交，
人在哪个提交上点的「同意合并」就只认哪个提交。

- 问（`ask_human` 带 `pr_url`、`preview_url`、`report_url`、`report_commit`）：PR 已合并或
  已关闭的不能问；报告之后 PR 有实质改动的也不能问（要评审员只评审之后的改动、重出报告），
  之后只同步了主干或只改了测试的照样能问，卡上写明报告基于哪个提交（见 `delta`）；选项由平台定。
- 记「批准合并」（`record_stage merge_approved`，配了平台合并时由平台在点同意时记，见 `ship`）：
  拍板人必须在这样一张卡上点了同意，卡上的 PR 就是这件事的 PR；平台读得到 PR 时，确认之后
  有实质改动的新提交要重新问。

读 PR 用 `WORK_TASK_GITHUB_TOKEN`（只读 Pull requests 即可）；没配时不读，照样要这些链接。
见 docs/superpowers/specs/2026-12-01-dispatcher-drives-to-done-design.md。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WorkTask, WorkTaskEvent
from coreman.core.logging import get_logger

log = get_logger(__name__)

APPROVE = {"key": "merge_ok", "label": "看过了，同意合并"}
# 与 pr_watch 同一个口径（不从那里导入：它依赖 delivery，会循环导入）。
PR_URL = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
COMMIT = re.compile(r"^[0-9a-f]{7,40}$")
TIMEOUT = 10.0
URL_MAX = 2000


@dataclass(frozen=True)
class PullRequest:
    title: str
    head: str
    state: str
    merged: bool
    # 目标分支（默认分支）和合并后的提交：判断新提交有没有实质改动、合并结果交回时用。
    base: str = ""
    merge_commit: str = ""


def token() -> str | None:
    try:
        from coreman.core.config import get_settings

        secret = get_settings().work_task_github_token
    except Exception:  # noqa: BLE001 拿不到配置（如测试环境）就不读 PR
        return None
    return secret.get_secret_value() if secret else None


async def _get(path: str, *, http: httpx.AsyncClient | None = None) -> Any:
    """读 GitHub API；没配令牌、读不到都返回 None。"""
    secret = token()
    if not secret:
        return None
    client = http or httpx.AsyncClient(timeout=TIMEOUT)
    try:
        response = await client.get(
            f"https://api.github.com/repos/{path}",
            headers={
                "Authorization": f"Bearer {secret}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    except httpx.HTTPError as exc:
        log.warning("merge_review_read_failed", error=type(exc).__name__)
        return None
    finally:
        if http is None:
            await client.aclose()
    if response.status_code != 200:
        log.warning("merge_review_read_failed", status=response.status_code)
        return None
    return response.json()


async def read(url: str, *, http: httpx.AsyncClient | None = None) -> PullRequest | None:
    """读 PR 的标题、当前提交和状态；没配令牌、读不到都返回 None。"""
    match = PR_URL.match(url)
    if match is None:
        return None
    owner, repo, number = match.groups()
    pr = await _get(f"{owner}/{repo}/pulls/{number}", http=http)
    if not isinstance(pr, dict):
        return None
    return PullRequest(
        title=str(pr.get("title") or "")[:200],
        head=str((pr.get("head") or {}).get("sha") or ""),
        state=str(pr.get("state") or ""),
        merged=bool(pr.get("merged")),
        base=str((pr.get("base") or {}).get("ref") or ""),
        merge_commit=str(pr.get("merge_commit_sha") or "") if pr.get("merged") else "",
    )


# ---- 报告之后的新提交要不要重新评审 ----------------------------------------------------------

# 测试文件：测试目录、test_*.py、*_test.*、*.test.*、*.spec.*、conftest.py。
TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|e2e|specs?|testdata|fixtures)/"
    r"|(^|/)test_[^/]+$|_test\.[^/]+$|\.(test|spec)\.[^/]+$|(^|/)conftest\.py$"
)
# compare 接口一次最多列 300 个文件：列满了就看不全，按有实质改动算。
FILES_MAX = 300
HUNK = re.compile(r"^@@[^@]*@@.*$", re.MULTILINE)


def is_test(path: str) -> bool:
    return bool(TEST_PATH.search(path))


@dataclass(frozen=True)
class Delta:
    """评审报告的提交到 PR 当前提交之间：`ok` 是报告还算不算数，`note` 写之后改了什么。"""

    ok: bool
    note: str
    compare_url: str


def compare_url(pr_url: str, base: str, head: str) -> str:
    match = PR_URL.match(pr_url)
    if match is None:
        return ""
    owner, repo, _ = match.groups()
    return f"https://github.com/{owner}/{repo}/compare/{base}...{head}"


async def _compare(
    owner: str, repo: str, base: str, head: str, http: httpx.AsyncClient | None
) -> dict[str, Any] | None:
    data = await _get(f"{owner}/{repo}/compare/{base}...{head}", http=http)
    return data if isinstance(data, dict) else None


def _own(data: dict[str, Any]) -> dict[str, str] | None:
    """PR 自己对非测试文件的改动（文件 → 去掉行号的补丁）；列不全时返回 None。"""
    files = list(data.get("files") or [])
    if len(files) >= FILES_MAX:
        return None
    own: dict[str, str] = {}
    for item in files:
        name = str(item.get("filename") or "")
        if not name or is_test(name):
            continue
        patch = item.get("patch")
        # 大文件、二进制没有补丁：只能比文件内容。
        own[name] = (
            f"{item.get('status')}:" + HUNK.sub("@@", patch)
            if isinstance(patch, str)
            else f"{item.get('status')}:sha:{item.get('sha')}"
        )
    return own


async def delta(
    pr_url: str,
    reviewed: str,
    head: str,
    *,
    base: str,
    http: httpx.AsyncClient | None = None,
) -> Delta:
    """报告之后的新提交要不要重新评审。

    只改了测试文件，或只是把默认分支同步进来（解决冲突没有改到非测试文件）时报告照样算数：
    比较报告时和现在 PR 自己（相对默认分支）对非测试文件的改动，一样就是没有实质改动。
    其余情况（读不到、PR 被改写、改了非测试文件）都要评审员只评审这之间的改动。
    """
    url = compare_url(pr_url, reviewed[:12], head[:12])
    match = PR_URL.match(pr_url)
    if match is None:
        return Delta(False, "读不到之后的改动", url)
    owner, repo, _ = match.groups()
    step = await _compare(owner, repo, reviewed, head, http)
    if step is None:
        return Delta(False, "读不到之后改了什么", url)
    status = str(step.get("status") or "")
    if status == "identical":
        return Delta(True, "没有改动", url)
    if status != "ahead":
        return Delta(False, "PR 被改写过（不是在报告的提交上追加的）", url)
    files = [str(f.get("filename") or "") for f in step.get("files") or []]
    if files and len(files) < FILES_MAX and all(is_test(f) for f in files):
        return Delta(True, "只改了测试", url)
    if not base:
        return Delta(False, "改了非测试文件", url)
    before = await _compare(owner, repo, base, reviewed, http)
    after = await _compare(owner, repo, base, head, http)
    mine = _own(before) if before is not None else None
    now_ = _own(after) if after is not None else None
    if mine is None or now_ is None:
        return Delta(False, "改动太多或读不到，看不出有没有改到非测试文件", url)
    if mine == now_:
        tests = any(is_test(f) for f in files)
        return Delta(True, "只同步了主干" + ("、改了测试" if tests else ""), url)
    changed = sorted(n for n in set(mine) | set(now_) if mine.get(n) != now_.get(n))
    shown = "、".join(changed[:5]) + ("等" if len(changed) > 5 else "")
    return Delta(False, f"改了非测试文件（{shown}）", url)


@dataclass(frozen=True)
class Links:
    pr_url: str
    preview_url: str
    report_url: str
    report_commit: str


def links(args: dict[str, Any]) -> Links | None:
    """`ask_human` 是不是在问合并：给了 pr_url、preview_url、report_url 任一个就是，都要合格。

    不合格抛 ValueError（原因写给员工看）。
    """
    pr_url = str(args.get("pr_url") or "").strip()
    preview_url = str(args.get("preview_url") or "").strip()
    report_url = str(args.get("report_url") or "").strip()
    report_commit = str(args.get("report_commit") or "").strip().lower()
    if not pr_url and not preview_url and not report_url:
        return None
    if not PR_URL.match(pr_url):
        raise ValueError(
            "pr_url 要是 GitHub PR 链接，如 https://github.com/<组织>/<仓库>/pull/<编号>"
        )
    if not preview_url.startswith(("https://", "http://")):
        raise ValueError(
            "合并前要给分支测试环境的 URL（preview_url，人点开就能验证这个分支）；"
            "拿不到就不要问合并，用 report_stuck 说明缺什么、要谁解决"
        )
    if not report_url.startswith(("https://", "http://")) or not COMMIT.match(report_commit):
        raise ValueError(
            "合并前要给评审报告：report_url（评审员出的报告链接）和 report_commit（报告评审、测试的"
            "那个提交）；还没有报告就先派评审员按 PR 当前提交评审、跑端到端，拿到报告再问合并"
        )
    return Links(pr_url[:URL_MAX], preview_url[:URL_MAX], report_url[:URL_MAX], report_commit)


async def facts(found: Links) -> dict[str, Any]:
    """卡片上的合并信息；PR 已合并、已关闭，或报告之后有要重新评审的改动，抛 ValueError。

    报告不是 PR 当前提交的、但之后只有同步主干或只改测试时照样能问，卡上写明报告基于哪个提交。
    """
    pr = await read(found.pr_url)
    if pr is not None and (pr.merged or pr.state == "closed"):
        raise ValueError("这个 PR 已经合并或关闭了，不用再问合并")
    note = ""
    if pr is not None and pr.head and not pr.head.startswith(found.report_commit):
        moved = await delta(found.pr_url, found.report_commit, pr.head, base=pr.base)
        if not moved.ok:
            raise ValueError(
                f"评审报告是提交 {found.report_commit[:7]} 的，PR 现在是 {pr.head[:7]}，"
                f"之后{moved.note}：先派评审员只评审这之间的改动（{moved.compare_url}）、"
                "重出报告，再问合并"
            )
        note = f"报告基于 {found.report_commit[:7]}，之后{moved.note}"
    return {
        "pr_url": found.pr_url,
        "preview_url": found.preview_url,
        "report_url": found.report_url,
        "report_commit": found.report_commit,
        "title": pr.title if pr else "",
        "head": pr.head if pr else "",
        **({"report_note": note} if note else {}),
    }


async def approval(
    session: AsyncSession, root: WorkTask, user_id: str, pr_url: str
) -> dict[str, Any] | None:
    """这位同事在这件事里、在这个 PR 的合并卡上点过「同意合并」：返回那张卡的合并信息。"""
    tree = select(WorkTask.id).where(
        or_(WorkTask.root_id == root.id, WorkTask.parent_id == root.id)
    )
    rows = await session.scalars(
        select(WorkTaskEvent)
        .where(
            WorkTaskEvent.work_task_id.in_(tree),
            WorkTaskEvent.kind == "answer",
            WorkTaskEvent.actor_id == user_id,
        )
        .order_by(WorkTaskEvent.id.desc())
    )
    for event in rows:
        detail = event.agent_detail or {}
        merge = detail.get("merge") or {}
        if detail.get("chosen") == APPROVE["key"] and merge.get("pr_url") == pr_url:
            return dict(merge)
    return None


async def check_head(merge: dict[str, Any]) -> str | None:
    """确认之后 PR 有没有要重新评审的新提交：有就返回一句原因，没有或读不到返回 None。

    之后只同步了主干、只改了测试的，确认照样算数（见 `delta`）。
    """
    pr = await read(str(merge.get("pr_url") or ""))
    seen = str(merge.get("head") or "")
    if pr is None or not seen:
        return None
    if pr.merged:
        return None
    if pr.head == seen:
        return None
    # 报告的提交：卡上的提交就是报告的那个时用完整的，否则用报告给的（可能是短的）。
    report = str(merge.get("report_commit") or "")
    reviewed = seen if not report or seen.startswith(report) else report
    moved = await delta(str(merge["pr_url"]), reviewed, pr.head, base=pr.base)
    if moved.ok:
        return None
    return (
        f"PR 在确认之后有新提交（{seen[:7]} → {pr.head[:7]}），{moved.note}：要评审员只评审"
        f"这之间的改动（{moved.compare_url}）、重出报告，重新给人看过再确认"
    )
