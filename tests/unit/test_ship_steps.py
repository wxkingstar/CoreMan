"""合并、等构建、发布每一步的规则：和在 GitHub 页面上点合并一样，能自己等的自己等。"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from coreman.core.work_tasks import merge_review, ship, ship_steps
from coreman.core.work_tasks.github_person import Person, Refused, Unavailable, request
from coreman.core.work_tasks.ship_steps import Done, Failed, Later
from tests.fakes.github import HEAD, MERGED, TAG, GitHub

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
    assert await look() == waiting  # 只改了测试的新提交：重新算
    github.pr["mergeable"] = False
    assert await look() == ship_steps.CONFLICT
    github.pr["head"] = {"sha": "d" * 40}
    changed = {"files": [{"filename": "app/x.py", "status": "modified", "patch": "@@ -1 +1 @@"}]}
    github.compared[f"{HEAD}...{'d' * 40}"] = github.compared[f"main...{'d' * 40}"] = changed
    moved = await look()
    assert isinstance(moved, Failed) and moved.detail == {"needs_review": True}
    github.pr["draft"] = True
    assert "还是草稿" in (await look()).line
    github.pr["state"] = "closed"
    assert "已经关掉了" in (await look()).line


@pytest.mark.parametrize("listed", ["checks", "statuses", "workflows"])
async def test_a_failure_past_the_first_hundred_stops_the_merge(listed: str):
    """检查超过 100 项、点同意之后没过的排在后面：看得到，不合并。"""
    steps = Steps()
    github = steps.github
    github.pr["mergeable_state"] = "unstable"
    late = T0 + timedelta(minutes=5)
    rows = [_check(f"job-{n}", "success", late) for n in range(120)]
    rows[110] = _check("job-110", "failure", late)
    if listed == "checks":
        github.checks[HEAD] = rows
    elif listed == "statuses":
        github.statuses[HEAD] = [
            {"context": r["name"], "state": r["conclusion"], "updated_at": r["completed_at"]}
            for r in rows
        ]
    else:
        github.no_checks = True
        github.pushes = [{**row, "head_sha": HEAD} for row in rows]
    result = await steps.merge()
    assert isinstance(result, Failed) and "job-110" in result.line
    assert github.sent("/merge") == []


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


async def _killed(steps: Steps, *, received: bool = True, **card: Any) -> None:
    """落库之后去触发，没来得及再存库进程就被杀：`memo` 退回触发之前存的样子。"""
    card = {**RELEASE, **card}
    first = await ship_steps.dispatch(steps.person, card, steps.memo, steps.at, sha=MERGED)
    assert isinstance(first, Later) and first.seconds == 0 and steps.github.writes == []
    saved = copy.deepcopy(steps.memo)
    if received:
        await ship_steps.dispatch(steps.person, card, steps.memo, steps.at, sha=MERGED)
        assert len(steps.github.sent("/dispatches")) == 1
    steps.memo = saved


@pytest.mark.parametrize("shared", [True, False])
async def test_release_triggered_just_before_the_process_died_is_not_sent_again(shared: bool):
    """触发成功、还没存库就被杀：恢复后跟着那次，不再发一次，几个环境共用一个流程也一样。"""
    steps = Steps()
    await _killed(steps, shared=shared)
    result = await steps.dispatch(300, shared=shared)
    assert isinstance(result, Later) and steps.memo["run"] == 42
    assert len(steps.github.sent("/dispatches")) == 1


@pytest.mark.parametrize("shared", [True, False])
async def test_run_not_listed_yet_after_a_restart_is_waited_for(shared: bool):
    """恢复得很快，刚触发的运行还没列出来：等一会儿再看，不当成没触发。"""
    steps = Steps()
    await _killed(steps, shared=shared)
    hidden, steps.github.runs = steps.github.runs, {}
    assert await steps.dispatch(60, shared=shared) == Later(5)
    steps.github.runs = hidden
    await steps.dispatch(5, shared=shared)
    assert steps.memo["run"] == 42 and len(steps.github.sent("/dispatches")) == 1


async def test_release_that_never_reached_github_is_sent_after_looking():
    """存了「要触发」、还没触发就被杀：找了一会儿确实没有，才触发，只触发一次。"""
    steps = Steps()
    await _killed(steps, received=False, shared=True)
    assert await steps.dispatch(300, shared=True) == Later(5)
    assert steps.github.sent("/dispatches") == []
    await steps.dispatch(180, shared=True)
    assert steps.memo["run"] == 42 and len(steps.github.sent("/dispatches")) == 1


async def test_two_candidates_after_a_restart_are_left_to_a_person():
    """几个环境共用流程，断开的时候他自己也触发过：分不清哪次是平台发的，请人确认。"""
    steps = Steps()
    await _killed(steps, shared=True)
    steps.github.start("promote.yml")
    result = await steps.dispatch(300, shared=True)
    assert isinstance(result, Failed) and "结果不明" in result.line
    assert len(steps.github.sent("/dispatches")) == 1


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


# ---- 几个 PR 一起合并之前 ----


async def test_all_pull_requests_are_waited_for_together():
    """有一个合不了马上说，不等别的；都还在等的写明在等哪几个；令牌看不到的交给别的办法。"""
    github = GitHub(both="bob-gh")
    web = github.add("o/web", "d" * 40)
    person = Person(github.client, ["both"])
    both = [CARD, {**CARD, "pr_url": "https://github.com/o/web/pull/7"}]
    memo: dict[str, Any] = {}

    async def check(card: dict[str, Any], mine: dict[str, Any]) -> Any:
        return await ship_steps.merge(person, card, mine, T0, who="", agreed_at=T0, check=True)

    async def ready() -> Any:
        return await ship_steps.ready(both, memo, check)

    for one in (github, web):
        one.pr["mergeable_state"] = "blocked"
        one.checks[HEAD] = [_check("tests", None)]
    waiting = "等 PR 的检查跑完，过了就合并"
    assert await ready() == Later(20, f"r：{waiting}；web：{waiting}")
    web.pr["mergeable"] = None
    assert await ready() == Later(5, f"r：{waiting}")
    web.pr.update(mergeable=True, mergeable_state="dirty")
    result = await ready()
    assert isinstance(result, Failed) and result.line.startswith("web：PR 和主干有冲突")
    assert result.detail == {"repos": {"web": {"conflict": True}}}

    web.pr["mergeable_state"] = "clean"
    both[1] = {**CARD, "pr_url": "https://github.com/o/hidden/pull/7"}
    github.pr["mergeable_state"] = "clean"
    with pytest.raises(Refused):
        await ready()
    both.pop()
    assert await ready() == Done() and github.writes == []


# ---- 一起上线的改动 ----

ONLINE = "0" * 40


def _commit(sha: str, message: str, *parents: str) -> dict[str, Any]:
    return {
        "sha": sha,
        "commit": {"message": message},
        "author": {"login": "carol-gh"},
        "parents": [{"sha": parent} for parent in parents],
    }


def _live(
    github: GitHub, sha: str = ONLINE, workflow: str = "promote.yml", tag: str = "v1"
) -> None:
    run = github.start(workflow)
    github.finish(run["id"], sha=sha, tag=tag)


async def _going(github: GitHub, **card: Any) -> dict[str, Any]:
    reader = ship_steps._quiet(Person(github.client, ["tok-bob"]))
    return await ship_steps.going_live(reader, {**RELEASE, **card})


async def test_scope_is_what_was_merged_into_the_main_branch():
    """沿着主干往回走：PR 里自己的提交不算，直接推上去的单独列。"""
    github = GitHub()
    _live(github)
    commits = [
        _commit("a1", "wip (#99)", ONLINE),
        _commit("m1", "Merge pull request #5 from o/price\n\n改价格", ONLINE, "a1"),
        _commit("m2", "修库存 (#6)\n\n* 顺手改 (#98)", "m1"),
        _commit("m3", "直接推的", "m2"),
        _commit("m4", "Merge pull request #8 from o/cart", "m3", "b1"),
    ]
    github.compared[f"{ONLINE}...main"] = {"total_commits": 5, "commits": commits}
    found = await _going(github)
    listed = [(pr["number"], pr["title"], pr["merged_by"]) for pr in found["prs"]]
    assert listed == [
        (n, t, "carol-gh") for n, t in (("8", "o/cart"), ("6", "修库存"), ("5", "改价格"))
    ]
    assert found["prs"][0]["url"] == "https://github.com/o/r/pull/8"
    assert found["other_commits"] == ["m3"] and found["incomplete"] is False
    assert (found["online"], found["target"]) == ({"tag": "v1"}, {"tag": "main"})
    github.compared[f"{ONLINE}...main"]["total_commits"] = 300
    assert (await _going(github))["incomplete"] is True


async def test_scope_follows_the_version_that_will_be_released():
    """写了版本的比那个版本；没写的，后面的环境比前一个环境现在的版本。"""
    github = GitHub()
    _live(github, workflow="prod.yml")
    _live(github, sha="5" * 40, tag="v2")
    one = {"total_commits": 1, "commits": [_commit("m1", "改 (#5)", ONLINE)]}
    github.compared[f"{ONLINE}...{'5' * 40}"] = one
    github.compared[f"{ONLINE}...{'6' * 12}"] = {"status": "identical"}
    prod = {"env": "prod", "before": "sand"}
    found = await _going(github, **prod)
    assert [pr["number"] for pr in found["prs"]] == ["5"] and found["target"] == {"tag": "v2"}
    assert (await _going(github, **prod, tag=f"{'6' * 12}-9"))["same_as_online"] is True
    github.deployments = [d for d in github.deployments if d["environment"] == "prod"]
    assert (await _going(github, **prod))["online_unknown"] == "没查到 sand 的发布记录"
    github.deployments.clear()
    assert (await _going(github, **prod))["online_unknown"] == "没查到 prod 的发布记录"


async def test_scope_says_what_would_be_taken_down():
    """要发的版本里没有线上的某些改动：写出会撤下哪些。"""
    github = GitHub()
    _live(github)
    head = "5" * 40
    github.compared[f"{ONLINE}...{head}"] = {
        "status": "diverged",
        "total_commits": 1,
        "commits": [_commit("m1", "改 (#5)", "base")],
    }
    github.compared[f"{head}...{ONLINE}"] = {
        "status": "diverged",
        "total_commits": 2,
        "commits": [_commit("n1", "热修 (#4)", "base"), _commit("n2", "手改", "n1")],
    }
    found = await _going(github, tag=head)
    assert [pr["number"] for pr in found["prs"]] == ["5"]
    assert [pr["number"] for pr in found["rolled_back_prs"]] == ["4"]
    assert found["other_commits"] == ["n2"] and found["incomplete"] is False
    github.compared[f"{head}...{ONLINE}"]["total_commits"] = 300
    assert (await _going(github, tag=head))["incomplete"] is True


async def test_scope_counts_what_would_be_taken_down_when_no_pr_is_found():
    """要撤下的改动查不到 PR：写会撤下几个提交，不混进「另有没有 PR 的提交」。"""
    github = GitHub()
    _live(github)
    head = "5" * 40
    github.compared[f"{ONLINE}...{head}"] = {"status": "behind", "total_commits": 0, "commits": []}
    github.compared[f"{head}...{ONLINE}"] = {
        "status": "ahead",
        "total_commits": 2,
        "commits": [_commit("n1", "手改", "base"), _commit("n2", "再改", "n1")],
    }
    found = await _going(github, tag=head)
    assert found["rolled_back_prs"] == [] and found["other_commits"] == []
    plan = ship.plan_of(found)
    assert plan["rolled_back_commits"] == 2 and ship.rolls_back(plan)
    # 往前发的不算回滚。
    github.compared[f"{ONLINE}...{head}"] = {
        "status": "ahead",
        "total_commits": 1,
        "commits": [_commit("m1", "手改", "base")],
    }
    ahead = await _going(github, tag=head)
    assert ahead["other_commits"] == ["m1"] and not ship.rolls_back(ship.plan_of(ahead))


@pytest.mark.parametrize(
    ("sha", "tag", "asked", "same"),
    [
        (MERGED, TAG, TAG, True),
        # 只写提交，长短不限。
        (MERGED, TAG, MERGED[:7], True),
        (MERGED, TAG, MERGED, True),
        (MERGED, TAG, HEAD[:12], False),
        # 同一个提交构建了两次，是两个版本。
        (MERGED, TAG, f"{MERGED[:12]}-12", False),
        (MERGED, "v1.8.0", "v1.8.0", True),
        (MERGED, "v1.8.0", "v1.7.0", False),
        # 记录里只有提交的比提交；写的版本看不出提交的，说不准。
        (MERGED[:12], "", TAG, True),
        (MERGED[:12], "", f"{HEAD[:12]}-9", False),
        (MERGED, "", "v1.8.0", None),
        ("", "", TAG, None),
    ],
)
def test_whether_a_version_is_the_one_running(sha: str, tag: str, asked: str, same: bool | None):
    assert ship_steps.Record(sha, tag).matches(asked) is same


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
