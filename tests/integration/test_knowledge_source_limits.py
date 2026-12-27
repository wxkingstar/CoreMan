"""知识库的来源边界：个人助理一概不读、读不到的员工跳过、密钥先打码、材料多时分批或截断。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.records import new_assistant_bot
from coreman.core.bots import rules_backup
from coreman.core.db.models import (
    Bot,
    BotSystemGrant,
    ChatLog,
    CronJob,
    InboundEvent,
    KnowledgeChat,
    PlatformApp,
    SystemCall,
    User,
    WorkTask,
)
from coreman.core.db.session import make_session_factory
from coreman.core.kb import chats, extract, rounds, runner, sources
from coreman.core.relay.agent_client import AgentError
from tests.fakes.runtime_node import add_node_relay
from tests.integration.test_kb_runner import (
    ALPHA_DIR,
    ALPHA_RULES,
    CIPHER,
    LONG,
    NOW,
    YESTERDAY,
    Model,
    Node,
    items,
    seed,
    spoken,
    task,
)

ASSISTANT_DIR, AIDE_DIR = "/w/assistant", "/w/aide"


class PartlyDownNode(Node):
    """在假节点上再加两种坏法：某个工作目录怎么都读不出来、某个实例的节点版本太旧。"""

    def __init__(self) -> None:
        super().__init__()
        self.offline: set[str] = set()
        self.stuck: set[str] = set()
        self.outdated: set[Any] = set()

    async def call_agent(self, relay, cipher, operation, payload=None):
        directory = (payload or {}).get("working_dir")
        if operation == "ping" and relay.id in self.outdated:
            return {"success": True}
        if directory in self.offline:
            raise AgentError("Agent 连接失败（ConnectError）")
        if directory in self.stuck:
            await asyncio.Event().wait()
        return await super().call_agent(relay, cipher, operation, payload)


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> PartlyDownNode:
    fake = PartlyDownNode()
    monkeypatch.setattr(rules_backup, "call_agent", fake.call_agent)
    monkeypatch.setattr(rounds, "call_agent", fake.call_agent)
    return fake


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch, node: PartlyDownNode) -> Model:
    fake = Model(node)
    monkeypatch.setattr(rounds, "run_round", fake.run_round)
    return fake


def sent(model: Model) -> str:
    """交给模型的全部材料：抽取、编译、整理各回合都算。"""
    return "\n".join(call["content"] for call in model.calls)


async def named(session: AsyncSession, key: str) -> Bot:
    return (await session.execute(select(Bot).where(Bot.bot_key == key))).scalar_one()


async def owner_of(session: AsyncSession) -> User:
    return (await session.execute(select(User).where(User.login_name == "owner"))).scalar_one()


async def add_assistant(session: AsyncSession) -> Bot:
    """一位开通好的个人助理，和普通员工在同一个实例上，条件上样样都读得到。"""
    app = PlatformApp(
        platform="feishu",
        name="个人助理",
        capabilities=["assistant"],
        app_id="cli_demo",
        secret_enc="unused",
    )
    session.add(app)
    await session.flush()
    lead = await named(session, "lead")
    bot = new_assistant_bot(
        await owner_of(session),
        app,
        relay_server_id=lead.relay_server_id,
        model=lead.model,
        working_dir=ASSISTANT_DIR,
        credentials_enc="unused",
    )
    bot.name, bot.assistant_state = "贴身助理", "active"
    bot.description, bot.system_prompt = "替本人看消息", "本人不想公开的习惯"
    session.add(bot)
    await session.flush()
    return bot


def cron(bot: Bot, owner: User, name: str, prompt: str) -> CronJob:
    return CronJob(
        bot_id=bot.id,
        name=name,
        cron_expression="0 9 * * *",
        timezone="America/New_York",
        prompt=prompt,
        created_by=owner.id,
        target_chats=["oc_group"],
    )


async def test_rules_roster_and_activity_of_a_personal_assistant_stay_out(
    db_engine: AsyncEngine, model: Model, node: PartlyDownNode
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    node.files[ASSISTANT_DIR] = {"AGENTS.md": "# 私人规则\n\n只有本人知道的规则。\n"}
    async with factory() as session:
        assistant, alpha = await add_assistant(session), await named(session, "alpha")
        owner = await owner_of(session)
        session.add_all(
            [
                BotSystemGrant(bot_id=assistant.id, system_key="orders"),
                KnowledgeChat(platform="feishu", chat_id="oc_group", checked_at=NOW),
                cron(assistant, owner, "私人提醒", "每天提醒本人的私事"),
                cron(alpha, owner, "退款日报", "统计前一天的退款单"),
            ]
        )
        for bot, count in ((assistant, 50), (alpha, 40)):
            for _ in range(count):
                session.add(
                    SystemCall(
                        called_at=NOW - timedelta(days=1),
                        bot_id=bot.id,
                        system_key="orders",
                        operation_id="a",
                        method="GET",
                        risk="read",
                        outcome="ok",
                    )
                )
        await session.commit()

    report = await runner.run(factory, store, NOW)

    assert report["status"] == "ok"
    material = sent(model)
    # 同样几类来源里普通员工的都读到了，说明不是整类没读。
    for text in (
        "负责订单查询和退款",
        "可用的 AI 员工：订单助手\n",
        "## AI 员工「订单助手」",
        "## 「退款日报」",
        "主要由 AI 员工「订单助手」发起",
    ):
        assert text in material
    for text in ("贴身助理", "只有本人知道", "替本人看消息", "本人不想公开", "私事", "私人提醒"):
        assert text not in material
    refs = {row.source_ref for row in await items(db_engine)}
    assert {"rules:alpha", "cron:alpha", "usage:orders"} <= refs
    assert not [ref for ref in refs if "assistant" in ref]


async def test_tasks_a_personal_assistant_took_part_in_stay_out(
    db_engine: AsyncEngine, model: Model
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    async with factory() as session:
        assistant, alpha = await add_assistant(session), await named(session, "alpha")
        asked = task("T-22", "web", requester_bot_id=assistant.id)
        session.add_all(
            [
                task("T-21", "web", assignee_bot_id=assistant.id),
                asked,
                task("T-23", "web", dispatcher_bot_id=assistant.id),
                task("T-25", "web", assignee_bot_id=alpha.id),
                # 助理请普通员工做的：有普通员工参与也不读。
                task("T-26", "web", requester_bot_id=assistant.id, assignee_bot_id=alpha.id),
            ]
        )
        await session.flush()
        # 助理提的事拆给普通员工做：来由仍是助理那边的私事。
        session.add(
            task("T-24", "agent", root_id=asked.id, parent_id=asked.id, assignee_bot_id=alpha.id)
        )
        await session.commit()

    report = await runner.run(factory, store, NOW)

    assert report["notes"]["tasks_skipped"] == 3 + 5
    material = sent(model)
    assert "## T-25 " in material
    for code in ("T-21", "T-22", "T-23", "T-24", "T-26"):
        assert code not in material
    refs = {row.source_ref for row in await items(db_engine) if row.source_kind == "task"}
    assert refs == {"T-1", "T-2", "T-7", "T-25"}


async def test_groups_are_read_only_through_ordinary_employees(
    db_engine: AsyncEngine, model: Model, node: PartlyDownNode, monkeypatch: pytest.MonkeyPatch
) -> None:
    """助理的对话在库里是密文；这里直接写成明文，看的是按员工类型排除，不靠加密兜底。"""
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    node.session_purge = 1
    async with factory() as session:
        assistant, lead = await add_assistant(session), await named(session, "lead")

        def heard(bot: Bot, chat: str, sender: str, text: str) -> dict[str, Any]:
            return {
                "bot_id": bot.id,
                "platform": "feishu",
                "platform_msg_id": f"om_{chat}_{sender}_{bot.bot_key}",
                "kind": "message",
                "chat_type": "group",
                "chat_id": chat,
                "sender_platform_user_id": sender,
                "payload": spoken(text, sender),
                "reply_context": {},
                "received_at": YESTERDAY,
            }

        def answered(chat: str) -> dict[str, Any]:
            return {
                "bot_id": assistant.id,
                "bot_key": assistant.bot_key,
                "platform": "feishu",
                "chat_type": "group",
                "chat_id": chat,
                "message_type": "text",
                "message_content": f"本人问助理{LONG}",
                "response_content": f"助理答本人{LONG}",
                "status": "success",
                "request_at": YESTERDAY,
            }

        for row in (
            heard(lead, "oc_group", "u1", LONG),
            heard(lead, "oc_group", "u2", f"同意。{LONG}"),
            heard(lead, "oc_quiet", "u1", LONG),
            # 助理也在上面两个群里：第一个群里它最后收到消息；第二个群里只有它见过第二个人。
            heard(assistant, "oc_quiet", "u2", f"只对助理说{LONG}"),
            heard(assistant, "oc_group", "u3", f"只对助理说{LONG}"),
            # 只有助理在的群。
            heard(assistant, "oc_own", "u1", f"只对助理说{LONG}"),
            heard(assistant, "oc_own", "u2", f"只对助理说{LONG}"),
        ):
            await session.execute(insert(InboundEvent).values(**row))
        for chat in ("oc_group", "oc_answers"):
            await session.execute(insert(ChatLog).values(**answered(chat)))
        await session.commit()
        assistant_key = assistant.bot_key
    asked: list[tuple[str, str]] = []

    async def lookup(cipher: Any, bot: Bot, chat_id: str) -> chats.Info:
        asked.append((chat_id, bot.bot_key))
        return chats.Info(name="订单对接", external=False, humans=3)

    monkeypatch.setattr(chats, "lookup", lookup)

    report = await runner.run(factory, store, NOW, cipher=CIPHER)

    assert report["sources"]["group"] == {"units": 1, "batches": 1}
    # 只有助理在的群不查、不登记；查群信息也不借用助理的应用。
    assert sorted(asked) == [("oc_group", "lead"), ("oc_quiet", "lead")]
    async with factory() as session:
        listed = {row.chat_id: row.skip_reason for row in await session.scalars(_chats())}
    assert listed == {"oc_group": None, "oc_quiet": "solo"}
    (call,) = [c for c in model.of(extract.SYSTEM_PROMPT) if "工作群" in c["content"]]
    assert f"同意。{LONG}" in call["content"]
    material = sent(model)
    for text in ("只对助理说", "本人问助理", "助理答本人", assistant_key):
        assert text not in material
    refs = [row.source_ref for row in await items(db_engine) if row.source_kind == "group"]
    assert refs == ["group:feishu:oc_group:2026-11-28"]


def _chats() -> Any:
    return select(KnowledgeChat).order_by(KnowledgeChat.chat_id)


@pytest.mark.parametrize("failure", ["offline", "outdated", "stuck"])
async def test_an_employee_whose_node_cannot_be_read_does_not_stop_the_run(
    db_engine: AsyncEngine,
    model: Model,
    node: PartlyDownNode,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    node.files[AIDE_DIR] = {"AGENTS.md": "# 仓库助手\n\n负责盘点。\n"}
    async with factory() as session:
        relay = await add_node_relay(session, name="node-2")
        lead = await named(session, "lead")
        session.add(
            Bot(
                bot_key="aide",
                name="仓库助手",
                platform="feishu",
                created_by=lead.created_by,
                relay_server_id=relay.id,
                model=lead.model,
                working_dir=AIDE_DIR,
                credentials_enc="unused",
            )
        )
        await session.commit()
        relay_id = relay.id
    first = await runner.run(factory, store, NOW)
    assert first["sources"]["rules"] == {"units": 2, "batches": 2}
    before = (await store.get(runner.CURSOR_PREFIX + "rules"))["aide/AGENTS.md"]

    # 两位员工的规则都改了，排在前面的那位节点这晚读不到，后面的不受影响。
    node.files[ALPHA_DIR]["AGENTS.md"] = f"{ALPHA_RULES}\n## 发布\n发布走发布流程。\n"
    node.files[AIDE_DIR]["AGENTS.md"] += "\n## 时限\n每周五盘点。\n"
    if failure == "offline":
        node.offline.add(AIDE_DIR)
    elif failure == "outdated":
        node.outdated.add(relay_id)
    else:
        node.stuck.add(AIDE_DIR)
        monkeypatch.setattr(rules_backup, "BOT_TIMEOUT_SECONDS", 0.05)
    model.calls.clear()
    report = await runner.run(factory, store, NOW + timedelta(days=1))

    assert report["status"] == "ok" and report["notes"].get("rules_unreadable") == 1
    assert report["sources"] == {"rules": {"units": 1, "batches": 1}}
    assert report["compiled"] == 1 and "发布走发布流程" in sent(model)
    assert (await store.get(runner.CURSOR_PREFIX + "rules"))["aide/AGENTS.md"] == before

    # 节点回来后，那晚没读到的改动接着读。
    node.offline.clear()
    node.outdated.clear()
    node.stuck.clear()
    model.calls.clear()
    again = await runner.run(factory, store, NOW + timedelta(days=2))
    assert "rules_unreadable" not in again["notes"] and "每周五盘点" in sent(model)


async def test_secrets_in_prompts_and_job_instructions_are_masked(
    db_engine: AsyncEngine, model: Model
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    async with factory() as session:
        alpha = await named(session, "alpha")
        alpha.system_prompt = "先查订单再答。\napi_key = synthetic-prompt-value\n不确定就问人。"
        session.add_all(
            [
                KnowledgeChat(platform="feishu", chat_id="oc_group", checked_at=NOW),
                cron(
                    alpha,
                    await owner_of(session),
                    "退款日报",
                    "带上 token: synthetic-schedule-value 取数，按地区汇总",
                ),
            ]
        )
        await session.commit()

    await runner.run(factory, store, NOW)

    material = sent(model)
    assert "synthetic-prompt-value" not in material
    assert "synthetic-schedule-value" not in material
    # 只去掉密钥，其余的话照样给模型看。
    assert "先查订单再答。\napi_key = [REDACTED]\n不确定就问人。" in material
    assert "- 要做的事：带上 token: [REDACTED] 取数，按地区汇总" in material


async def test_many_tasks_are_read_batch_by_batch_and_none_twice(
    db_engine: AsyncEngine, model: Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.run(factory, store, NOW)
    codes = [f"T-{n}" for n in range(31, 36)]
    async with factory() as session:
        for n, code in enumerate(codes):
            # 第二、三件同一刻完成，正好落在两批的交界上。
            at = NOW + timedelta(minutes=min(n, 1) if n < 3 else n)
            session.add(task(code, "web", closed_at=at, report="记" * 1_000))
            await session.flush()
        # 最后完成的一件不该读（说不清从哪个群来）：跳过它，进度也要越过它。
        session.add(task("T-36", "dispatch", closed_at=NOW + timedelta(minutes=9)))
        await session.commit()
        second = (await session.scalars(select(WorkTask).where(WorkTask.code == codes[1]))).one()
        expected = {"closed_at": second.closed_at.isoformat(), "id": second.id}
    # 一批放得下两件，放不下三件。
    monkeypatch.setattr(sources, "BATCH_CHARS", 2_600)
    model.calls.clear()

    first = await runner.run(factory, store, NOW + timedelta(days=1), limit=1)

    assert first["sources"] == {"task": {"units": 3, "batches": 3}}
    assert first["batches"] == 1 and first["more"] is True
    (call,) = model.of(extract.SYSTEM_PROMPT)
    assert [code for code in codes if f"## {code} " in call["content"]] == codes[:2]
    # 只做了一批就停：进度停在这一批的最后一件，后面的留到下次。
    assert await store.get(runner.CURSOR_PREFIX + "task") == expected

    model.calls.clear()
    rest = await runner.run(factory, store, NOW + timedelta(days=2))
    assert rest["sources"] == {"task": {"units": 2, "batches": 2}} and rest["more"] is False
    found = [
        [code for code in codes if f"## {code} " in call["content"]]
        for call in model.of(extract.SYSTEM_PROMPT)
    ]
    assert found == [codes[2:4], codes[4:]]
    refs = [row.source_ref for row in await items(db_engine) if row.source_ref in codes]
    assert sorted(refs) == codes
    # 全读完了：下一次没有任何任务要看。
    model.calls.clear()
    idle = await runner.run(factory, store, NOW + timedelta(days=3))
    assert idle["sources"] == {} and "tasks_skipped" not in idle["notes"]


@pytest.mark.parametrize("limit", ["files", "characters"])
async def test_an_employee_with_too_many_documents_is_cut_short_and_reported(
    db_engine: AsyncEngine,
    model: Model,
    node: PartlyDownNode,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    arch = "# 架构现状\n订单同步走推送加拉取。\n"
    node.files[ALPHA_DIR][rules_backup.ARCH_DRAFT] = arch
    node.files[ALPHA_DIR]["docs/a-guide.md"] = "# 指南\n先看目录。\n"
    if limit == "files":
        monkeypatch.setattr(sources, "RULES_FILES_PER_BOT", 2)
    else:
        monkeypatch.setattr(sources, "RULES_CHARS_PER_BOT", len(ALPHA_RULES) + len(arch))

    report = await runner.run(factory, store, NOW)

    # 提示管理员没读全；先读的是规则正本和架构现状，被截掉的是其余文档。
    assert report["status"] == "ok" and report["notes"].get("rules_truncated") == 1
    material = sent(model)
    assert "负责订单查询和退款" in material and "推送加拉取" in material
    assert "先看目录" not in material and "原路退回" not in material
    cursor = await store.get(runner.CURSOR_PREFIX + "rules")
    assert set(cursor) == {"alpha/AGENTS.md", f"alpha/{rules_backup.ARCH_DOC}"}

    # 没读到的没记进度：上限放宽到刚好够就补读，也不再提示。
    whole = {k: v for k, v in node.files[ALPHA_DIR].items() if k != "CLAUDE.md"}
    monkeypatch.setattr(sources, "RULES_FILES_PER_BOT", len(whole))
    monkeypatch.setattr(sources, "RULES_CHARS_PER_BOT", sum(map(len, whole.values())))
    model.calls.clear()
    again = await runner.run(factory, store, NOW + timedelta(days=1))
    assert "rules_truncated" not in again["notes"]
    material = sent(model)
    assert "先看目录" in material and "原路退回" in material
    assert "负责订单查询和退款" not in material
