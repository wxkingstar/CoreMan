"""平台读 GitHub 上的 PR：请求怎么发、读不到怎么算；改动看不全、变大了不能当成没问题。"""

from __future__ import annotations

from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from coreman.core import config
from coreman.core.work_tasks import merge_review, ship_steps
from coreman.core.work_tasks.github_person import Person
from coreman.core.work_tasks.ship_steps import Done, Failed
from tests.fakes.github import HEAD, GitHub

PR = "https://github.com/o/r/pull/7"
NEW_HEAD, MERGED = "b" * 40, "c" * 40
MIGRATION = "db/migrations/0008_price.sql"
AGREED = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


# ---- 用平台的令牌读 ----------------------------------------------------------------------------


class Api:
    """假的 GitHub 接口：记下平台发出的请求和建的连接。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, token: str | None = "t0ken") -> None:
        self.answer: httpx.Response | Exception = httpx.Response(404)
        self.requests: list[httpx.Request] = []
        self.opened: list[httpx.AsyncClient] = []
        self._make = partial(httpx.AsyncClient, transport=httpx.MockTransport(self._reply))
        monkeypatch.setattr(httpx, "AsyncClient", self.client)
        secret = SecretStr(token) if token else None
        settings = SimpleNamespace(
            work_task_github_token=secret, work_task_github_credential_helper=""
        )
        monkeypatch.setattr(config, "get_settings", lambda: settings)

    def client(self, **more: Any) -> httpx.AsyncClient:
        self.opened.append(self._make(**more))
        return self.opened[-1]

    def _reply(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _pull(**more: Any) -> dict[str, Any]:
    base = {"ref": "main", "repo": {"default_branch": "main"}}
    return {
        "title": "改退货页面",
        "state": "open",
        "merged": False,
        "head": {"sha": HEAD},
        "base": base,
        # 还没合并的，这里是 GitHub 试合并出来的提交。
        "merge_commit_sha": "d" * 40,
        **more,
    }


async def test_a_pull_request_is_read_with_the_platform_token(monkeypatch: pytest.MonkeyPatch):
    api = Api(monkeypatch)
    api.answer = httpx.Response(200, json=_pull())
    found = await merge_review.read(PR)
    assert found == merge_review.PullRequest(
        "改退货页面", HEAD, "open", False, base="main", default="main"
    )
    (asked,) = api.requests
    assert (asked.method, str(asked.url)) == ("GET", "https://api.github.com/repos/o/r/pulls/7")
    assert asked.headers["Authorization"] == "Bearer t0ken"
    assert asked.headers["Accept"] == "application/vnd.github+json"
    assert asked.headers["X-GitHub-Api-Version"] == "2022-11-28"
    # 每读一次建一条连接，用完要关。
    assert [one.is_closed for one in api.opened] == [True]


async def test_a_merged_pull_request_says_what_was_merged_where(monkeypatch: pytest.MonkeyPatch):
    api = Api(monkeypatch)
    at = "2026-12-01T00:00:00Z"
    merged = {"state": "closed", "merged": True, "merge_commit_sha": MERGED, "merged_at": at}
    base = {"ref": "release/9", "repo": {"default_branch": "main"}}
    api.answer = httpx.Response(200, json=_pull(**merged, base=base))
    found = await merge_review.read(PR)
    assert found is not None and found.merged and found.state == "closed"
    assert (found.merge_commit, found.merged_at, found.into) == (MERGED, at, "release/9")


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(404, json={"message": "Not Found"}),
        httpx.Response(503, json=_pull()),
        httpx.ConnectError("down"),
        httpx.ReadTimeout("slow"),
    ],
    ids=["missing", "broken", "down", "slow"],
)
async def test_a_pull_request_that_cannot_be_read_is_unknown(
    monkeypatch: pytest.MonkeyPatch, answer: Any
):
    """读不到的当作不知道，不能让问合并、问发布跟着报错。"""
    api = Api(monkeypatch)
    api.answer = answer
    assert await merge_review.read(PR) is None
    assert len(api.requests) == 1 and api.opened[0].is_closed


async def test_nothing_is_asked_without_a_token(monkeypatch: pytest.MonkeyPatch):
    api = Api(monkeypatch, token=None)
    api.answer = httpx.Response(200, json=_pull())
    assert await merge_review.read(PR) is None
    assert api.requests == []


async def test_a_connection_that_was_handed_in_stays_open(monkeypatch: pytest.MonkeyPatch):
    """别人的连接接着还要用：读完一个不能关掉。"""
    api = Api(monkeypatch)
    api.answer = httpx.Response(200, json=_pull())
    async with api.client() as http:
        assert await merge_review.read(PR, http=http) is not None
        assert await merge_review.read(PR, http=http) is not None
    assert len(api.opened) == 1


# ---- 改动看不全 --------------------------------------------------------------------------------


@pytest.mark.parametrize(("early", "known"), [(True, [MIGRATION]), (False, None)])
async def test_too_many_files_to_look_through_is_not_no_migrations(early: bool, known: Any):
    """翻到最后一页还没完：迁移可能排在后面，不能说没有；已经看到的照样列出来。"""
    asked: list[int] = []

    async def get(path: str) -> Any:
        page = int(path.rpartition("=")[2])
        asked.append(page)
        names = [f"app/{page}_{n}.py" for n in range(100)]
        if early and page == 1:
            names[0] = MIGRATION
        return [{"filename": name, "status": "modified"} for name in names]

    assert await merge_review.migrations(PR, get=get) == known
    assert asked == list(range(1, merge_review.FILE_PAGES + 1))


async def test_a_light_change_must_be_readable_in_full():
    """换了张图片：卡上看不到改了什么，不能只凭 diff 就让他点同意。"""
    text = {"filename": "web/zh.ts", "status": "modified", "additions": 1, "patch": "@@ -1 +1 @@"}
    image = {"filename": "web/logo.png", "status": "modified", "additions": 0, "deletions": 0}

    async def get(path: str) -> Any:
        return files

    files = [text]
    assert (await merge_review.light_diff(PR, get=get)).files == ["web/zh.ts"]
    files = [text, image]
    with pytest.raises(ValueError, match="看不到 diff.*完整流程"):
        await merge_review.light_diff(PR, get=get)


def _compared(files: list[dict[str, Any]], commits: list[Any], base: str) -> dict[str, Any]:
    return {
        "status": "ahead",
        "files": files,
        "commits": commits,
        "total_commits": len(commits),
        **({"merge_base_commit": {"sha": base}} if base else {}),
    }


UNSURE = "改了 app/x.py，看不出是不是都在解决冲突"


@pytest.mark.parametrize(
    ("bases", "said"),
    [
        # GitHub 没说从哪个提交分出来的：说不清主干带进来了什么。
        (("", "2" * 40), UNSURE),
        (("1" * 40, ""), UNSURE),
        (("", ""), UNSURE),
        # 分出来的地方没变：主干没有新东西进来，改到的都是自己改的。
        (("1" * 40, "1" * 40), "改了 app/x.py"),
        (("1" * 40, "2" * 40), ""),
    ],
)
async def test_only_what_the_main_branch_changed_too_is_a_conflict(
    bases: tuple[str, str], said: str
):
    """合并提交里改了业务文件：看得出是在解决冲突的才不用人再看。"""
    before = {"filename": "app/x.py", "status": "modified", "patch": "@@ -1 +1 @@\n+fix"}
    after = {**before, "patch": "@@ -1 +1 @@\n+fix differently"}
    seen, merged = {"sha": HEAD, "parents": [{}]}, {"sha": NEW_HEAD, "parents": [{}, {}]}
    answers = {
        f"o/r/compare/{HEAD}...{NEW_HEAD}": {"status": "ahead", "files": [after]},
        f"o/r/compare/main...{HEAD}": _compared([before], [seen], bases[0]),
        f"o/r/compare/main...{NEW_HEAD}": _compared([after], [seen, merged], bases[1]),
        f"o/r/compare/{'1' * 40}...{'2' * 40}": {"files": [before]},
    }

    async def get(path: str) -> Any:
        return answers.get(path)

    found = await merge_review.delta(PR, HEAD, NEW_HEAD, base="main", get=get, people=True)
    if said:
        assert not found.ok and found.note == said and not found.resolved
    else:
        assert found.ok and found.resolved == ("app/x.py",)


# ---- 轻量通道：点了同意之后又推了改动 ----------------------------------------------------------


class Repo(GitHub):
    """`pulls/7` 改到的文件连补丁一起答。"""

    changed: list[dict[str, Any]] = []

    def _answer(self, request: httpx.Request, path: str, login: str) -> tuple[int, Any] | None:
        if path.endswith("/pulls/7/files"):
            return 200, self.changed
        return super()._answer(request, path, login)


def _change(name: str = "web/zh.ts", lines: int = 2) -> dict[str, Any]:
    patch = "@@ -1 +1 @@\n" + "\n".join(f"+line {n}" for n in range(lines))
    return {"filename": name, "status": "modified", "additions": lines, "patch": patch}


@pytest.mark.parametrize(
    ("after", "why"),
    [
        ([_change(lines=300)], "改了 300 行，超过 20 行"),
        ([{**_change(), "additions": 0, "deletions": 300}], "改了 300 行，超过 20 行"),
        ([_change(), _change("app/auth/login.py", 1)], "app/auth/login.py"),
        ([_change(), {"filename": "web/logo.png", "status": "added"}], "看不到 diff"),
        ([_change()], ""),
    ],
    ids=["too big", "too many removed", "sensitive", "unreadable", "same"],
)
@pytest.mark.parametrize("seen", [HEAD, ""])
async def test_a_light_change_that_grew_after_the_approval_is_not_merged(
    after: list[dict[str, Any]], why: str, seen: str
):
    """他点的是几行小改，之后又推了没人看过的：不合并，写明新提交和为什么要重新问。"""
    github = Repo()
    github.changed = [_change()]
    person = Person(github.client, ["tok-bob"])
    approved = await merge_review.light_diff(PR, get=lambda path: person.get(f"/repos/{path}"))
    github.pr["head"], github.changed = {"sha": NEW_HEAD}, after
    card = {"pr_url": PR, "head": seen, "light": True, "digest": approved.digest}
    result = await ship_steps.merge(person, card, {}, AGREED, who="bob", agreed_at=AGREED)
    if not why:
        assert isinstance(result, Done) and github.sent("/merge")
        return
    assert isinstance(result, Failed) and result.detail == {"needs_review": True}
    assert "没有合并" in result.line and why in result.line and NEW_HEAD[:7] in result.line
    assert github.writes == []
