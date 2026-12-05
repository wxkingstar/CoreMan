"""项目员工的架构现状文档：读员工草稿，以 GitHub App 开只改这一个文件的 PR 并合并。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.bots import arch_doc, rules_backup
from coreman.core.db.models import Bot, User
from coreman.core.db.session import make_session_factory
from coreman.core.relay.agent_client import AgentError
from tests.fakes.runtime_node import add_node_relay

NOW = datetime(2026, 12, 5, 3, tzinfo=UTC)
DRAFT = "# 架构现状\n\n最后核对：2026-12-01（主分支 abc123）\n\n订单同步走推送加拉取。\n"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()

# 工作目录 → 相对路径 → 文本
NODES: dict[str, dict[str, str]] = {
    "/w/erp": {"AGENTS.md": "# ERP\n", ".coreman/.gitignore": "*\n", arch_doc.DRAFT: DRAFT},
    "/w/bi": {"AGENTS.md": "# BI\n"},
    "/w/leak": {arch_doc.DRAFT: DRAFT + "token: ghp_" + "a" * 36 + "\n"},
}


def entries_of(files: dict[str, str], directory: str) -> list[dict[str, Any]]:
    prefix = f"{directory}/" if directory else ""
    seen: dict[str, dict[str, Any]] = {}
    for path, text in files.items():
        if not path.startswith(prefix):
            continue
        head, _, rest = path[len(prefix) :].partition("/")
        kind, size = ("directory", 0) if rest else ("file", len(text.encode()))
        seen[head] = {"name": head, "path": prefix + head, "type": kind, "size": size}
    return list(seen.values())


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> None:
    async def call_agent(relay, cipher, operation, payload=None):
        files = NODES.get((payload or {}).get("working_dir", ""))
        if files is None:
            raise AgentError("Agent 连接失败（ConnectError）")
        if operation == "workspace-list":
            return {"success": True, "entries": entries_of(files, payload["path"])}
        if operation == "workspace-read":
            return {"success": True, "content": files[payload["path"]], "eof": True}
        raise AssertionError(operation)

    monkeypatch.setattr(arch_doc, "call_agent", call_agent)


class FakeGitHub:
    """一个仓库 acme/erp：根目录树 t0 下有 docs/（树 td），td 里是 TARGET 当前内容。"""

    def __init__(
        self,
        current: str | None,
        *,
        branch_exists: bool = False,
        open_pr: bool = False,
        pr_files: tuple[str, ...] = (arch_doc.TARGET,),
        merge_status: int = 200,
    ) -> None:
        self.current, self.branch_exists, self.open_pr = current, branch_exists, open_pr
        self.pr_files, self.merge_status = pr_files, merge_status
        self.calls: list[tuple[str, str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.calls.append((request.method, path, body))
        if path.startswith("/app/") or path.endswith("/installation"):
            claims = jwt.decode(
                request.headers["Authorization"].removeprefix("Bearer "),
                KEY.public_key(),
                algorithms=["RS256"],
            )
            assert claims["iss"] == "42"
            if path == "/repos/acme/erp/installation":
                return httpx.Response(200, json={"id": 7})
            assert path == "/app/installations/7/access_tokens"
            assert body == {
                "repositories": ["erp"],
                "permissions": {"contents": "write", "pull_requests": "write"},
            }
            return httpx.Response(201, json={"token": "inst-token"})
        assert request.headers["Authorization"] == "Bearer inst-token"
        path = path.removeprefix("/repos/acme/erp")
        method = request.method
        if method == "GET" and path == "":
            return httpx.Response(200, json={"default_branch": "master"})
        if path == "/git/ref/heads/master":
            return httpx.Response(200, json={"object": {"sha": "c0"}})
        if path == "/git/commits/c0":
            return httpx.Response(200, json={"tree": {"sha": "t0"}})
        if path == "/git/trees/t0":
            return httpx.Response(200, json={"tree": [{"path": "docs", "sha": "td"}]})
        if path == "/git/trees/td":
            tree = []
            if self.current is not None:
                tree = [{"path": "架构现状.md", "sha": rules_backup.blob_sha(self.current)}]
            return httpx.Response(200, json={"tree": tree})
        if method == "POST" and path == "/git/trees":
            return httpx.Response(201, json={"sha": "t1"})
        if method == "POST" and path == "/git/commits":
            return httpx.Response(201, json={"sha": "c1"})
        if method == "POST" and path == "/git/refs":
            return httpx.Response(422 if self.branch_exists else 201, json={})
        if method == "PATCH" and path == f"/git/refs/heads/{arch_doc.BRANCH}":
            return httpx.Response(200, json={})
        if method == "GET" and path == "/pulls":
            assert request.url.params["head"] == f"acme:{arch_doc.BRANCH}"
            return httpx.Response(200, json=[{"number": 5}] if self.open_pr else [])
        if method == "POST" and path == "/pulls":
            return httpx.Response(201, json={"number": 9})
        if method == "GET" and path.endswith("/files"):
            return httpx.Response(200, json=[{"filename": f} for f in self.pr_files])
        if method == "PUT" and path.endswith("/merge"):
            if self.merge_status != 200:
                return httpx.Response(self.merge_status, json={"message": "Base branch policy"})
            return httpx.Response(200, json={"sha": "m1", "merged": True})
        if method == "DELETE" and path == f"/git/refs/heads/{arch_doc.BRANCH}":
            return httpx.Response(204)
        raise AssertionError(f"{method} {path}")

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))

    def did(self, method: str, suffix: str) -> list[Any]:
        return [b for m, p, b in self.calls if m == method and p.endswith(suffix)]


async def seed(engine: AsyncEngine) -> None:
    factory = make_session_factory(engine)
    async with factory() as session:
        user = User(login_name="owner", display_name="Owner", role="member", source="sync")
        session.add(user)
        await session.flush()
        relay = await add_node_relay(session)
        session.add_all(
            [
                Bot(
                    bot_key=key,
                    name=f"员工 {key}",
                    platform="feishu",
                    created_by=user.id,
                    relay_server_id=relay.id,
                    model="claude-sonnet-4-6",
                    working_dir=working_dir,
                    credentials_enc="unused",
                    **values,
                )
                for key, working_dir, values in (
                    ("erp", "/w/erp", {}),
                    ("bi", "/w/bi", {}),
                    ("leak", "/w/leak", {}),
                    ("off", "/w/erp", {"enabled": False}),
                )
            ]
        )
        await session.commit()


async def sync(
    engine: AsyncEngine, github: FakeGitHub, repos: dict[str, str], **kwargs: Any
) -> dict[str, Any]:
    async with github.client() as http:
        return await arch_doc.run(
            make_session_factory(engine),
            repos,
            arch_doc.AppAuth("42", PEM),
            NOW,
            http=http,
            **kwargs,
        )


def test_stale_needs_a_recent_checked_date() -> None:
    today = date(2026, 12, 5)
    assert arch_doc.checked_on(DRAFT) == date(2026, 12, 1)
    assert not arch_doc.is_stale(DRAFT, today)
    assert arch_doc.is_stale("最后核对：2026-11-01", today)
    assert arch_doc.is_stale("没有核对日期", today)
    assert arch_doc.is_stale("最后核对：2026-13-40", today)


async def test_changed_draft_is_merged_as_a_single_file_pr(db_engine: AsyncEngine, agent) -> None:
    await seed(db_engine)
    github = FakeGitHub("旧内容\n")
    report = await sync(db_engine, github, {"erp": "acme/erp"})

    erp = report["bots"]["erp"]
    assert erp == {
        "repo": "acme/erp",
        "checked": "2026-12-01",
        "stale": False,
        "status": "merged",
        "pr": 9,
        "commit": "m1",
    }
    (tree,) = github.did("POST", "/git/trees")
    assert tree == {"base_tree": "t0", "tree": [rules_backup.upsert(arch_doc.TARGET, DRAFT)]}
    (commit,) = github.did("POST", "/git/commits")
    assert commit["parents"] == ["c0"]
    (merge,) = github.did("PUT", "/merge")
    assert merge["sha"] == "c1" and merge["merge_method"] == "squash"
    assert github.did("DELETE", f"/git/refs/heads/{arch_doc.BRANCH}")


async def test_same_content_does_nothing(db_engine: AsyncEngine, agent) -> None:
    await seed(db_engine)
    github = FakeGitHub(DRAFT)
    report = await sync(db_engine, github, {"erp": "acme/erp"})

    assert report["bots"]["erp"]["status"] == "unchanged"
    assert not [c for c in github.calls if c[0] in ("POST", "PUT", "PATCH") and "/repos/" in c[1]]


async def test_reuses_open_pr_and_refuses_extra_files(db_engine: AsyncEngine, agent) -> None:
    await seed(db_engine)
    github = FakeGitHub(
        "旧内容\n",
        branch_exists=True,
        open_pr=True,
        pr_files=(arch_doc.TARGET, "internal/app.go"),
    )
    report = await sync(db_engine, github, {"erp": "acme/erp"})

    erp = report["bots"]["erp"]
    assert erp["status"] == "refused" and erp["pr"] == 5
    assert github.did("PATCH", f"/git/refs/heads/{arch_doc.BRANCH}") == [
        {"sha": "c1", "force": True}
    ]
    assert not github.did("POST", "/pulls")
    assert not github.did("PUT", "/merge")


async def test_merge_rejected_keeps_pr_for_next_round(db_engine: AsyncEngine, agent) -> None:
    await seed(db_engine)
    github = FakeGitHub(None, merge_status=405)
    report = await sync(db_engine, github, {"erp": "acme/erp"})

    erp = report["bots"]["erp"]
    assert erp["status"] == "merge_refused" and erp["pr"] == 9
    assert "Base branch policy" in erp["reason"]
    assert not github.did("DELETE", f"/git/refs/heads/{arch_doc.BRANCH}")


async def test_skips_missing_drafts_secrets_and_inactive_bots(
    db_engine: AsyncEngine, agent
) -> None:
    await seed(db_engine)
    github = FakeGitHub("旧内容\n")
    report = await sync(
        db_engine,
        github,
        {"bi": "acme/bi", "leak": "acme/leak", "off": "acme/off", "ghost": "acme/ghost"},
    )

    bots = report["bots"]
    assert bots["bi"]["status"] == "no_draft"
    assert bots["leak"]["status"] == "refused"
    assert bots["off"]["status"] == "inactive"
    assert bots["ghost"]["status"] == "inactive"
    assert github.calls == []


async def test_dry_run_reads_without_github(db_engine: AsyncEngine, agent) -> None:
    await seed(db_engine)
    github = FakeGitHub("旧内容\n")
    report = await sync(db_engine, github, {"erp": "acme/erp"}, apply=False)

    assert report["bots"]["erp"]["status"] == "dry_run"
    assert github.calls == []


async def test_rejects_malformed_repo(db_engine: AsyncEngine, agent) -> None:
    await seed(db_engine)
    with pytest.raises(arch_doc.SyncError):
        await sync(db_engine, FakeGitHub(None), {"erp": "erp"})
