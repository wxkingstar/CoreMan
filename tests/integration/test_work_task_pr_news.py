"""PR 上没人在等的动静（检查没过、冲突）直接交给做它的员工；发布的动静什么时候才叫牵头的员工。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.db.models import WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import github_hooks, pr_news, pr_state, ship, waits
from tests.fakes.github import page_of
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_github_hooks import (
    HEAD,
    MERGE_SHA,
    NEW_HEAD,
    PR,
    REPO,
    _event,
    _handed_to_staff,
    _run,
    _turns,
)
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_waits import (
    PR8,
    _call,
    _child,
    _lead,
    _runs_a_turn,
    _wait_ci,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)

MINUTE = timedelta(minutes=1)
BASE_HEAD = "e" * 40


def check(name: str = "unit", conclusion: str | None = "success", run: int = 1, **more) -> dict:
    return {
        "id": run,
        "name": name,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "html_url": f"https://github.com/{REPO}/actions/runs/{run}/job/{run}",
        **more,
    }


class Hub:
    """假的 GitHub：几个 PR 的当前提交、能不能合并、各提交上的检查，PR 上的评审和评论。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *numbers: int, repo: str = REPO) -> None:
        self.repo = repo
        self.prs: dict[int, dict[str, Any]] = {
            number: {
                "number": number,
                "head": {"sha": HEAD if number == 7 else NEW_HEAD},
                "base": {"ref": "main"},
                "state": "open",
                "mergeable": True,
                "mergeable_state": "clean",
            }
            for number in numbers or (7,)
        }
        self.checks: dict[str, list[dict[str, Any]]] = {}
        self.runs: list[dict[str, Any]] = []
        self.jobs: list[dict[str, Any]] = []
        self.statuses: list[dict[str, Any]] = []
        self.reviews: list[dict[str, Any]] = []
        self.inline: dict[int, list[dict[str, Any]]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {number: [] for number in self.prs}
        self.events: list[dict[str, Any]] = []
        self.annotations: dict[str, list[dict[str, Any]]] = {}
        monkeypatch.setattr(github_hooks, "_reasons", {})
        self.down = False
        # 令牌没有权限看的：接口路径的结尾。
        self.denied: tuple[str, ...] = ()
        self.asked: list[str] = []
        self.cfg = github_hooks.Config(
            token="t0ken", deploy={"*": {"prod": "ship", "test": "deploy test"}}
        )
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self._reply))
        monkeypatch.setattr(github_hooks, "config", lambda: self.cfg)

    def _reply(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(f"/repos/{self.repo}")
        self.asked.append(path)
        if self.down:
            return httpx.Response(503)
        if self.denied and path.endswith(self.denied):
            return httpx.Response(403)
        parts = path.strip("/").split("/")
        body: Any = None
        if path.endswith("/check-runs"):
            body = {"check_runs": page_of(self.checks.get(parts[1], []), request.url.params)}
        elif path.endswith("/annotations"):
            body = self.annotations.get(parts[1], [])
        elif path.endswith("/status"):
            rows = [] if parts[1] == BASE_HEAD else self.statuses
            body = {"statuses": page_of(rows, request.url.params)}
        elif path == "/actions/runs":
            rows = [] if request.url.params.get("head_sha") == BASE_HEAD else self.runs
            body = {"workflow_runs": page_of(rows, request.url.params)}
        elif parts[0] == "actions":
            body = {"jobs": page_of(self.jobs, request.url.params)}
        elif parts[0] == "branches":
            body = {"commit": {"sha": BASE_HEAD}}
        elif parts[0] == "compare":
            body = {"status": "ahead"}
        elif path.endswith("/reviews"):
            body = self.reviews
        elif parts[0] == "pulls" and parts[-1] == "comments":
            body = self.inline.get(int(parts[3]), [])
        elif parts[0] == "issues" and parts[-1] == "comments":
            body = self.comments.get(int(parts[1]))
        elif parts[0] == "issues" and parts[-1] == "events":
            body = self.events
        elif parts[0] == "pulls" and len(parts) == 2:
            body = self.prs.get(int(parts[1]))
        return httpx.Response(200, json=body) if body is not None else httpx.Response(404)

    def conflicts(self, number: int = 7) -> None:
        self.prs[number].update(mergeable=False, mergeable_state="dirty")


async def tick(s, hub: Hub | None = None, after: timedelta = 2 * MINUTE) -> int:
    cfg = hub.cfg if hub else github_hooks.config()
    count = await github_hooks.tick(s.db, utcnow() + after, cfg, hub.http if hub else None)
    await s.db.commit()
    await s.db.refresh(s.row)
    return count


async def maker(s, url: str = PR, title: str = "改页面") -> WorkTask:
    """派给员工的一件，产出是这个 PR；它这一轮已经结束。"""
    child = await _child(s, title)
    child.artifacts = [{"title": "PR", "url": url}]
    await rests(s, child)
    return child


async def rests(s, child: WorkTask) -> None:
    await _finish_runs(s.db, child)
    child.status, child.waiting_on = "in_progress", None
    await s.db.commit()


async def ci(s, conclusion: str = "failure", run: int = 1, number: int = 7, head: str = HEAD):
    payload = _run(run, "tests", "completed", conclusion, head)
    payload["workflow_run"]["pull_requests"] = [{"number": number}]
    return await _event(s.db, "workflow_run", payload)


async def notes(s, row: WorkTask) -> list[str]:
    return [turn.payload["work_note"] for turn in await _turns(s.db, row)]


async def history(s, row: WorkTask | None = None) -> list[str]:
    events = select(WorkTaskEvent.human_text).where(
        WorkTaskEvent.work_task_id == (row or s.row).id, WorkTaskEvent.kind == "github"
    )
    return [text or "" for text in await s.db.scalars(events.order_by(WorkTaskEvent.id))]


async def main_moves(s) -> None:
    push = {
        "ref": "refs/heads/main",
        "after": MERGE_SHA,
        "repository": {"full_name": REPO, "default_branch": "main"},
    }
    await _event(s.db, "push", push)


# ---- 没人等的检查没过 --------------------------------------------------------------------------


async def test_a_red_ci_nobody_waits_for_goes_to_the_one_who_made_the_pr(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", "failure", 5), check("lint", "success", 6)]
    await ci(s)
    assert await tick(s, hub) == 2
    (note,) = await notes(s, child)
    assert PR in note and "unit" in note and "/actions/runs/5/" in note and "lint" not in note
    assert await _turns(s.db, s.row) == []
    (said,) = await history(s)
    assert "检查没过（unit）" in said and child.code in said

    # 同一个提交又有别的检查跑完、重跑了还是没过：不再说。
    await _finish_runs(s.db, child)
    await ci(s, run=2)
    assert await tick(s, hub) == 0
    # 推了新提交又没过：再说一次。
    hub.prs[7]["head"] = {"sha": NEW_HEAD}
    hub.checks[NEW_HEAD] = [check("unit", "failure", 8)]
    await ci(s, run=3, head=NEW_HEAD)
    assert await tick(s, hub) == 2
    assert len(await notes(s, child)) == 1


def wrong(message: str, path: str = ".github", line: int = 1, level: str = "failure") -> dict:
    return {"annotation_level": level, "path": path, "start_line": line, "message": message}


async def test_what_the_failed_checks_complained_about_goes_along(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    other = {"html_url": f"https://github.com/{REPO}/runs/8"}
    hub.checks[HEAD] = [
        check("web", "failure", 5),
        check("unit", "failure", 6),
        check("lint", "success", 7),
        check("scan", "failure", 8, **other),
    ]
    hub.annotations = {
        "5": [
            wrong("Process completed with exit code 2."),
            wrong("Type 'a' is not\n  assignable", "web/src/a.ts", 21),
            wrong("Node.js 20 is deprecated", level="warning"),
        ],
        "6": [wrong("Process completed with exit code 1.")],
        "7": [wrong("not looked at")],
        "8": [wrong(f"finding {n} " + "x" * 300) for n in range(5)],
    }
    await ci(s)
    assert await tick(s, hub) == 2
    (note,) = await notes(s, child)
    assert "报错：web/src/a.ts:21 Type 'a' is not assignable" in note
    assert "exit code" not in note and "deprecated" not in note and "not looked at" not in note
    assert note.count("报错：") == 2 and "finding 0" in note and "（另有 2 条）" in note
    assert "x" * 250 not in note


@pytest.mark.parametrize("how", ["denied", "down"])
async def test_a_failure_is_told_without_what_it_complained_about(db_session, monkeypatch, how):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    if how == "denied":
        hub.denied = ("/annotations",)
    else:
        reply = hub._reply

        def flaky(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503) if "/annotations" in request.url.path else reply(request)

        hub.http = httpx.AsyncClient(transport=httpx.MockTransport(flaky))
    await ci(s)
    assert await tick(s, hub) == 2
    (note,) = await notes(s, child)
    assert "unit" in note and "报错" not in note


async def test_a_finished_check_is_read_once(monkeypatch):
    hub = Hub(monkeypatch)
    hub.annotations = {"5": [wrong("runner lost")]}
    failed = [("unit", check(run=5)["html_url"]), ("ext", "https://ci.example.com/1"), ("st", "")]
    for _ in range(2):
        found = await github_hooks.reasons(hub.http, "t0ken", REPO, failed)
        assert found == {failed[0][1]: "runner lost"}
    assert hub.asked == ["/check-runs/5/annotations"]


@pytest.mark.parametrize("listed", ["checks", "statuses", "workflows", "jobs"])
async def test_a_failure_past_the_first_hundred_is_seen(db_session, monkeypatch, listed: str):
    """一个提交上的检查超过 100 项、没过的排在后面：照样看得到，不当成都过了。"""
    s = await _lead(db_session, monkeypatch)
    hub = Hub(monkeypatch)
    rows = [check(f"job-{n}", "success", n + 1) for n in range(120)]
    rows[110] = check("job-110", "failure", 111)
    if listed == "checks":
        hub.checks[HEAD] = rows
    elif listed == "statuses":
        hub.statuses = [
            {"context": row["name"], "state": row["conclusion"], "target_url": "https://x"}
            for row in rows
        ]
    else:
        # 令牌没有 Checks 权限：按 Actions 的运行、运行里的 job 看。
        hub.denied = ("/check-runs",)
        hub.runs = [{**row, "id": n} for n, row in enumerate(rows)]
        if listed == "jobs":
            hub.runs, hub.jobs = [{"id": 1, "name": "tests", "status": "completed"}], rows
    state = await pr_state.read(s.db, PR, utcnow(), hub.cfg, hub.http)
    assert state is not None and [name for name, _ in state.failed] == ["job-110"]


async def test_another_job_failing_later_on_the_same_commit_is_told(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s)
    assert await tick(s, hub) == 2
    await _finish_runs(s.db, child)
    hub.checks[HEAD].append(check("e2e", "failure", 6))
    await ci(s, run=2)
    assert await tick(s, hub) == 2
    assert "e2e" in (await notes(s, child))[0]


async def test_all_green_or_still_running_wakes_nobody(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check()]
    await ci(s, "success")
    assert await tick(s, hub) == 0
    assert "ci_look" not in s.row.delivery
    # 还有一项在跑：等它跑完再说。
    hub.checks[HEAD] = [check("unit", "failure", 5), check("e2e", None, 6)]
    await _event(s.db, "workflow_run", _run(6, "e2e", "in_progress", None))
    await ci(s, run=5)
    assert await tick(s, hub) == 0 and await history(s) == []
    hub.checks[HEAD] = [check("unit", "failure", 5), check("e2e", "success", 6)]
    await ci(s, "success", run=6)
    assert await tick(s, hub) == 2
    assert len(await notes(s, child)) == 1


async def _all_passed(s, hub: Hub, child: WorkTask) -> None:
    """它自己用 wait_for_ci 等到了这个提交「全部通过」。"""
    hub.checks[HEAD] = [check("unit", "success", 5)]
    got = await github_hooks.wait_ci(s.db, child, s.staff.id, PR, [], utcnow(), hub.http)
    assert got["passed"]
    await s.db.commit()


async def test_red_after_it_had_heard_all_passed_is_told(db_session, monkeypatch):
    """草稿转成正式，同一个提交又跑了全量、没过：它知道的是「全部通过」，要告诉它。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    await _all_passed(s, hub, child)
    hub.checks[HEAD].append(check("e2e", "failure", 6))
    await ci(s, run=6)
    assert await tick(s, hub) == 2
    assert "e2e" in (await notes(s, child))[0]


async def test_the_same_check_failing_again_after_all_passed_is_told(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s, run=5)
    assert await tick(s, hub, MINUTE) == 2
    await rests(s, child)
    hub.checks[HEAD] = [check("unit", "success", 5)]
    later = utcnow() + 2 * MINUTE
    assert (await github_hooks.wait_ci(s.db, child, s.staff.id, PR, [], later, hub.http))["passed"]
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s, run=5)
    assert await tick(s, hub, 5 * MINUTE) == 2
    assert len(await notes(s, child)) == 1


async def test_giving_up_on_the_ci_is_not_knowing_how_it_ended(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", None, 5)]
    await _event(s.db, "workflow_run", _run(5, "tests", "in_progress", None))
    got = await github_hooks.wait_ci(s.db, child, s.staff.id, PR, [], utcnow(), hub.http)
    assert not got.get("done")
    await s.db.commit()
    await tick(s, hub, 95 * MINUTE)
    assert "没收到结果" in (await notes(s, child))[0]
    await rests(s, child)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s, run=5)
    await tick(s, hub, 100 * MINUTE)
    assert "检查没过" in (await notes(s, child))[0]


async def test_a_check_is_known_by_its_whole_name(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("test-e2e", "failure", 5)]
    await ci(s, run=5)
    assert await tick(s, hub) == 2
    await rests(s, child)
    hub.checks[HEAD] = [check("test-e2e", "success", 5), check("test", "failure", 6)]
    await ci(s, run=6)
    assert await tick(s, hub, 5 * MINUTE) == 2


@pytest.mark.parametrize("ends", ["result", "gives_up"])
async def test_what_it_waits_for_itself_is_not_said_twice_nor_lost(db_session, monkeypatch, ends):
    """要告诉它的话还没交，它自己又在等同一个 PR 的检查：结论交给它就不再说；它不等了照样说。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    ci_ = {"pr_url": PR, "repo": REPO, "number": 7, "head_sha": HEAD, "since": utcnow().isoformat()}
    child.status, child.waiting_on = "waiting", waits.shape({"ci": ci_})
    await pr_news.tell(
        s.db, s.row, PR, utcnow(), "没过", lead="没过", what="ci", head=HEAD, must=True
    )
    await s.db.commit()
    assert await tick(s, hub, MINUTE) == 0
    assert s.row.delivery["pr_news"]
    if ends == "gives_up":
        await rests(s, child)
        assert await tick(s, hub) == 1
    else:
        hub.checks[HEAD] = [check("unit", "failure", 5)]
        await ci(s, run=5)
        assert await tick(s, hub) == 1
        assert "CI 跑完了" in (await notes(s, child))[0]
        await _finish_runs(s.db, child)
        assert await tick(s, hub, 5 * MINUTE) == 0
    assert "pr_news" not in s.row.delivery


@pytest.mark.parametrize("token", [True, False])
async def test_a_check_run_again_counts_by_its_newest_run(db_session, monkeypatch, token):
    """同一个 workflow 在同一个提交上又触发了一次、过了：旧的那次没过不算。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    if not token:
        hub.cfg = github_hooks.Config()
    hub.checks[HEAD] = [check("unit", "failure", 5), check("unit", "success", 9)]
    await ci(s, run=5)
    await ci(s, "success", run=9)
    assert await tick(s, hub) == 0
    assert await notes(s, child) == [] and await history(s) == []
    if token:
        got = await github_hooks.wait_ci(s.db, child, s.staff.id, PR, [], utcnow(), hub.http)
        assert got["passed"]


async def test_another_workflow_with_the_same_job_name_does_not_cover_it(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("build", "failure", 5), check("build", "success", 9)]
    hub.runs = [
        {"id": 5, "name": "app", "workflow_id": 1, "event": "pull_request"},
        {"id": 9, "name": "docs", "workflow_id": 2, "event": "pull_request"},
    ]
    await ci(s, run=5)
    assert await tick(s, hub) == 2
    assert "build" in (await notes(s, child))[0]


@pytest.mark.parametrize("token", [True, False])
async def test_a_cancelled_run_that_was_replaced_is_no_failure(db_session, monkeypatch, token):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    if not token:
        hub.cfg = github_hooks.Config()
    hub.checks[HEAD] = [check("unit", "cancelled", 5), check("unit", "success", 6)]
    await ci(s, "cancelled", run=5)
    await ci(s, "success", run=6)
    assert await tick(s, hub) == 0
    assert await notes(s, child) == [] and await history(s) == []


async def test_a_cancelled_run_that_was_replaced_does_not_fail_the_wait(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    await ci(s, "cancelled", run=5)
    await ci(s, "success", run=6)
    assert await tick(s) == 1
    assert "全部通过" in (await notes(s, s.row))[0]


async def test_without_a_token_the_events_decide(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    child = await maker(s)
    await ci(s)
    assert await tick(s) == 2
    assert "tests" in (await notes(s, child))[0]


@pytest.mark.parametrize("gone", ["done", "cancelled", "nobody"])
async def test_the_lead_is_told_when_the_one_who_made_it_is_gone(db_session, monkeypatch, gone):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    if gone == "nobody":
        child.assignee_bot_id = None
    else:
        child.status = gone
    await s.db.commit()
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s)
    assert await tick(s, hub) == 2
    (note,) = await notes(s, s.row)
    assert "unit" in note and "派员工" in note
    assert await _turns(s.db, child) == []


async def test_an_employee_working_on_its_own_is_told_itself(db_session, monkeypatch):
    """没有牵头的员工，这件事就是它自己在做：叫它自己修，不是叫它派人。"""
    s = await _lead(db_session, monkeypatch)
    hub = Hub(monkeypatch)
    await _handed_to_staff(s.db, s.row, s.lead, [s.staff])
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s)
    assert await tick(s, hub) == 2
    (note,) = await notes(s, s.row)
    assert "你做的 PR" in note and "派员工" not in note


async def test_an_employee_waiting_for_an_approval_is_not_disturbed(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    ask = {"id": "q", "kind": "approve", "to_user_id": str(s.bob.id), "holds": True}
    child.status, child.ask = "waiting", ask
    child.waiting_on = {"kind": "human", "user_id": str(s.bob.id), "human_text": "等批准"}
    await s.db.commit()
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s)
    await tick(s, hub)
    await tick(s, hub, 5 * MINUTE)
    await s.db.refresh(child)
    assert child.ask == ask and s.row.delivery["pr_news"]
    assert await notes(s, child) == [] and await notes(s, s.row) == []


async def test_a_reviewer_quoting_the_pr_is_not_the_one_who_made_it(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    reviewer = await _child(s, "评审")
    reviewer.assignee_bot_id = s.lead.id
    reviewer.artifacts = [{"title": "PR", "url": PR}]
    await rests(s, reviewer)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s)
    assert await tick(s, hub) == 2
    assert len(await notes(s, child)) == 1 and await _turns(s.db, reviewer) == []


async def test_the_one_waiting_gets_it_and_nobody_else(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    child = await maker(s)
    await _wait_ci(s)
    await ci(s)
    assert await tick(s) == 1
    assert len(await notes(s, s.row)) == 1 and await notes(s, child) == []
    # 已经交给等它的人了：之后不再当成没人知道。
    await _runs_a_turn(s)
    await _finish_runs(s.db, s.row)
    await ci(s, run=1)
    assert await tick(s) == 0


async def test_told_after_the_running_turn_ends_and_not_twice(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await _child(s)
    child.artifacts = [{"title": "PR", "url": PR}]
    await s.db.commit()
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s)
    before = len(await _turns(s.db, child))
    assert await tick(s, hub) == 1  # 记下了，这一轮还在跑先不叫
    assert s.row.delivery["pr_news"] and len(await _turns(s.db, child)) == before
    assert await tick(s, hub) == 0
    await rests(s, child)
    assert await tick(s, hub) == 1
    assert len(await notes(s, child)) == 1 and "pr_news" not in s.row.delivery


async def test_it_is_dropped_when_the_turn_already_heard_it(db_session, monkeypatch):
    """它那一轮里自己用 wait_for_ci 拿到了同一个结论：结束后不再叫一次。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    root = s.row
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await pr_news.tell(s.db, root, PR, utcnow(), "没过", lead="没过", what="ci", head=HEAD)
    got = await github_hooks.wait_ci(s.db, child, s.staff.id, PR, [], utcnow(), hub.http)
    assert got["done"] and not got["passed"]
    await s.db.commit()
    assert await tick(s, hub) == 0
    assert await notes(s, child) == [] and "pr_news" not in root.delivery


@pytest.mark.parametrize("news", ["ci", "conflict"])
async def test_a_paused_task_only_records(db_session, monkeypatch, news):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause")
    await s.db.commit()
    waiting = dict(s.row.waiting_on)
    if news == "ci":
        hub.checks[HEAD] = [check("unit", "failure", 5)]
        await ci(s)
    else:
        hub.conflicts()
        await main_moves(s)
    for _ in range(3):
        await tick(s, hub)
    assert s.row.waiting_on == waiting
    assert await notes(s, child) == [] and await _turns(s.db, s.row) == []
    assert len(await history(s)) == 1
    await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume")
    await s.db.commit()
    await tick(s, hub)
    assert len(await notes(s, child)) == 1


async def test_nothing_is_said_while_the_platform_is_merging_it(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)

    async def busy(*args: Any, **more: Any) -> bool:
        return True

    monkeypatch.setattr(ship, "busy", busy)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s)
    assert await tick(s, hub) == 0
    assert await notes(s, child) == [] and await history(s) == []


async def test_an_unreadable_github_is_asked_again_later(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s)
    hub.down = True
    assert await tick(s, hub) == 0
    assert s.row.delivery["ci_look"] and await history(s) == []
    asked = len(hub.asked)
    assert await tick(s, hub) == 0 and len(hub.asked) == asked  # 还没到再读的时候
    hub.down = False
    assert await tick(s, hub, 4 * MINUTE) == 2
    assert len(await notes(s, child)) == 1


async def test_checks_that_also_fail_on_the_target_branch_do_not_count(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks = {HEAD: [check("e2e", "failure", 5)], BASE_HEAD: [check("e2e", "failure", 3)]}
    await ci(s)
    assert await tick(s, hub) == 0
    assert await notes(s, child) == []


async def test_a_failed_release_run_on_the_same_commit_does_not_count(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", "success", 5), check("release", "failure", 9)]
    hub.runs = [{"id": 5, "name": "tests"}, {"id": 9, "name": "ship"}]
    await ci(s, "success", run=5)
    assert await tick(s, hub) == 0
    assert await notes(s, child) == []


async def test_a_second_registered_pr_is_looked_after_too(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, first = Hub(monkeypatch, 7, 8), await maker(s)
    second = await maker(s, PR8, "改接口")
    opened = {"stage": "pr_open", "url": PR8}
    assert (await _call(s, "record_stage", **opened))["ok"]
    await _finish_runs(s.db, s.row)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s)
    assert await tick(s, hub) == 2
    assert len(await notes(s, first)) == 1 and await notes(s, second) == []


async def test_the_employee_that_opened_the_pr_is_known_by_its_record(db_session, monkeypatch):
    """自己记的「已开 PR」最准：只在说明里写着这个 PR 的不算。"""
    s = await _lead(db_session, monkeypatch)
    child = await _child(s)
    made = await _call(
        SimpleNamespace(**{**vars(s), "row": child, "lead": s.staff}),
        "record_stage",
        stage="pr_open",
        url=PR8,
    )
    assert made["ok"], made
    await s.db.refresh(s.row)
    found = await pr_news.maker(s.db, s.row, PR8)
    assert found is not None and found.code == child.code


# ---- 冲突 --------------------------------------------------------------------------------------


async def test_a_conflict_goes_to_the_one_who_made_the_pr(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.conflicts()
    await main_moves(s)
    assert await tick(s, hub) == 2
    (note,) = await notes(s, child)
    assert "冲突" in note and "目标分支合进来" in note
    assert await _turns(s.db, s.row) == []
    (said,) = await history(s)
    assert "冲突" in said and child.code in said
    await _finish_runs(s.db, child)
    await main_moves(s)
    assert await tick(s, hub) == 0  # 同一个提交只说一次


async def test_a_conflict_that_cannot_be_handed_over_goes_to_the_lead(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    s.staff.enabled = False
    await s.db.commit()
    hub.conflicts()
    await main_moves(s)
    assert await tick(s, hub) == 2
    assert await _turns(s.db, child) == []
    (note,) = await notes(s, s.row)
    assert "冲突" in note and "没能叫起来" in note


async def test_a_conflict_fixed_meanwhile_is_not_told(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await _child(s)
    child.artifacts = [{"title": "PR", "url": PR}]
    await s.db.commit()
    hub.conflicts()
    await main_moves(s)
    assert await tick(s, hub, timedelta()) == 1  # 它这一轮还在跑
    hub.prs[7].update(head={"sha": NEW_HEAD}, mergeable=True, mergeable_state="clean")
    pr = {"number": 7, "head": {"sha": NEW_HEAD}, "state": "open", "html_url": PR}
    await _event(s.db, "pull_request", {"action": "synchronize", "pull_request": pr})
    await rests(s, child)
    assert await tick(s, hub) == 0
    assert await notes(s, child) == [] and "pr_news" not in s.row.delivery


async def test_the_wait_of_the_one_who_made_it_is_kept(db_session, monkeypatch):
    """叫它去解冲突，不冲掉它约好的时间。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    at = (utcnow() + timedelta(hours=3)).isoformat()
    child.status, child.waiting_on = "waiting", waits.shape({"wake_at": at})
    await s.db.commit()
    hub.conflicts()
    await main_moves(s)
    assert await tick(s, hub) == 2
    assert waits.current(child)["wake_at"] == at


# ---- 发布的动静 --------------------------------------------------------------------------------


async def released(s, conclusion: str = "success", run: int = 41, name: str = "ship", **more):
    payload = _run(run, name, "completed", conclusion, MERGE_SHA)
    payload["workflow_run"].update(pull_requests=[], **more)
    return await _event(s.db, "workflow_run", payload)


async def _merged(s, stage: str = "merged", **waiting: Any) -> None:
    s.row.delivery = {**s.row.delivery, "stage": stage, "merge_sha": MERGE_SHA}
    if waiting:
        s.row.status, s.row.waiting_on = "waiting", waits.shape(waiting)
    await s.db.commit()


async def test_a_release_nobody_waits_for_is_only_recorded(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    await _merged(s, codes=[child.code], wake_on="all")
    await released(s)
    assert await tick(s, hub) == 0
    assert s.row.delivery["deployments"][-1]["conclusion"] == "success"
    assert await _turns(s.db, s.row) == []
    # 之后因为别的原因叫起来时带上。
    await main_moves(s)
    pr = {"number": 7, "merged": False, "state": "closed", "html_url": PR}
    await _event(s.db, "pull_request", {"action": "closed", "pull_request": pr})
    await tick(s, hub)
    (note,) = await notes(s, s.row)
    assert "prod 环境发布成功" in note and "被关掉了" in note
    assert "github_wake" not in s.row.delivery


async def test_a_quiet_release_goes_along_with_the_next_turn(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    await _merged(s, codes=[child.code], wake_on="all")
    await released(s)
    await tick(s, hub)
    from coreman.core.work_tasks import execute

    assert await execute.resume(s.db, s.row, s.bob, "标题也改一下")
    await s.db.commit()
    (note,) = await notes(s, s.row)
    assert "标题也改一下" in note and "prod 环境发布成功" in note
    assert "github_wake" not in s.row.delivery


@pytest.mark.parametrize("why", ["approved", "failed", "idle"])
async def test_a_release_somebody_waits_for_wakes_the_lead(db_session, monkeypatch, why):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    waiting = {} if why == "idle" else {"codes": [child.code], "wake_on": "all"}
    await _merged(s, "release_approved" if why == "approved" else "merged", **waiting)
    await released(s, "failure" if why == "failed" else "success")
    assert await tick(s, hub) == 1
    assert "prod 环境发布" in (await notes(s, s.row))[0]


async def test_a_cancelled_release_without_a_newer_one_wakes_the_lead(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = Hub(monkeypatch)
    await _merged(s, "release_approved")
    event = await released(s, "cancelled")
    assert await tick(s, hub, timedelta(seconds=5)) == 0
    assert event.processed_at is None and await history(s) == []
    assert await tick(s, hub, 2 * MINUTE) == 0  # 还没到约三分钟
    assert await tick(s, hub, 4 * MINUTE) == 1
    (note,) = await notes(s, s.row)
    assert "被取消" in note and "prod" in note
    assert s.row.delivery["deployments"][-1]["conclusion"] == "cancelled"


async def test_a_cancelled_release_followed_by_a_newer_one_is_ignored(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = Hub(monkeypatch)
    await _merged(s, "release_approved")
    event = await released(s, "cancelled")
    await tick(s, hub, timedelta(seconds=5))
    newer = _run(42, "ship", "in_progress", None, MERGE_SHA)
    newer["workflow_run"]["pull_requests"] = []
    await _event(s.db, "workflow_run", newer)
    assert await tick(s, hub, 4 * MINUTE) == 0
    await s.db.refresh(event)
    assert "newer" in event.outcome
    assert await _turns(s.db, s.row) == [] and "deployments" not in s.row.delivery


async def test_a_cancelled_release_replaced_by_a_rollback_wakes_the_lead(db_session, monkeypatch):
    """顶掉它的那一次发的是不带这次合并的旧版：改动没发上去，要告诉牵头的员工。"""
    s = await _lead(db_session, monkeypatch)
    hub = Hub(monkeypatch)
    await _merged(s, "release_approved")
    await released(s, "cancelled")
    back = _run(42, "ship", "in_progress", None, MERGE_SHA)
    back["workflow_run"].update(
        pull_requests=[], event="workflow_dispatch", display_title=f"ship {'a1' * 20}"
    )
    await _event(s.db, "workflow_run", back)

    async def contains(client: Any, token: Any, repo: str, base: str, head: str) -> bool:
        return head == MERGE_SHA

    monkeypatch.setattr(github_hooks, "_contains", contains)
    assert await tick(s, hub, 4 * MINUTE) == 1
    assert "没有发上去" in (await notes(s, s.row))[0]


async def test_a_cancelled_release_while_paused_is_only_recorded(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = Hub(monkeypatch)
    await _merged(s, "release_approved")
    await released(s, "cancelled")
    await tick(s, hub, timedelta(seconds=5))
    await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause")
    await s.db.commit()
    waiting = dict(s.row.waiting_on)
    await tick(s, hub, 4 * MINUTE)
    assert s.row.waiting_on == waiting and await _turns(s.db, s.row) == []
    assert s.row.delivery["deployments"][-1]["conclusion"] == "cancelled"


# ---- 事件丢了、一直修不好 ----------------------------------------


async def test_waiting_for_a_ci_whose_end_was_never_reported(db_session, monkeypatch):
    """它在等检查，「跑完」的事件却没送到：平台已经看到没过，过几分钟就告诉它，不等到超时。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    start = utcnow()
    hub.checks[HEAD] = [check("unit", None, 5)]
    got = await github_hooks.wait_ci(s.db, child, s.staff.id, PR, [], start, hub.http)
    assert not got.get("done"), got
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    state = await pr_state.read(s.db, PR, start, hub.cfg, hub.http)
    assert await pr_news.call_maker(s.db, s.row, state, start, must=True) == (child, True)
    await s.db.commit()
    await pr_news.deliver(s.db, start + 2 * MINUTE)
    assert await notes(s, child) == []  # 通常它自己等得到，先不重复说
    await pr_news.deliver(s.db, start + 6 * MINUTE)
    (note,) = await notes(s, child)
    assert "unit" in note and "pr_news" not in s.row.delivery


async def _red_again(s, hub: Hub, n: int) -> str:
    """又推了一个提交，还是没过。"""
    head = f"{n:040x}"
    hub.prs[7]["head"] = {"sha": head}
    hub.checks[head] = [check("unit", "failure", n)]
    pr = {"number": 7, "head": {"sha": head}, "state": "open", "html_url": PR}
    await _event(s.db, "pull_request", {"action": "synchronize", "pull_request": pr})
    await ci(s, run=n, head=head)
    return head


async def test_a_pr_that_keeps_failing_goes_to_the_lead(db_session, monkeypatch):
    """修了好几次还没过：不再一直叫它照样修，告诉牵头的员工换个办法，之后再重新数。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    for n in range(1, 6):
        await _red_again(s, hub, n)
        await tick(s, hub, 3 * n * MINUTE)
        assert len(await notes(s, child)) == 1 and await notes(s, s.row) == [], n
        await rests(s, child)
    await _red_again(s, hub, 6)
    await tick(s, hub, 18 * MINUTE)
    (note,) = await notes(s, s.row)
    assert await notes(s, child) == []
    assert "5 次" in note and child.code in note and "unit" in note
    await _finish_runs(s.db, s.row)
    await _red_again(s, hub, 7)
    await tick(s, hub, 21 * MINUTE)
    assert len(await notes(s, child)) == 1


async def test_an_employee_on_its_own_is_told_to_stop_and_think(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = Hub(monkeypatch)
    await _handed_to_staff(s.db, s.row, s.lead, [s.staff])
    s.row.goal_kind = "development"
    for n in range(1, 7):
        await rests(s, s.row)
        await _red_again(s, hub, n)
        await tick(s, hub, 3 * n * MINUTE)
        (note,) = await notes(s, s.row)
        assert ("report_stuck" in note) is (n == 6), note


async def test_failing_now_and_then_is_not_a_streak(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    for n in range(1, 8):
        await _red_again(s, hub, n)
        await tick(s, hub, n * 60 * MINUTE)
        assert len(await notes(s, child)) == 1, n
        await rests(s, child)
