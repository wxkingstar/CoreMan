"""调度员知识库的一次运行：收集 → 抽取 → 过滤 → 入库 → 编译 → 检查，节点和模型都用假的。"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from coreman.core.bots import rules_backup
from coreman.core.db.models import (
    Bot,
    BotSystemGrant,
    BusinessSystem,
    ChatLog,
    CronJob,
    InboundEvent,
    KnowledgeChat,
    KnowledgeItem,
    KnowledgeQuery,
    KnowledgeRun,
    OutboxItem,
    PlatformApp,
    RelayServer,
    SystemCall,
    SystemCatalog,
    Team,
    User,
    UserIdentity,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
)
from coreman.core.db.session import make_session_factory
from coreman.core.kb import chats, extract, notify, rounds, runner, wiki
from coreman.core.relay.agent_client import AgentError
from coreman.core.settings_store import SettingsStore
from tests.fakes.runtime_node import add_node_relay

NOW = datetime(2026, 11, 28, 18, 30, tzinfo=UTC)
LEAD_DIR, ALPHA_DIR = "/w/lead", "/w/alpha"
ALPHA_RULES = "# 订单助手\n\n## 职责\n负责订单查询和退款。\n\n## 交接\n合并代码要人确认。\n"


class Node:
    """假节点：按工作目录放文件，支持列目录和读文件；编译回合直接改这里的文件。"""

    def __init__(self) -> None:
        self.files: dict[str, dict[str, str]] = {
            LEAD_DIR: {"AGENTS.md": "# 调度员\n\n人写的定位说明。\n"},
            ALPHA_DIR: {"AGENTS.md": ALPHA_RULES, "docs/refund.md": "# 退款\n原路退回。\n"},
        }
        self.session_purge = 0
        self.purged: list[str] = []

    async def call_agent(self, relay, cipher, operation, payload=None):
        payload = payload or {}
        if operation == "ping":
            return {"success": True, "workspace_protocol": 1, "session_purge": self.session_purge}
        if operation == "session-purge":
            self.purged.extend(payload["sessions"])
            return {"success": True, "removed": 1}
        files = self.files.get(payload["working_dir"])
        if files is None:
            raise AgentError("Agent 连接失败（ConnectError）")
        if operation == "workspace-git-status":
            return {"success": True, "initialized": True, "remote": "https://example.com/r.git"}
        if operation == "workspace-list":
            prefix = f"{payload['path']}/" if payload["path"] else ""
            seen: dict[str, dict[str, Any]] = {}
            for path, text in files.items():
                if not path.startswith(prefix):
                    continue
                head, _, rest = path[len(prefix) :].partition("/")
                kind = "directory" if rest else "file"
                size = 0 if rest else len(text.encode())
                seen[head] = {"name": head, "path": prefix + head, "type": kind, "size": size}
            return {"success": True, "entries": list(seen.values())}
        if operation == "workspace-read":
            return {"success": True, "content": files[payload["path"]], "eof": True}
        raise AssertionError(operation)


class Model:
    """假模型：抽取回合每个来源出一条事实；编译回合把条目写进假节点的 docs/roles.md。"""

    def __init__(self, node: Node) -> None:
        self.node = node
        self.calls: list[dict[str, Any]] = []
        self.extract_extra: list[dict[str, str]] = []
        self.leak = ""
        self.fix_works = True
        self.tidy_works = True
        self.tidy_drops = ""
        self.recheck_drops = ""
        self.purge_works = True
        self.skip_ids: set[int] = set()
        self.fail_with: Exception | None = None
        self.before_call: Any = None

    async def run_round(self, backend, *, system_prompt, content, working_dir, max_turns, **_):
        self.calls.append(
            {
                "provider": backend.provider,
                "dir": working_dir,
                "prompt": system_prompt,
                "content": content,
                "purge": _.get("purge", False),
            }
        )
        if self.before_call is not None:
            await self.before_call(len(self.calls))
        if self.fail_with is not None:
            raise self.fail_with
        if system_prompt == extract.SYSTEM_PROMPT:
            assert working_dir == extract.SCRATCH_DIR
            refs = re.search(r"可用的来源标识：(.+)", content).group(1).split("、")  # type: ignore[union-attr]
            items = [
                {
                    "kind": "process",
                    "topic": "交接",
                    "text": f"来自 {ref} 的做法：合并前要人确认。",
                    "confidence": "stated",
                    "source": ref,
                }
                for ref in refs
            ]
            extra = [{**item, "source": refs[0]} for item in self.extract_extra]
            self.extract_extra = []
            return json.dumps(items + extra, ensure_ascii=False)
        files = self.node.files[working_dir]
        if system_prompt == wiki.TIDY_PROMPT:
            if self.tidy_drops:
                files["docs/roles.md"] = "\n".join(
                    line
                    for line in files["docs/roles.md"].splitlines()
                    if self.tidy_drops not in line
                )
            if self.tidy_works:
                pages = sorted(p for p in files if p.startswith("docs/") and p != "docs/index.md")
                files["docs/index.md"] = "\n".join(
                    f"- [{page}]({page.removeprefix('docs/')})" for page in pages
                )
            return "完成"
        if system_prompt == wiki.RECHECK_PROMPT:
            if self.recheck_drops:
                files["docs/roles.md"] = "\n".join(
                    line
                    for line in files["docs/roles.md"].splitlines()
                    if self.recheck_drops not in line
                )
            return "<摘要>给 docs/roles.md 标了待确认</摘要>"
        if system_prompt == wiki.PURGE_PROMPT:
            gone = set(re.findall(r"K-\d+", content))
            if self.purge_works:
                for path, text in files.items():
                    files[path] = "\n".join(
                        line
                        for line in text.splitlines()
                        if not gone & set(re.findall(r"K-\d+", line))
                    )
                # 旧日志里留着清除记录（以前的提示要求写），核对不能把它当残留。
                log = files.get("docs/log.md", "# 编译日志")
                files["docs/log.md"] = f"{log}\n- 清除 {'、'.join(sorted(gone))}"
            return "完成"
        if system_prompt == wiki.FIX_PROMPT:
            if self.fix_works:
                files["docs/roles.md"] = files["docs/roles.md"].replace(self.leak, "")
            return "完成"
        assert system_prompt == wiki.SYSTEM_PROMPT and working_dir == LEAD_DIR
        lines = [files.get("docs/roles.md", "# 职责")]
        for line in content.splitlines():
            if line.startswith("{"):
                row = json.loads(line)
                if int(row["id"].removeprefix("K-")) not in self.skip_ids:
                    lines.append(f"- {row['text']}（{row['source']}，{row['id']}）")
        if self.leak:
            lines.append(self.leak)
        files["docs/roles.md"] = "\n".join(lines)
        return "写好了。\n<摘要>改了 docs/roles.md</摘要>"

    def of(self, prompt: str) -> list[dict[str, Any]]:
        return [call for call in self.calls if call["prompt"] == prompt]


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> Node:
    fake = Node()
    monkeypatch.setattr(rules_backup, "call_agent", fake.call_agent)
    monkeypatch.setattr(rounds, "call_agent", fake.call_agent)
    return fake


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch, node: Node) -> Model:
    fake = Model(node)
    monkeypatch.setattr(rounds, "run_round", fake.run_round)
    return fake


def task(code: str, source: str, **values: Any) -> WorkTask:
    values.setdefault("status", "done")
    values.setdefault("closed_at", NOW - timedelta(hours=3))
    return WorkTask(
        code=code,
        title=f"任务 {code}",
        source=source,
        summary="做完了",
        brief="把订单同步接上",
        requester_name="王小明",
        **values,
    )


def message(bot_id: uuid.UUID, chat_id: str, sender: str, chat_type: str = "group") -> InboundEvent:
    return InboundEvent(
        bot_id=bot_id,
        platform="feishu",
        platform_msg_id=f"om_{uuid.uuid4().hex}",
        kind="message",
        chat_type=chat_type,
        chat_id=chat_id,
        sender_platform_user_id=sender,
        payload={},
        reply_context={},
    )


async def seed(engine: AsyncEngine) -> SettingsStore:
    factory = make_session_factory(engine)
    async with factory() as session:
        team = Team(slug="ops", name_zh="运营")
        session.add(team)
        await session.flush()
        owner = User(
            login_name="owner",
            display_name="王小明",
            role="member",
            source="sync",
            position="运营负责人",
            team_id=team.id,
            email="owner@example.com",
            mobile="13800138000",
        )
        service = User(login_name="svc", display_name="服务账号", role="member", source="service")
        session.add_all([owner, service])
        await session.flush()
        claude = await add_node_relay(session, health_status="healthy")
        node_id = claude.runtime_node_id
        session.add(
            RelayServer(
                runtime_node_id=node_id,
                name="node/codex",
                model_provider="codex",
                health_status="healthy",
            )
        )

        def bot(key: str, name: str, working_dir: str, **values: Any) -> Bot:
            return Bot(
                bot_key=key,
                name=name,
                platform="feishu",
                created_by=owner.id,
                relay_server_id=claude.id,
                model="claude-sonnet-4-6",
                working_dir=working_dir,
                credentials_enc="unused",
                **values,
            )

        lead = bot("lead", "调度员", LEAD_DIR, group_role="dispatcher")
        alpha = bot("alpha", "订单助手", ALPHA_DIR, description="查订单、做退款")
        session.add_all([lead, alpha, bot("gone", "停用的", "/w/gone", enabled=False)])
        await session.flush()
        session.add(BusinessSystem(key="orders", name="订单系统", description="管订单和退款"))
        await session.flush()
        session.add(
            SystemCatalog(
                system_key="orders",
                spec_url="https://orders.example.com/openapi.json",
                status="ok",
                compiled={
                    "guide": "先查再改",
                    "modules": [{"name": "refund", "display_name": "退款", "operations": ["a"]}],
                    "operations": {"a": {"summary": "查退款单", "risk": "read"}},
                },
            )
        )
        session.add(BotSystemGrant(bot_id=alpha.id, system_key="orders"))
        root = task("T-1", "web")
        session.add(root)
        await session.flush()
        session.add_all(
            [
                task("T-2", "dispatch", chat_id="oc_group", platform="feishu"),
                # 只有一个人说过话的群、私聊：都不算多人群里发起的。
                task("T-3", "dispatch", chat_id="oc_solo", platform="feishu"),
                task("T-4", "dispatch", chat_id="oc_private", platform="feishu"),
                # 业务系统任务的镜像不读；没做完的不读。
                task("T-5", "api"),
                task("T-6", "web", status="todo", closed_at=None),
                # 子任务跟着根任务走。
                task("T-7", "agent", root_id=root.id, parent_id=root.id, assignee_bot_id=alpha.id),
                task("T-8", "agent"),
                message(lead.id, "oc_group", "u1"),
                message(lead.id, "oc_group", "u2"),
                message(lead.id, "oc_solo", "u1"),
                message(lead.id, "oc_solo", "u1"),
                message(lead.id, "oc_private", "u1", "single"),
                message(lead.id, "oc_private", "u2", "single"),
            ]
        )
        await session.commit()
    store = SettingsStore(factory)
    await runner.configure(factory, store, bot_key="lead", enabled=True)
    return store


async def items(engine: AsyncEngine) -> list[KnowledgeItem]:
    async with make_session_factory(engine)() as session:
        rows = await session.execute(select(KnowledgeItem).order_by(KnowledgeItem.id))
        return list(rows.scalars())


async def test_run_extracts_filters_compiles_and_records(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    model.extract_extra = [
        {
            "kind": "role",
            "topic": "联系人",
            "text": "退款找 someone@example.com。",
            "confidence": "stated",
        }
    ]

    report = await runner.run(factory, store, NOW)

    assert report["status"] == "ok" and report["provider"] == "claude"
    assert report["mode"] == "daily" and report["more"] is False
    assert report["sources"] == {
        "rules": {"units": 1, "batches": 1},
        "catalog": {"units": 1, "batches": 1},
        "roster": {"units": 1, "batches": 1},
        "task": {"units": 1, "batches": 1},
    }
    assert report["notes"] == {"tasks_skipped": 3}
    assert report["dropped_reasons"] == {"邮箱": 1}
    rows = await items(db_engine)
    by_ref = {row.source_ref: row for row in rows if row.status == "compiled"}
    assert set(by_ref) == {
        "rules:alpha",
        "catalog:orders",
        "roster",
        "T-1",
        "T-2",
        "T-7",
    }
    assert by_ref["T-2"].source_kind == "task"
    assert by_ref["T-2"].occurred_on is not None
    dropped = [row for row in rows if row.status == "dropped"]
    assert [(row.dropped_reason, row.text) for row in dropped] == [("邮箱", "")]
    assert report["extracted"] == 7 and report["dropped"] == 1 and report["compiled"] == 6

    extraction = model.of(extract.SYSTEM_PROMPT)
    sent = "\n".join(call["content"] for call in extraction)
    # 一个员工的几份规则文档放在同一批里。
    (rules_call,) = [call for call in extraction if "规则文档" in call["content"].split("\n")[0]]
    assert "【文件 AGENTS.md】" in rules_call["content"]
    assert "【文件 docs/refund.md】" in rules_call["content"]
    # 名录只有姓名、职位、团队；服务账号、停用的员工、承接员工自己都不在里面。
    assert "王小明（运营负责人）" in sent and "团队「运营」" in sent
    assert "owner@example.com" not in sent and "13800138000" not in sent
    assert "服务账号" not in sent and "停用的" not in sent and "AI 员工「调度员」" not in sent
    assert "可用的 AI 员工：订单助手" in sent and "orders.example.com" not in sent
    # 不够条件的任务没有交给模型。
    for code in ("T-3", "T-4", "T-5", "T-6", "T-8"):
        assert f"## {code} " not in sent
    assert "## T-7 " in sent and "上级任务：T-1" in sent and "执行：AI 员工「订单助手」" in sent

    wiki_text = model.node.files[LEAD_DIR]["docs/roles.md"]
    # 来源标记写员工名、系统名，不写标识。
    assert "（T-2，K-" in wiki_text and "（规则文档 订单助手，K-" in wiki_text
    assert "（系统目录 订单系统，K-" in wiki_text and "（名录，K-" in wiki_text
    assert model.node.files[LEAD_DIR]["AGENTS.md"].startswith("# 调度员")

    async with factory() as session:
        run = (await session.execute(select(KnowledgeRun))).scalar_one()
    assert run.status == "ok" and run.batches == 4 and run.compiled == 6
    assert run.summary == "改了 docs/roles.md" and run.finished_at is not None
    # 各阶段耗时记进运行详情；编译跑了两段，合成一项。
    phases = {"collect", "cleanup", "extract", "compile", "tidy", "publish"}
    assert set(run.detail["timings"]) == phases
    assert all(seconds >= 0 for seconds in run.detail["timings"].values())
    assert (await store.get(runner.STATE_KEY))["status"] == "ok"

    # 什么都没变：第二次不再调用模型。
    model.calls.clear()
    again = await runner.run(factory, store, NOW + timedelta(days=1))
    assert again["status"] == "ok" and again["sources"] == {} and again["batches"] == 0
    assert model.calls == []


async def test_changed_document_only_sends_the_new_section(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.run(factory, store, NOW)
    model.calls.clear()
    model.node.files[ALPHA_DIR]["AGENTS.md"] = ALPHA_RULES + "\n## 发布\n发布走发布流程。\n"

    report = await runner.run(factory, store, NOW + timedelta(days=1))

    assert report["sources"] == {"rules": {"units": 1, "batches": 1}}
    (call,) = model.of(extract.SYSTEM_PROMPT)
    assert "发布走发布流程" in call["content"] and "负责订单查询和退款" not in call["content"]
    assert report["compiled"] == 1


async def test_architecture_doc_is_read_right_after_agents_md(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    model.node.files[ALPHA_DIR][rules_backup.ARCH_DRAFT] = "# 架构现状\n订单同步走推送加拉取。\n"

    await runner.run(make_session_factory(db_engine), store, NOW)

    (rules_call,) = [
        call
        for call in model.of(extract.SYSTEM_PROMPT)
        if "规则文档" in call["content"].split("\n")[0]
    ]
    text = rules_call["content"]
    assert "推送加拉取" in text
    assert text.index("【文件 AGENTS.md】") < text.index(f"【文件 {rules_backup.ARCH_DOC}】")
    assert text.index(f"【文件 {rules_backup.ARCH_DOC}】") < text.index("【文件 docs/refund.md】")


async def test_changed_architecture_doc_gets_the_wiki_rechecked_once(
    db_engine: AsyncEngine, model, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    doc = "# 架构现状\n最后核对：2026-11-27\n订单同步走推送加拉取。\n"
    model.node.files[ALPHA_DIR][rules_backup.ARCH_DRAFT] = doc

    # 到了一次的上限：留到下次。
    limit = wiki.RECHECK_PER_RUN
    monkeypatch.setattr(wiki, "RECHECK_PER_RUN", 0)
    first = await runner.run(factory, store, NOW)
    assert model.of(wiki.RECHECK_PROMPT) == [] and first["rechecked"] == []
    monkeypatch.setattr(wiki, "RECHECK_PER_RUN", limit)

    model.calls.clear()
    report = await runner.run(factory, store, NOW + timedelta(days=1))
    (call,) = model.of(wiki.RECHECK_PROMPT)
    assert call["dir"] == LEAD_DIR
    assert "AI 员工「订单助手」" in call["content"] and "推送加拉取" in call["content"]
    assert report["rechecked"] == ["alpha"] and report["status"] == "ok"
    assert "按「订单助手」的架构现状复核" in report["summary"]
    assert report["timings"].get("recheck") is not None

    # 文档没变：不再复核。
    model.calls.clear()
    await runner.run(factory, store, NOW + timedelta(days=2))
    assert model.of(wiki.RECHECK_PROMPT) == []

    # 文档变了：再复核一次。
    model.node.files[ALPHA_DIR][rules_backup.ARCH_DRAFT] = doc + "退款走原路退回。\n"
    model.calls.clear()
    await runner.run(factory, store, NOW + timedelta(days=3))
    assert len(model.of(wiki.RECHECK_PROMPT)) == 1

    # 复核规则改版：文档没变也按新规则再做一次。
    monkeypatch.setattr(wiki, "RECHECK_RULES", wiki.RECHECK_RULES + "-next")
    model.calls.clear()
    await runner.run(factory, store, NOW + timedelta(days=4))
    assert len(model.of(wiki.RECHECK_PROMPT)) == 1


async def test_recheck_that_loses_a_citation_needs_review(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    model.node.files[ALPHA_DIR][rules_backup.ARCH_DRAFT] = "# 架构现状\n订单同步走推送加拉取。\n"
    model.recheck_drops = "（名录，K-"

    report = await runner.run(factory, store, NOW)

    (lost,) = [item for item in await items(db_engine) if item.source_ref == "roster"]
    assert report["status"] == "needs_review" and report["lost"] == [lost.id]


async def test_preview_reads_sources_but_calls_no_model(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)

    report = await runner.run(factory, store, NOW, apply=False)

    assert report["preview"] is True and report["sources"]["task"]["batches"] == 1
    assert model.calls == [] and await items(db_engine) == []
    async with factory() as session:
        assert (await session.execute(select(KnowledgeRun))).first() is None
    assert await store.get(runner.STATE_KEY) is None


async def over_quota(engine: AsyncEngine, *providers: str) -> None:
    async with make_session_factory(engine)() as session:
        await session.execute(
            update(RelayServer)
            .where(RelayServer.model_provider.in_(providers))
            .values(
                rate_limit_7d_used_pct=Decimal(90),
                rate_limit_7d_resets_at=datetime.now(UTC) + timedelta(days=2),
            )
        )
        await session.commit()


async def test_falls_back_to_codex_when_claude_is_over_quota(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    await over_quota(db_engine, "claude")

    report = await runner.run(make_session_factory(db_engine), store, NOW)

    assert report["status"] == "ok" and report["provider"] == "codex"
    assert {call["provider"] for call in model.calls} == {"codex"}


async def test_skips_without_touching_progress_when_no_backend_has_quota(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    await over_quota(db_engine, "claude", "codex")
    factory = make_session_factory(db_engine)

    report = await runner.run(factory, store, NOW)

    assert report["status"] == "skipped" and "额度超过阈值" in report["error"]
    assert model.calls == [] and await items(db_engine) == []
    assert await store.get(runner.CURSOR_PREFIX + "task") is None
    async with factory() as session:
        run = (await session.execute(select(KnowledgeRun))).scalar_one()
    assert run.status == "skipped" and run.finished_at is not None


async def test_leak_in_wiki_is_fixed_or_flagged(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    model.leak = "- 联系 13800138000"

    fixed = await runner.run(factory, store, NOW)

    assert fixed["status"] == "ok" and fixed["hits"] == []
    assert len(model.of(wiki.FIX_PROMPT)) == 1
    assert "docs/roles.md 第" in model.of(wiki.FIX_PROMPT)[0]["content"]
    assert "13800138000" not in model.node.files[LEAD_DIR]["docs/roles.md"]

    # 修不掉：标成需要人看，命中的位置记下来。
    model.fix_works = False
    model.calls.clear()
    model.node.files[ALPHA_DIR]["docs/refund.md"] = "# 退款\n原路退回。\n\n## 时限\n七天内。\n"
    flagged = await runner.run(factory, store, NOW + timedelta(days=1))

    assert flagged["status"] == "needs_review"
    assert [hit["rule"] for hit in flagged["hits"]] == ["手机号"]
    assert len(model.of(wiki.FIX_PROMPT)) == wiki.MAX_FIXES


async def test_item_never_cited_is_given_up_after_a_few_attempts(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    model.skip_ids = {1}

    for day in range(wiki.MAX_ATTEMPTS):
        await runner.run(factory, store, NOW + timedelta(days=day))

    first = (await items(db_engine))[0]
    assert (first.status, first.dropped_reason, first.attempts) == (
        "dropped",
        runner.NOT_COMPILED,
        wiki.MAX_ATTEMPTS,
    )


async def test_round_failure_keeps_progress_for_the_next_run(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    model.fail_with = rounds.RoundError("运行时报错：节点离线")

    failed = await runner.run(factory, store, NOW)

    assert failed["status"] == "failed" and "节点离线" in failed["error"]
    assert await items(db_engine) == [] and await store.get(runner.CURSOR_PREFIX + "rules") is None
    model.fail_with = None
    report = await runner.run(factory, store, NOW + timedelta(hours=1))
    assert report["status"] == "ok" and report["compiled"] == 6


async def test_unexpected_error_still_closes_the_run(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    model.fail_with = RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await runner.run(factory, store, NOW)

    async with factory() as session:
        run = (await session.execute(select(KnowledgeRun))).scalar_one()
    assert (run.status, run.error) == ("failed", "RuntimeError") and run.finished_at is not None
    model.fail_with = None
    assert (await runner.run(factory, store, NOW + timedelta(hours=1)))["status"] == "ok"


async def test_cold_start_resets_progress_and_ends_itself(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.run(factory, store, NOW)
    model.calls.clear()

    partial = await runner.run(factory, store, NOW + timedelta(days=1), cold_start=True, limit=2)

    assert partial["mode"] == "cold_start" and partial["more"] is True and partial["batches"] == 2
    assert await store.get(runner.COLD_KEY) is True
    rest = await runner.run(factory, store, NOW + timedelta(days=2))
    assert rest["mode"] == "cold_start" and rest["more"] is False and rest["batches"] == 2
    assert await store.get(runner.COLD_KEY) is False


async def test_only_a_dispatcher_can_hold_the_knowledge_base(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)

    with pytest.raises(runner.KnowledgeError, match="必须是调度员"):
        await runner.configure(factory, store, bot_key="alpha")
    with pytest.raises(runner.KnowledgeError, match="没有标识为"):
        await runner.configure(factory, store, bot_key="nobody")
    async with factory() as session:
        await session.execute(update(Bot).where(Bot.bot_key == "lead").values(enabled=False))
        await session.commit()
    with pytest.raises(runner.KnowledgeError, match="已停用"):
        await runner.run(factory, store, NOW)
    report = await runner.run_due(factory, store, NOW)
    assert report is not None and report["status"] == "failed"
    status = await runner.status(factory, store)
    assert status["bot_key"] == "lead" and status["bot_problem"] == "承接知识库的 AI 员工已停用"


async def test_run_due_respects_switch_and_schedule(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.configure(factory, store, enabled=False)
    assert await runner.run_due(factory, store, NOW) is None
    await runner.configure(factory, store, enabled=True, hour=2, timezone="Asia/Shanghai")

    first = await runner.run_due(factory, store, NOW)

    assert first is not None and first["status"] == "ok"
    assert await runner.run_due(factory, store, NOW + timedelta(minutes=20)) is None
    assert await runner.run_due(factory, store, NOW + timedelta(days=1)) is not None


async def test_stops_between_batches_once_quota_crosses_the_threshold(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)

    async def burn(call: int) -> None:
        # 第二批跑的时候额度用过了线：第三批不该再开始。
        if call == 2:
            await over_quota(db_engine, "claude", "codex")

    model.before_call = burn

    report = await runner.run(factory, store, NOW)

    assert report["status"] == "ok" and report["batches"] == 2 and report["more"] is True
    assert "中途停下" in report["error"] and "额度超过阈值" in report["error"]
    assert report["compiled"] == 0 and model.of(wiki.SYSTEM_PROMPT) == []
    assert {row.status for row in await items(db_engine)} == {"pending"}
    # 额度恢复后接着做：前两批不重抽，之前抽出的条目一起编译。
    model.before_call = None
    async with factory() as session:
        await session.execute(update(RelayServer).values(rate_limit_7d_used_pct=Decimal(10)))
        await session.commit()
    rest = await runner.run(factory, store, NOW + timedelta(hours=1))
    assert rest["status"] == "ok" and rest["batches"] == 2 and rest["more"] is False
    assert rest["compiled"] == 6


class FakeStream:
    """假的运行时客户端：吐出给定的事件。"""

    def __init__(self, events: list[Any]) -> None:
        self.events = events

    async def chat_stream(self, request, *, total_timeout):
        for event in self.events:
            yield event

    async def aclose(self) -> None:
        return None


async def test_round_records_the_quota_it_brings_back(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.relay import probe
    from coreman.core.relay.sse import FinishEvent, RateLimitEvent, TextDelta

    factory = make_session_factory(db_engine)
    async with factory() as session:
        relay = await add_node_relay(session, health_status="healthy")
        await session.commit()
        relay_id = relay.id
    # 保存额度按真实时钟丢弃「来自未来」的观测，所以这里用真实的现在。
    real_now = datetime.now(UTC)
    resets = (real_now + timedelta(days=2)).isoformat()
    limits = {
        "five_hour": {"used_percentage": 12, "resets_at": resets},
        "seven_day": {"used_percentage": 96, "resets_at": resets},
    }
    events = [TextDelta("好"), RateLimitEvent(limits), FinishEvent("stop")]
    monkeypatch.setattr(probe, "make_client", lambda relay: FakeStream(events))
    backend = rounds.Backend(relay=relay, provider="claude", model="m")

    text = await rounds.run_round(
        backend,
        system_prompt="s",
        content="c",
        working_dir="w",
        max_turns=1,
        limit_seconds=5,
        factory=factory,
    )

    assert text == "好"
    async with factory() as session:
        saved = await session.get(RelayServer, relay_id)
        assert saved is not None and saved.rate_limit_7d_used_pct == Decimal(96)
        assert saved.rate_limit_5h_used_pct == Decimal(12)
        assert rounds.within_quota(saved, {"seven_day": 95, "five_hour": 80}, real_now) is False
    # 格式不对的额度不影响这一轮，也不改已有记录。
    monkeypatch.setattr(
        probe,
        "make_client",
        lambda relay: FakeStream(
            [TextDelta("行"), RateLimitEvent({"seven_day": "?"}), FinishEvent("stop")]
        ),
    )
    again = await rounds.run_round(
        backend,
        system_prompt="s",
        content="c",
        working_dir="w",
        max_turns=1,
        limit_seconds=5,
        factory=factory,
    )
    assert again == "行"
    async with factory() as session:
        saved = await session.get(RelayServer, relay_id)
        assert saved is not None and saved.rate_limit_7d_used_pct == Decimal(96)


async def test_round_asks_the_node_to_drop_its_session_record(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.relay import probe
    from coreman.core.relay.sse import FinishEvent, TextDelta

    factory = make_session_factory(db_engine)
    async with factory() as session:
        relay = await add_node_relay(session, health_status="healthy")
        await session.commit()
    seen: list[Any] = []

    class Recording(FakeStream):
        async def chat_stream(self, request, *, total_timeout):
            seen.append(request.session_id)
            async for event in super().chat_stream(request, total_timeout=total_timeout):
                yield event

    calls: list[tuple[str, dict[str, Any]]] = []

    async def call_agent(relay, cipher, operation, payload=None):
        calls.append((operation, payload or {}))
        if operation == "session-purge":
            raise AgentError("节点操作失败")
        return {"success": True}

    monkeypatch.setattr(
        probe, "make_client", lambda relay: Recording([TextDelta("好"), FinishEvent("stop")])
    )
    monkeypatch.setattr(rounds, "call_agent", call_agent)
    backend = rounds.Backend(relay=relay, provider="claude", model="m")
    common = {"system_prompt": "s", "content": "c", "max_turns": 1, "limit_seconds": 5}

    assert await rounds.run_round(backend, working_dir="w", **common) == "好"
    assert seen == [""] and calls == []

    # 一次性的会话标识；节点删不掉也不影响这一轮的结果。
    assert await rounds.run_round(backend, working_dir="w", purge=True, **common) == "好"
    assert uuid.UUID(seen[1])
    assert calls == [("session-purge", {"working_dir": "w", "sessions": [seen[1]]})]


def spoken(text: str, sender: str, kind: str = "user") -> dict[str, Any]:
    return {
        "sender": {"sender_type": kind, "platform_user_id": sender},
        "parts": [{"type": "text", "text": text}],
    }


LONG = (
    "订单同步这件事以后由订单助手负责接口对接，运营这边只提需求和验收，"
    "遇到口径不一致的地方由运营负责人拍板。接口文档以订单系统的为准，下游各系统按它适配；"
    "改接口之前先在这个群里说一声，等运营负责人确认以后再动，验收通过才算做完。"
)
YESTERDAY = NOW - timedelta(hours=10)


async def seed_groups(engine: AsyncEngine) -> None:
    """昨天的群对话：一个正常的群、一个外部群、一个群名敏感的群，外加私聊。"""
    async with make_session_factory(engine)() as session:
        bots = {row.bot_key: row for row in (await session.execute(select(Bot))).scalars()}
        owner = (await session.execute(select(User).where(User.login_name == "owner"))).scalar_one()
        session.add(UserIdentity(user_id=owner.id, platform="feishu", platform_user_id="u1"))

        def said(bot: str, chat: str, msg: str, payload: dict[str, Any], **values: Any):
            return InboundEvent(
                bot_id=bots[bot].id,
                platform="feishu",
                platform_msg_id=msg,
                kind="message",
                chat_type=values.pop("chat_type", "group"),
                chat_id=chat,
                sender_platform_user_id=payload["sender"]["platform_user_id"],
                payload=payload,
                reply_context={},
                received_at=values.pop("at", YESTERDAY),
            )

        def answered(chat: str, answer: str, **values: Any) -> ChatLog:
            return ChatLog(
                bot_id=bots["alpha"].id,
                bot_key="alpha",
                platform="feishu",
                user_name="王小明",
                chat_type="group",
                chat_id=chat,
                message_type="text",
                message_content="问一下",
                response_content=answer,
                status="success",
                request_at=YESTERDAY + timedelta(minutes=2),
                response_at=YESTERDAY + timedelta(minutes=3),
                **values,
            )

        first, second = spoken(LONG, "u1"), spoken("好的，就这么定。" + LONG, "u2")
        session.add_all(
            [
                # 同一条消息被两个 AI 员工各收到一次。
                said("lead", "oc_group", "om_1", first),
                said("alpha", "oc_group", "om_1", first),
                said("lead", "oc_group", "om_2", second, at=YESTERDAY + timedelta(minutes=1)),
                said("lead", "oc_group", "om_3", spoken("卡片", "", "bot")),
                answered("oc_group", "收到，订单同步由我来接。"),
                answered("oc_group", "这是只给本人看的回复", private=True),
                said("lead", "oc_ext", "om_4", spoken(LONG, "u1")),
                said("lead", "oc_ext", "om_5", spoken(LONG, "u2")),
                said("lead", "oc_hr", "om_6", spoken(LONG, "u1")),
                said("lead", "oc_hr", "om_7", spoken(LONG, "u2")),
                said("lead", "oc_solo", "om_8", spoken(LONG, "u1")),
                said(
                    "lead", "oc_p2p", "om_9", spoken("私聊里的话" + LONG, "u1"), chat_type="single"
                ),
            ]
        )
        await session.commit()


@pytest.fixture
def group_info(monkeypatch: pytest.MonkeyPatch) -> dict[str, chats.Info | None]:
    known: dict[str, chats.Info | None] = {
        "oc_group": chats.Info(name="订单对接", external=False, humans=2),
        "oc_ext": chats.Info(name="供应商沟通", external=True, humans=5),
        "oc_hr": chats.Info(name="人事绩效沟通", external=False, humans=3),
        "oc_solo": chats.Info(name="我的小群", external=False, humans=1),
    }

    async def lookup(cipher, bot, chat_id):
        return known.get(chat_id)

    monkeypatch.setattr(chats, "lookup", lookup)
    return known


CIPHER: Any = object()


async def test_group_dialogs_are_read_only_from_ordinary_internal_groups(
    db_engine: AsyncEngine, model, group_info
) -> None:
    store = await seed(db_engine)
    await seed_groups(db_engine)
    factory = make_session_factory(db_engine)

    # 节点还不能删会话记录：群对话不读，并说明原因。
    old = await runner.run(factory, store, NOW, apply=False, cipher=CIPHER)
    assert "group" not in old["sources"] and old["notes"]["group_needs_node_upgrade"] == 1
    # 没给密钥（查不了群信息）：也不读。
    model.node.session_purge = 1
    assert "group" not in (await runner.run(factory, store, NOW, apply=False))["sources"]

    report = await runner.run(factory, store, NOW, cipher=CIPHER)

    assert report["status"] == "ok" and report["sources"]["group"] == {"units": 1, "batches": 1}
    assert report["notes"]["group_skipped_external"] == 1
    assert report["notes"]["group_skipped_sensitive_name"] == 1
    assert report["notes"]["group_skipped_solo"] == 1
    extraction = model.of(extract.SYSTEM_PROMPT)
    assert all(call["purge"] for call in extraction)
    (call,) = [item for item in extraction if "工作群" in item["content"]]
    text = call["content"]
    assert "可用的来源标识：群聊 2026-11-28" in text and "oc_group" not in text
    assert text.count("王小明：订单同步这件事") == 1
    assert "同事 1：好的，就这么定。" in text and "AI 员工「订单助手」：收到" in text
    assert "只给本人看" not in text and "卡片" not in text
    sent = "\n".join(item["content"] for item in extraction)
    assert "私聊里的话" not in sent and "供应商" not in sent
    (row,) = [item for item in await items(db_engine) if item.source_kind == "group"]
    assert row.source_ref == "group:feishu:oc_group:2026-11-28" and row.status == "compiled"
    assert row.occurred_on is not None and row.occurred_on.isoformat() == "2026-11-28"
    assert "（群聊 2026-11-28，K-" in model.node.files[LEAD_DIR]["docs/roles.md"]
    assert "oc_group" not in model.node.files[LEAD_DIR]["docs/roles.md"]
    assert await store.get(runner.CURSOR_PREFIX + "group") == {"feishu:oc_group": "2026-11-28"}
    states = {row["chat_id"]: row["state"] for row in await runner.chat_rows(factory)}
    assert states == {
        "oc_group": "scanning",
        "oc_ext": "external",
        "oc_hr": "sensitive_name",
        "oc_solo": "solo",
    }

    # 读过的日子不再读；查不到群信息的群按外部群处理。
    group_info["oc_group"] = None
    again = await runner.run(factory, store, NOW + timedelta(days=1), cipher=CIPHER)
    assert "group" not in again["sources"]


async def test_blocking_a_group_purges_what_came_from_it(
    db_engine: AsyncEngine, model, group_info
) -> None:
    store = await seed(db_engine)
    await seed_groups(db_engine)
    factory = make_session_factory(db_engine)
    model.node.session_purge = 1
    await runner.run(factory, store, NOW, cipher=CIPHER)
    (row,) = [item for item in await items(db_engine) if item.source_kind == "group"]
    marker = f"K-{row.id}）"
    assert marker in model.node.files[LEAD_DIR]["docs/roles.md"]

    async with factory() as session:
        owner = (
            await session.execute(select(User.id).where(User.login_name == "owner"))
        ).scalar_one()
    assert await runner.exclude_chat(factory, store, "feishu", "oc_group", actor_id=owner) == 1

    (gone,) = [item for item in await items(db_engine) if item.source_kind == "group"]
    assert gone.status == "purged" and gone.text == ""
    assert (await runner.status(factory, store))["purge_pending"] is True
    # 还没到每天的运行时间，也马上清。
    report = await runner.run_due(factory, store, NOW + timedelta(minutes=10), cipher=CIPHER)
    assert report is not None and report["mode"] == "purge" and report["purged"] == 1
    assert marker not in model.node.files[LEAD_DIR]["docs/roles.md"]
    assert f"- K-{row.id}" in model.of(wiki.PURGE_PROMPT)[0]["content"]
    assert (await runner.status(factory, store))["purge_pending"] is False
    assert await runner.run_due(factory, store, NOW + timedelta(minutes=20)) is None
    async with factory() as session:
        chat = await session.get(KnowledgeChat, ("feishu", "oc_group"))
        assert chat is not None and chat.manual and chat.excluded_by == owner
        session.add(
            InboundEvent(
                bot_id=row.bot_id,
                platform="feishu",
                platform_msg_id="om_later",
                kind="message",
                chat_type="group",
                chat_id="oc_group",
                sender_platform_user_id="u1",
                payload=spoken(LONG + LONG, "u1"),
                reply_context={},
                received_at=NOW + timedelta(hours=1),
            )
        )
        await session.commit()

    # 黑名单里的群不再读。
    later = await runner.run(factory, store, NOW + timedelta(days=1), cipher=CIPHER)
    assert "group" not in later["sources"] and later["notes"]["group_skipped_manual"] == 1

    # 移出黑名单：只读移出之后的日子。
    assert await runner.include_chat(factory, store, "feishu", "oc_group") is True
    assert await runner.include_chat(factory, store, "feishu", "oc_group") is False
    async with factory() as session:
        chat = await session.get(KnowledgeChat, ("feishu", "oc_group"))
        assert chat is not None and not chat.manual and chat.scan_from is not None
    resumed = await runner.run(factory, store, NOW + timedelta(days=1), cipher=CIPHER)
    assert "group" not in resumed["sources"]


async def test_purge_that_leaves_traces_is_flagged_and_not_retried_every_few_minutes(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.run(factory, store, NOW)
    target = next(item for item in await items(db_engine) if item.source_ref == "T-1")
    model.purge_works = False
    model.calls.clear()

    assert await runner.purge_items(factory, store, [target.id, 999_999]) == 1
    report = await runner.cleanup(factory, store, NOW + timedelta(minutes=5))

    assert report is not None and report["status"] == "needs_review"
    assert report["purge_left"] == [target.id]
    assert len(model.of(wiki.PURGE_PROMPT)) == 1 + wiki.MAX_FIXES
    assert await runner.cleanup(factory, store, NOW + timedelta(minutes=15)) is None
    # 每日运行里再试一次，这次清掉了。
    model.purge_works = True
    daily = await runner.run(factory, store, NOW + timedelta(days=1))
    assert daily["status"] == "ok" and daily["purged"] == 1
    assert f"K-{target.id}）" not in model.node.files[LEAD_DIR]["docs/roles.md"]


async def test_dead_run_is_closed_and_a_live_one_blocks(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    async with factory() as session:
        lead = (await session.execute(select(Bot).where(Bot.bot_key == "lead"))).scalar_one()
        live = KnowledgeRun(bot_id=lead.id, mode="daily", heartbeat_at=datetime.now(UTC))
        session.add(live)
        await session.commit()
        live_id = live.id

    with pytest.raises(runner.KnowledgeError, match="已有一次"):
        await runner.run(factory, store, NOW)

    # 心跳停了：按中断收尾，新的运行照常开始。
    async with factory() as session:
        await session.execute(
            update(KnowledgeRun)
            .where(KnowledgeRun.id == live_id)
            .values(heartbeat_at=datetime.now(UTC) - 2 * runner.STALE_RUNNING)
        )
        await session.commit()
    report = await runner.run(factory, store, NOW)
    assert report["status"] == "ok"
    async with factory() as session:
        dead = await session.get(KnowledgeRun, live_id)
        assert dead is not None and dead.status == "failed" and dead.error == runner.INTERRUPTED
        done = (
            await session.execute(select(KnowledgeRun).where(KnowledgeRun.id != live_id))
        ).scalar_one()
        assert done.heartbeat_at is not None


async def test_no_backend_means_no_source_is_read(
    db_engine: AsyncEngine, model, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = await seed(db_engine)
    await over_quota(db_engine, "claude", "codex")

    async def collect(*args: Any, **kwargs: Any):
        raise AssertionError("没有后端时不该读来源")

    monkeypatch.setattr(runner, "collect", collect)

    report = await runner.run(make_session_factory(db_engine), store, NOW)

    assert report["status"] == "skipped" and report["sources"] == {}


async def test_items_left_from_last_time_are_compiled_before_new_material(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    async with factory() as session:
        lead = (await session.execute(select(Bot).where(Bot.bot_key == "lead"))).scalar_one()
        session.add(
            KnowledgeItem(
                bot_id=lead.id,
                kind="role",
                topic="遗留",
                text="上次抽出来还没编进去的一条。",
                source_kind="task",
                source_ref="T-1",
            )
        )
        await session.commit()

    report = await runner.run(factory, store, NOW)

    kinds = [call["prompt"] for call in model.calls]
    assert kinds[0] == wiki.SYSTEM_PROMPT and "上次抽出来还没编进去" in model.calls[0]["content"]
    assert kinds.index(extract.SYSTEM_PROMPT) == 1
    assert report["compiled"] == 7


async def test_structure_problems_get_one_tidy_round_and_are_reported(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)

    fixed = await runner.run(factory, store, NOW)

    # 新写出来的页没有登记到目录：整理回合补上。
    assert len(model.of(wiki.TIDY_PROMPT)) == 1
    assert "docs/roles.md：没有任何页面链接到它" in model.of(wiki.TIDY_PROMPT)[0]["content"]
    assert fixed["lint"] == [] and fixed["status"] == "ok"

    # 修不好的问题：报告出来，试过几次就不再每晚重试。
    model.tidy_works = False
    del model.node.files[LEAD_DIR]["docs/index.md"]
    for day in range(1, 5):
        model.calls.clear()
        report = await runner.run(factory, store, NOW + timedelta(days=day))
        assert [item["kind"] for item in report["lint"]] == ["orphan"]
        assert len(model.of(wiki.TIDY_PROMPT)) == (1 if day <= runner.TIDY_TRIES else 0)
        assert report["status"] == "ok"


async def test_tidy_round_that_loses_a_citation_needs_review(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    model.tidy_drops = "（名录，K-"

    report = await runner.run(factory, store, NOW)

    (lost,) = [item for item in await items(db_engine) if item.source_ref == "roster"]
    assert report["status"] == "needs_review" and report["lost"] == [lost.id]


async def seed_admins(engine: AsyncEngine) -> None:
    async with make_session_factory(engine)() as session:
        admin = User(login_name="root", display_name="管理员", role="platform_admin", source="sync")
        session.add(admin)
        await session.flush()
        session.add_all(
            [
                UserIdentity(user_id=admin.id, platform="feishu", platform_user_id="u_admin"),
                PlatformApp(
                    platform="feishu", name="通知应用", capabilities=["notify"], secret_enc="unused"
                ),
            ]
        )
        await session.commit()


@pytest.mark.parametrize(
    ("recipient", "expected"), [(None, ["amy", "u_admin"]), ("root", ["u_admin"]), ("lee", [])]
)
async def test_review_recipients(db_engine: AsyncEngine, model, recipient, expected) -> None:
    store = await seed(db_engine)
    await seed_admins(db_engine)
    async with make_session_factory(db_engine)() as session:
        for login, role in (("amy", "ai_committee"), ("lee", "team_lead")):
            user = User(login_name=login, display_name=login, role=role, source="sync")
            session.add(user)
            await session.flush()
            session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=login))
        await session.commit()

        if recipient:
            uid = await session.scalar(select(User.id).where(User.login_name == recipient))
            await store.set(notify.RECIPIENT_KEY, str(uid))

    await runner.run(make_session_factory(db_engine), store, NOW)

    async with make_session_factory(db_engine)() as session:
        rows = await session.execute(select(OutboxItem).where(OutboxItem.kind == "notify"))
        to = sorted(row.target["platform_user_id"] for row in rows.scalars())
    assert to == expected


async def notices(engine: AsyncEngine) -> list[str]:
    async with make_session_factory(engine)() as session:
        rows = await session.execute(
            select(OutboxItem).where(OutboxItem.kind == "notify").order_by(OutboxItem.id)
        )
        return [row.payload["content"] for row in rows.scalars()]


async def test_review_goes_to_platform_admins_after_a_run_that_changed_something(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    await seed_admins(db_engine)
    factory = make_session_factory(db_engine)

    await runner.run(factory, store, NOW)

    (first,) = await notices(db_engine)
    assert "并入 Wiki 6 条" in first and "改了 docs/roles.md" in first
    assert "2026-11-29 的运行：正常完成" in first
    # 什么都没变的一次运行不打扰人。
    await runner.run(factory, store, NOW + timedelta(days=1))
    assert len(await notices(db_engine)) == 1

    # 关掉审阅通知后，需要人看的问题照样发。
    await runner.configure(factory, store, review="off")
    model.leak, model.fix_works = "- 联系 13800138000", False
    model.node.files[ALPHA_DIR]["docs/refund.md"] = "# 退款\n原路退回。\n\n## 时限\n七天内。\n"
    await runner.run(factory, store, NOW + timedelta(days=2))
    alert = (await notices(db_engine))[-1]
    assert "需要处理：编译后检查仍有 1 处命中规则过滤" in alert and "手机号" in alert
    assert "13800138000" not in alert


async def test_admins_hear_about_it_when_nothing_has_run_for_days(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    await seed_admins(db_engine)
    await over_quota(db_engine, "claude", "codex")
    factory = make_session_factory(db_engine)
    async with factory() as session:
        await session.execute(
            update(RelayServer).values(rate_limit_7d_resets_at=NOW + timedelta(days=30))
        )
        lead = (await session.execute(select(Bot).where(Bot.bot_key == "lead"))).scalar_one()
        session.add(
            KnowledgeRun(
                bot_id=lead.id,
                mode="daily",
                status="skipped",
                started_at=NOW - timedelta(days=4),
                finished_at=NOW - timedelta(days=4),
            )
        )
        await session.commit()

    await runner.run_due(factory, store, NOW)
    await runner.run_due(factory, store, NOW + timedelta(hours=1))

    (alert,) = await notices(db_engine)
    assert "连续 3 天以上没有跑成" in alert and "额度超过阈值" in alert


def test_review_text_lists_what_needs_a_person() -> None:
    report = {
        "status": "needs_review",
        "compiled": 3,
        "extracted": 4,
        "dropped": 1,
        "dropped_reasons": {"金额": 1},
        "purge_left": [5, 6],
        "lint": [{"kind": "broken_link", "path": "docs/a.md", "detail": "x"}],
    }
    text = notify.run_text(report, "2026-11-29")
    assert "规则过滤丢弃 1 条（金额 1）" in text
    assert "清除之后 Wiki 里仍然有这些条目的内容：K-5、K-6" in text and "体检：断链 1" in text


async def test_item_purged_while_a_purge_is_running_is_picked_up_next_time(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.run(factory, store, NOW)
    by_ref = {item.source_ref: item for item in await items(db_engine)}
    first, late = by_ref["T-1"], by_ref["T-2"]
    model.calls.clear()

    async def purge_another(count: int) -> None:
        if count == 1:
            await runner.purge_items(factory, store, [late.id])

    model.before_call = purge_another
    await runner.purge_items(factory, store, [first.id])
    report = await runner.cleanup(factory, store, NOW + timedelta(minutes=5))

    text = model.node.files[LEAD_DIR]["docs/roles.md"]
    assert report is not None and report["status"] == "ok" and report["purged"] == 1
    assert f"K-{first.id}）" not in text and f"K-{late.id}）" in text
    # 标志还在：下一次接着把后来那条清掉。
    model.before_call = None
    again = await runner.cleanup(factory, store, NOW + timedelta(minutes=15))
    assert again is not None and again["purged"] == 1
    assert f"K-{late.id}）" not in model.node.files[LEAD_DIR]["docs/roles.md"]
    assert await runner.cleanup(factory, store, NOW + timedelta(minutes=25)) is None


async def test_cleanup_that_cannot_start_is_not_recorded_as_a_failed_daily_run(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.run(factory, store, NOW)
    target = next(item for item in await items(db_engine) if item.source_ref == "T-1")
    await runner.purge_items(factory, store, [target.id])
    async with factory() as session:
        session.add(
            KnowledgeRun(bot_id=target.bot_id, mode="daily", heartbeat_at=datetime.now(UTC))
        )
        await session.commit()

    assert await runner.run_due(factory, store, NOW + timedelta(minutes=10)) is None

    assert (await store.get(runner.STATE_KEY))["status"] == "ok"
    assert (await runner.status(factory, store))["purge_pending"] is True


async def seed_activity(engine: AsyncEngine) -> None:
    """定时任务、调用记录和任务过程：发到可读群的、发给个人的、发到外部群的定时任务各一个。"""
    async with make_session_factory(engine)() as session:
        alpha = (await session.execute(select(Bot).where(Bot.bot_key == "alpha"))).scalar_one()
        owner = (await session.execute(select(User).where(User.login_name == "owner"))).scalar_one()
        session.add_all(
            [
                KnowledgeChat(platform="feishu", chat_id="oc_group", checked_at=NOW),
                KnowledgeChat(
                    platform="feishu", chat_id="oc_ext", skip_reason="external", checked_at=NOW
                ),
            ]
        )

        def job(name: str, **values: Any) -> CronJob:
            return CronJob(
                bot_id=alpha.id,
                name=name,
                cron_expression="0 9 * * *",
                timezone="America/New_York",
                prompt=f"{name}：按纽约时间前一天统计退款单",
                created_by=owner.id,
                **values,
            )

        session.add_all(
            [
                job("退款日报", target_chats=["oc_group"]),
                job("给我的提醒", target_users=[owner.id]),
                job("外部群周报", target_chats=["oc_ext"]),
                job(
                    "一次性提醒",
                    target_chats=["oc_group"],
                    schedule_kind="once",
                    run_at=NOW + timedelta(days=1),
                ),
            ]
        )
        session.add(BusinessSystem(key="orders_test", name="订单系统测试", environment="test"))

        def call(system: str, op: str, outcome: str = "ok", days: int = 1) -> SystemCall:
            return SystemCall(
                called_at=NOW - timedelta(days=days),
                bot_id=alpha.id,
                system_key=system,
                operation_id=op,
                method="GET",
                risk="read",
                outcome=outcome,
            )

        session.add_all(
            [
                *[call("orders", "a", days=day) for day in range(1, 7)],
                # 只是发起、等人确认的不算；目录里没有的操作、太久以前的、测试环境的都不算。
                *[call("orders", "a", outcome="proposed") for _ in range(20)],
                *[call("orders", "zzz") for _ in range(10)],
                *[call("orders", "a", days=40) for _ in range(10)],
                *[call("orders_test", "a") for _ in range(10)],
            ]
        )
        t2 = (await session.execute(select(WorkTask).where(WorkTask.code == "T-2"))).scalar_one()
        session.add_all(
            [
                WorkTaskEvent(
                    work_task_id=t2.id,
                    kind="asked",
                    actor_type="bot",
                    human_text="调度员问王小明：要不要先在测试环境试？",
                    agent_detail={},
                ),
                WorkTaskEvent(
                    work_task_id=t2.id,
                    kind="answer",
                    actor_type="human",
                    human_text="王小明：先在测试环境试",
                    agent_detail={},
                ),
                WorkTaskEvent(
                    work_task_id=t2.id,
                    kind="progress",
                    actor_type="bot",
                    human_text="跑到一半了",
                    agent_detail={},
                ),
            ]
        )
        await session.commit()


async def test_scheduled_jobs_call_statistics_and_task_steps_are_read(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    await seed_activity(db_engine)
    factory = make_session_factory(db_engine)

    report = await runner.run(factory, store, NOW)

    assert report["status"] == "ok"
    assert report["sources"]["cron"] == {"units": 1, "batches": 1}
    assert report["sources"]["usage"] == {"units": 1, "batches": 1}
    assert report["notes"]["cron_skipped_personal"] == 1
    assert report["notes"]["cron_skipped_chat"] == 1
    sent = "\n".join(call["content"] for call in model.of(extract.SYSTEM_PROMPT))
    # 只有发到可读群的定时任务；不带群的标识。
    assert "## 「退款日报」" in sent and "时间表：`0 9 * * *`（时区 America/New_York）" in sent
    assert "发到：1 个群" in sent and "oc_group" not in sent
    for name in ("给我的提醒", "外部群周报", "一次性提醒"):
        assert name not in sent
    # 调用统计只有档位和发起的 AI 员工；目录里没有的操作、测试环境的系统都不出现。
    (usage_call,) = [
        call for call in model.of(extract.SYSTEM_PROMPT) if "调用统计" in call["content"]
    ]
    assert "- 查退款单（读）：时常用到，主要由 AI 员工「订单助手」发起" in usage_call["content"]
    assert "zzz" not in usage_call["content"] and "订单系统测试" not in usage_call["content"]
    # 任务带上过程里的问答，进度一类的不带。
    assert "### 过程" in sent and "王小明：先在测试环境试" in sent and "跑到一半了" not in sent
    wiki_text = model.node.files[LEAD_DIR]["docs/roles.md"]
    assert "（定时任务 订单助手，K-" in wiki_text and "（调用统计 订单系统，K-" in wiki_text

    # 次数变了但档位没变：不重抽。
    async with factory() as session:
        alpha = (await session.execute(select(Bot).where(Bot.bot_key == "alpha"))).scalar_one()
        session.add(
            SystemCall(
                called_at=NOW,
                bot_id=alpha.id,
                system_key="orders",
                operation_id="a",
                method="GET",
                risk="read",
                outcome="ok",
            )
        )
        await session.commit()
    again = await runner.run(factory, store, NOW + timedelta(days=1))
    assert "usage" not in again["sources"] and "cron" not in again["sources"]


def racing_factory(
    engine: AsyncEngine, when: Callable[[AsyncSession], bool], rival: Callable[[], Awaitable[Any]]
) -> tuple[async_sessionmaker[AsyncSession], list[Any]]:
    """会话工厂：第一次遇到 `when` 成立的提交时，让 `rival` 抢在提交之前动手。

    等到 `rival` 做完或被数据库锁挡住才真正提交，提交后再等它做完；它的结果放进返回的列表。
    """
    results: list[Any] = []
    started = False

    class Racing(AsyncSession):
        async def commit(self) -> None:
            nonlocal started
            if started or not when(self):
                await super().commit()
                return
            started = True
            task = asyncio.ensure_future(rival())
            async with engine.connect() as probe:
                while not task.done():
                    waiting = await probe.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity"
                            " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                        )
                    )
                    await probe.rollback()
                    if waiting:
                        break
            await super().commit()
            results.extend(await asyncio.gather(task, return_exceptions=True))

    return async_sessionmaker(engine, class_=Racing, expire_on_commit=False), results


def on_first(model: Model, prompt: str, action: Callable[[], Awaitable[Any]]) -> None:
    """第一次跑到用这个提示词的回合时做一件事。"""
    done = False

    async def before(_: int) -> None:
        nonlocal done
        if not done and model.calls[-1]["prompt"] == prompt:
            done = True
            await action()

    model.before_call = before


async def test_item_purged_while_it_is_being_compiled_stays_purged_and_leaves_the_wiki(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)

    async def purge() -> None:
        target = next(item for item in await items(db_engine) if item.source_ref == "T-1")
        assert await runner.purge_items(factory, store, [target.id]) == 1

    on_first(model, wiki.SYSTEM_PROMPT, purge)
    report = await runner.run(factory, store, NOW)

    gone = next(item for item in await items(db_engine) if item.source_ref == "T-1")
    assert gone.status == "purged" and gone.text == "" and gone.compiled_at is None
    assert report["compiled"] == 5
    assert (await runner.status(factory, store))["purge_pending"] is True
    # 这一轮已经写进去了：几分钟后的清除回合把它去掉。
    assert f"K-{gone.id}）" in model.node.files[LEAD_DIR]["docs/roles.md"]
    cleaned = await runner.run_due(factory, store, NOW + timedelta(minutes=10))
    assert cleaned is not None and cleaned["mode"] == "purge" and cleaned["purged"] == 1
    assert f"K-{gone.id}）" not in model.node.files[LEAD_DIR]["docs/roles.md"]


async def test_item_purged_just_before_the_compile_result_is_saved_stays_purged(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    plain = make_session_factory(db_engine)

    async def purge() -> int:
        target = next(item for item in await items(db_engine) if item.source_ref == "T-1")
        return await runner.purge_items(plain, store, [target.id])

    factory, results = racing_factory(
        db_engine, lambda s: any(isinstance(row, KnowledgeItem) for row in s.dirty), purge
    )
    await runner.run(factory, store, NOW)

    assert results == [1]
    gone = next(item for item in await items(db_engine) if item.source_ref == "T-1")
    assert gone.status == "purged"
    cleaned = await runner.cleanup(plain, store, NOW + timedelta(minutes=10))
    assert cleaned is not None and cleaned["purged"] == 1
    assert f"K-{gone.id}）" not in model.node.files[LEAD_DIR]["docs/roles.md"]


async def test_item_purged_before_its_batch_is_never_sent_to_the_model(
    db_engine: AsyncEngine, model, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    monkeypatch.setattr(wiki, "CHUNK", 1)
    purged: list[int] = []

    async def purge_last() -> None:
        purged.append((await items(db_engine))[-1].id)
        await runner.purge_items(factory, store, purged)

    on_first(model, wiki.SYSTEM_PROMPT, purge_last)
    report = await runner.run(factory, store, NOW)

    assert report["compiled"] == 5
    sent = "\n".join(call["content"] for call in model.of(wiki.SYSTEM_PROMPT))
    assert f'"K-{purged[0]}"' not in sent
    assert f"K-{purged[0]}）" not in model.node.files[LEAD_DIR]["docs/roles.md"]


def group_calls(model: Model) -> list[dict[str, Any]]:
    return [call for call in model.of(extract.SYSTEM_PROMPT) if "工作群" in call["content"]]


@pytest.mark.parametrize("then_include", [False, True], ids=["blocked", "blocked-then-unblocked"])
async def test_group_blocked_during_a_run_is_not_read(
    db_engine: AsyncEngine, model, group_info, then_include: bool
) -> None:
    store = await seed(db_engine)
    await seed_groups(db_engine)
    factory = make_session_factory(db_engine)
    model.node.session_purge = 1

    async def block() -> None:
        assert await runner.exclude_chat(factory, store, "feishu", "oc_group") == 0
        if then_include:
            # 移出黑名单只从今天之后读起：手里这份以前的对话仍然不读。
            assert await runner.include_chat(factory, store, "feishu", "oc_group")

    on_first(model, extract.SYSTEM_PROMPT, block)
    report = await runner.run(factory, store, NOW, cipher=CIPHER)

    assert report["status"] == "ok" and report["sources"]["group"]["batches"] == 1
    # 还没交给模型的对话不再发出去，也没有条目。
    assert group_calls(model) == []
    assert [item for item in await items(db_engine) if item.source_kind == "group"] == []
    assert "群聊 2026-11-28" not in model.node.files[LEAD_DIR]["docs/roles.md"]
    assert report["compiled"] == 6


async def test_group_blocked_while_its_dialog_is_being_extracted_leaves_nothing(
    db_engine: AsyncEngine, model, group_info
) -> None:
    store = await seed(db_engine)
    await seed_groups(db_engine)
    factory = make_session_factory(db_engine)
    model.node.session_purge = 1

    async def block(_: int) -> None:
        if model.calls[-1] in group_calls(model):
            await runner.exclude_chat(factory, store, "feishu", "oc_group")

    model.before_call = block
    await runner.run(factory, store, NOW, cipher=CIPHER)

    assert len(group_calls(model)) == 1
    assert [item for item in await items(db_engine) if item.source_kind == "group"] == []
    assert "群聊 2026-11-28" not in model.node.files[LEAD_DIR]["docs/roles.md"]


async def test_group_blocked_just_before_its_items_are_saved_gets_them_purged(
    db_engine: AsyncEngine, model, group_info
) -> None:
    store = await seed(db_engine)
    await seed_groups(db_engine)
    plain = make_session_factory(db_engine)
    model.node.session_purge = 1

    factory, results = racing_factory(
        db_engine,
        lambda s: any(
            isinstance(row, KnowledgeItem) and row.source_kind == "group" for row in s.new
        ),
        lambda: runner.exclude_chat(plain, store, "feishu", "oc_group"),
    )
    await runner.run(factory, store, NOW, cipher=CIPHER)

    # 拉黑要等入库提交完，才看得到并清掉刚入库的那条。
    assert results == [1]
    (row,) = [item for item in await items(db_engine) if item.source_kind == "group"]
    assert row.status == "purged" and row.text == ""
    assert "群聊 2026-11-28" not in model.node.files[LEAD_DIR]["docs/roles.md"]


async def run_rows(engine: AsyncEngine) -> list[KnowledgeRun]:
    async with make_session_factory(engine)() as session:
        return list((await session.execute(select(KnowledgeRun))).scalars())


async def test_second_run_is_refused_while_the_first_is_still_collecting(
    db_engine: AsyncEngine, model, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    entered, release = asyncio.Event(), asyncio.Event()
    collect = runner.collect

    async def slow(*args: Any, **kwargs: Any):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await collect(*args, **kwargs)

    monkeypatch.setattr(runner, "collect", slow)
    first = asyncio.create_task(runner.run(factory, store, NOW))
    await entered.wait()
    try:
        with pytest.raises(runner.KnowledgeError, match="已有一次"):
            await runner.run(factory, store, NOW)
    finally:
        release.set()
        report = await first

    assert report["status"] == "ok" and report["extracted"] == 6
    assert [row.status for row in await run_rows(db_engine)] == ["ok"]


async def test_two_runs_starting_at_the_same_moment_leave_only_one(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    plain = make_session_factory(db_engine)
    factory, results = racing_factory(
        db_engine,
        lambda s: any(isinstance(row, KnowledgeRun) for row in s.new),
        lambda: runner.run(plain, store, NOW),
    )
    report = await runner.run(factory, store, NOW)

    assert report["status"] == "ok"
    (refused,) = results
    assert isinstance(refused, runner.KnowledgeError) and "已有一次" in str(refused)
    assert len(await run_rows(db_engine)) == 1


async def test_failure_while_collecting_closes_the_run(
    db_engine: AsyncEngine, model, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)

    async def broken(*args: Any, **kwargs: Any):
        raise ValueError("读不出来")

    with monkeypatch.context() as patch:
        patch.setattr(runner, "collect", broken)
        with pytest.raises(ValueError):
            await runner.run(factory, store, NOW, cold_start=True)

    (row,) = await run_rows(db_engine)
    assert row.status == "failed" and row.error == "ValueError" and row.finished_at is not None
    # 占位已经放开，下一次照常跑。
    assert (await runner.run(factory, store, NOW + timedelta(hours=1)))["status"] == "ok"


async def test_item_purged_while_an_unfinished_purge_ends_is_not_left_until_tomorrow(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.run(factory, store, NOW)
    by_ref = {item.source_ref: item for item in await items(db_engine)}
    model.purge_works = False
    on_first(
        model,
        wiki.PURGE_PROMPT,
        lambda: runner.purge_items(factory, store, [by_ref["T-2"].id]),
    )
    await runner.purge_items(factory, store, [by_ref["T-1"].id])
    first = await runner.cleanup(factory, store, NOW + timedelta(minutes=5))
    assert first is not None and first["purge_left"] == [by_ref["T-1"].id]

    model.purge_works = True
    again = await runner.cleanup(factory, store, NOW + timedelta(minutes=15))
    assert again is not None and again["purged"] == 2


async def test_item_purged_at_the_very_end_of_a_purge_is_still_picked_up(
    db_engine: AsyncEngine, model, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.run(factory, store, NOW)
    by_ref = {item.source_ref: item for item in await items(db_engine)}
    await runner.purge_items(factory, store, [by_ref["T-1"].id])
    save = store.set
    late = [by_ref["T-2"].id]

    async def racing_set(key: str, value: Any, *args: Any, **kwargs: Any) -> None:
        if key == runner.PURGE_KEY and value is False and late:
            await runner.purge_items(factory, store, [late.pop()])
        await save(key, value, *args, **kwargs)

    monkeypatch.setattr(store, "set", racing_set)
    await runner.cleanup(factory, store, NOW + timedelta(minutes=5))
    again = await runner.cleanup(factory, store, NOW + timedelta(minutes=15))

    assert again is not None and again["purged"] == 1
    assert f"K-{by_ref['T-2'].id}）" not in model.node.files[LEAD_DIR]["docs/roles.md"]


async def test_weekly_digest_counts_each_run_once(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    await seed_admins(db_engine)
    factory = make_session_factory(db_engine)
    await runner.configure(factory, store, review="weekly")
    start = datetime.now(UTC)

    await runner.run(factory, store, start)
    model.node.files[ALPHA_DIR]["docs/refund.md"] = "# 退款\n原路退回。\n\n## 时限\n七天内。\n"
    await runner.run(factory, store, start + timedelta(days=7))

    first, second = await notices(db_engine)
    assert "运行 1 次" in first and "并入 Wiki 6 条" in first
    assert "运行 1 次" in second and "并入 Wiki 1 条" in second


async def test_wiki_past_the_employee_file_limit_is_still_read_in_full(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    files = model.node.files[LEAD_DIR]
    pages = {f"docs/p/{n:04}.md": f"# 第 {n} 页\n" for n in range(rules_backup.MAX_BOT_FILES + 20)}
    # 新条目写进排在最后的一页：读不到它，条目会被当成没落页。
    files.update(pages)

    report = await runner.run(make_session_factory(db_engine), store, NOW)

    assert report["status"] == "ok" and report["compiled"] == 6
    assert {row.status for row in await items(db_engine) if row.dropped_reason is None} == {
        "compiled"
    }
    async with make_session_factory(db_engine)() as session:
        lead, relay = (
            await session.execute(
                select(Bot, RelayServer)
                .join(RelayServer, RelayServer.id == Bot.relay_server_id)
                .where(Bot.bot_key == "lead")
            )
        ).one()
    assert set(await wiki.read_tree(relay, lead)) == set(files)


async def test_incomplete_wiki_stops_compiling_and_tells_admins_once_a_day(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    await seed_admins(db_engine)
    factory = make_session_factory(db_engine)
    files = model.node.files[LEAD_DIR]
    files["docs/huge.md"] = "a" * (rules_backup.MAX_FILE_BYTES + 1)
    # 不是文本的文件本来就不读，不算没读全。
    files["docs/pic.png"] = "x"

    first = await runner.run(factory, store, NOW)
    again = await runner.run(factory, store, NOW + timedelta(hours=1))

    assert first["status"] == again["status"] == "failed"
    assert "docs/huge.md" in first["error"] and "已停止编译" in first["error"]
    # 条目留着等下次，不记次数、不丢弃；模型没有动过 Wiki。
    rows = [row for row in await items(db_engine) if row.dropped_reason is None]
    assert rows and {(row.status, row.attempts) for row in rows} == {("pending", 0)}
    assert model.of(wiki.SYSTEM_PROMPT) == []
    (alert,) = await notices(db_engine)
    assert "Wiki 没有读全（1 处没读到，例如 docs/huge.md）" in alert

    del files["docs/huge.md"]
    fixed = await runner.run(factory, store, NOW + timedelta(hours=2))
    assert fixed["status"] == "ok" and fixed["compiled"] == len(rows)


async def test_incomplete_wiki_is_not_reported_as_purged(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.run(factory, store, NOW)
    target = (await items(db_engine))[0]
    async with factory() as session:
        await session.execute(
            update(KnowledgeItem).where(KnowledgeItem.id == target.id).values(status="purged")
        )
        await session.commit()
    await store.set(runner.PURGE_KEY, True)
    model.node.files[LEAD_DIR]["docs/huge.md"] = "a" * (rules_backup.MAX_FILE_BYTES + 1)

    report = await runner.cleanup(factory, store, NOW + timedelta(hours=1))

    assert report is not None and report["status"] == "failed" and report["purged"] == 0
    assert await store.get(runner.PURGE_KEY) is True


async def test_a_dropped_item_keeps_its_topic_only_when_the_topic_is_clean(
    db_engine: AsyncEngine, model
) -> None:
    store = await seed(db_engine)
    shared = {"kind": "role", "confidence": "stated"}
    model.extract_extra = [
        {**shared, "topic": "找 a@example.com", "text": "退款找他。"},
        {**shared, "topic": "联系人", "text": "退款找 a@example.com。"},
    ]

    report = await runner.run(make_session_factory(db_engine), store, NOW)

    dropped = [row for row in await items(db_engine) if row.status == "dropped"]
    assert [(row.topic, row.text) for row in dropped] == [("", ""), ("联系人", "")]
    assert report["dropped_reasons"] == {"邮箱": 2}


async def test_tasks_that_drew_on_the_knowledge_base_say_so(db_engine: AsyncEngine, model) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    async with factory() as session:
        alpha = (await session.execute(select(Bot).where(Bot.bot_key == "alpha"))).scalar_one()
        ids = {row.code: row.id for row in (await session.execute(select(WorkTask))).scalars()}
        # T-1 跑了两轮，第二轮才查到；T-2 查了没查到；T-7 没搜，直接读了页。
        rounds_of = {"T-1": (101, 102), "T-2": (103,), "T-7": (104,)}
        session.add_all(
            WorkTaskRun(
                work_task_id=ids[code],
                bot_id=alpha.id,
                chat_task_id=number,
                session_key="s",
                trigger="dispatch",
            )
            for code, numbers in rounds_of.items()
            for number in numbers
        )
        session.add_all(
            [
                KnowledgeQuery(bot_id=alpha.id, task_id=102, query="甲", pages=["systems/orders"]),
                KnowledgeQuery(bot_id=alpha.id, task_id=103, query="乙", pages=[]),
                ChatLog(
                    bot_id=alpha.id,
                    bot_key="alpha",
                    platform="feishu",
                    chat_type="group",
                    chat_id="oc_group",
                    task_id=104,
                    message_type="text",
                    tools_used=["mcp__coreman_systems__knowledge_read"],
                    status="success",
                    request_at=NOW,
                ),
            ]
        )
        await session.commit()

    await runner.run(factory, store, NOW)

    (sent,) = [c["content"] for c in model.of(extract.SYSTEM_PROMPT) if "## T-1 " in c["content"]]
    parts = {part.split(" ")[0]: part for part in sent.split("## T-")[1:]}
    assert {code for code, part in parts.items() if "执行中查过知识库" in part} == {"1", "7"}
    # 只加标注，内容照样交给抽取。
    assert all("把订单同步接上" in part for part in parts.values())


@pytest.mark.parametrize(("review", "told"), [("daily", True), ("weekly", True), ("off", False)])
async def test_batches_that_could_not_be_parsed_show_up_in_the_regular_digest(
    db_engine: AsyncEngine, model, monkeypatch: pytest.MonkeyPatch, review: str, told: bool
) -> None:
    store = await seed(db_engine)
    await seed_admins(db_engine)
    factory = make_session_factory(db_engine)
    await runner.configure(factory, store, review="off")
    start = datetime.now(UTC)
    await runner.run(factory, store, start)
    await runner.configure(factory, store, review=review)
    model.node.files[ALPHA_DIR]["docs/refund.md"] = "# 退款\n原路退回。\n\n## 时限\n七天内。\n"

    async def unreadable(*_: Any, **__: Any) -> list[extract.Draft]:
        raise extract.ParseError("不是 JSON")

    monkeypatch.setattr(runner, "extract_batch", unreadable)
    report = await runner.run(factory, store, start + timedelta(days=1))

    # 个别批次没解析出来不算「需要看」，只随平常的摘要说一声。
    assert report["status"] == "ok" and report["failed_batches"] == 1
    sent = await notices(db_engine)
    assert len(sent) == int(told)
    assert all("有 1 批材料没能解析出条目" in text for text in sent)
