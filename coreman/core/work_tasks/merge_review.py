"""合并 PR 前要人审：问的时候必须给 PR 的 GitHub 链接、分支测试环境的 URL 和评审报告
（链接加报告对应的提交），卡片上三个按钮直接打开；平台自己读 PR 的标题和当前提交，
人在哪个提交上点的「同意合并」就只认哪个提交。

- 问（`ask_human` 带 `pr_url`、`preview_url`、`report_url`、`report_commit`）：PR 已合并或
  已关闭的不能问；报告之后 PR 有实质改动的也不能问（要评审员只评审之后的改动、重出报告），
  之后只同步了主干或只改了测试的照样能问，卡上写明报告基于哪个提交（见 `delta`）；选项由平台定。
- 记「批准合并」（`record_stage merge_approved`，配了平台合并时由平台在点同意时记，见 `ship`）：
  拍板人必须在这样一张卡上点了同意，卡上的 PR 就是这件事的 PR；平台读得到 PR 时，确认之后
  有实质改动的新提交要重新问。
- 轻量通道（`ask_human` 带 `pr_url` 和 `light=true`）：改文案、改几个字这类小改，平台从 GitHub
  读 PR 的 diff 判定（见 `light_diff`），合格的不要分支测试环境和评审报告，卡上直接展示 diff，
  技术负责人一人点同意就算验收和批准合并；确认之后 diff 变了要按新 diff 重新问。
- 合并卡写明 PR 有没有表结构改动（改到了数据库迁移文件，见 `migrations`）：有的只能先合并，发布
  另外问（见 `ship.hold_back`）；读不到文件列表的不拦，写明没能核对。
- 一件事有几个 PR 的（几个仓库，或同一个仓库的几个修复）放一张卡：第一个写在卡上，其余在
  `more` 里（见 `each`、`repo_card`）。

读 PR 用平台的只读令牌（只要 Pull requests，见 github_token）；没配时不读，照样要这些链接。
见 docs/superpowers/specs/2026-12-01-dispatcher-drives-to-done-design.md。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WorkTask
from coreman.core.logging import get_logger
from coreman.core.work_tasks import github_token

log = get_logger(__name__)

APPROVE = {"key": "merge_ok", "label": "看过了，同意合并"}
# 仓库登记了发布步骤的合并卡：点一次同意，平台合并后接着发到第一个环境（见 `ship.merge_options`）。
SHIP_KEY = "ship_ok"
APPROVE_KEYS = (APPROVE["key"], SHIP_KEY)
FULL_FLOW = {"key": "full_flow", "label": "改走完整流程"}
# 与 pr_watch 同一个口径（不从那里导入：它依赖 delivery，会循环导入）。
PR_URL = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
COMMIT = re.compile(r"^[0-9a-f]{7,40}$")
TASK_PAGE = re.compile(r"/work-tasks/[^/]+/?\Z")
TIMEOUT = 10.0
URL_MAX = 2000

# 读 GitHub 接口（`<组织>/<仓库>/…`）；读不到返回 None。不给时用平台的只读令牌读（`_get`）。
Reader = Callable[[str], Awaitable[Any]]


@dataclass(frozen=True)
class PullRequest:
    title: str
    head: str
    state: str
    merged: bool
    # 目标分支和合并后的提交：判断新提交有没有实质改动、合并结果交回时用。
    base: str = ""
    merge_commit: str = ""
    # 仓库的默认分支：目标分支不是它的，合并了也上不了线。
    default: str = ""
    # 合并的时间：同一个仓库先后合并了几个 PR 的，看得出哪个在后。
    merged_at: str = ""
    # 谁合并的（GitHub 登录名）。
    merged_by: str = ""
    # 从哪个分支开的。
    branch: str = ""

    @property
    def into(self) -> str:
        """不是合进默认分支的，合进哪个分支。"""
        return "" if self.base == self.default or not self.default else self.base


def token() -> github_token.Token | None:
    """平台的只读令牌；没配、拿不到配置（如测试环境）就不读 PR。"""
    return github_token.configured()


async def _get(path: str, *, http: httpx.AsyncClient | None = None) -> Any:
    """读 GitHub API；没配令牌、读不到都返回 None。"""
    source, full = token(), f"/repos/{path}"
    try:
        secret = await github_token.value(source, full)
    except github_token.Unavailable:
        return None
    if not secret:
        return None
    client = http or httpx.AsyncClient(timeout=TIMEOUT)
    try:
        response = await client.get(
            f"https://api.github.com{full}",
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
    if response.status_code == 401:
        github_token.forget(source, full)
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
    return pull_request(pr) if isinstance(pr, dict) else None


def pr_key(url: str) -> str:
    """一个 PR 的记号 `<组织>/<仓库>#<编号>`（小写）；不是 PR 链接返回空。"""
    match = PR_URL.match(url)
    return "{}/{}#{}".format(*match.groups()).lower() if match else ""


def same_pr(a: str, b: str) -> bool:
    """两个链接是不是同一个 PR。"""
    return bool(pr_key(a)) and pr_key(a) == pr_key(b)


# ---- 一张卡上的几项 --------------------------------------------------------------------------


def must_click(merge: dict[str, Any]) -> str:
    """这个 PR 为什么只能在卡上点同意（GitHub 上的批准、评论不算）；可以不点的返回空。

    涉及钱、有没有表结构改动只写在卡上：没点卡的，不知道他看过没有。"""
    if merge.get("money"):
        return "这个 PR 涉及钱、价格"
    if merge.get("migrations"):
        return "这个 PR 含表结构改动"
    return "没能核对这个 PR 有没有表结构改动" if merge.get("migrations_unknown") else ""


def each(card: dict[str, Any]) -> list[dict[str, Any]]:
    """合并卡上的每个 PR、发布卡上的每个仓库，按要做的顺序：第一个写在卡上，其余在 `more` 里。"""
    first = {key: value for key, value in card.items() if key != "more"}
    return [first, *(card.get("more") or [])]


def together(cards: list[dict[str, Any]]) -> dict[str, Any]:
    """`each` 反过来：几项的内容合成一张卡。"""
    first, *more = cards
    return {**first, **({"more": more} if more else {})}


def repo_name(card: dict[str, Any]) -> str:
    """仓库的短名。"""
    match = PR_URL.match(str(card.get("pr_url") or ""))
    return match.group(2) if match else str(card.get("repo") or "")


def names(cards: list[dict[str, Any]]) -> list[str]:
    """一张卡上每一项的短名，写在每句话前面：仓库名；同一个仓库有几个 PR 的带上编号（web#12）。"""
    repos = [repo_name(card) for card in cards]
    numbers = [PR_URL.match(str(card.get("pr_url") or "")) for card in cards]
    return [
        f"{repo}#{number.group(3)}" if number and repos.count(repo) > 1 else repo
        for repo, number in zip(repos, numbers, strict=True)
    ]


def pull_request(pr: dict[str, Any]) -> PullRequest:
    """GitHub 接口里的一个 PR。"""
    base = pr.get("base") or {}
    return PullRequest(
        title=str(pr.get("title") or "")[:200],
        head=str((pr.get("head") or {}).get("sha") or ""),
        state=str(pr.get("state") or ""),
        merged=bool(pr.get("merged")),
        base=str(base.get("ref") or ""),
        merge_commit=str(pr.get("merge_commit_sha") or "") if pr.get("merged") else "",
        default=str((base.get("repo") or {}).get("default_branch") or ""),
        merged_at=str(pr.get("merged_at") or ""),
        merged_by=str((pr.get("merged_by") or {}).get("login") or ""),
        branch=str((pr.get("head") or {}).get("ref") or ""),
    )


def _into(pr: PullRequest | None) -> dict[str, str]:
    """PR 不是合进默认分支的：卡上写明合进哪个分支，合并后不接着发布。"""
    return {"into": pr.into} if pr is not None and pr.into else {}


# ---- 之后的新提交要不要重新评审、重新请人看 ------------------------------------------------------

# 测试文件：测试目录、test_*.py、*_test.*、*.test.*、*.spec.*、conftest.py。
TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|e2e|specs?|testdata|fixtures)/"
    r"|(^|/)test_[^/]+$|_test\.[^/]+$|\.(test|spec)\.[^/]+$|(^|/)conftest\.py$"
)
# 从接口定义、表结构生成的代码：内容由别处的改动决定。文案、图标这类生成的内容人看得见，
# 不算在内（`__generated__`、`*.generated.*`、`*.gen.tsx` 照常要看）。
GENERATED_PATH = re.compile(
    r"(^|/)generated/|\.gen\.(go|ts|js|py|json|ya?ml)$|generated[-_]sdk[^/]*\.json$"
)
# 文档：docs 目录里的和仓库的说明文件；别处的 md、txt 可能是页面内容，不算。
DOC_PATH = re.compile(
    r"(^|/)docs?/.*\.(md|mdx|rst|txt)$"
    r"|(^|/)(README|CHANGELOG|CONTRIBUTING|AGENTS|CLAUDE)[^/]*\.(md|rst)$",
    re.IGNORECASE,
)
# 依赖的锁文件：内容由依赖声明决定，声明变了会另外看出来。
LOCK_PATH = re.compile(
    r"(^|/)(package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.ya?ml|go\.sum|[^/]+\.lockb?)$"
)
# 数据库迁移：各种框架常见的目录。
MIGRATION_PATH = re.compile(
    r"(^|/)(migrations?|alembic/versions)/([^/]+/)*[^/]+\.(sql|py|go|rb|php|ts|js|java|kt|prisma|xml"
    r"|ya?ml|json|toml)$|(^|/)(db|database)/migrate/.+|(^|/)changelog/([^/]+/)*[^/]+\.sql$",
    re.IGNORECASE,
)
# 迁移文件名前面的编号，和文件里只跟着编号变的几行。
MIGRATION_NUMBER = re.compile(r"^V?\d[\d._]*(?=[_-]|\.)", re.IGNORECASE)
MIGRATION_ORDER = re.compile(
    r"^[+\- ]\s*(down_revision|revision|Revision ID|Revises|Create Date)\b.*$", re.MULTILINE
)
# compare 接口一次最多列 300 个文件：列满了就看不全，按有实质改动算。
FILES_MAX = 300
# 新增的提交逐个看改了哪些文件，最多看这么多个。
COMMITS_MAX = 10
HUNK = re.compile(r"^@@[^@]*@@.*$", re.MULTILINE)


def is_test(path: str) -> bool:
    return bool(TEST_PATH.search(path))


def is_migration(path: str) -> bool:
    """新增、改动它就是改表结构；测试目录里的不算。"""
    name = path.rsplit("/", 1)[-1]
    return bool(MIGRATION_PATH.search(path)) and name != "__init__.py" and not is_test(path)


@dataclass(frozen=True)
class Delta:
    """看过的那个提交到 PR 当前提交之间：`ok` 是看过的还算不算数，`note` 写之后改了什么。"""

    ok: bool
    note: str
    compare_url: str
    # 解决冲突时改到的业务文件：照样算数，但要让他知道改了哪几个。
    resolved: tuple[str, ...] = ()


def compare_url(pr_url: str, base: str, head: str) -> str:
    match = PR_URL.match(pr_url)
    if match is None:
        return ""
    owner, repo, _ = match.groups()
    return f"https://github.com/{owner}/{repo}/compare/{base}...{head}"


async def _compare(
    owner: str, repo: str, base: str, head: str, get: Reader | None
) -> dict[str, Any] | None:
    data = await (get or _get)(f"{owner}/{repo}/compare/{base}...{head}")
    return data if isinstance(data, dict) else None


def _paths(data: dict[str, Any]) -> list[str]:
    """改到的文件；改了名的连原来的名字一起算（代码文件改名成测试文件，也是改了代码）。"""
    return [
        str(name)
        for item in data.get("files") or []
        for name in (item.get("previous_filename"), item.get("filename"))
        if name
    ]


def _own(data: dict[str, Any]) -> dict[str, str] | None:
    """PR 自己的改动（文件 → 去掉行号的补丁）；列不全时返回 None。"""
    files = list(data.get("files") or [])
    if len(files) >= FILES_MAX:
        return None
    own: dict[str, str] = {}
    for item in files:
        name, patch = str(item.get("filename") or ""), item.get("patch")
        # 大文件、二进制没有补丁：只能比文件内容。
        own[name] = (
            f"{item.get('status')}:" + HUNK.sub("@@", patch)
            if isinstance(patch, str)
            else f"{item.get('status')}:sha:{item.get('sha')}"
        )
        if item.get("previous_filename"):
            own[str(item["previous_filename"])] = "renamed"
    return own


def _quiet(path: str, people: bool) -> str:
    """改了它不用重新看的文件，写成 `note` 里的几个字；要重新看的返回空。"""
    if is_test(path):
        return "改了测试"
    if GENERATED_PATH.search(path):
        return "重新生成了文件"
    if people and LOCK_PATH.search(path):
        return "更新了锁文件"
    return "改了文档" if people and DOC_PATH.search(path) else ""


def _renumbered(mine: dict[str, str], now_: dict[str, str]) -> set[str]:
    """只换了编号的迁移（主干上先占了那个编号）：前后两个文件名去掉编号一样，内容除了写着
    前后顺序的几行也一样。"""

    def same(path: str, body: str) -> tuple[str, str]:
        folder, _, name = path.rpartition("/")
        return f"{folder}/{MIGRATION_NUMBER.sub('', name)}", MIGRATION_ORDER.sub("", body)

    def moved(of: dict[str, str], other: dict[str, str]) -> dict[tuple[str, str], str]:
        return {
            same(name, body): name
            for name, body in of.items()
            if is_migration(name) and other.get(name) != body
        }

    gone, new = moved(mine, now_), moved(now_, mine)
    return {name for key in gone.keys() & new.keys() for name in (gone[key], new[key])}


def _only(words: list[str]) -> str:
    return "只" + "、".join(dict.fromkeys(words))


async def _resolved(
    repo: str,
    before: dict[str, Any],
    after: dict[str, Any],
    renumbered: set[str],
    get: Reader,
) -> list[str] | None:
    """PR 新增的提交都只是合并别的分支、解决冲突，或只动了不用看的文件：返回写进 `note` 的话；
    有一个改了别的、或看不全就返回 None。`before`、`after` 是前后两个提交相对默认分支的比较。"""
    commits = list(after.get("commits") or [])
    if int(after.get("total_commits") or 0) > len(commits):
        return None
    seen = {c.get("sha") for c in before.get("commits") or []}
    added = [c for c in commits if c.get("sha") not in seen]
    plain = [c for c in added if len(c.get("parents") or []) < 2]
    if len(added) == len(plain) or len(plain) > COMMITS_MAX:
        return None
    words = []
    for commit in plain:
        data = await get(f"{repo}/commits/{commit.get('sha')}")
        paths = _paths(data) if isinstance(data, dict) else []
        found = [
            "改了迁移编号" if path in renumbered else _quiet(path, people=True) for path in paths
        ]
        if not found or not all(found):
            return None
        words += found
    return words


async def _synced(
    owner: str, repo: str, before: dict[str, Any], after: dict[str, Any], get: Reader | None
) -> set[str] | None:
    """这中间同步进来的主干改到了哪些文件（PR 也改了的才会有冲突）；读不到、列不全返回 None。"""
    bases = [
        str((data.get("merge_base_commit") or {}).get("sha") or "") for data in (before, after)
    ]
    if not all(bases):
        return None
    if bases[0] == bases[1]:
        return set()
    main = await _compare(owner, repo, bases[0], bases[1], get)
    if main is None or len(main.get("files") or []) >= FILES_MAX:
        return None
    return set(_paths(main))


def _named(paths: list[str]) -> str:
    return "、".join(paths[:5]) + ("等" if len(paths) > 5 else "")


async def delta(
    pr_url: str,
    reviewed: str,
    head: str,
    *,
    base: str,
    get: Reader | None = None,
    people: bool = False,
) -> Delta:
    """看过提交 `reviewed` 之后的新提交，要不要重新看。

    默认问的是评审报告还算不算数：只改了测试、只重新生成了文件，或只是把默认分支同步进来
    （比较前后 PR 自己相对默认分支的改动，别的文件都一样）的照样算数。其余情况（读不到、
    PR 被改写、改了别的文件）都要评审员只评审这之间的改动。

    `people`：问的是人验收过、同意过的还算不算数。文档、锁文件、只换了编号的迁移和解决冲突也
    不用人再看一遍（评审员照样复审）；被改写过的按 PR 自己的改动比。解决冲突只能改到主干也改了
    的文件：合并提交里带进了新文件、改了没有冲突的业务文件的，要人再看。
    """
    url = compare_url(pr_url, reviewed[:12], head[:12])
    match = PR_URL.match(pr_url)
    if match is None:
        return Delta(False, "读不到之后的改动", url)
    owner, repo, _ = match.groups()
    step = await _compare(owner, repo, reviewed, head, get)
    if step is None:
        return Delta(False, "读不到之后改了什么", url)
    status = str(step.get("status") or "")
    if status == "identical":
        return Delta(True, "没有改动", url)
    if status != "ahead" and not people:
        return Delta(False, "PR 被改写过（不是在报告的提交上追加的）", url)
    words = [_quiet(path, people) for path in _paths(step)]
    if status == "ahead" and words and all(words) and len(step["files"]) < FILES_MAX:
        return Delta(True, _only(words), url)
    if not base:
        return Delta(False, "改了非测试文件", url)
    before = await _compare(owner, repo, base, reviewed, get)
    after = await _compare(owner, repo, base, head, get)
    mine = _own(before) if before is not None else None
    now_ = _own(after) if after is not None else None
    if before is None or after is None or mine is None or now_ is None:
        return Delta(False, "改动太多或读不到，看不出有没有改到非测试文件", url)
    changed = sorted(n for n in set(mine) | set(now_) if mine.get(n) != now_.get(n))
    renumbered = _renumbered(mine, now_) if people else set()
    real = [name for name in changed if name not in renumbered and not _quiet(name, people)]
    if not real:
        quiet = ["改了迁移编号" if n in renumbered else _quiet(n, people) for n in changed]
        return Delta(True, _only(["同步了主干", *quiet]), url)
    if not people:
        return Delta(False, f"改了非测试文件（{_named(real)}）", url)
    resolved = await _resolved(f"{owner}/{repo}", before, after, renumbered, get or _get)
    if resolved is not None:
        main = await _synced(owner, repo, before, after, get)
        if main is None:
            return Delta(False, f"改了 {_named(real)}，看不出是不是都在解决冲突", url)
        if all(name in mine and name in main for name in real):
            note = _only([f"同步了主干、解决了冲突（改到 {'、'.join(real)}）", *resolved])
            return Delta(True, note, url, tuple(real))
        real = [name for name in real if name not in mine or name not in main]
    new = [name for name in real if name not in mine]
    old = [name for name in real if name in mine]
    said = [f"多了 {_named(new)}"] if new else []
    return Delta(False, "，".join([*said, *([f"改了 {_named(old)}"] if old else [])]), url)


# ---- 表结构改动 ----------------------------------------------------------------------------

# PR 改的文件一页 100 个，最多翻这么多页；再多的看不全。
FILE_PAGES = 10


async def migrations(pr_url: str, *, get: Reader | None = None) -> list[str] | None:
    """PR 新增、改动了哪些数据库迁移文件；读不到、文件太多看不全返回 None。"""
    match = PR_URL.match(pr_url)
    if match is None:
        return None
    path = "{}/{}/pulls/{}/files".format(*match.groups())
    found: list[str] = []
    for page in range(1, FILE_PAGES + 1):
        rows = await (get or _get)(f"{path}?per_page=100&page={page}")
        if not isinstance(rows, list):
            return found or None
        found += [
            name
            for row in rows
            if row.get("status") != "removed" and is_migration(name := str(row.get("filename")))
        ]
        if len(rows) < 100:
            return found
    return found or None


async def _tables(pr_url: str) -> dict[str, Any]:
    """合并卡上写明这个 PR 有没有表结构改动，没能核对的也写明。"""
    files = await migrations(pr_url)
    return {"migrations_unknown": True} if files is None else {"migrations": files}


# ---- 轻量通道：小改动看 diff 就能合并 ------------------------------------------------------

LIGHT_LINES_MAX = 20
LIGHT_FILES_MAX = 3
# 碰了这些就不算小改：迁移、依赖、CI 与部署、鉴权和权限、环境配置。
LIGHT_BLOCKED = re.compile(
    r"(^|/)(migrations?|alembic|\.github|deploy|k8s|helm|charts?)/"
    r"|(^|/)(Dockerfile[^/]*|docker-compose[^/]*|requirements[^/]*\.txt|pyproject\.toml"
    r"|setup\.(py|cfg)|package(-lock)?\.json|pnpm-lock\.yaml|[^/]*\.lock|go\.(mod|sum)"
    r"|\.env[^/]*)$"
    r"|(^|[/_.-])(auth|permissions?|secrets?|credentials?)([/_.-]|$)",
    re.IGNORECASE,
)
# 卡片上最多展示这么长的 diff（不到 20 行的改动一般放得下）。
PATCH_SHOWN = 3000


@dataclass(frozen=True)
class Diff:
    lines: int
    files: list[str]
    patch: str
    # 去掉行号的补丁摘要：之后只同步了主干时不变，改了代码就变。
    digest: str


async def light_diff(pr_url: str, *, get: Reader | None = None) -> Diff:
    """读 PR 相对默认分支的改动，判定能不能走轻量通道；不能就抛 ValueError（原因写给员工看）。"""
    match = PR_URL.match(pr_url)
    if match is None:
        raise ValueError("pr_url 要是 GitHub PR 链接")
    owner, repo, number = match.groups()
    files = await (get or _get)(
        f"{owner}/{repo}/pulls/{number}/files?per_page={LIGHT_FILES_MAX + 1}"
    )
    full = "，按完整流程走（写用例、评审、需求方验收）"
    if not isinstance(files, list):
        raise ValueError("平台读不到这个 PR 的改动，不能走轻量通道" + full)
    if len(files) > LIGHT_FILES_MAX:
        raise ValueError(f"改了超过 {LIGHT_FILES_MAX} 个文件，不能走轻量通道" + full)
    lines = sum(int(f.get("additions") or 0) + int(f.get("deletions") or 0) for f in files)
    if lines > LIGHT_LINES_MAX:
        raise ValueError(f"改了 {lines} 行，超过 {LIGHT_LINES_MAX} 行，不能走轻量通道" + full)
    names = [str(f.get("filename") or "") for f in files]
    blocked = [n for n in names if LIGHT_BLOCKED.search(n) or is_migration(n)]
    if blocked:
        raise ValueError(
            f"改到了 {'、'.join(blocked)}（迁移、依赖、CI 与部署、鉴权或配置），"
            "不能走轻量通道" + full
        )
    if any(not isinstance(f.get("patch"), str) for f in files):
        raise ValueError("有文件看不到 diff（二进制或太大），不能走轻量通道" + full)
    patch = "\n".join(f"--- {f['filename']}\n{f['patch']}" for f in files)
    digest = hashlib.sha256(
        "\n".join(
            f"{f['filename']}:{f.get('status')}:{HUNK.sub('@@', f['patch'])}" for f in files
        ).encode()
    ).hexdigest()
    return Diff(lines, names, patch, digest)


# touches_money 怎么判断，写给员工看。
MONEY_HOW = (
    "这个 PR 会不会改到钱、价格或预约报价——售价、成本、佣金、运费、税费、汇率、优惠、支付、退款、"
    "结算、打款、开票，和给客户的预约报价，它们的计算、写入、展示、开关和默认值都算；"
    "看改动本身，不看改了几行，拿不准就写 true。写 true 的另写 money_note"
    "（一句话：改了哪个金额、会影响谁），显示在卡上，这次只合并，上线另外问一次。"
)
MONEY_NOTE_MAX = 100
# 合并卡、发布卡、验收卡上直接写出来的两句，长的背景收起来也看得到。
CHANGES_MAX = 60
UNTESTED_MAX = 120


@dataclass(frozen=True)
class Links:
    pr_url: str
    preview_url: str
    report_url: str
    report_commit: str
    light: bool = False
    # 涉及钱、价格、预约报价的一句说明；不涉及是空的。
    money: str = ""
    # 改了什么、影响谁；哪些没测到（都测到了写「没有」）。没写的是空的。
    changes: str = ""
    untested: str = ""

    def said(self) -> dict[str, str]:
        """员工写给放行人看的两句；没写的不带。"""
        both = {"changes": self.changes, "untested": self.untested}
        return {key: text for key, text in both.items() if text}


def links(args: dict[str, Any]) -> Links | None:
    """`ask_human` 是不是在问合并：给了 pr_url、preview_url、report_url 任一个就是，都要合格。

    `light=true` 是轻量通道：只要 PR 链接，diff 合不合格由 `facts` 读 GitHub 判定。
    不合格抛 ValueError（原因写给员工看）。
    """
    pr_url = str(args.get("pr_url") or "").strip()
    preview_url = str(args.get("preview_url") or "").strip()
    report_url = str(args.get("report_url") or "").strip()
    report_commit = str(args.get("report_commit") or "").strip().lower()
    light = args.get("light") is True
    if not pr_url and not preview_url and not report_url and not light:
        return None
    if not PR_URL.match(pr_url):
        raise ValueError(
            "pr_url 要是 GitHub PR 链接，如 https://github.com/<组织>/<仓库>/pull/<编号>"
        )
    if light:
        if preview_url and not preview_url.startswith(("https://", "http://")):
            raise ValueError("preview_url 要以 https:// 开头")
        return Links(
            pr_url[:URL_MAX],
            preview_url[:URL_MAX],
            "",
            "",
            True,
            _money(args),
            changes=_said(args, "changes", CHANGES_MAX),
            untested=_said(args, "untested", UNTESTED_MAX),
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
    if TASK_PAGE.search(urlsplit(report_url).path):
        raise ValueError(
            "report_url 不能是任务页链接：要填评审员出的评审报告本身（点开就能在线看的网页）；"
            "评审员只在任务里写了结论、没出报告的，先让它补一份报告再问合并"
        )
    return Links(
        pr_url[:URL_MAX],
        preview_url[:URL_MAX],
        report_url[:URL_MAX],
        report_commit,
        money=_money(args),
        changes=_said(args, "changes", CHANGES_MAX),
        untested=_said(args, "untested", UNTESTED_MAX),
    )


def said(args: dict[str, Any]) -> dict[str, str]:
    """发布卡、验收卡上的那两句（合并卡见 `Links.said`）；没写的不带。"""
    both = {
        "changes": _said(args, "changes", CHANGES_MAX),
        "untested": _said(args, "untested", UNTESTED_MAX),
    }
    return {key: text for key, text in both.items() if text}


def _said(args: dict[str, Any], key: str, limit: int) -> str:
    text = " ".join(str(args.get(key) or "").split())
    if len(text) > limit:
        raise ValueError(f"{key} 最多 {limit} 字，现在 {len(text)} 字：细节写在 context 里")
    return text


def _money(args: dict[str, Any]) -> str:
    """员工写明的：这个 PR 涉不涉及钱、价格、预约报价（见 `MONEY_HOW`）。"""
    touches = args.get("touches_money")
    note = " ".join(str(args.get("money_note") or "").split())
    if not isinstance(touches, bool):
        raise ValueError(f"问合并必须写 touches_money（true 或 false）：{MONEY_HOW}")
    if not touches:
        return ""
    if not note:
        raise ValueError("touches_money=true 时要写 money_note：一句话说改了哪个金额、会影响谁")
    if len(note) > MONEY_NOTE_MAX:
        raise ValueError(f"money_note 最多 {MONEY_NOTE_MAX} 字，现在 {len(note)} 字")
    return note


async def merged_facts(found: Links, pr: PullRequest) -> dict[str, Any]:
    """已经合并了、还留在卡上的 PR（几个 PR 一起问，它合并了还没发布）：只接着发布。"""
    return {
        "pr_url": found.pr_url,
        "preview_url": found.preview_url,
        "report_url": found.report_url,
        "title": pr.title,
        "head": pr.head,
        "merged": True,
        "money": found.money,
        **found.said(),
        **await _tables(found.pr_url),
        **_into(pr),
    }


async def facts(found: Links) -> dict[str, Any]:
    """卡片上的合并信息；PR 已合并、已关闭，或报告之后有要重新评审的改动，抛 ValueError。

    报告不是 PR 当前提交的、但之后只有同步主干或只改测试时照样能问，卡上写明报告基于哪个提交。
    """
    pr = await read(found.pr_url)
    if pr is not None and (pr.merged or pr.state == "closed"):
        raise ValueError("这个 PR 已经合并或关闭了，不用再问合并")
    if found.light:
        diff = await light_diff(found.pr_url)
        return {
            "pr_url": found.pr_url,
            **({"preview_url": found.preview_url} if found.preview_url else {}),
            "title": pr.title if pr else "",
            "head": pr.head if pr else "",
            "light": True,
            "lines": diff.lines,
            "files": diff.files,
            "patch": diff.patch[:PATCH_SHOWN],
            "digest": diff.digest,
            # 改到迁移的走不了轻量通道，上面已经看过。
            "migrations": [],
            "money": found.money,
            **found.said(),
            **_into(pr),
        }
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
        "base": pr.base if pr else "",
        **({"report_note": note} if note else {}),
        "money": found.money,
        **found.said(),
        **await _tables(found.pr_url),
        **_into(pr),
    }


async def approval(
    session: AsyncSession, root: WorkTask, user_id: str, pr_url: str
) -> dict[str, Any] | None:
    """这个 PR 最近一次在合并卡上的答复，是这位同事点的「同意合并」：返回那张卡的合并信息。
    之后又有人在新的卡上答了别的、那张卡取消了，都不算。他没在卡上点、平台按 GitHub 上的批准办的
    （`exact`）也不算：只供平台自己合并，没合成的重新问，由平台核对那次批准还算不算。"""
    from coreman.core.work_tasks import carry  # carry 引用本模块

    given = await carry.approved_merge(session, root, pr_url)
    if given is None or str(given.user.id) != user_id or given.card.get("exact"):
        return None
    return given.card


async def check_head(
    merge: dict[str, Any], *, pr: PullRequest | None = None, get: Reader | None = None
) -> str | None:
    """确认之后 PR 有没有改目标分支、有没有要重新评审的新提交：有就返回一句原因，没有或读不到
    返回 None。

    之后只同步了主干、只改了测试的，确认照样算数（见 `delta`）。`pr` 是刚读到的 PR，不给就现读。
    """
    pr = pr or await read(str(merge.get("pr_url") or ""))
    report = str(merge.get("report_commit") or "")
    # 发卡时没读到 PR 的，卡上没有提交：按报告评审的那个提交核对（轻量通道直接比 diff）。
    seen = str(merge.get("head") or "") or report
    light = bool(merge.get("light"))
    if pr is None or pr.merged:
        return None
    into = str(merge.get("into") or pr.default)
    if into and pr.base != into:
        return f"PR 的目标分支改成了 {pr.base}（确认时是 {into}）：看过再重新问"
    if not (seen or light):
        return None
    if seen and pr.head.startswith(seen):
        return None
    if merge.get("exact"):
        # 发卡之前他在 GitHub 上批准的（见 early_approval）：没看过卡，只认那一个提交。
        return f"PR 在他批准之后有新提交（{seen[:7]} → {pr.head[:7]}）：重新问，发卡请他看着点"
    if light:
        # 轻量通道确认的是 diff 本身：之后只同步了主干 diff 不变，照样算数。
        change = (
            f"PR 在确认之后有新提交（{seen[:7]} → {pr.head[:7]}）"
            if seen
            else f"PR 现在是提交 {pr.head[:7]}"
        )
        try:
            diff = await light_diff(str(merge["pr_url"]), get=get)
        except ValueError as exc:
            return f"{change}，{exc}"
        if diff.digest == merge.get("digest"):
            return None
        return f"{change}，diff 变了：要按新的 diff 重新问技术负责人"
    # 报告的提交：卡上的提交就是报告的那个时用完整的，否则用报告给的（可能是短的）。
    reviewed = seen if not report or seen.startswith(report) else report
    moved = await delta(str(merge["pr_url"]), reviewed, pr.head, base=pr.base, get=get)
    if moved.ok:
        return None
    return (
        f"PR 在确认之后有新提交（{seen[:7]} → {pr.head[:7]}），{moved.note}：要评审员只评审"
        f"这之间的改动（{moved.compare_url}）、重出报告，重新给人看过再确认"
    )
