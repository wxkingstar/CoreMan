"""AI 员工查知识库：谁能查、在哪能查、查到什么、报错记成什么；没开放时一切照旧。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.auth.system_access import build_system_access
from coreman.core.chat import alert_sources
from coreman.core.chat.dispatch import DISCUSSION
from coreman.core.db.models import (
    Bot,
    BusinessSystem,
    CronJob,
    InboundEvent,
    KnowledgeChat,
    KnowledgeFeedback,
    KnowledgeItem,
    KnowledgePage,
    KnowledgeQuery,
    KnowledgeStatement,
    RepoGate,
    Setting,
    Task,
    User,
    WorkTask,
)
from coreman.core.db.session import make_session_factory
from coreman.core.kb import access, chats, pages, tools
from coreman.core.prompting.system_prompt import Speaker
from coreman.core.systems_catalog import policy
from coreman.core.systems_catalog import tools as catalog_tools
from tests.api.test_systems_catalog import URL, bearer, bot_cipher, call, turn

NAMES = {"knowledge_search", "knowledge_read", "knowledge_report"}


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """假的飞书群信息：没列出的群查不到；记下问了几次。"""
    known: dict[str, Any] = {"asked": []}

    async def lookup(cipher: object, bot: Bot, chat_id: str) -> chats.Info | None:
        known["asked"].append((bot.bot_key, chat_id))
        return known.get(chat_id)

    monkeypatch.setattr(chats, "lookup", lookup)
    access.forget()
    yield known
    access.forget()


async def put(session: AsyncSession, key: str, value: Any) -> None:
    await session.execute(delete(Setting).where(Setting.key == key))
    session.add(Setting(key=key, value=value))
    await session.commit()


async def opened(session: AsyncSession, engine: AsyncEngine) -> tuple[Bot, User, Task, list[int]]:
    """开放给全部员工，里面有两页内容。"""
    bot, member, task = await turn(session, granted=False)
    items = [
        KnowledgeItem(
            bot_id=bot.id,
            kind="role",
            topic="分工",
            text="x",
            source_kind=kind,
            source_ref="r",
            status="compiled",
            occurred_on=date(2026, 12, day),
        )
        for kind, day in (("rules", 1), ("group", 20))
    ]
    session.add_all(items)
    await session.commit()
    a, b = [item.id for item in items]
    tree = {
        "docs/systems/orders.md": f"# 订单系统\n\n- 退货由订单助手受理（规则文档 甲，K-{a}）\n"
        f"- 退货一般两天内处理完（群聊 2026-12-20，K-{b}）\n"
        f"- 退货必须找小明批准（群聊 2026-12-20，K-{b}）\n"
        f"- 见[退货流程](../playbooks/returns.md)（规则文档 甲，K-{a}）\n",
        "docs/playbooks/returns.md": "# 退货流程\n\n"
        + "\n".join(
            f"## 第 {n} 步\n\n- 验货第 {n} 步{'细节' * 60}（规则文档 甲，K-{a}）" for n in range(90)
        ),
        "docs/company/pay.md": f"# 薪资口径\n\n- 退货提成（规则文档 甲，K-{a}）\n",
    }
    await pages.sync(make_session_factory(engine), tree, chats.DEFAULT_KEYWORDS)
    await put(session, access.READERS_KEY, {"mode": "all", "bot_ids": []})
    return bot, member, task, [a, b]


async def listed(client: httpx.AsyncClient, auth: dict[str, str]) -> set[str]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    response = await client.post(URL, json=body, headers=auth)
    return {tool["name"] for tool in response.json()["result"]["tools"]}


async def instructions(client: httpx.AsyncClient, auth: dict[str, str]) -> str:
    params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}}
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}
    response = await client.post(URL, json=body, headers=auth)
    return response.json()["result"]["instructions"]  # type: ignore[no-any-return]


async def mounted(session: AsyncSession, bot: Bot, member: User, task: Task, **over: Any) -> Any:
    mount = policy.Mount(task.id, "https://coreman.example.com" + URL, 1800)
    values = {"catalog": mount, **over}
    result = await build_system_access(
        session,
        bot_cipher(),
        bot=bot,
        speaker=Speaker("zs", member.id, member.login_name, member.display_name),
        issuer="coreman",
        external_key=None,
        **values,
    )
    await session.commit()
    return result


# 挂载 -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("granted", [True, False])
async def test_nothing_changes_until_it_is_opened(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, granted: bool
) -> None:
    bot, member, task = await turn(db_session, granted=granted)
    result = await mounted(db_session, bot, member, task)
    assert "知识库" not in result.prompt
    if not granted:
        assert result.prompt == "" and set(result.env) == {"COREMAN_USER_SUBJECT"}
    auth = bearer(app, task, member)
    assert not await listed(client, auth) & NAMES
    assert await instructions(client, auth) == catalog_tools.INSTRUCTIONS
    refused = await call(client, auth, "knowledge_search", {"query": "退货"})
    assert refused["error"] == "knowledge_closed"


async def test_it_is_mounted_without_any_business_system(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, member, task, _ = await opened(db_session, db_engine)
    result = await mounted(db_session, bot, member, task)
    assert result.prompt == tools.PROMPT
    capability = policy.read_capability(bot_cipher(), result.env[policy.TOKEN_ENV])
    assert (capability.task_id, capability.actor) == (task.id, member.id)
    auth = bearer(app, task, member)
    assert await listed(client, auth) == NAMES
    assert await instructions(client, auth) == tools.INSTRUCTIONS
    # 挂不了目录的运行时，以及讨论汇总、冷启动那样什么都不签发的轮次：没有凭据。
    assert (await mounted(db_session, bot, member, task, catalog=None)).prompt == ""
    held = await mounted(db_session, bot, member, task, withhold=True)
    assert policy.TOKEN_ENV not in held.env


async def test_it_joins_the_catalog_when_there_is_one(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, member, task, _ = await opened(db_session, db_engine)
    system = await db_session.get(BusinessSystem, "stock")
    assert system is not None
    system.default_for_all_bots = True
    await db_session.commit()
    result = await mounted(db_session, bot, member, task)
    assert result.prompt.startswith("# 业务系统访问") and result.prompt.endswith(tools.PROMPT)
    auth = bearer(app, task, member)
    names = await listed(client, auth)
    assert names > NAMES and "systems_search" in names
    said = await instructions(client, auth)
    assert catalog_tools.INSTRUCTIONS in said and tools.INSTRUCTIONS in said


async def test_only_the_chosen_employees_and_never_assistants(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, member, task, _ = await opened(db_session, db_engine)
    auth = bearer(app, task, member)
    await put(db_session, access.READERS_KEY, {"mode": "selected", "bot_ids": [str(uuid.uuid4())]})
    assert (await call(client, auth, "knowledge_search", {"query": "退货"}))["stop"] is True
    assert (await mounted(db_session, bot, member, task)).prompt == ""
    await put(db_session, access.READERS_KEY, {"mode": "selected", "bot_ids": [str(bot.id)]})
    assert (await call(client, auth, "knowledge_search", {"query": "退货"}))["results"]
    assert not access.Policy(mode="all").allows(Bot(kind="assistant", enabled=True))


# 在哪能查 ---------------------------------------------------------------------------------------


async def said_in(session: AsyncSession, bot: Bot, task: Task, chat_type: str, chat: str) -> None:
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=uuid.uuid4().hex,
        kind="message",
        chat_type=chat_type,
        chat_id=chat,
        payload={},
        reply_context={},
    )
    session.add(event)
    await session.flush()
    task.inbound_event_id = event.id
    await session.commit()


async def test_groups_with_outsiders_get_nothing(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    lookups: dict[str, Any],
) -> None:
    bot, member, task, _ = await opened(db_session, db_engine)
    auth = bearer(app, task, member)
    lookups["oc_in"] = chats.Info(name="薪酬讨论", external=False, humans=3)
    lookups["oc_out"] = chats.Info(name="合作方", external=True, humans=3)

    async def ask(query: str) -> dict[str, Any]:
        return await call(client, auth, "knowledge_search", {"query": query})

    await said_in(db_session, bot, task, "single", "p2p")
    assert (await ask("退货 受理"))["results"]
    # 群名敏感只是不读这个群的对话，群里的同事照样能查。
    await said_in(db_session, bot, task, "group", "oc_in")
    assert (await ask("退货 订单"))["results"]
    for chat in ("oc_out", "oc_nobody_knows"):
        await said_in(db_session, bot, task, "group", chat)
        for name, args in (
            ("knowledge_search", {"query": f"退货 {chat}"}),
            ("knowledge_read", {"page": "systems/orders"}),
            ("knowledge_report", {"problem": f"缺 {chat}"}),
        ):
            refused = await call(client, auth, name, args)
            assert refused["error"] == "knowledge_not_here", (chat, name)
            assert "订单" not in refused["message"]
        task.payload = {}
        await db_session.commit()
    # 查过的结论记着，不会每次都去问飞书。
    assert [chat for _, chat in lookups["asked"]] == ["oc_in", "oc_out", "oc_nobody_knows"]
    assert (await db_session.scalars(select(KnowledgeFeedback))).all() == []


async def test_what_is_already_known_about_a_group_is_used(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    lookups: dict[str, Any],
) -> None:
    bot, member, task, _ = await opened(db_session, db_engine)
    auth = bearer(app, task, member)
    now = datetime.now(UTC)
    old = now - chats.CHECK_TTL - timedelta(minutes=1)
    for chat, reason, checked in (
        ("oc_solo", "solo", now),
        ("oc_ext", "external", now),
        ("oc_stale", None, old),
    ):
        db_session.add(
            KnowledgeChat(platform="feishu", chat_id=chat, skip_reason=reason, checked_at=checked)
        )
    await said_in(db_session, bot, task, "group", "oc_solo")
    assert (await call(client, auth, "knowledge_search", {"query": "退货"}))["results"]
    await said_in(db_session, bot, task, "group", "oc_ext")
    assert "error" in await call(client, auth, "knowledge_search", {"query": "退货流程"})
    assert lookups["asked"] == []
    # 过期的结论不算数，重新查；查不到就不给。
    await said_in(db_session, bot, task, "group", "oc_stale")
    assert "error" in await call(client, auth, "knowledge_search", {"query": "退货 步骤"})
    assert [chat for _, chat in lookups["asked"]] == ["oc_stale"]


async def test_silent_work_is_judged_by_the_group_it_belongs_to(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    lookups: dict[str, Any],
) -> None:
    bot, member, task, _ = await opened(db_session, db_engine)
    values: dict[str, Any] = {
        "source": "web",
        "status": "in_progress",
        "requester_user_id": member.id,
        "requester_name": "张三",
        "principal_user_id": member.id,
        "assignee_bot_id": bot.id,
        "tracked": True,
    }
    root = WorkTask(
        title="对接", platform="feishu", chat_id="oc_out", dispatcher_bot_id=bot.id, **values
    )
    db_session.add(root)
    await db_session.flush()
    child = WorkTask(title="查一下", parent_id=root.id, root_id=root.id, **values)
    db_session.add(child)
    await db_session.flush()
    task.payload = {"work_task_id": child.id}
    await said_in(db_session, bot, task, "single", "work:T-2")
    lookups["oc_out"] = chats.Info(name="合作方", external=True, humans=3)
    auth = bearer(app, task, member)
    assert "error" in await call(client, auth, "knowledge_search", {"query": "退货"})
    # 没有调度员的任务，chat_id 是和某个人的私聊，不拿去当群查。
    root.dispatcher_bot_id = None
    await db_session.commit()
    assert (await call(client, auth, "knowledge_search", {"query": "退货流程"}))["results"]
    assert [chat for _, chat in lookups["asked"]] == ["oc_out"]


async def test_scheduled_runs_are_judged_by_every_group_they_post_to(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    lookups: dict[str, Any],
) -> None:
    bot, member, task, _ = await opened(db_session, db_engine)
    lookups["oc_in"] = chats.Info(name="日报", external=False, humans=3)
    lookups["oc_out"] = chats.Info(name="合作方", external=True, humans=3)
    job = CronJob(
        bot_id=bot.id,
        name="日报",
        prompt="x",
        cron_expression="0 9 * * *",
        timezone="UTC",
        target_chats=["oc_in"],
        created_by=member.id,
    )
    db_session.add(job)
    await db_session.flush()
    task.kind = "cron_run"
    task.payload = {"cron_job_id": str(job.id), "config": {"target_chats": ["oc_in"]}}
    await db_session.commit()
    auth = bearer(app, task, member)
    assert (await call(client, auth, "knowledge_search", {"query": "退货"}))["results"]
    # 跑着的时候改了目标群，也按新的判断。
    job.target_chats = ["oc_in", "oc_out"]
    await db_session.commit()
    assert "error" in await call(client, auth, "knowledge_search", {"query": "退货流程"})


@pytest.mark.parametrize("payload", [{"origin": alert_sources.ORIGIN}, {"work_mode": DISCUSSION}])
async def test_alert_and_discussion_turns_get_nothing(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    payload: dict[str, Any],
) -> None:
    _, member, task, _ = await opened(db_session, db_engine)
    task.payload = payload
    await db_session.commit()
    found = await call(client, bearer(app, task, member), "knowledge_search", {"query": "退货"})
    assert found["error"] == "knowledge_not_here"


# 查到什么 ---------------------------------------------------------------------------------------


async def test_searching_and_opening_a_page_is_recorded(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    _, member, task, _ = await opened(db_session, db_engine)
    auth = bearer(app, task, member)
    found = await call(client, auth, "knowledge_search", {"query": "退货谁受理"})
    first = found["results"][0]
    assert (first["page"], first["title"]) == ("systems/orders", "订单系统")
    lines = {line["text"]: line for line in first["lines"]}
    assert any("订单助手受理" in text and line["basis"] == "有依据" for text, line in lines.items())
    everything = str(found)
    assert "小明" not in everything and "提成" not in everything and "company/pay" not in everything

    read = await call(client, auth, "knowledge_read", {"page": "systems/orders"})
    assert "退货一般两天内处理完（群聊 2026-12-20" in read["content"]
    assert read["content"].count("〔仅供参考〕") == 1
    assert "退货流程〔页面 playbooks/returns〕" in read["content"]
    assert "另有 1 句" in read["note"] and "next_cursor" not in read

    await call(client, auth, "knowledge_search", {"query": "找 13800138000 的退货"})
    await call(client, auth, "knowledge_search", {"query": "天气"})
    rows = (await db_session.scalars(select(KnowledgeQuery).order_by(KnowledgeQuery.id))).all()
    assert [row.query for row in rows] == ["退货谁受理", tools.HIDDEN, "天气"]
    assert "systems/orders" in rows[0].pages and rows[0].opened == ["systems/orders"]
    assert rows[2].pages == []

    async with make_session_factory(db_engine)() as session:
        late = datetime.now(UTC) + timedelta(days=tools.QUERY_DAYS + 1)
        assert await tools.cleanup(session, late, limit=2) == 2
        assert await tools.cleanup(session, datetime.now(UTC)) == 0


async def test_long_pages_and_sections(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    _, member, task, _ = await opened(db_session, db_engine)
    auth = bearer(app, task, member)
    part = await call(client, auth, "knowledge_read", {"page": "playbooks/returns"})
    assert "第 89 步" in part["sections"]
    whole, parts = part["content"], 1
    while cursor := part.get("next_cursor"):
        args = {"page": "playbooks/returns", "cursor": cursor}
        part = await call(client, auth, "knowledge_read", args)
        whole, parts = whole + part["content"], parts + 1
    assert parts > 1 and all(f"验货第 {n} 步" in whole for n in range(90))

    one = await call(
        client, auth, "knowledge_read", {"page": "docs/playbooks/returns.md", "section": "第 7 步"}
    )
    assert "验货第 7 步" in one["content"] and "验货第 8 步" not in one["content"]
    wrong = {"page": "playbooks/returns", "section": "没有"}
    assert "第 1 步" in (await call(client, auth, "knowledge_read", wrong))["sections"]
    stale = {"page": "playbooks/returns", "cursor": "zz.10"}
    assert (await call(client, auth, "knowledge_read", stale))["error"] == "cursor_expired"
    missing = await call(client, auth, "knowledge_read", {"page": "playbooks/退货"})
    assert missing["error"] == "page_not_found"
    assert "playbooks/returns" in [item["page"] for item in missing["similar"]]
    # 扣下的页和没有的页说法一样，不透露它存在。
    held = await call(client, auth, "knowledge_read", {"page": "company/pay"})
    assert held["error"] == "page_not_found" and "薪资" not in str(held)


async def test_registered_facts_come_first_and_are_always_current(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, member, task, _ = await opened(db_session, db_engine)
    gate = RepoGate(
        repo="example/shop-api",
        kind="external",
        approvers=[member.id],
        releases=[{"env": "prod", "workflow": "secret-workflow.yaml"}],
        note="内部备注",
    )
    db_session.add(gate)
    await db_session.commit()
    auth = bearer(app, task, member)
    found = await call(client, auth, "knowledge_search", {"query": "shop-api 上线谁批准"})
    first = found["results"][0]
    assert first["page"] == "registry/releases" and "张三" in first["lines"][0]["text"]
    page = await call(client, auth, "knowledge_read", {"page": "registry/releases"})
    assert "example/shop-api" in page["content"]
    for private in ("secret-workflow", "内部备注"):
        assert private not in str(found) + str(page)
    bots = await call(client, auth, "knowledge_read", {"page": "registry/bots"})
    assert bot.name in bots["content"]
    # 停用的人不再列出来，也不用等下一次同步。
    member_two = User(login_name="lisi", display_name="李四", status="disabled")
    db_session.add(member_two)
    await db_session.flush()
    gate.approvers = [member_two.id]
    await db_session.commit()
    again = await call(client, auth, "knowledge_read", {"page": "registry/releases"})
    assert again["error"] == "page_not_found"


async def test_topics_can_be_opened_one_by_one(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    _, member, task, _ = await opened(db_session, db_engine)
    await put(db_session, access.TOPICS_KEY, ["playbooks"])
    auth = bearer(app, task, member)
    found = await call(client, auth, "knowledge_search", {"query": "退货"})
    assert {item["page"] for item in found["results"]} == {"playbooks/returns"}
    closed = await call(client, auth, "knowledge_search", {"query": "退货", "topic": "systems"})
    assert closed["results"] == []
    missing = await call(client, auth, "knowledge_read", {"page": "systems/orders"})
    assert missing["error"] == "page_not_found" and "systems/orders" not in str(missing)


async def test_hiding_and_purging_take_effect_on_the_next_call(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    _, member, task, (_, chat_item) = await opened(db_session, db_engine)
    auth = bearer(app, task, member)
    read = {"page": "systems/orders"}
    assert "两天内" in (await call(client, auth, "knowledge_read", read))["content"]
    item = await db_session.get(KnowledgeItem, chat_item)
    assert item is not None
    item.status = "purged"
    await db_session.commit()
    after = await call(client, auth, "knowledge_read", read)
    assert "两天内" not in after["content"] and "订单助手" in after["content"]
    page = await db_session.scalar(select(KnowledgePage).where(KnowledgePage.path == read["page"]))
    assert page is not None
    page.visibility = "hidden"
    task.payload = {}
    await db_session.commit()
    assert "error" in await call(client, auth, "knowledge_read", read)


# 报错 -------------------------------------------------------------------------------------------


async def test_a_mistake_is_recorded_once_and_changes_nothing(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, member, task, _ = await opened(db_session, db_engine)
    auth = bearer(app, task, member)
    found = await call(client, auth, "knowledge_search", {"query": "退货谁受理"})
    line = found["results"][0]["lines"][0]
    body = {"target": line["id"], "problem": "已经改由仓库受理", "evidence": "T-9"}
    assert (await call(client, auth, "knowledge_report", body))["recorded"] is True
    again = await call(client, auth, "knowledge_report", {**body, "problem": "再说一次"})
    assert "已经报过" in again["message"]
    await call(client, auth, "knowledge_report", {"problem": "缺少换货流程"})
    await call(client, auth, "knowledge_report", {"problem": "缺少补发流程"})
    rows = (
        await db_session.scalars(select(KnowledgeFeedback).order_by(KnowledgeFeedback.id))
    ).all()
    assert [row.problem for row in rows] == [body["problem"], "缺少换货流程", "缺少补发流程"]
    first = rows[0]
    assert (first.bot_id, first.user_id, first.task_id) == (bot.id, member.id, task.id)
    assert first.page == "systems/orders" and "退货" in first.quote
    texts = (await db_session.scalars(select(KnowledgeStatement.text))).all()
    assert first.quote in texts

    phone = {"problem": "找 13800138000 问"}
    assert (await call(client, auth, "knowledge_report", phone))["error"] == "sensitive_content"
    # 指到没给出去的句，和指到不存在的句一样。
    hidden = await db_session.scalar(
        select(KnowledgeStatement.id).where(KnowledgeStatement.text.contains("小明"))
    )
    for target in (f"S-{hidden}", "S-999999", "company/pay"):
        result = await call(client, auth, "knowledge_report", {"target": target, "problem": "x"})
        assert result["error"] == "target_not_found", target


async def test_bad_arguments_are_explained(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    _, member, task, _ = await opened(db_session, db_engine)
    auth = bearer(app, task, member)
    wrong = await call(client, auth, "knowledge_search", {"query": "x", "topic": "nope"})
    assert wrong["error"] == "invalid_arguments" and "topic" in wrong["message"]
    for _ in range(2):
        await call(client, auth, "knowledge_search", {"query": "重复"})
    stopped = await call(client, auth, "knowledge_search", {"query": "重复"})
    assert stopped["error"] == "repeated_call"
