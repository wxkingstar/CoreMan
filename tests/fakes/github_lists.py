"""列表接口按请求里的条件筛、按每页条数截断的假 GitHub：漏带条件、漏带条数时看到的和真的一样不全。

基类 `GitHub` 的列表一次全给、不看参数。这里照 GitHub 的规矩：不写条数一页 30 项、最多 100 项，
作业默认只给最近一次重跑的，两个提交是同一个时比较接口回 `identical`。
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from tests.fakes.github import GitHub

DEFAULT_PAGE, MAX_PAGE = 30, 100


def commit(char: str) -> str:
    return char * 40


def action_run(
    run_id: int,
    head: str,
    *,
    name: str = "ci",
    event: str = "push",
    branch: str = "main",
    status: str = "completed",
    conclusion: str | None = "success",
    **more: Any,
) -> dict[str, Any]:
    """`/actions/runs` 里的一行。"""
    return {
        "id": run_id,
        "name": name,
        "workflow_id": name,
        "head_sha": head,
        "head_branch": branch,
        "event": event,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "run_attempt": 1,
        "html_url": f"https://ci.example.com/actions/runs/{run_id}",
        **more,
    }


class ListedGitHub(GitHub):
    """`pushes` 是仓库里全部的运行（新的在前），不只推送触发的。"""

    def _answer(self, request: httpx.Request, path: str, login: str) -> tuple[int, Any] | None:
        params = dict(request.url.params)
        rest = path.removeprefix(f"/repos/{self.name}").lstrip("/")
        if match := re.fullmatch(r"commits/(\w+)/check-runs", rest):
            rows = self.checks.get(match[1], [])
            return 200, {"total_count": len(rows), "check_runs": self._page(rows, params)}
        if match := re.fullmatch(r"commits/(\w+)/status", rest):
            rows = self.statuses.get(match[1], [])
            return 200, {"total_count": len(rows), "statuses": self._page(rows, params)}
        if rest == "actions/runs":
            rows = [run for run in self.pushes if self._wanted(run, params)]
            return 200, {"total_count": len(rows), "workflow_runs": self._page(rows, params)}
        if match := re.fullmatch(r"actions/runs/(\d+)/jobs", rest):
            rows = self.jobs.get(int(match[1]), [])
            if params.get("filter", "latest") == "latest":
                last = max((job.get("run_attempt", 1) for job in rows), default=1)
                rows = [job for job in rows if job.get("run_attempt", 1) == last]
            return 200, {"total_count": len(rows), "jobs": self._page(rows, params)}
        if rest == "deployments":
            rows = [
                row
                for row in self.deployments
                if params.get("environment", row["environment"]) == row["environment"]
                and params.get("task", row["task"]) == row["task"]
            ]
            return 200, self._page(rows, params)
        if match := re.fullmatch(r"compare/(\w+)\.\.\.(\w+)", rest):
            size = min(len(match[1]), len(match[2]))
            if match[1][:size] == match[2][:size]:
                return 200, {"status": "identical", "files": []}
        return super()._answer(request, path, login)

    @staticmethod
    def _wanted(run: dict[str, Any], params: dict[str, str]) -> bool:
        return (
            params.get("branch", run["head_branch"]) == run["head_branch"]
            and params.get("event", run["event"]) == run["event"]
            and params.get("head_sha", run["head_sha"]) == run["head_sha"]
            # GitHub 的 status 既认状态也认结果。
            and params.get("status", run["status"]) in (run["status"], run["conclusion"])
        )

    @staticmethod
    def _page(rows: list[dict[str, Any]], params: dict[str, str]) -> list[dict[str, Any]]:
        size = min(int(params.get("per_page") or DEFAULT_PAGE), MAX_PAGE)
        start = (int(params.get("page") or 1) - 1) * size
        return rows[start : start + size]
