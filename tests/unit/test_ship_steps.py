"""合并、等构建、发布每一步的规则：和在 GitHub 页面上点合并一样，能自己等的自己等。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from coreman.core.work_tasks import merge_review, ship_steps
from coreman.core.work_tasks.github_person import Person, Refused, Unavailable, request
from coreman.core.work_tasks.ship_steps import Done, Failed, Later
from tests.fakes.github import HEAD, MERGED, GitHub

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
CARD = {"pr_url": "https://github.com/o/r/pull/7", "head": HEAD, "report_commit": HEAD}
RELEASE = {"owner": "o", "repo": "r", "env": "sand", "workflow": "promote.yml", "inputs": {}}


class Steps:
    """对着假的 GitHub 一步一步走，`memo` 照引擎的样子留着。"""

    def __init__(self, github: GitHub | None = None, *tokens: str, reader: str | None = None):
        self.github = github or GitHub()
        self.person = Person(self.github.client, list(tokens or ["tok-bob"]), reader)
        self.memo: dict[str, Any] = {}
        self.at = T0

    async def merge(self, seconds: float = 0, **card: Any) -> Any:
        self.at += timedelta(seconds=seconds)
        return await ship_steps.merge(
            self.person, {**CARD, **card}, self.memo, self.at, who="bob", agreed_at=T0
        )

    async def build(self, seconds: float = 0) -> Any:
        self.at += timedelta(seconds=seconds)
        return await ship_steps.build(self.person, RELEASE, self.memo, self.at, sha=MERGED)

    async def dispatch(self, seconds: float = 0, **card: Any) -> Any:
        """触发发布：落库、触发、找到运行为止。"""
        self.at += timedelta(seconds=seconds)
        while True:
            result = await ship_steps.dispatch(
                self.person, {**RELEASE, **card}, self.memo, self.at, sha=MERGED
            )
            if result != Later(0, result.text if isinstance(result, Later) else ""):
                return result

    async def track(self, seconds: float = 0, **card: Any) -> Any:
        self.at += timedelta(seconds=seconds)
        return await ship_steps.track(
            self.person, {**RELEASE, **card}, self.memo, self.at, who="bob", retry_on=[]
        )


def _check(name: str, conclusion: str | None, at: datetime = T0 - timedelta(hours=1)) -> dict:
    return {
        "name": name,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "completed_at": at.isoformat() if conclusion else None,
        "html_url": f"https://ci.example.com/{name}",
    }


# ---- 合并 ----


async def test_behind_branch_is_updated_first():
    steps = Steps()
    steps.github.pr["mergeable_state"] = "behind"
    assert await steps.merge() == Later(10, "正在把主干同步进 PR，检查跑过就合并")
    assert steps.github.writes == [
        ("PUT", "/repos/o/r/pulls/7/update-branch", {"expected_head_sha": HEAD})
    ]
    # GitHub 接下后要过一会儿才推上来：这期间只等，太久没动静才再试一次。
    assert await steps.merge(10) == Later(10) and len(steps.github.writes) == 1
    await steps.merge(120)
    assert len(steps.github.writes) == 2


@pytest.mark.parametrize(
    ("pr", "line"),
    [
        ({"mergeable_state": "dirty"}, "有冲突"),
        ({"state": "closed"}, "已经关掉了"),
        ({"draft": True}, "还是草稿"),
    ],
)
async def test_pull_requests_that_cannot_be_merged(pr: dict[str, Any], line: str):
    steps = Steps()
    steps.github.pr.update(pr)
    result = await steps.merge()
    assert isinstance(result, Failed) and line in result.line and steps.github.writes == []


async def test_blocked_waits_for_checks_and_never_forces():
    """GitHub 不让合并：检查在跑就等，没过就写明哪一项，绝不拿他的管理员权限硬合。"""
    steps = Steps()
    steps.github.pr["mergeable_state"] = "blocked"
    steps.github.checks[HEAD] = [_check("verify", None)]
    assert isinstance(await steps.merge(), Later)
    steps.github.checks[HEAD] = [_check("verify", "failure")]
    assert isinstance(await steps.merge(20), Later)  # 刚跑完，后面的检查可能还没建出来
    result = await steps.merge(60)
    assert isinstance(result, Failed) and "检查没过：verify" in result.line
    assert result.detail["checks"][0]["name"] == "verify" and steps.github.writes == []


async def test_status_reported_by_an_outside_ci_is_waited_for():
    """外部 CI 用提交状态报的检查：在跑就等，没过就写明是哪一项。"""
    steps = Steps()
    steps.github.pr["mergeable_state"] = "blocked"
    steps.github.checks[HEAD] = [_check("lint", "success")]
    status = {"context": "ci/build", "state": "pending", "target_url": "https://ci.example.com/9"}
    steps.github.statuses[HEAD] = [status]
    assert isinstance(await steps.merge(), Later)
    assert isinstance(await steps.merge(600), Later)
    status["state"] = "failure"
    await steps.merge(20)
    result = await steps.merge(60)
    assert isinstance(result, Failed) and "检查没过：ci/build" in result.line
    assert result.detail["checks"] == [{"name": "ci/build", "url": "https://ci.example.com/9"}]


async def test_only_checks_that_broke_after_the_approval_stop_the_merge():
    """不是必需的检查：点同意之前就没过的、主干上同样没过的不拦，之后新跑出来没过的才拦。"""
    steps = Steps()
    steps.github.pr["mergeable_state"] = "unstable"
    steps.github.checks[HEAD] = [_check("flaky", "failure")]
    assert isinstance(await steps.merge(), Done)

    late = [_check("e2e", "failure", T0 + timedelta(minutes=5))]
    steps = Steps()
    steps.github.pr["mergeable_state"] = "unstable"
    steps.github.checks[HEAD] = late
    result = await steps.merge()
    assert isinstance(result, Failed) and "点同意之后新跑的检查没过：e2e" in result.line

    steps.github.checks["0" * 40] = late  # 主干上也没过
    assert isinstance(await steps.merge(5), Done)


async def test_look_before_another_system_merges():
    """经 MCP 系统合并前看一眼：有冲突的不合，检查没跑完的等；按读的人算的「不让合并」不算数。"""
    steps = Steps(GitHub(reader="platform"), reader="reader")
    github, memo = steps.github, steps.memo

    async def look(seconds: float = 0) -> Any:
        steps.at += timedelta(seconds=seconds)
        return await ship_steps.look(steps.person, CARD, memo, steps.at)

    github.pr["mergeable_state"] = "blocked"
    github.checks[HEAD] = [_check("lint", "failure")]
    assert await look() == Done()  # 没过的检查由那边的工具拒绝
    github.checks[HEAD].append(_check("verify", None))
    waiting = Later(20, "等 PR 的检查跑完，过了就合并")
    assert await look(89 * 60) == waiting
    assert await look(60) == Done()  # 等了一个半小时还没跑完：交给那边的工具说
    github.pr["head"] = {"sha": "b" * 40}
    github.checks["b" * 40] = [_check("verify", None)]
    assert await look() == waiting  # 新提交重新算
    github.pr["mergeable"] = False
    assert await look() == ship_steps.CONFLICT
    github.pr["state"] = "closed"
    assert await look() == Done()


async def test_merge_method_follows_what_the_repo_allows():
    steps = Steps()
    steps.github.pr["base"]["repo"] = {"allow_merge_commit": False, "allow_squash_merge": True}
    assert isinstance(await steps.merge(), Done)
    assert steps.github.sent("/merge")[0]["merge_method"] == "squash"

    # 规则集不允许的方式只有合并时才知道：换下一种。
    steps = Steps()
    steps.github.merge_reply = 405, {"message": "Merge commits are not allowed on this repository."}
    assert await steps.merge() == Later(0)
    steps.github.merge_reply = None
    assert isinstance(await steps.merge(), Done)
    assert [body["merge_method"] for body in steps.github.sent("/merge")] == ["merge", "squash"]


async def test_new_code_after_the_approval_is_not_merged(monkeypatch: pytest.MonkeyPatch):
    """核对新提交时 GitHub 断了：恢复后照样核对，不当成看过的。"""
    steps, away = Steps(), [True]
    steps.github.pr["head"] = {"sha": "b" * 40}

    async def changed(*args: Any, **kwargs: Any) -> merge_review.Delta:
        if away:
            away.clear()
            raise Unavailable("HTTP 502")
        return merge_review.Delta(False, "改了非测试文件", "https://github.com/o/r/compare/a...b")

    monkeypatch.setattr(merge_review, "delta", changed)
    with pytest.raises(Unavailable):
        await steps.merge()
    result = await steps.merge(60)
    assert isinstance(result, Failed) and result.detail["needs_review"]
    assert steps.github.writes == []


async def test_card_without_a_commit_is_checked_against_the_report(
    monkeypatch: pytest.MonkeyPatch,
):
    """发卡时没读到 PR、卡上没有提交：按报告评审的提交核对，之后推了新代码的不合并。"""
    seen: list[str] = []

    async def changed(url: str, reviewed: str, *args: Any, **kwargs: Any) -> merge_review.Delta:
        seen.append(reviewed)
        return merge_review.Delta(False, "改了非测试文件", "https://github.com/o/r/compare/a...b")

    monkeypatch.setattr(merge_review, "delta", changed)
    steps = Steps()
    steps.github.pr["head"] = {"sha": "b" * 40}
    result = await steps.merge(head="", report_commit=HEAD[:7])
    assert isinstance(result, Failed) and result.detail["needs_review"] and seen == [HEAD[:7]]
    steps = Steps()
    assert isinstance(await steps.merge(head="", report_commit=HEAD[:7]), Done)


async def test_light_card_without_a_commit_is_checked_against_the_diff(
    monkeypatch: pytest.MonkeyPatch,
):
    async def diff(*args: Any, **kwargs: Any) -> merge_review.Diff:
        return merge_review.Diff(1, ["a.txt"], "+a", "now")

    monkeypatch.setattr(merge_review, "light_diff", diff)
    card = {"head": "", "report_commit": "", "light": True}
    result = await Steps().merge(**card, digest="before")
    assert isinstance(result, Failed) and "diff 变了" in result.line
    assert isinstance(await Steps().merge(**card, digest="now"), Done)


# ---- 等构建 ----


async def test_repo_without_builds_does_not_wait_long():
    steps = Steps()
    assert isinstance(await steps.build(), Later)
    assert await steps.build(120) == Done()


async def test_build_replaced_by_a_newer_push_is_followed():
    """别人紧跟着合并，这次的构建被顶掉：等最新那次，它也包含这次合并。"""
    steps = Steps()
    newer = {"id": 2, "head_sha": "d" * 40, "status": "in_progress"}
    steps.github.pushes = [
        newer,
        {"id": 1, "head_sha": MERGED, "status": "completed", "conclusion": "cancelled"},
    ]
    assert isinstance(await steps.build(), Later)
    newer.update(status="completed", conclusion="success")
    assert await steps.build(20) == Done()


async def test_broken_build_is_mentioned_but_a_lost_machine_is_rerun():
    steps = Steps()
    build = {
        "id": 1,
        "name": "image",
        "head_sha": MERGED,
        "status": "completed",
        "conclusion": "failure",
        "html_url": "https://ci.example.com/1",
    }
    steps.github.pushes = [build]
    steps.github.jobs[1] = [{"id": 10, "name": "build", "conclusion": "failure", "steps": []}]
    steps.github.annotations[10] = ["The self-hosted runner lost communication with the server."]
    assert "正在重跑" in (await steps.build()).text
    assert steps.github.writes[-1][1] == "/repos/o/r/actions/runs/1/rerun-failed-jobs"
    result = await steps.build(20)  # 重跑过一次还是没过：写进原因，由发布那一步决定
    assert result == Done("", {"note": "主干构建没过：image（https://ci.example.com/1）"})


# ---- 发布 ----


async def test_a_replaced_release_is_followed():
    """同仓库的发布排队只留最新的：被顶掉时跟着顶掉它的那一次。"""
    steps = Steps()
    steps.github.start("promote.yml")
    steps.memo = {"run": 42, "wanted": MERGED}
    steps.github.finish(42, "cancelled")
    steps.github.start("promote.yml")
    result = await steps.track()
    assert isinstance(result, Later) and "顶掉了" in result.text and steps.memo["run"] == 43
    steps.github.finish(43)
    done = await steps.track(10)
    assert isinstance(done, Done) and done.detail["verified"]


async def test_release_of_an_older_version_is_sent_again():
    """发上去的还是上一个版本：等一会儿再发，几次都不对就交回，不说成已上线。"""
    steps = Steps()
    old = "e" * 40
    steps.github.older = {old}
    for _ in range(ship_steps.OLDER_MAX + 1):
        run = steps.github.start("promote.yml")
        steps.memo.update(run=run["id"], wanted=MERGED)
        steps.github.finish(run["id"], sha=old, tag="eeeeeeeeeeee-1")
        result = await steps.track(180)
    assert isinstance(result, Failed) and "不包含这次合并" in result.line


async def test_release_waits_for_a_human_step_for_a_long_time():
    steps = Steps()
    steps.github.start("promote.yml")
    steps.memo = {"run": 42, "wanted": MERGED, "run_at": T0.isoformat()}
    assert isinstance(await steps.track(3600), Later)
    late = await steps.track(3 * 3600)
    assert isinstance(late, Failed) and "3 小时" in late.line


async def test_registered_workflow_that_is_missing_says_so():
    steps = Steps()
    steps.github.workflows.clear()
    result = await ship_steps.dispatch(steps.person, RELEASE, {}, T0, sha=MERGED)
    assert isinstance(result, Failed) and "没有登记的发布流程 promote.yml" in result.line


async def test_accepted_dispatch_without_a_run_id_is_found_by_actor():
    steps = Steps()
    steps.github.silent = True
    memo: dict[str, Any] = {}
    for _ in range(3):
        result = await ship_steps.dispatch(steps.person, RELEASE, memo, T0, sha=MERGED)
        if "tried" in memo and len(steps.github.runs) == 1:
            steps.github.start("promote.yml", actor="alice-gh")  # 别人紧接着也发了一次
    assert isinstance(result, Later) and memo["run"] == 42
    assert len(steps.github.sent("/dispatches")) == 1


async def test_his_earlier_runs_are_not_taken_for_this_release():
    """他以前手动发过、之后又有很多推送触发的运行：照样触发新的一次，不拿旧的当结果。"""
    steps = Steps()
    old = steps.github.start("promote.yml")
    steps.github.finish(old["id"], "failure")
    for _ in range(60):
        steps.github.start("promote.yml", event="push")
    result = await steps.dispatch()
    assert isinstance(result, Later) and len(steps.github.sent("/dispatches")) == 1
    assert steps.memo["run"] == max(steps.github.runs)


async def test_lost_reply_is_found_under_any_of_his_accounts():
    """他存了两个账号的令牌，触发成功的是第二个、答复丢了：找得到那次运行，不重复触发。"""
    github = GitHub(one="one-gh", two="two-gh")
    github.readonly, github.lose_reply = {"one"}, True
    steps = Steps(github, "one", "two")
    assert await steps.dispatch() == Later(5)
    await steps.dispatch(5)
    assert steps.memo["run"] == 42 and len(github.runs) == 1


async def test_workflow_shared_by_environments_never_follows_another_one():
    """几个环境用同一个流程：别的环境的运行不当成这次的，不论是顶掉它的还是等重发时他自己发的。"""
    steps = Steps()
    await steps.dispatch(shared=True)
    steps.github.finish(42, "cancelled")
    steps.github.start("promote.yml", actor="alice-gh")
    result = await steps.track(shared=True)
    assert isinstance(result, Failed) and "被取消了" in result.line and steps.memo["run"] == 42

    steps = Steps()
    await steps.dispatch(shared=True)
    steps.github.fail(42, "Deploy", "The self-hosted runner lost communication with the server.")
    assert isinstance(await steps.track(shared=True), Later)
    steps.github.start("promote.yml")
    await steps.dispatch(60, shared=True)
    assert steps.memo["run"] == 44 and len(steps.github.sent("/dispatches")) == 2


# ---- 令牌 ----


async def test_a_refused_token_gives_way_to_the_next_one():
    github = GitHub(good="bob-gh")
    person = Person(github.client, ["stale", "good"])
    assert (await person.call("GET", "/user"))[1] == {"login": "bob-gh"}
    await person.call("GET", "/user")
    assert github.used == ["good", "good"] and person._values[0] == "good"


async def test_the_platform_token_only_reads():
    github = GitHub(reader="platform")
    person = Person(github.client, ["stale"], "reader")
    assert (await person.get("/repos/o/r"))["default_branch"] == "main"
    with pytest.raises(Refused):
        await person.call("PUT", "/repos/o/r/pulls/7/merge", {})


@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (403, {"x-ratelimit-remaining": "0"}, Unavailable),
        (403, {}, Refused),
        (429, {}, Unavailable),
        (502, {}, Unavailable),
        (404, {}, Refused),
    ],
)
async def test_limits_and_outages_are_not_mistaken_for_missing_access(
    status: int, headers: dict[str, str], error: type[Exception]
):
    transport = httpx.MockTransport(lambda _: httpx.Response(status, headers=headers, json={}))
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(error):
            await request(http, "tok", "GET", "/repos/o/r")
