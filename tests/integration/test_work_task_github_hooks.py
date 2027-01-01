"""GitHub webhook 事件：CI 结果交回等它的任务、合并当场记阶段、GitHub 上批准合并、冲突、发布。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from coreman.core.db.models import (
    GithubWebhookEvent,
    InboundEvent,
    OutboxItem,
    Task,
    WorkTask,
    WorkTaskEvent,
    WorkTaskMessage,
)
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    agent_tools,
    delivery,
    execute,
    github_hooks,
    handover,
    merge_review,
    progress,
    service,
    sources,
)
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _finish_runs, _use

REPO = "acme/shop"
PR = f"https://github.com/{REPO}/pull/7"
HEAD = "a" * 40
NEW_HEAD = "b" * 40
MERGE_SHA = "c" * 40
_seq = iter(range(1, 10_000))


@pytest.fixture(autouse=True)
def _webhook_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github_hooks, "enabled", lambda: True)
    monkeypatch.setattr(github_hooks, "config", lambda: github_hooks.Config())

    async def none(*_: Any, **__: Any) -> list[str]:
        return []

    # PR 没有表结构改动：有的、没能核对的只能在卡上点同意（见 `merge_review.must_click`）。
    monkeypatch.setattr(merge_review, "migrations", none)


async def _event(db_session, event: str, payload: dict[str, Any]) -> GithubWebhookEvent:
    trimmed = github_hooks.trim(event, {"repository": {"full_name": "Acme/Shop"}, **payload})
    assert trimmed is not None
    # 接口每收一条各用一个事务；测试里几步共用一个，默认的 now() 会早到事务开始那一刻。
    row = GithubWebhookEvent(delivery_id=f"d-{next(_seq)}", received_at=utcnow(), **trimmed)
    db_session.add(row)
    await db_session.flush()
    return row


def _run(run_id: int, name: str, status: str, conclusion: str | None, head: str = HEAD) -> dict:
    return {
        "action": "completed" if status == "completed" else "requested",
        "workflow_run": {
            "id": run_id,
            "name": name,
            "status": status,
            "conclusion": conclusion,
            "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
            "head_sha": head,
            "pull_requests": [{"number": 7}],
        },
    }


async def _latest_turn(db_session, row: WorkTask) -> Task:
    return await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{row.code}").order_by(Task.id.desc())
    )


async def _pr_open(db_session, row, lead, turn) -> None:
    assert (
        await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": PR})
    )["ok"]
    # 需求方已在分支环境验收过：之后才能问合并。
    data = dict(row.delivery)
    data["history"] = [*data["history"], {"stage": "accepted"}]
    row.delivery = data
    await db_session.flush()


async def test_wait_for_ci_hands_back_failed_runs(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    listed = {t["name"] for t in agent_tools.definitions()}
    assert "wait_for_ci" not in listed
    assert "wait_for_ci" in {t["name"] for t in agent_tools.definitions(ci=True)}
    await _pr_open(db_session, row, lead, turn)
    # 先收到 PR 的新提交：等的就是这个提交的 CI。
    await _event(
        db_session,
        "pull_request",
        {"action": "synchronize", "pull_request": {"number": 7, "head": {"sha": HEAD}}},
    )
    await _event(db_session, "workflow_run", _run(1, "tests", "queued", None))
    await _event(db_session, "workflow_run", _run(2, "lint", "queued", None))
    bad = await _use(db_session, row, lead, turn, "wait_for_ci", {"pr_url": "nope"})
    assert bad["error"] == "invalid_arguments"
    waited = await _use(db_session, row, lead, turn, "wait_for_ci", {"pr_url": PR})
    assert waited["ok"] and not waited.get("done"), waited
    assert row.status == "waiting" and row.waiting_on["kind"] == "ci"
    assert row.waiting_on["ci"]["head_sha"] == HEAD
    await _finish_runs(db_session, row)
    await db_session.commit()

    later = utcnow() + timedelta(minutes=2)
    # 只跑完一个：接着等。
    await _event(db_session, "workflow_run", _run(1, "tests", "completed", "failure"))
    assert await github_hooks.tick(db_session, later, github_hooks.Config()) == 0
    assert row.waiting_on["kind"] == "ci"
    # 旧提交的结果不算。
    await _event(db_session, "workflow_run", _run(9, "tests", "completed", "success", NEW_HEAD))
    await _event(db_session, "workflow_run", _run(2, "lint", "completed", "success"))
    assert await github_hooks.tick(db_session, later, github_hooks.Config()) == 1
    await db_session.commit()
    woke = await _latest_turn(db_session, row)
    assert woke.payload["work_trigger"] == "ci"
    note = woke.payload["work_note"]
    assert "没通过" in note and "tests" in note and "actions/runs/1" in note
    assert "lint" not in note


async def test_ci_from_check_runs_when_a_token_is_set(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    seen: list[str] = []
    finished = {"e2e": False}
    monkeypatch.setattr(github_hooks, "_reasons", {})

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": HEAD}, "state": "open"})
        if request.url.path == f"/repos/{REPO}/check-runs/5/annotations":
            lost = "The self-hosted runner lost communication with the server."
            return httpx.Response(200, json=[{"annotation_level": "failure", "message": lost}])
        assert request.url.path == f"/repos/{REPO}/commits/{HEAD}/check-runs"
        e2e = {"name": "e2e", "status": "in_progress", "conclusion": None}
        if finished["e2e"]:
            e2e = {
                "name": "e2e",
                "status": "completed",
                "conclusion": "timed_out",
                "html_url": "https://github.com/acme/shop/runs/5",
            }
        return httpx.Response(
            200,
            json={
                "check_runs": [
                    {"name": "unit (3.12)", "status": "completed", "conclusion": "success"},
                    e2e,
                ]
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = github_hooks.Config(token="t0ken")
    monkeypatch.setattr(github_hooks, "config", lambda: cfg)
    waited = await github_hooks.wait_ci(db_session, row, lead.id, PR, [], utcnow(), http)
    assert waited["ok"] and not waited.get("done")
    assert row.waiting_on["ci"]["head_sha"] == HEAD
    await _finish_runs(db_session, row)
    checked = sum("check-runs" in p for p in seen)
    # 没有新的「跑完」事件不去查。
    assert await github_hooks.tick(db_session, utcnow(), cfg, http) == 0
    assert sum("check-runs" in p for p in seen) == checked
    finished["e2e"] = True
    await _event(
        db_session,
        "check_suite",
        {
            "action": "completed",
            "check_suite": {
                "id": 3,
                "status": "completed",
                "conclusion": "failure",
                "head_sha": HEAD,
                "app": {"slug": "ci-app", "name": "CI"},
                "pull_requests": [{"number": 7}],
            },
        },
    )
    assert await github_hooks.tick(db_session, utcnow(), cfg, http) == 1
    note = (await _latest_turn(db_session, row)).payload["work_note"]
    assert "e2e" in note and "runs/5" in note and "unit" not in note
    assert "报错：The self-hosted runner lost communication" in note and "不要改代码" in note


async def test_ci_from_actions_jobs_when_check_runs_are_refused(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """细粒度令牌没有 Checks 权限：check-runs 被拒时用 Actions 接口查 job，发布 workflow 不算。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    lint = {"status": "in_progress", "conclusion": None}
    monkeypatch.setattr(github_hooks, "_reasons", {})

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": HEAD}, "state": "open"})
        if path.endswith(("/check-runs", "/runs/12/jobs", "/annotations")):
            return httpx.Response(403, headers={"X-Accepted-GitHub-Permissions": "checks=read"})
        if path == f"/repos/{REPO}/actions/runs":
            assert request.url.params["head_sha"] == HEAD
            runs = [
                {"id": 11, "name": "tests", "status": "completed", "conclusion": "failure"},
                {"id": 12, "name": "lint", **lint, "html_url": "https://x/runs/12"},
                {"id": 13, "name": "Deploy test", "status": "queued", "conclusion": None},
            ]
            return httpx.Response(200, json={"workflow_runs": runs})
        assert path == f"/repos/{REPO}/actions/runs/11/jobs"
        jobs = [
            {"name": "unit", "status": "completed", "conclusion": "success"},
            {
                "name": "e2e",
                "status": "completed",
                "conclusion": "failure",
                "html_url": "https://github.com/acme/shop/actions/runs/11/job/5",
            },
        ]
        return httpx.Response(200, json={"jobs": jobs})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = github_hooks.Config(token="t0ken", deploy={"*": {"test": "deploy test"}})
    monkeypatch.setattr(github_hooks, "config", lambda: cfg)
    waited = await github_hooks.wait_ci(db_session, row, lead.id, PR, [], utcnow(), http)
    assert waited["ok"] and not waited.get("done")
    await _finish_runs(db_session, row)
    # lint 还没跑完：接着等。
    await _event(db_session, "workflow_run", _run(11, "tests", "completed", "failure"))
    assert await github_hooks.tick(db_session, utcnow(), cfg, http) == 0
    assert row.waiting_on["kind"] == "ci"
    lint.update(status="completed", conclusion="success")
    await _event(db_session, "workflow_run", _run(12, "lint", "completed", "success"))
    assert await github_hooks.tick(db_session, utcnow(), cfg, http) == 1
    note = (await _latest_turn(db_session, row)).payload["work_note"]
    assert "没通过" in note and "e2e" in note and "job/5" in note
    assert "unit" not in note and "lint" not in note


async def test_api_refusal_log_names_the_missing_permission():
    """令牌缺权限被拒时，日志里要看得出是哪个接口、缺哪一项权限。"""
    from structlog.testing import capture_logs

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, headers={"X-Accepted-GitHub-Permissions": "checks=read"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with capture_logs() as logs:
            path = "/repos/company/demo/commits/abc/check-runs?per_page=100"
            assert await github_hooks._get(http, "token", path) is None
    (line,) = [log for log in logs if log["event"] == "github_hooks_api_failed"]
    assert (line["status"], line["path"], line["needs"]) == (
        403,
        "/repos/company/demo/commits/abc/check-runs",
        "checks=read",
    )


async def test_ci_wait_times_out(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    assert (await _use(db_session, row, lead, turn, "wait_for_ci", {"pr_url": PR}))["ok"]
    await _finish_runs(db_session, row)
    assert await github_hooks.tick(db_session, utcnow(), github_hooks.Config()) == 0
    later = utcnow() + github_hooks.CI_TIMEOUT + timedelta(minutes=1)
    assert await github_hooks.tick(db_session, later, github_hooks.Config()) == 1
    note = (await _latest_turn(db_session, row)).payload["work_note"]
    assert "gh pr checks" in note


async def test_merge_event_records_the_stage_and_wakes_the_lead(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    # 认不出的 PR 忽略。
    other = await _event(
        db_session,
        "pull_request",
        {"action": "closed", "pull_request": {"number": 8, "merged": True, "state": "closed"}},
    )
    merged = await _event(
        db_session,
        "pull_request",
        {
            "action": "closed",
            "pull_request": {
                "number": 7,
                "merged": True,
                "state": "closed",
                "html_url": PR,
                "merge_commit_sha": MERGE_SHA,
                "head": {"sha": HEAD},
            },
        },
    )
    assert await github_hooks.tick(db_session, utcnow(), github_hooks.Config()) == 1
    await db_session.commit()
    assert other.outcome == "ignored: no task" and merged.outcome.startswith("closed: 1")
    assert row.delivery["stage"] == "merged" and row.delivery["merge_sha"] == MERGE_SHA
    assert "github_wake" not in row.delivery
    woke = await _latest_turn(db_session, row)
    assert woke.payload["work_trigger"] == "github" and "已经合并" in woke.payload["work_note"]


async def test_lead_wake_waits_for_the_running_turn(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _event(
        db_session,
        "pull_request",
        {"action": "closed", "pull_request": {"number": 7, "merged": False, "state": "closed"}},
    )
    # 这件事还有一轮在排队：先不叫，记着。
    assert await github_hooks.tick(db_session, utcnow(), github_hooks.Config()) == 0
    assert delivery.closed(row) == {"acme/shop#7"} and row.delivery["github_wake"]
    await _finish_runs(db_session, row)
    assert await github_hooks.tick(db_session, utcnow(), github_hooks.Config()) == 1
    assert "github_wake" not in row.delivery


async def test_head_sha_is_stored_on_synchronize(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _event(
        db_session,
        "pull_request",
        {"action": "synchronize", "pull_request": {"number": 7, "head": {"sha": NEW_HEAD}}},
    )
    await github_hooks.tick(db_session, utcnow(), github_hooks.Config())
    assert row.delivery["head_sha"] == NEW_HEAD
    events = list(
        await db_session.scalars(
            select(WorkTaskEvent).where(
                WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "github"
            )
        )
    )
    assert events and NEW_HEAD[:7] in events[-1].human_text


async def _ask_merge(db_session, row, lead, turn, bob) -> WorkTask:
    asked = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {
            "question": "同意合并这个 PR 吗？",
            "context": "看 PR 和分支测试环境",
            "to_user_id": str(bob.id),
            "pr_url": PR,
            "preview_url": "https://r-1.dev.example.com",
            "report_url": "https://files.example.com/review-7.html",
            "report_commit": HEAD,
            "touches_money": False,
        },
    )
    assert asked.get("code"), asked
    assert (await _use(db_session, row, lead, turn, "wait_for", {}))["ok"]
    await _finish_runs(db_session, row)
    return await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))


@pytest.mark.parametrize("via", ["review", "comment"])
async def test_tech_owner_approves_on_github(db_session, monkeypatch: pytest.MonkeyPatch, via: str):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    question = await _ask_merge(db_session, row, lead, turn, bob)
    alice.github_login, bob.github_login = "alice-gh", "Bob-GH"
    await db_session.flush()

    async def send(login: str, commit: str = HEAD) -> GithubWebhookEvent:
        if via == "review":
            return await _event(
                db_session,
                "pull_request_review",
                {
                    "action": "submitted",
                    "pull_request": {"number": 7, "html_url": PR},
                    "review": {"state": "APPROVED", "commit_id": commit, "user": {"login": login}},
                },
            )
        return await _event(
            db_session,
            "issue_comment",
            {
                "action": "created",
                "issue": {"number": 7, "pull_request": {"html_url": PR}},
                "comment": {"body": " /merge ", "user": {"login": login}},
            },
        )

    # 不是技术负责人、也不是被问的人：不算。
    first = await send("alice-gh")
    await github_hooks.tick(db_session, utcnow(), github_hooks.Config())
    assert first.outcome == "approved: 0 card(s)" and question.status != "done"
    if via == "review":
        # 批准的不是合并卡上的提交：不算。
        stale = await send("bob-gh", NEW_HEAD)
        await github_hooks.tick(db_session, utcnow(), github_hooks.Config())
        assert stale.outcome == "approved: 0 card(s)" and question.status != "done"
    ok = await send("bob-gh")
    await github_hooks.tick(db_session, utcnow(), github_hooks.Config())
    await db_session.commit()
    assert ok.outcome == "approved: 1 card(s)"
    assert question.status == "done"
    assert await merge_review.approval(db_session, row, str(bob.id), PR) is not None
    answer = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == question.id, WorkTaskEvent.kind == "answer"
        )
    )
    assert answer.agent_detail["channel"] == "github"
    # 问题有了答复，平台照常交回牵头的调度员。
    assert (await _latest_turn(db_session, row)).payload["work_trigger"] == "resume"


async def test_default_branch_push_flags_conflicts(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    states = iter([{"mergeable": None}, {"mergeable": False, "mergeable_state": "dirty"}])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/repos/{REPO}/pulls/7"
        pr = {"state": "open", "head": {"sha": HEAD}, **next(states)}
        return httpx.Response(200, json=pr)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    push = {
        "ref": "refs/heads/main",
        "after": MERGE_SHA,
        "repository": {"full_name": REPO, "default_branch": "main"},
    }
    # 没有令牌查不了能否合并。
    await _event(db_session, "push", push)
    await github_hooks.tick(db_session, utcnow(), github_hooks.Config(), http)
    assert "mergeable_check" not in row.delivery
    cfg = github_hooks.Config(token="t0ken")
    await _event(db_session, "push", push)
    # GitHub 还没算出来：下一轮再查。
    assert await github_hooks.tick(db_session, utcnow(), cfg, http) == 0
    assert row.delivery["mergeable_check"]["base"] == MERGE_SHA
    later = utcnow() + github_hooks.RECHECK
    assert await github_hooks.tick(db_session, later, cfg, http) == 2
    assert row.delivery["conflict_heads"] == {"acme/shop#7": HEAD}
    note = (await _latest_turn(db_session, row)).payload["work_note"]
    assert "冲突" in note and PR in note


def _conflicting(head: str) -> dict[str, Any]:
    return {"head": {"sha": head}, "mergeable": False, "mergeable_state": "dirty"}


async def _main_moves(db_session, row: WorkTask, pr: dict[str, Any]) -> tuple[int, int]:
    """默认分支来一个新提交，这时在跟的 PR 是 `pr` 这样。返回一共记了几条冲突、叫醒过几次。"""

    def handler(request: httpx.Request) -> httpx.Response:
        _, number = github_hooks.parse_pr(row.delivery["pr_url"])
        assert request.url.path == f"/repos/{REPO}/pulls/{number}"
        return httpx.Response(200, json={"state": "open", **pr})

    push = {
        "ref": "refs/heads/main",
        "after": f"{next(_seq):040x}",
        "repository": {"full_name": REPO, "default_branch": "main"},
    }
    await _event(db_session, "push", push)
    cfg = github_hooks.Config(token="t0ken")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await github_hooks.tick(db_session, utcnow(), cfg, http, BASE)
    assert "mergeable_check" not in row.delivery
    await _finish_runs(db_session, row)
    recorded = select(func.count()).where(
        WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.human_text.contains("冲突")
    )
    woken = select(func.count()).where(
        Task.session_key == f"work:{row.code}", Task.payload["work_trigger"].astext == "github"
    )
    return await db_session.scalar(recorded), await db_session.scalar(woken)


async def test_a_conflict_is_told_once_per_commit(db_session, monkeypatch: pytest.MonkeyPatch):
    """默认分支一直往前走：同一个提交的冲突只记一条、只叫醒一次。推了新提交还是冲突的、
    解决过又冲突了的，再说一次。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    # 没有冲突了，只是还缺评审或检查。
    resolved = {"head": {"sha": NEW_HEAD}, "mergeable": True, "mergeable_state": "blocked"}
    for pr, told in [
        (_conflicting(HEAD), 1),
        (_conflicting(HEAD), 1),
        (_conflicting(HEAD), 1),
        (_conflicting(NEW_HEAD), 2),
        (_conflicting(NEW_HEAD), 2),
        (resolved, 2),
        (_conflicting(NEW_HEAD), 3),
        (_conflicting(NEW_HEAD), 3),
    ]:
        assert await _main_moves(db_session, row, pr) == (told, told)


async def test_another_pr_with_the_same_commit_is_told_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """换了 PR 跟按新的算，同一个分支重新开的（提交一样）也是；换回说过的那个不重复说。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    for number, told in [(7, 1), (8, 2), (7, 2)]:
        opened = {"stage": "pr_open", "url": f"https://github.com/{REPO}/pull/{number}"}
        assert (await _use(db_session, row, lead, turn, "record_stage", opened))["ok"]
        await _finish_runs(db_session, row)
        for _ in range(2):
            assert await _main_moves(db_session, row, _conflicting(HEAD)) == (told, told)


async def test_conflicts_told_before_heads_were_kept(db_session, monkeypatch: pytest.MonkeyPatch):
    """以前记的是默认分支的提交，看不出说过的是 PR 的哪个提交：再说一次，之后不重复。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    row.delivery = {**row.delivery, "conflict_base": MERGE_SHA}
    await _finish_runs(db_session, row)
    for _ in range(3):
        assert await _main_moves(db_session, row, _conflicting(HEAD)) == (1, 1)


async def test_deploy_workflow_records_the_result(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    row.delivery = {**row.delivery, "stage": "merged", "merge_sha": MERGE_SHA}
    await _finish_runs(db_session, row)
    cfg = github_hooks.Config(deploy={"*": {"test": "Deploy test*"}, "acme/shop": {"prod": "ship"}})
    assert github_hooks.deploy_env(REPO, "ship", cfg.deploy) == "prod"
    assert github_hooks.deploy_env(REPO, "deploy test", cfg.deploy) is None
    assert github_hooks.deploy_env("acme/other", "deploy test env", cfg.deploy) == "test"
    run = _run(41, "ship", "completed", "failure", MERGE_SHA)
    run["workflow_run"]["pull_requests"] = []
    await _event(db_session, "workflow_run", run)
    assert await github_hooks.tick(db_session, utcnow(), cfg) == 1
    deployed = row.delivery["deployments"][-1]
    assert deployed["env"] == "prod" and deployed["conclusion"] == "failure"
    assert deployed["url"].endswith("/actions/runs/41")
    assert deployed["repo"] == REPO.lower() and deployed["merge_sha"] == MERGE_SHA
    note = (await _latest_turn(db_session, row)).payload["work_note"]
    assert "prod 环境发布没成功" in note

    # 手动触发的发布：head_sha 只是触发时默认分支的最新提交，不是发上去的版本（T-424）。
    manual = _run(42, "ship", "completed", "success", MERGE_SHA)
    manual["workflow_run"].update(event="workflow_dispatch", display_title="ship")
    await _finish_runs(db_session, row)
    await _event(db_session, "workflow_run", manual)
    assert await github_hooks.tick(db_session, utcnow(), cfg) == 1
    deployed = row.delivery["deployments"][-1]
    assert deployed["conclusion"] == "success" and deployed["sha"] == ""
    assert deployed["merge_sha"] == ""
    assert "看不出发的是哪个版本" in (await _latest_turn(db_session, row)).payload["work_note"]


def _told(conclusion: str, *, sure: bool = False, **more: Any) -> dict[str, Any]:
    """已经告诉过的一次发布；`sure`：看得出发的版本包含这次合并。"""
    merged = MERGE_SHA if sure else ""
    entry = {"env": "prod", "repo": REPO, "conclusion": conclusion, "merge_sha": merged}
    return {**entry, "for": MERGE_SHA, **more}


OK, UNSURE = _told("success", sure=True), _told("success")
FAILED = _told("failure")


@pytest.mark.parametrize(
    ("said", "ok", "sure", "told"),
    [
        ([], True, False, True),
        ([UNSURE], True, False, False),
        ([UNSURE], True, True, True),
        ([OK], True, True, False),
        ([OK], False, True, False),
        ([UNSURE], False, False, False),
        ([], False, False, True),
        ([FAILED], False, True, False),
        ([FAILED], True, False, True),
        # 别的环境、别的仓库、上一次合并的发布不算说过。
        ([{**OK, "env": "sand"}], True, False, True),
        ([{**OK, "repo": "acme/other"}], True, False, True),
        ([_told("success", **{"for": "e" * 40})], True, False, True),
    ],
)
def test_releases_of_the_same_merge_are_told_once(said, ok: bool, sure: bool, told: bool):
    """之后别人的每次发布也包含这次合并：确认发到了就不再说；看不出版本的，成功、没成功各说一次。"""
    root = WorkTask(delivery={"stage": "release_approved", "deployments": said})
    for manual in (False, True):
        assert (
            github_hooks._news(root, REPO, "prod", MERGE_SHA, ok=ok, sure=sure, manual=manual)
            is told
        )


@pytest.mark.parametrize(
    ("env", "ok", "sure", "manual", "told"),
    [
        ("test", True, False, True, False),
        ("preview-1", False, False, True, False),
        ("test", True, True, True, True),
        ("test", True, False, False, True),
        ("prod", False, True, True, False),
        ("prod", False, False, False, True),
        ("prod", True, False, True, True),
    ],
)
def test_manual_runs_of_other_people_are_not_told(
    env: str, ok: bool, sure: bool, manual: bool, told: bool
):
    """没有批准发布时，手动发到测试环境看不出版本的、手动发没成功的，是别人在发自己的。"""
    root = WorkTask(delivery={"stage": "merged"})
    assert github_hooks._news(root, REPO, env, MERGE_SHA, ok=ok, sure=sure, manual=manual) is told


async def test_later_releases_do_not_wake_the_lead_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    row.delivery = {**row.delivery, "stage": "merged", "merge_sha": MERGE_SHA}
    await _finish_runs(db_session, row)
    cfg = github_hooks.Config(deploy={"*": {"prod": "ship", "test": "trial"}})

    async def finished(run_id: int, name: str, conclusion: str) -> str:
        """手动触发的一次发布跑完了；返回平台怎么处理的。"""
        run = _run(run_id, name, "completed", conclusion, MERGE_SHA)
        run["workflow_run"].update(event="workflow_dispatch", display_title=name)
        event = await _event(db_session, "workflow_run", run)
        await github_hooks.tick(db_session, utcnow(), cfg)
        return event.outcome

    quiet = [(1, "ship", "cancelled"), (2, "trial", "success"), (3, "ship", "failure")]
    for run in quiet:
        assert "no task" in await finished(*run)
    assert "deployments" not in row.delivery and "github_wake" not in row.delivery
    assert await finished(4, "ship", "success") == "deploy prod: 1 task(s)"
    assert "prod 环境发布成功" in (await _latest_turn(db_session, row)).payload["work_note"]
    await _finish_runs(db_session, row)
    for n in (5, 6):
        assert "no task" in await finished(n, "ship", "success")
    assert len(row.delivery["deployments"]) == 1 and "github_wake" not in row.delivery


def test_merge_commit_belongs_to_the_repo_it_was_merged_in():
    """以前的记录只有一个合并提交，之后又换了别的仓库的 PR 跟：不能当成那个仓库的。"""
    other = "https://github.com/acme/other/pull/3"
    merged = {"stage": "merged", "by": "平台", "url": PR}
    old = {"pr_url": other, "merge_sha": MERGE_SHA, "history": [merged]}
    root = WorkTask(delivery=old)
    assert delivery.merge_sha(root, REPO) == MERGE_SHA
    assert delivery.merge_sha(root, "acme/other") == ""
    # 没有平台记的「已合并」（员工自己记的）：是现在跟的这个 PR 的。
    root = WorkTask(delivery={**old, "pr_url": PR, "history": []})
    assert delivery.merge_sha(root, REPO) == MERGE_SHA


def test_deployed_sha_of_manual_runs_comes_from_the_title():
    head = {"head_sha": "a" * 40}
    assert github_hooks.deployed_sha(head) == "a" * 40
    manual = {**head, "event": "workflow_dispatch"}
    assert github_hooks.deployed_sha({**manual, "display_title": "www-web-prod"}) == ""
    titled = {**manual, "display_title": "prod db693671daf3-50280269031"}
    assert github_hooks.deployed_sha(titled) == "db693671daf3"
    assert github_hooks.deployed_sha({**head, "trigger": "workflow_dispatch"}) == ""


DEPLOYED = "d" * 40


def _release_api(
    *, record: dict | None = None, states: tuple[str, ...] = ("success",), code: int = 200
) -> tuple[httpx.AsyncClient, list[str]]:
    """只有发布记录和比较提交两类接口的 GitHub；返回 (客户端, 比较过的提交)。"""
    compared: list[str] = []
    row = {
        "id": 9,
        "sha": DEPLOYED,
        "task": "release",
        "environment": "prod",
        "creator": {"login": "github-actions[bot]"},
        "payload": {"run_id": 42, "run_attempt": 1},
        **(record or {}),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/repos/{REPO.lower()}/deployments":
            assert dict(request.url.params)["environment"] == "prod"
            assert dict(request.url.params)["task"] == "release"
            return httpx.Response(code, json=[row])
        if path == f"/repos/{REPO.lower()}/deployments/9/statuses":
            return httpx.Response(200, json=[{"state": s} for s in states])
        assert "/compare/" in path, path
        compared.append(path.rsplit("/", 1)[1])
        return httpx.Response(200, json={"status": "ahead"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), compared


async def test_manual_deploy_is_identified_by_its_release_record(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """正式发布的运行标题只有 workflow 名，实际发的提交在流水线写的发布记录里。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    row.delivery = {**row.delivery, "stage": "merged", "merge_sha": MERGE_SHA}
    before = list(row.delivery.get("history") or [])
    await _finish_runs(db_session, row)
    cfg = github_hooks.Config(token="t0ken", deploy={"*": {"prod": "ship"}})
    manual = _run(42, "ship", "completed", "success", "e" * 40)
    manual["workflow_run"].update(event="workflow_dispatch", display_title="ship", run_attempt=1)
    http, compared = _release_api()
    await _event(db_session, "workflow_run", manual)
    assert await github_hooks.tick(db_session, utcnow(), cfg, http) == 1
    entry = row.delivery["deployments"][-1]
    assert (entry["env"], entry["conclusion"]) == ("prod", "success")
    assert (entry["sha"], entry["merge_sha"]) == (DEPLOYED, MERGE_SHA)
    # 比较的是实际发的提交，不是触发时的默认分支。
    assert compared == [f"{MERGE_SHA}...{DEPLOYED}"]
    # 发布记录不等于有人批准或验收：阶段不动。
    assert row.delivery["stage"] == "merged"
    assert list(row.delivery.get("history") or []) == before


@pytest.mark.parametrize(
    "api",
    [
        {"code": 403},
        {"record": {"payload": {"run_id": 41, "run_attempt": 1}}},
        {"record": {"payload": {"run_id": 42, "run_attempt": 2}}},
        {"record": {"payload": ""}},
        {"record": {"task": "deploy"}},
        {"record": {"environment": "sand"}},
        {"record": {"creator": {"login": "someone"}}},
        {"states": ()},
        {"states": ("failure",)},
        {"states": ("failure", "success")},
    ],
)
async def test_release_record_that_does_not_match_stays_unconfirmed(api):
    run = {
        "id": 42,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "display_title": "ship",
        "conclusion": "success",
        "head_sha": "e" * 40,
    }
    http, _ = _release_api(**api)
    assert await github_hooks.released_sha(http, "t", REPO.lower(), "prod", run) == ""


async def test_release_record_superseded_by_a_later_one_still_counts():
    run = {"id": 42, "event": "workflow_dispatch", "conclusion": "success"}
    http, _ = _release_api(states=("inactive", "success"))
    assert await github_hooks.released_sha(http, "t", REPO.lower(), "prod", run) == DEPLOYED
    # 没成功的发布、没配令牌：不认。
    failed = {**run, "conclusion": "failure"}
    assert await github_hooks.released_sha(http, "t", REPO.lower(), "prod", failed) == ""
    assert await github_hooks.released_sha(http, None, REPO.lower(), "prod", run) == ""


async def test_old_events_are_swept(db_session, monkeypatch: pytest.MonkeyPatch):
    old = await _event(db_session, "push", {"ref": "refs/heads/x", "after": HEAD})
    fresh = await _event(db_session, "push", {"ref": "refs/heads/y", "after": HEAD})
    old.received_at = utcnow() - github_hooks.KEEP - timedelta(days=1)
    await db_session.commit()
    await github_hooks.tick(db_session, utcnow(), github_hooks.Config())
    await db_session.commit()
    left = list(await db_session.scalars(select(GithubWebhookEvent.id)))
    assert left == [fresh.id]


async def test_turn_end_keeps_the_ci_wait(db_session, monkeypatch: pytest.MonkeyPatch):
    from coreman.runtime.worker.chat import work

    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    assert (await _use(db_session, row, lead, turn, "wait_for_ci", {"pr_url": PR}))["ok"]
    await db_session.commit()
    line = await work.settle_turn(
        db_session,
        code=row.code,
        bot_id=lead.id,
        chat_task_id=turn.id,
        body="推上去了，等 CI",
        log_status="succeeded",
        error_message=None,
        base_url="http://localhost",
    )
    assert line == "⏳ 进行中 · 在等 CI 结果，跑完我接着做"
    assert row.status == "waiting" and row.waiting_on["kind"] == "ci"


# ---- 人暂停了 ------------------------------------------------------------------------------------


async def _news(db_session, row: WorkTask, kind: str) -> None:
    """GitHub 来一条动静，调度器处理完这一轮。"""
    if kind == "conflict":
        await _main_moves(db_session, row, _conflicting(HEAD))
        return
    if kind == "released":
        run = _run(41, "ship", "completed", "failure", MERGE_SHA)
        run["workflow_run"]["pull_requests"] = []
        await _event(db_session, "workflow_run", run)
    else:
        pr = {
            "number": 7,
            "merged": kind == "merged",
            "state": "closed",
            "html_url": PR,
            "merge_commit_sha": MERGE_SHA,
        }
        await _event(db_session, "pull_request", {"action": "closed", "pull_request": pr})
    await _tick(db_session)


async def _tick(db_session) -> int:
    cfg = github_hooks.Config(deploy={"*": {"prod": "ship"}})
    count = await github_hooks.tick(db_session, utcnow(), cfg)
    await db_session.commit()
    return count


async def _turns(db_session, row: WorkTask) -> list[Task]:
    """这件事还在排队的回合。"""
    return list(
        await db_session.scalars(
            select(Task)
            .where(Task.session_key == f"work:{row.code}", Task.status == "queued")
            .order_by(Task.id)
        )
    )


async def _no_more_turns(db_session, row: WorkTask) -> None:
    """继续的那一轮做完了：不再为暂停期间的动静另叫一轮。"""
    assert "github_wake" not in row.delivery
    await _finish_runs(db_session, row)
    assert await _tick(db_session) == 0 and await _turns(db_session, row) == []


@pytest.mark.parametrize(
    ("kind", "recorded", "told"),
    [
        ("merged", "已合并", "已经合并"),
        ("closed", "被关掉了", "被关掉了"),
        ("conflict", "冲突了", "冲突了"),
        ("released", "prod 环境发布没成功", "prod 环境发布没成功"),
    ],
)
async def test_github_news_during_a_pause_waits_for_resume(
    db_session, monkeypatch: pytest.MonkeyPatch, kind: str, recorded: str, told: str
):
    """人暂停了：GitHub 的动静照记，不叫醒牵头的员工；点了继续，和那一轮一起交给它。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    if kind == "released":
        row.delivery = {**row.delivery, "stage": "merged", "merge_sha": MERGE_SHA}
    assert await _click(db_session, lead, cipher, row, "alice", "pause") == "work_task_paused"
    await _finish_runs(db_session, row)
    paused = dict(row.waiting_on)

    await _news(db_session, row, kind)
    assert await _tick(db_session) == 0
    await db_session.refresh(row)
    assert (row.status, row.waiting_on) == ("waiting", paused)
    assert await _turns(db_session, row) == []
    events = select(WorkTaskEvent.human_text).where(WorkTaskEvent.work_task_id == row.id)
    assert recorded in await db_session.scalar(events.order_by(WorkTaskEvent.id.desc()).limit(1))

    assert await _click(db_session, lead, cipher, row, "alice", "resume") == "work_task_resumed"
    (woke,) = await _turns(db_session, row)
    assert woke.payload["work_trigger"] == "patrol"
    assert "继续推进" in woke.payload["work_note"] and told in woke.payload["work_note"]
    await _no_more_turns(db_session, row)


async def test_resuming_without_github_news_says_nothing_about_it(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _click(db_session, lead, cipher, row, "alice", "pause")
    await _finish_runs(db_session, row)
    assert await _click(db_session, lead, cipher, row, "alice", "resume") == "work_task_resumed"
    (woke,) = await _turns(db_session, row)
    assert "GitHub" not in woke.payload["work_note"]


async def test_github_news_is_kept_when_resuming_fails(db_session, monkeypatch: pytest.MonkeyPatch):
    """没能继续（代表人停用了）：还是暂停着，攒的话也还在，下次继续再交。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _click(db_session, lead, cipher, row, "alice", "pause")
    await _finish_runs(db_session, row)
    await _news(db_session, row, "conflict")
    # 从早到晚都要在：冲突之后又合并了，它要知道冲突不用解决了。
    await _news(db_session, row, "merged")
    assert row.principal_user_id == bob.id
    bob.status = "disabled"
    resume = (db_session, lead, cipher, row, "alice", "resume")
    assert await _click(*resume) == "work_task_resume_failed"
    await db_session.refresh(row)
    assert progress.is_paused(row) and await _turns(db_session, row) == []
    assert await _tick(db_session) == 0 and await _turns(db_session, row) == []

    bob.status = "active"
    assert await _click(*resume) == "work_task_resumed"
    (woke,) = await _turns(db_session, row)
    note = woke.payload["work_note"]
    assert 0 < note.index("冲突了") < note.index("已经合并")
    await _no_more_turns(db_session, row)


async def test_a_long_pause_drops_no_github_news(db_session, monkeypatch: pytest.MonkeyPatch):
    """冲突只说一次：暂停得再久、后面的动静再多，继续时也还在。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _click(db_session, lead, cipher, row, "alice", "pause")
    await _finish_runs(db_session, row)
    await _news(db_session, row, "conflict")
    reopened = {"number": 7, "state": "open", "html_url": PR, "head": {"sha": HEAD}}
    for _ in range(github_hooks.WAKES_MAX):
        await _news(db_session, row, "closed")
        await _event(db_session, "pull_request", {"action": "reopened", "pull_request": reopened})
        await _tick(db_session)

    await _click(db_session, lead, cipher, row, "alice", "resume")
    (woke,) = await _turns(db_session, row)
    note = woke.payload["work_note"]
    assert "冲突了" in note and note.count("被关掉了") == github_hooks.WAKES_MAX


# ---- 整件事在人手上 -----------------------------------------------------------------------------


@pytest.mark.parametrize("back", ["card", "page"])
async def test_github_news_while_a_person_holds_it_goes_to_the_ai_later(
    db_session, monkeypatch: pytest.MonkeyPatch, back: str
):
    """整件事由人负责：动静攒着，交回 AI 员工时一起交。冲突要有人处理，私聊告诉他一次。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    to = service.Assignee("human", bob.id)
    await handover.hand_over(db_session, row, alice, to, mode="whole", base_url=BASE)
    await db_session.commit()
    await _news(db_session, row, "conflict")
    await _news(db_session, row, "conflict")
    reopened = {"number": 7, "state": "open", "html_url": PR, "head": {"sha": HEAD}}
    for _ in range(github_hooks.WAKES_MAX):
        await _news(db_session, row, "closed")
        await _event(db_session, "pull_request", {"action": "reopened", "pull_request": reopened})
        await _tick(db_session)
    assert await _turns(db_session, row) == []
    (told,) = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{row.id}:news:%"))
    )
    assert told.target == {"user_id": "ou_bob"} and "冲突了" in str(told.payload["card"])

    if back == "card":
        await execute.answer(
            db_session,
            row,
            bob,
            ask_id=row.ask["id"],
            option=service.TRY_AI,
            text="",
            channel="web",
        )
        await db_session.commit()
        (woke,) = await _turns(db_session, row)
        assert "由人负责期间 GitHub 上" in woke.payload["work_note"]
        assert "冲突了" in woke.payload["work_note"]
        await _no_more_turns(db_session, row)
        return
    # 任务页上转给它、还没叫它开工：先留着，和开工的那一轮一起交。
    await handover.hand_over(
        db_session, row, bob, service.Assignee("bot", staff[0].id), base_url=BASE
    )
    await db_session.commit()
    assert await _tick(db_session) == 0 and row.delivery["github_wake"]
    await execute.start_now(db_session, row, bob)
    (woke,) = await _turns(db_session, row)
    assert "冲突了" in woke.payload["work_note"]
    await _no_more_turns(db_session, row)


async def _message(db_session, row: WorkTask, bot, ago: timedelta) -> InboundEvent:
    """发起人在群里说的一条话。"""
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"om_{next(_seq)}",
        kind="message",
        chat_type="group",
        chat_id=row.chat_id,
        sender_platform_user_id="ou_alice",
        payload={"parts": [{"type": "text", "text": "导出加一列"}]},
        reply_context={"chat_id": row.chat_id},
        received_at=utcnow() - ago,
    )
    db_session.add(event)
    await db_session.flush()
    return event


@pytest.mark.parametrize("resent", [True, False])
async def test_github_news_waits_while_paused_by_a_recalled_message(
    db_session, monkeypatch: pytest.MonkeyPatch, resent: bool
):
    """依据的消息撤回了而暂停的：重发了、或发起人点了「继续」，也和那一轮一起交。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    gone = await _message(db_session, row, lead, timedelta(minutes=20))
    mark = WorkTaskMessage(
        work_task_id=row.id,
        bot_id=lead.id,
        event_id=gone.id,
        chat_id=row.chat_id,
        message_id=gone.platform_msg_id,
        sender_pid="ou_alice",
        content="导出加两列",
        alive_at=utcnow() - timedelta(minutes=10),
    )
    db_session.add(mark)
    await sources.recalled(db_session, row, mark, utcnow() - timedelta(minutes=9), BASE)
    paused = dict(row.waiting_on)
    assert paused["by"] == sources.RECALL_KIND
    await _news(db_session, row, "conflict")
    await db_session.refresh(row)
    assert (row.status, row.waiting_on) == ("waiting", paused)
    assert await _turns(db_session, row) == []

    if resent:
        await _message(db_session, row, lead, timedelta(minutes=8))
        await sources.review(db_session, row, mark, BASE)
    else:
        mark.state = "asked"
        keep = await _click(db_session, lead, cipher, row, "alice", sources.CHOICE_KEEP)
        assert keep == "work_task_resumed"
    woke, *hers = await _turns(db_session, row)
    note = woke.payload["work_note"]
    assert ("重发了" if resent else "继续做") in note and "冲突了" in note
    # 重发的是别人（不是代表人）：重发的内容另排一轮，以她的身份做。
    assert [turn.user_id for turn in hers] == ([alice.id] if resent else [])
    await _no_more_turns(db_session, row)


async def _handed_to_staff(db_session, row: WorkTask, lead, staff) -> None:
    """调度员把整件事转交给了一位员工，由它在群里直接办。"""
    row.assignee_bot_id = staff[0].id
    row.origin_event_id = (await _message(db_session, row, lead, timedelta(hours=1))).id
    await db_session.commit()


async def test_github_news_reaches_an_employee_working_directly(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _handed_to_staff(db_session, row, lead, staff)
    await _click(db_session, lead, cipher, row, "alice", "pause")
    await _finish_runs(db_session, row)
    await _news(db_session, row, "conflict")
    assert progress.is_paused(row)
    assert await _click(db_session, lead, cipher, row, "alice", "resume") == "work_task_resumed"
    (woke,) = await _turns(db_session, row)
    assert woke.bot_id == staff[0].id and woke.payload["work_trigger"] == "dispatch"
    assert "继续推进" in woke.payload["work_note"] and "冲突了" in woke.payload["work_note"]
    await _no_more_turns(db_session, row)


@pytest.mark.parametrize("option", [service.APPROVE, service.SELF])
async def test_github_news_waits_for_the_approval_after_resuming(
    db_session, monkeypatch: pytest.MonkeyPatch, option: str
):
    """暂停前在等人批准：继续后那张卡照旧有效，不为攒的话叫醒员工；他答复后和那一轮一起交。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _handed_to_staff(db_session, row, lead, staff)
    service.ask_approve(row, alice.id, "把测试库 12 条记录改成已完成")
    ask = dict(row.ask)
    await _click(db_session, lead, cipher, row, "alice", "pause")
    await _finish_runs(db_session, row)
    await _news(db_session, row, "conflict")
    assert progress.is_paused(row) and row.ask == ask
    assert await _click(db_session, lead, cipher, row, "alice", "resume") == "work_task_resumed"

    async def answer(option: str) -> None:
        assert await _tick(db_session) == 0
        await db_session.refresh(row)
        assert service.holds(row) and row.waiting_on["user_id"] == str(alice.id)
        assert await _turns(db_session, row) == []
        await execute.answer(
            db_session, row, alice, ask_id=row.ask["id"], option=option, text="", channel="web"
        )
        await db_session.commit()

    assert row.ask == ask
    # 答复了但交不出去（员工停用了）：问题放回去，攒的话也还在。
    staff[0].enabled = False
    await answer(service.APPROVE)
    staff[0].enabled = True
    await answer(option)
    if option == service.SELF:
        await answer(service.HANDLED)
    (woke,) = await _turns(db_session, row)
    note = woke.payload["work_note"]
    assert note.startswith("alice") and "冲突了" in note
    await _no_more_turns(db_session, row)


async def test_new_github_news_after_resuming_wakes_as_usual(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """继续了、还在等人批准时又来了新动静：和没暂停过的一样叫醒员工，攒的话一起交。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _handed_to_staff(db_session, row, lead, staff)
    service.ask_approve(row, alice.id, "把测试库 12 条记录改成已完成")
    await _click(db_session, lead, cipher, row, "alice", "pause")
    await _finish_runs(db_session, row)
    await _news(db_session, row, "conflict")
    await _click(db_session, lead, cipher, row, "alice", "resume")
    assert await _tick(db_session) == 0 and await _turns(db_session, row) == []

    await _news(db_session, row, "merged")
    (woke,) = await _turns(db_session, row)
    note = woke.payload["work_note"]
    assert woke.payload["work_trigger"] == "github"
    assert 0 < note.index("冲突了") < note.index("已经合并")
    await _no_more_turns(db_session, row)


async def test_a_pause_while_github_is_asked_is_kept(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch
):
    """等 GitHub 回话时人点了暂停：不能拿之前读到的状态把它盖掉。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    # 上一轮 GitHub 还没算出能不能合并，这一轮接着查。
    check = {"since": utcnow().isoformat(), "base": MERGE_SHA}
    row.delivery = {**row.delivery, "mergeable_check": check}
    await db_session.commit()
    row_id = row.id
    paused = {"kind": "paused", "human_text": "alice暂停了"}

    async def handler(request: httpx.Request) -> httpx.Response:
        async with make_session_factory(db_engine)() as other:
            mine = await other.get(WorkTask, row_id, with_for_update=True)
            mine.status, mine.waiting_on = "waiting", paused
            await other.commit()
        return httpx.Response(200, json={"state": "open", **_conflicting(HEAD)})

    cfg = github_hooks.Config(token="t0ken")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        assert await github_hooks.tick(db_session, utcnow(), cfg, http) == 1
    await db_session.commit()
    await db_session.refresh(row)
    assert (row.status, row.waiting_on) == ("waiting", paused)
    assert await _turns(db_session, row) == []
    assert "冲突了" in row.delivery["github_wake"][0]["note"]
