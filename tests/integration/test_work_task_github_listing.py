"""忙仓库里读 GitHub 的列表：检查、运行、发布都只看和这件事有关的，超过一页默认条数的也看得到。

替身照 GitHub 的规矩按条件筛、按每页条数截断（见 `tests/fakes/github_lists.py`）。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import github_hooks, pr_state
from tests.fakes.github import HEAD, MERGED
from tests.fakes.github_lists import ListedGitHub, action_run, commit
from tests.integration.test_work_task_github_hooks import (
    MERGE_SHA,
    PR,
    REPO,
    _event,
    _latest_turn,
    _pr_open,
    _run,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_live_check import (
    RELEASE,
    _ask,
    _merged_already,
    _questions,
    _stages,
)
from tests.integration.test_work_task_patrol import _finish_runs

DEPLOY = {"*": {"prod": "ship"}}
URL = f"https://github.com/{REPO}/actions/runs"


def _hub(name: str = REPO) -> ListedGitHub:
    github = ListedGitHub(t0ken="platform")
    github.name = name
    # 别的提交的运行：比要找的都新，占满第一页。
    github.pushes = [action_run(1000 - n, commit("9")) for n in range(150)]
    return github


def _job(run_id: int, name: str, conclusion: str | None = "success") -> dict[str, Any]:
    return {
        "id": run_id * 10,
        "name": name,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "started_at": utcnow().isoformat(),
        "html_url": f"{URL}/{run_id}/job/{run_id * 10}",
        "app": {"slug": "github-actions"},
    }


async def _state(db_session, github: ListedGitHub) -> pr_state.State:
    """平台现在看这个 PR 是什么样。"""
    cfg = github_hooks.Config(token="t0ken", deploy=DEPLOY)
    async with github.client as http:
        state = await pr_state.read(db_session, PR, utcnow(), cfg, http)
    assert state is not None
    return state


# ---- 同名检查、发布的检查 ----


async def test_same_named_check_of_another_workflow_does_not_hide_a_failure(db_session):
    """两个 workflow 都有叫 build 的作业，一过一不过：后跑过的那个不能盖掉没过的。"""
    github = _hub()
    github.pushes += [
        action_run(12, HEAD, name="docs", event="pull_request"),
        action_run(11, HEAD, name="tests", event="pull_request", conclusion="failure"),
    ]
    github.checks[HEAD] = [_job(11, "build", "failure"), _job(12, "build")]
    state = await _state(db_session, github)
    assert state.failed == [("build", f"{URL}/11/job/110")]
    assert state.broken


async def test_same_check_run_again_and_passed_counts_as_passed(db_session):
    """上一条的反面：同一个 workflow 又跑过一次、过了的，只看最新一次。"""
    github = _hub()
    github.pushes += [
        action_run(12, HEAD, name="tests", event="pull_request"),
        action_run(11, HEAD, name="tests", event="pull_request", conclusion="failure"),
    ]
    github.checks[HEAD] = [_job(11, "build", "failure"), _job(12, "build")]
    state = await _state(db_session, github)
    assert state.failed == [] and not state.broken


async def test_failed_release_on_the_same_commit_is_not_a_broken_check(db_session):
    """这个提交上的发布没成：不是 PR 的检查没过。"""
    github = _hub()
    github.pushes.append(action_run(13, HEAD, name="ship", conclusion="failure"))
    github.checks[HEAD] = [_job(13, "deploy", "failure"), _job(11, "unit")]
    state = await _state(db_session, github)
    assert state.failed == [] and not state.broken


# ---- 检查超过 30 项 ----


@pytest.mark.parametrize("kind", ["check", "status"])
async def test_failure_past_the_first_thirty_checks_is_shown(db_session, kind: str):
    github = _hub()
    if kind == "check":
        rows = [_job(n + 1, f"job-{n}") for n in range(40)]
        rows[34] = _job(35, "job-34", "failure")
        github.checks[HEAD] = rows
    else:
        github.statuses[HEAD] = [
            {
                "context": f"job-{n}",
                "state": "failure" if n == 34 else "success",
                "target_url": f"{URL}/{n + 1}/job/{(n + 1) * 10}",
            }
            for n in range(40)
        ]
    state = await _state(db_session, github)
    assert state.failed == [("job-34", f"{URL}/35/job/350")]
    assert state.broken


Setup = Callable[[ListedGitHub], Awaitable[Any]]


@pytest.fixture
def waiting(db_session, monkeypatch: pytest.MonkeyPatch) -> Setup:
    """牵头的员工登记了等这个 PR 的 CI、这一轮已经结束；返回这件事。"""

    async def start(github: ListedGitHub) -> Any:
        lead, _, _, _, _, turn, _, row = await _group(db_session, monkeypatch)
        cfg = github_hooks.Config(token="t0ken", deploy=DEPLOY)
        monkeypatch.setattr(github_hooks, "config", lambda: cfg)
        github.checks[HEAD] = [_job(1, "job-0", None)]
        waited = await github_hooks.wait_ci(
            db_session, row, lead.id, PR, [], utcnow(), github.client
        )
        assert waited["ok"] and not waited.get("done"), waited
        await _finish_runs(db_session, row)
        return row

    return start


async def test_waiting_for_ci_sees_a_running_check_past_the_first_thirty(
    db_session, waiting: Setup
):
    """第 35 项还在跑：不能说都过了；跑完没过，写明是哪一项。"""
    github = _hub()
    row = await waiting(github)
    cfg = github_hooks.config()
    rows = [_job(n + 1, f"job-{n}") for n in range(40)]
    rows[34] = _job(35, "job-34", None)
    github.checks[HEAD] = rows
    await _event(db_session, "workflow_run", _run(1, "tests", "completed", "success"))
    assert await github_hooks.tick(db_session, utcnow(), cfg, github.client) == 0
    assert row.waiting_on["kind"] == "ci"

    rows[34] = _job(35, "job-34", "failure")
    await _event(db_session, "workflow_run", _run(35, "tests", "completed", "failure"))
    assert await github_hooks.tick(db_session, utcnow(), cfg, github.client) == 1
    note = (await _latest_turn(db_session, row)).payload["work_note"]
    assert "没通过" in note and f"- job-34：{URL}/35/job/350" in note


# ---- 发布的正好就是这次合并 ----


@pytest.mark.parametrize(
    ("version", "found"),
    [
        # 刚合并就手动发：标题里的短提交号就是这次合并。
        (MERGE_SHA[:12], True),
        # 发的是比这次合并旧的版本：不包含它。
        ("b" * 12, False),
    ],
)
async def test_release_titled_with_a_short_commit_is_matched_to_the_merge(
    db_session, monkeypatch: pytest.MonkeyPatch, version: str, found: bool
):
    lead, _, _, _, _, turn, _, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    row.delivery = {**row.delivery, "stage": "merged", "merge_sha": MERGE_SHA}
    await _finish_runs(db_session, row)
    # 事件里的仓库名是小写的。
    github = _hub(REPO.lower())
    github.older = {"b" * 12}
    manual = _run(42, "ship", "completed", "success", "e" * 40)
    manual["workflow_run"].update(
        event="workflow_dispatch", display_title=f"prod {version}-42", run_attempt=1
    )
    event = await _event(db_session, "workflow_run", manual)
    cfg = github_hooks.Config(token="t0ken", deploy=DEPLOY)
    woken = await github_hooks.tick(db_session, utcnow(), cfg, github.client)
    if not found:
        assert woken == 0 and "deployments" not in row.delivery
        return
    assert woken == 1 and event.outcome == "deploy prod: 1 task(s)"
    entry = row.delivery["deployments"][-1]
    assert (entry["env"], entry["conclusion"]) == ("prod", "success")
    assert (entry["sha"], entry["merge_sha"]) == (version, MERGE_SHA)
    assert "prod 环境发布成功" in (await _latest_turn(db_session, row)).payload["work_note"]


# ---- 线上版本只认成功的发布 ----


@pytest.mark.parametrize(
    ("newest", "live"),
    [
        ({"conclusion": "failure"}, False),
        ({"status": "in_progress"}, False),
        ({"conclusion": "success"}, True),
    ],
)
async def test_only_a_successful_release_counts_as_live(
    db_session, monkeypatch: pytest.MonkeyPatch, newest: dict[str, str], live: bool
):
    """最新一次带着这次改动的发布没成、还在跑，线上还是不带它的旧版：照常发发布卡。"""
    lead, bob, turn, row = await _merged_already(db_session, monkeypatch)
    old = commit("b")
    github = ListedGitHub(t0ken="platform")
    github.older = {old}
    github.pushes = [
        action_run(3, MERGED, name="release-prod", **newest),
        action_run(2, old, name="release-prod"),
    ]
    cfg = github_hooks.Config(token="t0ken", deploy={"*": {"prod": "release*"}})
    monkeypatch.setattr(github_hooks, "config", lambda: cfg)
    fetch = github_hooks._get

    async def through_fake(client: Any, token: str | None, path: str) -> Any:
        return await fetch(github.client, token, path)

    monkeypatch.setattr(github_hooks, "_get", through_fake)
    out = await _ask(db_session, row, lead, turn, bob, RELEASE)
    if live:
        assert out["skipped"] == "released", out
        assert _stages(row)[-1] == "released" and row.delivery["version"] == MERGED[:12]
        return
    assert out.get("code"), out
    assert await _questions(db_session, row) == 1
    assert "released" not in _stages(row) and "version" not in row.delivery
