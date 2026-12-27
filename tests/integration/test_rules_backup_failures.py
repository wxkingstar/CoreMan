"""规则备份碰到意外：GitHub 拒收、节点没交全或不应答时怎么记、多久再试；哪些令牌不进共用仓库。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import rules_backup
from coreman.core.db.models import Bot
from coreman.core.db.session import make_session_factory
from coreman.core.settings_store import SettingsStore
from tests.integration.test_rules_backup import NOW, FakeGitHub, entries_of
from tests.integration.worker_helpers import seed_bot

REPO, SECRET = "acme/rules", "secret-token"
HALF = "# 销售\n\n只传到这"


class GitHub(FakeGitHub):
    """`broken` 是（方法，路径，怎么坏）：状态码，或连接时抛的错；没有就一切正常。"""

    broken: tuple[str, str, int | httpx.HTTPError] | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.broken is not None:
            method, path, how = self.broken
            if (request.method, request.url.path) == (method, f"/repos/{REPO}{path}"):
                if isinstance(how, int):
                    return httpx.Response(how, json={"message": "no"})
                raise how
        return super().handler(request)

    def committed(self) -> dict[str, str | None]:
        """最近一次提交改了哪些文件：路径 → 内容，删掉的是 None。"""
        return {entry["path"]: entry.get("content") for entry in self.trees[-1]["tree"]}


class Node:
    """员工所在的节点：工作目录 → 文件。`partial` 里的只读得到前半截，`cut` 里的目录没列全，
    `stuck` 里的工作目录一直不应答。"""

    def __init__(self) -> None:
        self.files: dict[str, dict[str, str | None]] = {}
        self.partial: dict[str, str] = {}
        self.cut: set[str] = set()
        self.stuck: set[str] = set()

    async def call(
        self, relay: Any, cipher: Any, operation: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if operation == "ping":
            return {"success": True, "workspace_protocol": 1}
        assert payload is not None
        if payload["working_dir"] in self.stuck:
            await asyncio.Event().wait()
        files = self.files[payload["working_dir"]]
        if operation == "workspace-git-status":
            return {"success": True, "initialized": False}
        if operation == "workspace-list":
            listed = entries_of(files, payload["path"])
            return {"success": True, "entries": listed, "truncated": payload["path"] in self.cut}
        assert operation == "workspace-read", operation
        half = self.partial.get(payload["path"])
        whole = files[payload["path"]]
        return {
            "success": True,
            "content": whole if half is None else half,
            "eof": half is None,
        }


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> Node:
    fake = Node()
    monkeypatch.setattr(rules_backup, "call_agent", fake.call)
    return fake


async def _employees(session: AsyncSession, node: Node) -> tuple[Bot, Bot]:
    """两位员工 sales_bot、stock_bot，各有一份工作说明和一篇文档。"""
    first, _, _ = await seed_bot(session)
    second = Bot(
        bot_key="stock_bot",
        platform="wecom",
        name="仓库",
        created_by=first.created_by,
        relay_server_id=first.relay_server_id,
        model=first.model,
        working_dir="/data/skills/stock_bot",
        credentials_enc=first.credentials_enc,
    )
    session.add(second)
    await session.commit()
    for bot in (first, second):
        node.files[bot.working_dir] = {
            "AGENTS.md": f"# {bot.name}\n\n只传到这里才算完整\n",
            "docs/refunds.md": "退款规则\n",
        }
    return first, second


@pytest.fixture
def due(db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> Any:
    """到点就备份一轮，请求都落在给定的假 GitHub 上。"""
    factory = make_session_factory(db_engine)
    store = SettingsStore(factory, ttl_seconds=0)
    original = rules_backup.run

    async def due(github: GitHub, after: timedelta = timedelta()) -> dict[str, Any] | None:
        async def run(*args: Any, **kwargs: Any) -> dict[str, Any]:
            async with github.client() as http:
                return await original(*args, **kwargs, http=http)

        monkeypatch.setattr(rules_backup, "run", run)
        report = await rules_backup.run_due(factory, store, REPO, SECRET, NOW + after)
        if report is not None:
            # 管理员看到的就是存下来的这一份。
            assert await store.get(rules_backup.STATE_KEY) == report
        return report

    return due


DENIED = "GitHub 拒绝访问（HTTP {}），请检查仓库名与令牌的 Contents 写权限"


@pytest.mark.parametrize(
    ("method", "path", "how", "said"),
    [
        # 读完之后别人往分支推过：不强推，更新分支被拒。
        ("PATCH", "/git/refs/heads/main", 422, "GitHub 请求失败（HTTP 422）"),
        ("GET", "/git/trees/t0", 502, "GitHub 请求失败（HTTP 502）"),
        ("GET", "", 401, DENIED.format(401)),
        ("POST", "/git/trees", 403, DENIED.format(403)),
        ("GET", "", 404, DENIED.format(404)),
        ("GET", "", httpx.ConnectError(f"Bearer {SECRET}"), "连接 GitHub 失败（ConnectError）"),
        ("POST", "/git/commits", httpx.ReadTimeout(""), "连接 GitHub 失败（ReadTimeout）"),
    ],
    ids=["pushed-over", "server-error", "expired", "read-only", "renamed", "down", "timeout"],
)
async def test_a_round_github_did_not_take_is_a_failure_and_is_retried_in_an_hour(
    db_session: AsyncSession, node: Node, due: Any, method: str, path: str, how: Any, said: str
) -> None:
    """没推上去就不能说已提交：记下原因（不带令牌），满一小时再来一遍。"""
    await _employees(db_session, node)
    github = GitHub({})
    github.broken = (method, path, how)
    report = await due(github)
    assert report == {"at": NOW.isoformat(), "repo": REPO, "error": said}
    assert SECRET not in str(report)

    github.broken = None
    assert await due(github, timedelta(minutes=59)) is None
    retried = await due(github, timedelta(hours=1))
    assert retried is not None and retried["commit"] == "c1" and "error" not in retried


async def test_a_finished_round_is_repeated_after_a_full_day(
    db_session: AsyncSession, node: Node, due: Any
) -> None:
    first, _ = await _employees(db_session, node)
    github = GitHub({})
    assert (await due(github))["commit"] == "c1"
    node.files[first.working_dir]["docs/refunds.md"] = "改过的退款规则\n"
    assert await due(github, timedelta(hours=24) - timedelta(seconds=1)) is None
    assert len(github.commits) == 1
    again = await due(github, timedelta(hours=24))
    assert again is not None and again["at"] == (NOW + timedelta(hours=24)).isoformat()
    assert len(github.commits) == 2
    assert github.committed()["bots/sales_bot/docs/refunds.md"] == "改过的退款规则\n"


async def test_a_half_read_file_is_not_published_as_the_whole_one(
    db_session: AsyncSession, node: Node, due: Any
) -> None:
    """列出之后又变长的文件只读到前半截：不当成完整内容提交，列进没备份的里面。"""
    await _employees(db_session, node)
    node.partial = {"AGENTS.md": HALF}
    github = GitHub({})
    report = await due(github)
    for key in ("sales_bot", "stock_bot"):
        assert report["bots"][key]["skipped"] == ["AGENTS.md"]
        assert report["bots"][key]["files"] == 1
    published = github.committed()
    assert HALF not in published.values()
    assert published["bots/sales_bot/docs/refunds.md"] == "退款规则\n"


async def test_a_directory_too_big_to_list_is_pointed_out(
    db_session: AsyncSession, node: Node, due: Any
) -> None:
    first, second = await _employees(db_session, node)
    node.files[first.working_dir]["docs/old/2025.md"] = "旧规则\n"
    node.cut = {"docs/old"}
    report = await due(GitHub({}))
    assert report["bots"]["sales_bot"]["skipped"] == ["docs/old/"]
    # 列出来的照样备份；别的员工没有这个目录，不受影响。
    assert report["bots"]["sales_bot"]["files"] == 3
    assert report["bots"]["stock_bot"]["skipped"] == []


async def test_an_employee_whose_node_never_answers_does_not_stop_the_round(
    db_session: AsyncSession, node: Node, due: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _ = await _employees(db_session, node)
    node.stuck = {first.working_dir}
    monkeypatch.setattr(rules_backup, "BOT_TIMEOUT_SECONDS", 0.05)
    github = GitHub({"bots/sales_bot/AGENTS.md": "s1"})
    report = await asyncio.wait_for(due(github), 10)
    assert report["bots"]["sales_bot"] == {"status": "failed", "reason": "读取超时"}
    assert report["bots"]["stock_bot"]["status"] == "updated" and report["commit"] == "c1"
    # 没读到的这位保留上一次的内容。
    published = github.committed()
    assert "bots/stock_bot/AGENTS.md" in published
    assert not any(path.startswith("bots/sales_bot/") for path in published)


# 分段拼出来：完整的样子会被代码托管平台当成真的令牌拦下。
TOKENS = {
    "github-fine-grained": "github_pat_" + "1AbC_dEf" * 8,
    "gitlab": "glpat-" + "aB3-_" * 4,
    "model-service": "sk-" + "proj-" + "aB3_" * 8,
    "aws": "AKIA" + "Q3EXAMPLE7" + "ABCDEF",
    "aliyun": "LTAI" + "5tExample012",
    **{f"slack-{kind}": f"xox{kind}-" + "123456789012-abcDEF" for kind in "abprs"},
}


@pytest.mark.parametrize("name", TOKENS)
async def test_a_bare_token_in_a_sentence_does_not_reach_the_shared_repository(
    db_session: AsyncSession, node: Node, due: Any, name: str
) -> None:
    """备份仓库是共用的：写在普通句子里、没有「token:」这类前缀的令牌也要抹掉。"""
    first, _ = await _employees(db_session, node)
    token = TOKENS[name]
    node.files[first.working_dir]["docs/api.md"] = f"调用时带上 {token} 就行。\n备用 {token} 。\n"
    github = GitHub({})
    report = await due(github)
    assert report["bots"]["sales_bot"]["redacted"] == 2
    published = github.committed()["bots/sales_bot/docs/api.md"]
    assert published == "调用时带上 [REDACTED] 就行。\n备用 [REDACTED] 。\n"


def test_words_that_only_look_like_tokens_are_kept() -> None:
    text = (
        "先看 risk-assessment-of-the-refund-process 和 task-list-for-the-warehouse-team；"
        "glpat- 开头的是 GitLab 令牌，sk- 开头的是模型服务的，AKIA、LTAI 开头的是云厂商的；"
        "xoxo-from-the-support-team 不是令牌；商品编号 AKIA12345。"
    )
    assert rules_backup.redact(text) == (text, 0)
