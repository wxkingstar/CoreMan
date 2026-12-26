"""员工规则文档每日备份：从节点读 AGENTS.md / docs/，经 Git Data API 一次提交到共用仓库。"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.bots import rules_backup
from coreman.core.db.models import Bot, User
from coreman.core.db.session import make_session_factory
from coreman.core.relay.agent_client import AgentError
from coreman.core.settings_store import SettingsStore
from tests.fakes.runtime_node import add_node_relay

NOW = datetime(2026, 11, 10, 3, tzinfo=UTC)
TOKEN = "ghp_" + "a" * 36


def node_files(**files: str | None) -> dict[str, Any]:
    """路径 → 文本；值为 None 表示链接。目录由路径推出。"""
    return {"git": {"initialized": False}, "files": files}


NODES: dict[str, dict[str, Any]] = {
    "/w/alpha": node_files(
        **{
            "AGENTS.md": "# Alpha\n\nSee docs/refunds.md\n",
            "CLAUDE.md": None,
            "docs/refunds.md": f"退款规则\napi_key: {'k' * 20}\n用 {TOKEN} 调用\n",
            "docs/sub/limits.yaml": "max: 3\n",
            "docs/logo.png": "binary",
            "docs/huge.md": "x" * (rules_backup.MAX_FILE_BYTES + 1),
            "notes.md": "不在备份范围",
        }
    ),
    "/w/repo": {"git": {"initialized": True, "remote": "https://example.com/r.git"}, "files": {}},
    # 节点拒绝在这个仓库里执行 git（配置了凭证助手）：它自己是仓库
    "/w/locked": {"git_error": "Git 配置含不受支持的执行或凭证设置", "files": {}},
    # 与 Git 无关的失败照常记为失败，并带上节点的说明
    "/w/foreign": {"git_error": "工作目录属于其他员工或所有权标记无效", "files": {}},
}


def entries_of(files: dict[str, str | None], directory: str) -> list[dict[str, Any]]:
    prefix = f"{directory}/" if directory else ""
    seen: dict[str, dict[str, Any]] = {}
    for path, text in files.items():
        if not path.startswith(prefix):
            continue
        head, _, rest = path[len(prefix) :].partition("/")
        full = prefix + head
        if rest:
            seen[head] = {"name": head, "path": full, "type": "directory", "size": 0}
        else:
            kind = "link" if text is None else "file"
            size = 0 if text is None else len(text.encode())
            seen[head] = {"name": head, "path": full, "type": kind, "size": size}
    return list(seen.values())


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict]]:
    calls: list[tuple[str, dict]] = []

    async def call_agent(relay, cipher, operation, payload=None):
        payload = payload or {}
        calls.append((operation, payload))
        if operation == "ping":
            return {"success": True, "workspace_protocol": 1}
        node = NODES.get(payload["working_dir"])
        if node is None:
            raise AgentError("Agent 连接失败（ConnectError）")
        if operation == "workspace-git-status":
            if "git_error" in node:
                raise AgentError(
                    "Agent 未完成操作，请查看该实例状态",
                    code="operation_failed",
                    detail=node["git_error"],
                )
            return {"success": True, **node["git"]}
        if operation == "workspace-list":
            return {"success": True, "entries": entries_of(node["files"], payload["path"])}
        if operation == "workspace-read":
            text = node["files"][payload["path"]]
            assert payload["length"] >= len(text.encode())
            binary = payload["path"].endswith(".png")
            return {"success": True, "content": None if binary else text, "eof": True}
        raise AssertionError(operation)

    monkeypatch.setattr(rules_backup, "call_agent", call_agent)
    return calls


class FakeGitHub:
    def __init__(self, tree: dict[str, str], *, empty: bool = False) -> None:
        self.tree, self.empty = tree, empty
        self.commits: list[dict[str, Any]] = []
        self.trees: list[dict[str, Any]] = []
        # 读回备份时能取到的文件内容（sha → 文本）。
        self.texts: dict[str, str] = {}
        # 更早的备份：提交时间 → 那时的目录。
        self.earlier: dict[datetime, dict[str, str]] = {}
        self.until: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer secret-token"
        path = request.url.path.removeprefix("/repos/acme/rules")
        if request.method == "GET" and path == "":
            return httpx.Response(200, json={"default_branch": "main"})
        if path == "/git/ref/heads/main":
            if self.empty:
                return httpx.Response(409, json={})
            return httpx.Response(200, json={"object": {"sha": "c0"}})
        if path == "/git/commits/c0":
            return httpx.Response(200, json={"tree": {"sha": "t0"}})
        if request.method == "GET" and path.startswith("/git/trees/"):
            sha = path.removeprefix("/git/trees/")
            held = {"t0": self.tree} | {f"t-{at:%d}": tree for at, tree in self.earlier.items()}
            tree = [{"path": p, "type": "blob", "sha": s} for p, s in held[sha].items()]
            return httpx.Response(200, json={"tree": tree, "truncated": False})
        if path.startswith("/git/blobs/"):
            text = self.texts[path.removeprefix("/git/blobs/")]
            # GitHub 给的 base64 每 60 个字符换一行。
            return httpx.Response(200, json={"content": base64.encodebytes(text.encode()).decode()})
        if path == "/commits":
            assert request.url.params["per_page"] == "1"
            self.until.append(request.url.params["until"])
            asked = datetime.fromisoformat(self.until[-1])
            found = max((at for at in self.earlier if at <= asked), default=None)
            commits = [] if found is None else [{"commit": {"tree": {"sha": f"t-{found:%d}"}}}]
            return httpx.Response(200, json=commits)
        if request.method == "POST" and path == "/git/trees":
            self.trees.append(json.loads(request.content))
            return httpx.Response(201, json={"sha": "t1"})
        if request.method == "POST" and path == "/git/commits":
            self.commits.append(json.loads(request.content))
            return httpx.Response(201, json={"sha": "c1"})
        if request.method == "PATCH" and path == "/git/refs/heads/main":
            assert json.loads(request.content) == {"sha": "c1", "force": False}
            return httpx.Response(200, json={})
        raise AssertionError(f"{request.method} {path}")

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


async def seed(engine: AsyncEngine) -> None:
    factory = make_session_factory(engine)
    async with factory() as session:
        user = User(login_name="owner", display_name="Owner", role="member", source="sync")
        session.add(user)
        await session.flush()
        relay = await add_node_relay(session)

        def bot(key: str, working_dir: str, **values: Any) -> Bot:
            return Bot(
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

        session.add_all(
            [
                bot("alpha", "/w/alpha"),
                bot("repo", "/w/repo", dev_mode=True),
                bot("offline", "/w/offline"),
                bot("locked", "/w/locked"),
                bot("foreign", "/w/foreign"),
                bot("disabled", "/w/alpha", enabled=False),
                bot("moving", "/w/alpha", workspace_state="migrating"),
            ]
        )
        await session.commit()


def test_redact_replaces_tokens_and_secret_assignments() -> None:
    text, hits = rules_backup.redact(
        f"token={TOKEN}\nPASSWORD: 'hunter2hunter2'\ntoken: 去飞书后台拿\n"
        "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n"
    )
    assert TOKEN not in text and "hunter2" not in text and "abc" not in text
    assert "token: 去飞书后台拿" in text
    assert hits == 3


# 分段拼出来：完整的样子会被代码托管平台当成真的令牌拦下。
TOKENS = {
    "github-classic": "ghp_" + "a" * 36,
    "github-fine-grained": "github_pat_" + "a1B2_" * 9,
    "gitlab": "glpat-" + "aB3-_" * 4,
    "model-service": "sk-" + "proj-" + "aB3_" * 8,
    "aws": "AKIA" + "Q3EXAMPLE7" + "ABCDEF",
    "aliyun": "LTAI" + "5tExample012",
    "slack": "xoxb-" + "123456789012-abcDEF",
}


@pytest.mark.parametrize("name", TOKENS)
@pytest.mark.parametrize("shape", ["测试令牌是{}", "用{}调用", "{}这个是测试的"])
def test_a_token_right_next_to_chinese_text_is_redacted(name: str, shape: str) -> None:
    text, hits = rules_backup.redact(shape.format(TOKENS[name]))
    assert text == shape.format(rules_backup.REDACTED) and hits == 1


def test_an_assignment_right_after_chinese_text_is_redacted() -> None:
    value = "k" * 20
    assert rules_backup.redact(f"测试用password: {value}") == ("测试用password: [REDACTED]", 1)
    # 名字后面跟着中文的写法照旧替换。
    assert rules_backup.redact(f"token值: {value}") == ("token值: [REDACTED]", 1)


def test_words_that_merely_contain_a_token_prefix_are_left_alone() -> None:
    text = "见risk-assessment-for-the-whole-platform，编号XAKIA" + "Q3EXAMPLE7" + "ABCDEF"
    assert rules_backup.redact(text) == (text, 0)


def test_plan_only_touches_collected_bots() -> None:
    same = "# A\n"
    existing = {
        "bots/a/AGENTS.md": rules_backup.blob_sha(same),
        "bots/a/docs/old.md": "x",
        "bots/b/AGENTS.md": "y",
    }
    entries = rules_backup.plan(existing, {"a": {"AGENTS.md": same, "docs/new.md": "new"}})
    assert entries == [
        {"path": "bots/a/docs/new.md", "mode": "100644", "type": "blob", "content": "new"},
        {"path": "bots/a/docs/old.md", "mode": "100644", "type": "blob", "sha": None},
    ]


async def test_backup_commits_rule_documents_once(db_engine: AsyncEngine, agent) -> None:
    await seed(db_engine)
    kept = "bots/offline/AGENTS.md"
    github = FakeGitHub({kept: "s1", "bots/alpha/docs/old.md": "s2"})
    async with github.client() as http:
        report = await rules_backup.run(
            make_session_factory(db_engine), "acme/rules", "secret-token", NOW, http=http
        )

    assert report["commit"] == "c1"
    assert report["inactive"] == 2
    assert report["bots"]["repo"] == {"status": "own_repo"}
    assert report["bots"]["offline"]["status"] == "failed"
    assert report["bots"]["locked"] == {"status": "own_repo"}
    assert report["bots"]["foreign"] == {
        "status": "failed",
        "reason": "Agent 未完成操作，请查看该实例状态：工作目录属于其他员工或所有权标记无效",
    }
    alpha = report["bots"]["alpha"]
    assert alpha["status"] == "updated" and alpha["files"] == 3 and alpha["redacted"] == 2
    assert sorted(alpha["skipped"]) == ["docs/huge.md", "docs/logo.png"]

    (tree,) = github.trees
    assert tree["base_tree"] == "t0"
    changes = {e["path"]: e.get("content", e.get("sha")) for e in tree["tree"]}
    assert set(changes) == {
        "bots/alpha/AGENTS.md",
        "bots/alpha/docs/refunds.md",
        "bots/alpha/docs/sub/limits.yaml",
        "bots/alpha/docs/old.md",
        "INDEX.md",
    }
    assert changes["bots/alpha/docs/old.md"] is None
    assert TOKEN not in changes["bots/alpha/docs/refunds.md"]
    assert "k" * 20 not in changes["bots/alpha/docs/refunds.md"]
    assert "`alpha` | 员工 alpha" in changes["INDEX.md"]
    assert "`offline` | 员工 offline" in changes["INDEX.md"]
    assert github.commits[0]["parents"] == ["c0"]
    # 链接（CLAUDE.md → AGENTS.md）与 docs/ 之外的文件不读
    read = [p["path"] for op, p in agent if op == "workspace-read"]
    assert "CLAUDE.md" not in read and "notes.md" not in read


def test_arch_status_needs_a_recent_checked_date() -> None:
    today = datetime(2026, 12, 5).date()
    fresh = rules_backup.arch_status("# 架构\n最后核对：2026-12-01（主分支 abc）\n", today)
    assert fresh == {"checked": "2026-12-01", "stale": False}
    assert rules_backup.arch_status("最后核对：2026-11-01", today)["stale"]
    assert rules_backup.arch_status("没有日期", today) == {"checked": None, "stale": True}
    assert rules_backup.arch_status("最后核对：2026-13-40", today)["checked"] is None


async def test_architecture_doc_is_backed_up_even_for_own_repo_bots(
    db_engine: AsyncEngine, agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft = "# 架构现状\n\n最后核对：2026-11-09\n\n订单同步走推送加拉取。\n"
    alpha = dict(NODES["/w/alpha"]["files"])
    alpha[rules_backup.ARCH_DRAFT] = draft
    monkeypatch.setitem(NODES, "/w/alpha", {**NODES["/w/alpha"], "files": alpha})
    repo_files = {"AGENTS.md": "# 仓库规则\n", rules_backup.ARCH_DRAFT: draft}
    monkeypatch.setitem(NODES, "/w/repo", {**NODES["/w/repo"], "files": repo_files})
    await seed(db_engine)
    # 自带仓库的员工删掉草稿后，仓库里它上一次的架构现状保留，其余文件也不碰。
    github = FakeGitHub({"bots/locked/架构现状.md": "s9"})
    async with github.client() as http:
        report = await rules_backup.run(
            make_session_factory(db_engine), "acme/rules", "secret-token", NOW, http=http
        )

    status = {"checked": "2026-11-09", "stale": False}
    assert report["bots"]["alpha"]["arch_doc"] == status
    assert report["bots"]["repo"] == {"status": "updated", "changed": 1, "arch_doc": status}
    assert report["bots"]["locked"] == {"status": "own_repo"}
    (tree,) = github.trees
    changes = {e["path"]: e.get("content", e.get("sha")) for e in tree["tree"]}
    assert changes["bots/alpha/架构现状.md"] == draft
    assert changes["bots/repo/架构现状.md"] == draft
    assert not any(p.startswith(("bots/repo/AGENTS", "bots/locked/")) for p in changes)
    assert "`repo` | 员工 repo" in changes["INDEX.md"]


def _entry(path: str, kind: str = "file") -> dict[str, Any]:
    return {"name": path.rsplit("/", 1)[-1], "path": path, "type": kind, "size": 5}


@pytest.mark.parametrize(
    ("cut", "partial", "kept", "removed"),
    [
        # 列完目录之后文件又变大了，节点只给了前一半。
        (set(), {"AGENTS.md"}, {"AGENTS.md"}, {"CLAUDE.md", "docs/gone.md", "架构现状.md"}),
        (
            set(),
            {".coreman/架构现状.md"},
            {"架构现状.md"},
            {"CLAUDE.md", "docs/gone.md"},
        ),
        # 目录里条目太多，节点只列了前面一部分。
        ({"docs"}, set(), {"docs/gone.md", "docs/sub/gone.md"}, {"CLAUDE.md", "架构现状.md"}),
        ({"docs/sub"}, set(), {"docs/sub/gone.md"}, {"CLAUDE.md", "docs/gone.md"}),
        ({".coreman"}, set(), {"架构现状.md"}, {"CLAUDE.md", "docs/gone.md"}),
        # 根目录没列全：docs/ 列到了，里面删掉的照删；没看到的 CLAUDE.md 不能算删了。
        ({""}, set(), {"CLAUDE.md"}, {"docs/gone.md", "架构现状.md"}),
    ],
)
async def test_what_was_not_read_this_time_keeps_its_last_backup(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    cut: set[str],
    partial: set[str],
    kept: set[str],
    removed: set[str],
) -> None:
    listings = {
        "": [_entry("AGENTS.md"), _entry(".coreman", "directory"), _entry("docs", "directory")],
        ".coreman": [_entry(path) for path in partial if path.startswith(".coreman/")],
        "docs": [_entry("docs/here.md"), _entry("docs/sub", "directory")],
        "docs/sub": [_entry("docs/sub/here.md")],
    }

    async def call_agent(relay, cipher, operation, payload=None):
        if operation == "ping":
            return {"workspace_protocol": 1}
        if payload["working_dir"] != "/w/alpha":
            raise AgentError("Agent 连接失败（ConnectError）")
        path = payload.get("path")
        if operation == "workspace-git-status":
            return {"initialized": False}
        if operation == "workspace-list":
            return {"entries": listings[path], "truncated": path in cut}
        return {"content": "# 规则\n", "eof": path not in partial}

    monkeypatch.setattr(rules_backup, "call_agent", call_agent)
    await seed(db_engine)
    backed_up = ["AGENTS.md", "CLAUDE.md", "架构现状.md", "docs/gone.md", "docs/sub/gone.md"]
    github = FakeGitHub({f"bots/alpha/{path}": "old" for path in backed_up})
    async with github.client() as http:
        await rules_backup.run(
            make_session_factory(db_engine), "acme/rules", "secret-token", NOW, http=http
        )

    (tree,) = github.trees
    changes = {e["path"].removeprefix("bots/alpha/"): e for e in tree["tree"]}
    assert not kept & set(changes)
    assert all(changes[path]["sha"] is None for path in removed)
    assert changes["docs/here.md"]["content"] == "# 规则\n"


@pytest.mark.parametrize("missing", ["docs", ".coreman"])
async def test_a_directory_beyond_a_cut_root_listing_keeps_its_last_backup(
    db_engine: AsyncEngine, agent, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    listed = rules_backup.call_agent

    async def call_agent(relay, cipher, operation, payload=None):
        data = await listed(relay, cipher, operation, payload)
        if operation == "workspace-list" and payload["path"] == "":
            entries = [e for e in data["entries"] if e["name"] != missing]
            return {**data, "entries": entries, "truncated": True}
        return data

    monkeypatch.setattr(rules_backup, "call_agent", call_agent)
    await seed(db_engine)
    path = "docs/refunds.md" if missing == "docs" else rules_backup.ARCH_DOC
    github = FakeGitHub({f"bots/alpha/{path}": "old"})
    async with github.client() as http:
        await rules_backup.run(
            make_session_factory(db_engine), "acme/rules", "secret-token", NOW, http=http
        )
    (tree,) = github.trees
    assert f"bots/alpha/{path}" not in {entry["path"] for entry in tree["tree"]}


async def test_dry_run_reads_but_does_not_commit(db_engine: AsyncEngine, agent) -> None:
    await seed(db_engine)
    github = FakeGitHub({})
    async with github.client() as http:
        factory = make_session_factory(db_engine)
        first = await rules_backup.run(
            factory, "acme/rules", "secret-token", NOW, apply=False, http=http
        )
    assert first["commit"] is None and first["changed_files"] > 0 and github.trees == []


async def test_run_due_waits_a_day_and_retries_failures_hourly(
    db_engine: AsyncEngine, agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(db_engine)
    factory = make_session_factory(db_engine)
    store = SettingsStore(factory, ttl_seconds=0)
    empty = FakeGitHub({}, empty=True)
    original = rules_backup.run

    async def run(*args, **kwargs):
        async with empty.client() as http:
            return await original(*args, **kwargs, http=http)

    monkeypatch.setattr(rules_backup, "run", run)
    report = await rules_backup.run_due(factory, store, "acme/rules", "secret-token", NOW)
    assert report is not None and "初始提交" in report["error"]
    later = NOW + timedelta(minutes=30)
    assert await rules_backup.run_due(factory, store, "acme/rules", "t", later) is None
    empty.empty = False
    retried = await rules_backup.run_due(
        factory, store, "acme/rules", "secret-token", NOW + timedelta(hours=1)
    )
    assert retried is not None and retried["commit"] == "c1"
    next_day = NOW + timedelta(hours=24)
    assert await rules_backup.run_due(factory, store, "acme/rules", "t", next_day) is None


async def test_rejects_malformed_repo(db_engine: AsyncEngine) -> None:
    with pytest.raises(rules_backup.BackupError):
        await rules_backup.run(make_session_factory(db_engine), "not a repo", "t", NOW)


async def test_stored_reads_one_employee_back() -> None:
    """换到旧目录上接着做时取回来的：他自己的工作说明与 docs/，不含架构现状。"""
    rules, doc = "# 甲\n", "退款规则\n" * 40
    github = FakeGitHub(
        {
            "INDEX.md": "s0",
            "bots/alpha/AGENTS.md": "s1",
            "bots/alpha/docs/sub/refunds.md": "s2",
            f"bots/alpha/{rules_backup.ARCH_DOC}": "s3",
            "bots/alphabet/AGENTS.md": "s4",
        }
    )
    github.texts = {"s1": rules, "s2": doc}
    async with github.client() as http:
        found = await rules_backup.stored("acme/rules", "secret-token", "alpha", http=http)
        assert found.files == {"AGENTS.md": rules, "docs/sub/refunds.md": doc}
        assert found.changed == frozenset() and github.until == []
        # 从没备份过的员工。
        found = await rules_backup.stored("acme/rules", "secret-token", "beta", NOW, http=http)
        assert found == rules_backup.Stored({}) and github.until == []


async def test_stored_tells_which_files_changed_since() -> None:
    """与他离开那时的备份逐个比：后来改过、新加的才算；架构现状天天在变，不算。"""
    prefix = "bots/alpha"
    github = FakeGitHub(
        {
            f"{prefix}/AGENTS.md": "s1",
            f"{prefix}/docs/refunds.md": "s2",
            f"{prefix}/docs/new.md": "s3",
            f"{prefix}/{rules_backup.ARCH_DOC}": "s9",
        }
    )
    github.texts = {"s1": "# 甲", "s2": "退款", "s3": "新的"}
    before = {f"{prefix}/AGENTS.md": "s1", f"{prefix}/docs/refunds.md": "old"}
    github.earlier = {
        NOW - timedelta(days=5): {**before, f"{prefix}/AGENTS.md": "older"},
        NOW - timedelta(days=2): {**before, f"{prefix}/{rules_backup.ARCH_DOC}": "s8"},
        NOW - timedelta(days=1): dict(github.tree),
    }
    eastern = timezone(timedelta(hours=-5))
    async with github.client() as http:

        async def changed(at: datetime) -> list[str]:
            found = await rules_backup.stored("acme/rules", "secret-token", "alpha", at, http=http)
            assert set(found.files) == {"AGENTS.md", "docs/refunds.md", "docs/new.md"}
            return sorted(found.changed)

        since = NOW - timedelta(days=1, hours=6)
        assert await changed(since) == ["docs/new.md", "docs/refunds.md"]
        # 同一个时刻，别的时区写法一样。
        assert await changed(since.astimezone(eastern)) == ["docs/new.md", "docs/refunds.md"]
        assert github.until == ["2026-11-08T21:00:00Z"] * 2
        assert await changed(NOW) == []
        assert await changed(NOW - timedelta(days=4)) == [
            "AGENTS.md",
            "docs/new.md",
            "docs/refunds.md",
        ]
        # 那时还没有备份过：都是后来的。
        assert await changed(NOW - timedelta(days=9)) == [
            "AGENTS.md",
            "docs/new.md",
            "docs/refunds.md",
        ]


async def test_assistants_are_never_read_or_published(db_engine: AsyncEngine, agent) -> None:
    """共用备份仓库人人可读：个人助理的规则不读、不提交，名字也不进 INDEX.md。"""
    from tests.integration.assistant_helpers import into_assistant

    await seed(db_engine)
    factory = make_session_factory(db_engine)
    async with factory() as session:
        owner = await session.scalar(select(User).where(User.login_name == "owner"))
        relay = await add_node_relay(session, name="assistant-pool")
        bot = Bot(
            bot_key="private",
            name="张三的助理",
            platform="feishu",
            created_by=owner.id,
            relay_server_id=relay.id,
            model="claude-sonnet-4-6",
            working_dir="/w/alpha",
            credentials_enc="unused",
        )
        session.add(bot)
        await session.commit()
        await into_assistant(session, bot, owner)
        assistant_id = str(bot.id)
    github = FakeGitHub({})
    async with github.client() as http:
        report = await rules_backup.run(factory, "acme/rules", "secret-token", NOW, http=http)
    assert "private" not in report["bots"]
    assert report["inactive"] == 2
    (tree,) = github.trees
    paths = {entry["path"] for entry in tree["tree"]}
    assert not any(path.startswith("bots/private/") for path in paths)
    index = next(e["content"] for e in tree["tree"] if e["path"] == "INDEX.md")
    assert "private" not in index and "张三的助理" not in index
    # 助理的工作目录一次也没被读过。
    assert all(payload.get("bot_id") != assistant_id for _, payload in agent)
