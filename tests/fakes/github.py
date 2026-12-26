"""假的 GitHub（httpx.MockTransport）：一个仓库 `o/r`、一个 PR，按设定的状态答，记下写操作。

合并、构建、发布流程、发布记录都在内存里：`merge` 之后主干有了合并提交，`finish` 让一次发布
跑完。`tokens` 是认的令牌和它们的登录名，别的一律 401。要几个仓库时用 `add` 加，各有各的 PR
和发布，写操作按先后记在一起；同一个仓库再开 PR 用 `open_pr`。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

import httpx

HEAD, MERGED = "a" * 40, "c" * 40
TAG = f"{MERGED[:12]}-11"
RUN_URL = "https://github.com/o/r/actions/runs"


def page_of(rows: list[Any], params: Mapping[str, str]) -> list[Any]:
    """和真的一样分页：一页最多 100 条，不写是 30 条。"""
    page = int(params.get("page") or 1)
    size = min(int(params.get("per_page") or 30), 100)
    return rows[(page - 1) * size : page * size]


class GitHub:
    def __init__(self, **tokens: str) -> None:
        # 仓库名、合并后的提交；同样的令牌看得到的别的仓库。
        self.name, self.merged = "o/r", MERGED
        self.others: dict[str, GitHub] = {}
        self.tokens = tokens or {"tok-bob": "bob-gh"}
        # 只能读的令牌：写操作一律 403。
        self.readonly: set[str] = set()
        self.writes: list[tuple[str, str, Any]] = []
        self.used: list[str] = []
        self.pr: dict[str, Any] = {
            "title": "t",
            "state": "open",
            "merged": False,
            "draft": False,
            "head": {"sha": HEAD},
            "base": {"ref": "main", "repo": {}},
            "mergeable": True,
            "mergeable_state": "clean",
        }
        # 同一个仓库里别的、还开着的 PR；要能合并的用 `open_pr` 加。
        self.open_prs: set[int] = set()
        self.more: dict[int, dict[str, Any]] = {}
        # 主干最新的提交：最后合并的那个 PR 的。
        self.tip = ""
        # 提交 → 检查、外部 CI 报的提交状态；主干上推送触发的运行（新的在前）。
        self.checks: dict[str, list[dict[str, Any]]] = {}
        self.statuses: dict[str, list[dict[str, Any]]] = {}
        self.pushes: list[dict[str, Any]] = []
        self.workflows = {"promote.yml", "prod.yml"}
        self.runs: dict[int, dict[str, Any]] = {}
        self.jobs: dict[int, list[dict[str, Any]]] = {}
        self.annotations: dict[int, list[str]] = {}
        # 同一个 job 上不算报错的批注（notice）。
        self.notices: dict[int, list[str]] = {}
        self.deployments: list[dict[str, Any]] = []
        # PR 编号 → 改到的文件（文件名）；写 None 的读不到。
        self.files: dict[int, list[str] | None] = {}
        # 比 MERGED 旧、不包含它的提交；两个版本的比较（`<旧>...<新>`）里另外要答的内容。
        self.older: set[str] = set()
        self.compared: dict[str, dict[str, Any]] = {}
        # 连不上；接到了触发、但答复丢了；不返回运行编号。
        self.down = self.lose_reply = self.silent = False
        # 令牌没有 Checks 权限。
        self.no_checks = False
        # 合并接口怎么答：None 是合并成功。
        self.merge_reply: tuple[int, dict[str, Any]] | None = None

    def add(self, name: str, merged: str) -> GitHub:
        """再加一个仓库：令牌、写操作的记录和这个仓库共用，PR、构建、发布是它自己的。"""
        other = GitHub(**self.tokens)
        other.name, other.merged = name, merged
        other.readonly, other.writes, other.used = self.readonly, self.writes, self.used
        self.others[name] = other
        return other

    def open_pr(self, number: int, commit: str, **state: Any) -> dict[str, Any]:
        """这个仓库里再开一个 PR，合并后的提交是 `commit`；`pulls/7` 合并了也不影响它开着。"""
        opened = {"state": "open", "merged": False, "head": {"sha": HEAD}, "commit": commit}
        self.more[number] = {**self.pr, **opened, **state}
        return self.more[number]

    def pull(self, url: str) -> dict[str, Any]:
        """这个链接说的 PR。"""
        found = self.at(url)
        return found.more.get(int(url.rsplit("/", 1)[1]), found.pr)

    def at(self, url: str) -> GitHub:
        """这个链接、接口路径说的是哪个仓库。"""
        name = "/".join(re.sub(r"^https://github\.com/|^/repos/", "", url).split("/")[:2])
        return self.others.get(name, self)

    @property
    def tag(self) -> str:
        return f"{(self.tip or self.merged)[:12]}-11"

    @property
    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def sent(self, part: str) -> list[Any]:
        """写操作里路径含 `part` 的请求内容。"""
        return [body for _, path, body in self.writes if part in path]

    def finish(
        self, run_id: int, conclusion: str = "success", *, sha: str = "", tag: str = ""
    ) -> None:
        """一次发布跑完；成功的写一条发布记录。"""
        run = self.runs[run_id]
        run.update(status="completed", conclusion=conclusion)
        if conclusion == "success":
            self.deployments.insert(
                0,
                {
                    "id": 900 + run_id,
                    "task": "release",
                    "environment": "prod" if run["workflow"] == "prod.yml" else "sand",
                    "sha": sha or self.tip or self.merged,
                    "creator": {"login": "github-actions[bot]"},
                    "payload": {
                        "run_id": run_id,
                        "run_attempt": run["run_attempt"],
                        "tag": tag or self.tag,
                    },
                },
            )

    def fail(self, run_id: int, step: str, *annotations: str) -> None:
        """一次发布没成：没过的步骤，和页面上标出来的报错。"""
        self.finish(run_id, "failure")
        failed = [{"name": step, "conclusion": "failure"}]
        self.jobs[run_id] = [
            {"id": run_id * 10, "name": "deploy", "conclusion": "failure", "steps": failed}
        ]
        self.annotations[run_id * 10] = list(annotations)

    def rerun(self, run_id: int) -> None:
        """有人在页面上点了重跑：还是同一个编号，次数加一。"""
        run = self.runs[run_id]
        run.update(status="in_progress", conclusion=None, run_attempt=run["run_attempt"] + 1)

    def start(
        self, workflow: str, *, actor: str = "bob-gh", event: str = "workflow_dispatch"
    ) -> dict[str, Any]:
        run_id = 41 + len(self.runs) + 1
        self.runs[run_id] = {
            "id": run_id,
            "workflow": workflow,
            "workflow_id": workflow,
            "actor": {"login": actor},
            "event": event,
            "status": "in_progress",
            "conclusion": None,
            "run_attempt": 1,
            "created_at": f"2026-12-01T00:00:{len(self.runs):02d}Z",
            "html_url": f"https://github.com/{self.name}/actions/runs/{run_id}",
        }
        return self.runs[run_id]

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        token = request.headers["Authorization"].removeprefix("Bearer ")
        if token not in self.tokens:
            return httpx.Response(401, json={"message": "Bad credentials"})
        self.used.append(token)
        path, body = request.url.path, json.loads(request.content) if request.content else None
        repo = self.at(path)
        if request.method != "GET":
            if token in repo.readonly:
                return httpx.Response(403, json={"message": "Resource not accessible"})
            self.writes.append((request.method, path, body))
        found = repo._answer(request, path, self.tokens[token])
        if found is None:
            return httpx.Response(404, json={"message": "Not Found"})
        status, data = found
        return httpx.Response(status, json=data) if status != 204 else httpx.Response(204)

    def _answer(self, request: httpx.Request, path: str, login: str) -> tuple[int, Any] | None:
        if path == "/user":
            return 200, {"login": login}
        rest = path.removeprefix(f"/repos/{self.name}").lstrip("/")
        if rest == "":
            return 200, {"default_branch": "main"}
        if rest == "pulls/7":
            return 200, self.pr
        if (match := re.fullmatch(r"pulls/(\d+)", rest)) and int(match[1]) in self.open_prs:
            return 200, {**self.pr, "state": "open", "merged": False}
        if match := re.fullmatch(r"pulls/(\d+)/files", rest):
            names = self.files.get(int(match[1]), [])
            page = int(request.url.params.get("page") or 1)
            if names is None:
                return None
            shown = names[(page - 1) * 100 : page * 100]
            return 200, [{"filename": name, "status": "modified"} for name in shown]
        if rest == "pulls/7/merge":
            return self._merge()
        if (match := re.fullmatch(r"pulls/(\d+)(/merge)?", rest)) and int(match[1]) in self.more:
            pr = self.more[int(match[1])]
            return self._merge(pr) if match[2] else (200, pr)
        if rest == "pulls/7/update-branch":
            return 202, {"message": "Updating pull request branch."}
        if rest == "branches/main":
            return 200, {"commit": {"sha": "0" * 40}}
        if match := re.fullmatch(r"commits/(\w+)/check-runs", rest):
            if self.no_checks:
                return 403, {"message": "Resource not accessible by personal access token"}
            return 200, {"check_runs": page_of(self.checks.get(match[1], []), request.url.params)}
        if match := re.fullmatch(r"commits/(\w+)/status", rest):
            return 200, {"statuses": page_of(self.statuses.get(match[1], []), request.url.params)}
        if match := re.fullmatch(r"compare/(.+)\.\.\.(.+)", rest):
            status = "behind" if match[2] in self.older else "ahead"
            return 200, {"status": status, "files": [], **self.compared.get(match[0][8:], {})}
        if rest == "deployments":
            env = request.url.params["environment"]
            return 200, [d for d in self.deployments if d["environment"] == env]
        if re.fullmatch(r"deployments/\d+/statuses", rest):
            return 200, [{"state": "success"}]
        if match := re.fullmatch(r"check-runs/(\d+)/annotations", rest):
            job = int(match[1])
            return 200, [
                {"annotation_level": level, "message": note}
                for level, found in (("failure", self.annotations), ("notice", self.notices))
                for note in found.get(job, [])
            ]
        params = dict(request.url.params)
        return self._actions(rest, login, params) if rest.startswith("actions/") else None

    def _merge(self, pr: dict[str, Any] | None = None) -> tuple[int, Any]:
        if self.merge_reply is not None:
            return self.merge_reply
        pr = self.pr if pr is None else pr
        self.tip = pr.get("commit") or self.merged
        pr.update(state="closed", merged=True, merge_commit_sha=self.tip)
        return 200, {"merged": True, "sha": self.tip, "message": "merged"}

    def _actions(self, rest: str, login: str, params: dict[str, str]) -> tuple[int, Any] | None:
        if rest == "actions/runs":
            head = params.get("head_sha")
            runs = [r for r in self.pushes if head in (None, r.get("head_sha", head))]
            return 200, {"workflow_runs": page_of(runs, params)}
        if match := re.fullmatch(r"actions/workflows/([\w.-]+)/runs", rest):
            if match[1] not in self.workflows:
                return None
            runs = [
                r
                for r in self.runs.values()
                if r["workflow"] == match[1]
                and params.get("event") in (None, r["event"])
                and params.get("actor") in (None, r["actor"]["login"])
            ]
            runs.sort(key=lambda r: -r["id"])
            return 200, {"workflow_runs": runs[: int(params.get("per_page") or 30)]}
        if match := re.fullmatch(r"actions/workflows/([\w.-]+)/dispatches", rest):
            run = self.start(match[1], actor=login)
            if self.lose_reply:
                self.lose_reply = False
                raise httpx.ReadTimeout("lost")
            if self.silent:
                return 204, None
            return 200, {"workflow_run_id": run["id"], "html_url": run["html_url"]}
        if match := re.fullmatch(r"actions/runs/(\d+)/jobs", rest):
            return 200, {"jobs": self.jobs.get(int(match[1]), [])}
        if match := re.fullmatch(r"actions/runs/(\d+)/rerun-failed-jobs", rest):
            return 201, {}
        if match := re.fullmatch(r"actions/runs/(\d+)", rest):
            run = self.runs.get(int(match[1]))
            return (200, run) if run else None
        return None
