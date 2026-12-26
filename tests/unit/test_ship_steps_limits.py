"""合并、发布一直等不到结果或令牌缺权限时：等多久、再试几次、什么时候写明原因交回。"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

import httpx
import pytest

from coreman.core.work_tasks import ship_steps
from coreman.core.work_tasks.github_person import Refused
from coreman.core.work_tasks.ship_steps import Done, Failed, Later
from tests.fakes.github import HEAD, MERGED, GitHub
from tests.unit.test_ship_steps import T0, Steps, _check

DENIED = 403, {"message": "Resource not accessible by personal access token"}
NOT_FOUND = 404, {"message": "Not Found"}
WAITING = Later(20, "等 PR 的检查跑完，过了就合并")


class Limited(GitHub):
    """按路径换掉答复的 GitHub：没权限、读不到、请求没送到、新的运行还没列出来。"""

    def __init__(self, **tokens: str) -> None:
        super().__init__(**tokens)
        # 路径里含这一段的改答这个；写 None 的请求没送到。
        self.replies: dict[str, tuple[int, Any] | None] = {}
        self.unlisted = False

    def _answer(self, request: httpx.Request, path: str, login: str) -> tuple[int, Any] | None:
        for part, reply in self.replies.items():
            if part in path:
                if reply is None:
                    raise httpx.ConnectError("down")
                return reply
        head = request.url.params.get("head_sha")
        if path.endswith("/actions/runs") and head:
            return 200, {"workflow_runs": [r for r in self.pushes if r["head_sha"] == head]}
        if self.unlisted and re.search(r"/actions/workflows/[^/]+/runs$", path):
            return 200, {"workflow_runs": []}
        return super()._answer(request, path, login)


def _steps() -> tuple[Steps, Limited]:
    github = Limited()
    return Steps(github), github


def _blocked() -> tuple[Steps, Limited]:
    steps, github = _steps()
    github.pr["mergeable_state"] = "blocked"
    return steps, github


# ---- 合并：GitHub 不让合 ----


async def test_blocked_without_a_failing_check_points_at_the_conversations():
    """检查都过了还不让合：多半是评审对话没解决，等一会儿就交回，不一直写着「等检查」。"""
    steps, github = _blocked()
    github.checks[HEAD] = [_check("verify", "success")]
    assert await steps.merge() == WAITING
    assert await steps.merge(59) == WAITING
    result = await steps.merge(1)
    assert isinstance(result, Failed) and "没解决的评审对话" in result.line
    assert "检查没过" not in result.line and github.writes == []


async def test_checks_that_start_again_restart_the_short_wait():
    """检查都过了又冒出一项在跑：等它跑完重新等一会儿，不拿之前安静过的时间算、一跑完就交回。"""
    steps, github = _blocked()
    github.checks[HEAD] = [_check("verify", "success")]
    assert await steps.merge() == WAITING
    github.checks[HEAD] = [_check("verify", "success"), _check("e2e", None)]
    assert await steps.merge(20) == WAITING
    github.checks[HEAD] = [_check("verify", "success"), _check("e2e", "success")]
    assert await steps.merge(600) == WAITING
    assert isinstance(await steps.merge(60), Failed)


async def test_required_check_that_never_finishes_is_handed_back():
    steps, github = _blocked()
    github.checks[HEAD] = [_check("lint", "success"), _check("e2e", None)]
    assert await steps.merge() == WAITING
    assert await steps.merge(89 * 60) == WAITING
    result = await steps.merge(60)
    assert isinstance(result, Failed) and result.line == "PR 的检查一直没跑完（e2e），没有合并"
    assert result.detail["checks"] == [{"name": "e2e", "url": "https://ci.example.com/e2e"}]
    assert github.writes == []


@pytest.mark.parametrize(
    "pr",
    [
        {"mergeable": None, "mergeable_state": "unknown"},
        {"mergeable": True, "mergeable_state": "unknown"},
        {"mergeable": None, "mergeable_state": "clean"},
    ],
    ids=["neither", "state-unknown", "mergeable-unknown"],
)
async def test_mergeability_that_github_never_works_out_is_handed_back(pr: dict[str, Any]):
    steps, github = _steps()
    github.pr.update(pr)
    assert await steps.merge() == Later(5)
    assert await steps.merge(300) == Later(5)
    result = await steps.merge(1)
    assert isinstance(result, Failed) and "一直算不出" in result.line and github.writes == []


async def test_mergeability_worked_out_once_is_timed_afresh():
    """中间算出来过的，下次又算不出来时重新计时。"""
    steps, github = _steps()
    github.pr.update(mergeable=None, mergeable_state="unknown")
    await steps.merge()
    github.pr.update(mergeable=True, mergeable_state="blocked")
    github.checks[HEAD] = [_check("verify", None)]
    assert await steps.merge(200) == WAITING
    github.pr.update(mergeable=None, mergeable_state="unknown")
    assert await steps.merge(200) == Later(5)


# ---- 合并：令牌没有 Checks 权限 ----


async def test_without_checks_access_the_actions_runs_are_read():
    """细粒度令牌没有 Checks 权限：改看这个提交的 Actions 运行，在跑的等，没过的写出名字。"""
    steps, github = _blocked()
    github.replies["/check-runs"] = DENIED
    run = {"name": "ci", "head_sha": HEAD, "status": "in_progress", "html_url": "https://ci/1"}
    # 别的提交没过的运行不算这个 PR 的。
    other = {"name": "old", "head_sha": "b" * 40, "status": "completed", "conclusion": "failure"}
    github.pushes = [other, run]
    assert await steps.merge() == WAITING
    assert await steps.merge(600) == WAITING
    run.update(status="completed", conclusion="failure")
    assert await steps.merge(20) == WAITING
    result = await steps.merge(60)
    assert isinstance(result, Failed) and "检查没过：ci。" in result.line
    assert result.detail["checks"] == [{"name": "ci", "url": "https://ci/1"}]


async def test_without_checks_access_a_run_failing_after_consent_stops_the_merge():
    """能合并，但点同意之后新跑的没过：从 Actions 运行里也看得出是之后跑完的，不合并。"""
    steps, github = _steps()
    github.pr["mergeable_state"] = "unstable"
    github.replies["/check-runs"] = DENIED
    after = (T0 + timedelta(minutes=1)).isoformat()
    run = {"name": "ci", "head_sha": HEAD, "status": "completed", "conclusion": "failure"}
    github.pushes = [{**run, "updated_at": after}]
    result = await steps.merge(120)
    assert isinstance(result, Failed) and "点同意之后新跑的检查没过：ci" in result.line
    assert github.writes == []


async def test_without_status_access_the_checks_still_count():
    """读不到外部 CI 报的提交状态：看得到的检查照样算数。"""
    steps, github = _blocked()
    github.replies[f"/commits/{HEAD}/status"] = DENIED
    github.checks[HEAD] = [_check("verify", "failure")]
    await steps.merge()
    result = await steps.merge(60)
    assert isinstance(result, Failed) and "检查没过：verify" in result.line


async def test_checks_that_cannot_be_read_at_all_are_waited_for_half_an_hour():
    """检查、运行都不给看：可能还在跑，等半小时；还不让合的交回，请人到页面上看。"""
    steps, github = _blocked()
    github.replies = {"/check-runs": DENIED, "/actions/runs": DENIED}
    assert await steps.merge() == WAITING
    assert await steps.merge(29 * 60) == WAITING
    result = await steps.merge(60)
    assert isinstance(result, Failed) and "看不出是哪项检查" in result.line
    assert github.writes == []


# ---- 合并：先同步主干 ----


async def test_conflict_found_while_updating_the_branch():
    """同步主干时才发现有冲突：交回去解决，不停在「正在同步」。别的拒绝不当成冲突，过会儿再看。"""
    steps, github = _steps()
    github.pr["mergeable_state"] = "behind"
    github.replies["/update-branch"] = 422, {"message": "merge conflict between base and head"}
    assert await steps.merge() == ship_steps.CONFLICT

    steps, github = _steps()
    github.pr["mergeable_state"] = "behind"
    moved = "expected head sha does not match current head ref."
    github.replies["/update-branch"] = 422, {"message": moved}
    assert isinstance(await steps.merge(), Later)


async def test_branch_that_keeps_falling_behind_is_handed_back():
    """主干提交太勤，每次同步完又落后：同步 5 次就交回，不无限触发检查。"""
    steps, github = _steps()
    github.pr["mergeable_state"] = "behind"
    for round_ in range(5):
        assert await steps.merge(60) == Later(10, "正在把主干同步进 PR，检查跑过就合并")
        github.pr["head"] = {"sha": f"{round_ + 1}" * 40}
    result = await steps.merge(60)
    assert isinstance(result, Failed) and "同步了 5 次还是落后" in result.line
    # 每次都按 PR 当时的提交同步。
    heads = [body["expected_head_sha"] for body in github.sent("/update-branch")]
    assert heads == [HEAD, *(f"{n}" * 40 for n in range(1, 5))] and github.sent("/merge") == []


# ---- 合并：撞上别人刚合并、仓库不允许 ----


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (405, "Base branch was modified. Review and try the merge again."),
        (405, "Pull Request is not mergeable"),
        (405, "Merge already in progress"),
        (409, "Head branch was modified. Review and try the merge again."),
    ],
    ids=["base-modified", "not-mergeable", "in-progress", "head-modified"],
)
async def test_merge_that_raced_with_another_is_tried_again(status: int, message: str):
    steps, github = _steps()
    github.merge_reply = status, {"message": message}
    assert await steps.merge() == Later(5)
    github.merge_reply = None
    result = await steps.merge(5)
    assert isinstance(result, Done) and result.detail["commit"] == MERGED
    assert len(github.sent("/merge")) == 2


async def test_merge_that_keeps_racing_is_handed_back():
    steps, github = _steps()
    github.merge_reply = 405, {"message": "Base branch was modified."}
    for _ in range(9):
        assert await steps.merge(5) == Later(5)
    result = await steps.merge(5)
    assert result == Failed("合并没成功：Base branch was modified.")
    assert len(github.sent("/merge")) == 10


async def test_repo_that_allows_no_merge_method_says_so():
    """三种合并方式依次被规则集拒绝：各试一次就交回。"""
    steps, github = _steps()
    github.merge_reply = 405, {"message": "This merge method is not allowed on this repository."}
    for _ in range(3):
        assert await steps.merge() == Later(0)
    result = await steps.merge()
    assert isinstance(result, Failed) and "仓库不允许" in result.line
    tried = [body["merge_method"] for body in github.sent("/merge")]
    assert tried == ["merge", "squash", "rebase"]


# ---- 触发发布 ----


@pytest.mark.parametrize("shared", [False, True], ids=["own-workflow", "shared-workflow"])
async def test_run_that_shows_up_late_is_followed_not_sent_again(shared: bool):
    """触发的答复丢了，运行过一会儿才列出来：这期间只找不重发，出现了就跟着它。
    几个环境共用一个流程的也一样。"""
    steps, github = _steps()
    github.lose_reply = github.unlisted = True
    assert await steps.dispatch(shared=shared) == Later(5)
    for _ in range(5):
        assert await steps.dispatch(30, shared=shared) == Later(5)
    assert len(github.sent("/dispatches")) == 1
    github.unlisted = False
    result = await steps.dispatch(20, shared=shared)
    assert isinstance(result, Later) and steps.memo["run"] == 42
    assert len(github.sent("/dispatches")) == 1 and len(github.runs) == 1


async def test_dispatch_that_never_gets_through_is_sent_five_times_at_most():
    """触发一直送不到：隔 3 分钟确认没有新的运行才再触发，5 次都不成就交回。"""
    steps, github = _steps()
    github.replies["/dispatches"] = None
    assert await steps.dispatch() == Later(5)
    for sent in range(1, 5):
        assert await steps.dispatch(179) == Later(5)
        assert len(github.sent("/dispatches")) == sent
        assert await steps.dispatch(1) == Later(5)
        assert len(github.sent("/dispatches")) == sent + 1
    result = await steps.dispatch(180)
    assert result == Failed("连不上 GitHub，sand 的发布没触发成功")
    assert len(github.sent("/dispatches")) == 5


async def test_accepted_dispatch_that_never_shows_a_run_is_not_repeated():
    """GitHub 说接下了却一直看不到运行：可能已经在发，不再触发，请人去看。"""
    steps, github = _steps()
    github.silent = github.unlisted = True
    assert await steps.dispatch() == Later(5)
    assert await steps.dispatch(119) == Later(5)
    result = await steps.dispatch(1)
    assert isinstance(result, Failed) and "一直看不到运行" in result.line
    assert len(github.sent("/dispatches")) == 1


async def test_refused_dispatch_says_why():
    """登记的输入写错了：写出 GitHub 说的原因、指明去改登记，不当成已经触发。"""
    steps, github = _steps()
    github.replies["/dispatches"] = 422, {"message": 'Unexpected inputs provided: ["tagg"]'}
    result = await steps.dispatch()
    assert isinstance(result, Failed) and "run" not in steps.memo
    assert 'sand 的发布没触发成功：Unexpected inputs provided: ["tagg"]' in result.line
    assert "检查这个仓库登记的发布流程和输入" in result.line
    assert len(github.sent("/dispatches")) == 1


@pytest.mark.parametrize(
    ("path", "reply"),
    [("/actions/workflows/", DENIED), ("/repos/o/r", NOT_FOUND)],
    ids=["workflow-denied", "repo-hidden"],
)
async def test_token_that_cannot_see_the_workflow_is_not_a_wrong_registration(
    path: str, reply: tuple[int, Any]
):
    """看不到流程是令牌没权限（或连仓库都看不到）：换令牌，不说成登记写错了。"""
    steps, github = _steps()
    github.replies[path] = reply
    with pytest.raises(Refused):
        await steps.dispatch()
    assert github.writes == []


# ---- 跟着发布跑 ----


def _running(steps: Steps, github: Limited) -> None:
    github.start("promote.yml")
    steps.memo = {"run": 42, "wanted": MERGED, "run_at": T0.isoformat()}


async def test_release_that_cannot_be_compared_is_not_sent_again():
    """发上去了，但比不出包不包含这次合并：写明核对不了，不当成旧版本再发一遍。"""
    steps, github = _steps()
    _running(steps, github)
    github.finish(42, sha="d" * 40, tag="dddddddddddd-3")
    github.replies["/compare/"] = NOT_FOUND
    result = await steps.track(60)
    assert isinstance(result, Done) and "核对不了包不包含这次合并" in result.line
    assert "dddddddddddd-3" in result.line and result.detail["verified"] is False


@pytest.mark.parametrize(
    ("path", "line"),
    [
        ("/annotations", "sand 发布没成功：deploy（Deploy）"),
        ("/actions/runs/42/jobs", "sand 发布没成功"),
    ],
    ids=["annotations", "jobs"],
)
async def test_failed_release_is_a_failure_even_when_the_reason_is_hidden(path: str, line: str):
    """令牌看不到批注、看不到步骤：照样说没发成，看得到多少写多少。"""
    steps, github = _steps()
    _running(steps, github)
    github.fail(42, "Deploy", "health check failed")
    github.replies[path] = DENIED
    result = await steps.track(60)
    assert isinstance(result, Failed) and result.line == line
    assert result.detail["url"] == github.runs[42]["html_url"]
