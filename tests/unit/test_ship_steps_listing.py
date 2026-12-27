"""合并、等构建、看发布时读 GitHub 的列表：只看该看的那些，超过一页默认条数的也看得到。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from coreman.core.work_tasks import ship_steps
from coreman.core.work_tasks.ship_steps import Done, Failed, Later, Record
from tests.fakes.github import HEAD, MERGED
from tests.fakes.github_lists import ListedGitHub, action_run, commit
from tests.unit.test_ship_steps import T0, Steps, _check

REPO = "/repos/o/r"
MANY = 40


def _status(name: str, state: str) -> dict[str, Any]:
    return {
        "context": name,
        "state": state,
        "updated_at": (T0 + timedelta(minutes=5)).isoformat(),
        "target_url": f"https://ci.example.com/{name}",
    }


# ---- 检查超过 30 项 ----


@pytest.mark.parametrize("kind", ["check", "status"])
async def test_a_failure_past_the_first_thirty_checks_stops_the_merge(kind: str):
    """点同意之后新跑出来没过的那一项排在第 35 个：照样看得到，不合并。"""
    steps = Steps(ListedGitHub())
    steps.github.pr["mergeable_state"] = "unstable"
    late = T0 + timedelta(minutes=5)
    if kind == "check":
        rows = [_check(f"job-{n}", "success", late) for n in range(MANY)]
        rows[34] = _check("job-34", "failure", late)
        steps.github.checks[HEAD] = rows
    else:
        rows = [_status(f"job-{n}", "success") for n in range(MANY)]
        rows[34] = _status("job-34", "failure")
        steps.github.statuses[HEAD] = rows
    result = await steps.merge()
    assert isinstance(result, Failed) and "点同意之后新跑的检查没过：job-34" in result.line
    assert result.detail["checks"] == [{"name": "job-34", "url": "https://ci.example.com/job-34"}]
    assert steps.github.writes == []


async def test_a_check_still_running_past_the_first_thirty_is_waited_for():
    steps = Steps(ListedGitHub())
    steps.github.pr["mergeable_state"] = "unstable"
    rows = [_check(f"job-{n}", "success") for n in range(MANY)]
    rows[34] = _check("job-34", None)
    steps.github.checks[HEAD] = rows
    assert await steps.merge() == Later(20, "等 PR 的检查跑完就合并")
    rows[34] = _check("job-34", "success")
    assert isinstance(await steps.merge(20), Done)
    assert [path for _, path, _ in steps.github.writes] == ["/repos/o/r/pulls/7/merge"]


# ---- 主干构建 ----


@pytest.mark.parametrize(
    "other",
    [
        # 同一个提交上：定时跑的、有人手动触发的、从这个提交拉出来的别的分支的。
        {"event": "schedule"},
        {"event": "workflow_dispatch"},
        {"branch": "release/1"},
    ],
)
@pytest.mark.parametrize("state", [{"conclusion": "failure"}, {"status": "in_progress"}])
async def test_only_pushes_to_the_main_branch_count_as_its_build(
    other: dict[str, str], state: dict[str, str]
):
    """同一个提交上别的运行没过、没跑完：不当成主干构建没过，也不等它。"""
    steps = Steps(ListedGitHub())
    steps.github.pushes = [action_run(2, MERGED, name="nightly", **other, **state)]
    steps.github.pushes.append(action_run(1, MERGED, name="image"))
    assert await steps.build() == Done()
    read = steps.person.get
    for latest in (True, False):
        assert await ship_steps.broken(read, REPO, MERGED, latest=latest) == ""


async def test_build_of_the_merge_itself_that_failed_is_named():
    """上一条的反面：确实是推送到主干触发的，没过就写明。"""
    steps = Steps(ListedGitHub())
    steps.github.pushes = [
        action_run(2, MERGED, name="nightly", event="schedule"),
        action_run(1, MERGED, name="image", conclusion="failure"),
    ]
    note = "主干构建没过：image（https://ci.example.com/actions/runs/1）"
    assert await steps.build() == Done("", {"note": note})
    assert await ship_steps.broken(steps.person.get, REPO, MERGED, latest=False) == note


# ---- 失败的原因 ----


async def test_reasons_come_from_the_latest_attempt_only():
    """重跑过的运行：第一次没过、重跑过了的那个作业不写进原因；排在第 35 个的也看得到。"""
    steps = Steps(ListedGitHub())
    steps.github.jobs[1] = [
        {"id": 100, "name": "lint", "conclusion": "failure", "run_attempt": 1},
        *(
            {"id": 200 + n, "name": f"job-{n}", "conclusion": "success", "run_attempt": 2}
            for n in range(MANY)
        ),
    ]
    steps.github.jobs[1][35] = {
        "id": 300,
        "name": "deploy",
        "conclusion": "failure",
        "run_attempt": 2,
        "steps": [{"name": "push image", "conclusion": "failure"}],
    }
    steps.github.annotations[100] = ["old problem"]
    steps.github.annotations[300] = ["registry refused the image"]
    found = await ship_steps.reasons(steps.person, REPO, 1)
    assert found.show == "deploy（push image）：registry refused the image"
    assert "lint" not in found.text and "old problem" not in found.text


# ---- 发布记录 ----


def _deployment(row_id: int, env: str, sha: str, *, task: str = "release") -> dict[str, Any]:
    return {
        "id": row_id,
        "task": task,
        "environment": env,
        "sha": sha,
        "creator": {"login": "github-actions[bot]"},
        "payload": {"run_id": row_id, "run_attempt": 1, "tag": ""},
    }


async def test_live_version_is_found_behind_many_other_deployments():
    """别的环境发得勤、环境作业又自动生成一堆记录：照样找得到这个环境最近一次发布。"""
    steps = Steps(ListedGitHub())
    steps.github.deployments = [
        *(_deployment(500 + n, "sand", commit("d")) for n in range(MANY)),
        *(_deployment(300 + n, "prod", commit("e"), task="deploy") for n in range(MANY)),
        *(_deployment(200 + n, "prod", commit("f")) for n in range(25)),
        _deployment(9, "prod", MERGED),
    ]
    record = await ship_steps.live(steps.person.get, REPO, "prod")
    assert record == Record(commit("f"), "", "https://github.com/o/r/actions/runs/200")
    # 那次运行自己写的记录前面隔着 25 次更新的发布。
    found = await ship_steps.release_record(steps.person.get, REPO, "prod", 9, 1)
    assert found == Record(MERGED)
