"""全体成员在网页上看知识库，以及管理员管开放范围、看查询和反馈。"""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import AuditLog, Bot, KnowledgeFeedback, KnowledgePage, KnowledgeQuery
from coreman.core.db.session import make_session_factory
from coreman.core.kb import access, pages, tools
from tests.api.conftest import login_as
from tests.api.test_knowledge_admin import seed
from tests.api.test_knowledge_tools import put

ADMIN = "/api/admin/knowledge"
OPEN = "/api/knowledge"


async def content(db_engine: AsyncEngine) -> None:
    tree = {
        "docs/systems/orders.md": "# 订单系统\n\n- 退货由订单助手受理\n- 薪资另算\n",
        "docs/company/pay.md": "# 薪资口径\n\n- 退货提成\n",
    }
    await pages.sync(make_session_factory(db_engine), tree, ("薪资",))


async def test_members_see_nothing_until_it_is_opened(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    await login_as(client, db_session)
    await content(db_engine)
    assert (await client.get(OPEN)).json()["data"] == {"open": False}
    for path in ("/pages", "/page?path=systems/orders"):
        assert (await client.get(OPEN + path)).status_code == 403
    report = {"target": "systems/orders", "problem": "错了"}
    assert (await client.post(f"{OPEN}/feedback", json=report)).status_code == 403


async def test_members_browse_what_employees_can_find(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    member = await login_as(client, db_session)
    await content(db_engine)
    await put(db_session, access.WEB_KEY, True)
    await put(db_session, access.KEYWORDS_KEY, ["薪资"])
    assert (await client.get(OPEN)).json()["data"] == {"open": True}

    async def listed(**params: Any) -> dict[str, dict[str, Any]]:
        data = (await client.get(f"{OPEN}/pages", params=params)).json()["data"]
        assert data["total"] == len(data["items"])
        return {item["path"]: item for item in data["items"]}

    assert set(await listed()) == {"systems/orders"}
    assert await listed(topic="roles") == {}
    found = await listed(q="退货")
    assert found["systems/orders"]["snippets"] == ["退货由订单助手受理"]
    # 不给的内容搜不到，也看不出它存在。
    assert await listed(q="薪资") == {}
    assert (await client.get(f"{OPEN}/page?path=company/pay")).status_code == 404
    page = (await client.get(f"{OPEN}/page?path=systems/orders")).json()["data"]
    assert "订单助手" in page["content"] and "薪资" not in page["content"]
    assert page["omitted"] == 1
    assert (await client.get(f"{OPEN}/pages?topic=x")).status_code == 422

    async def report(target: str, problem: str) -> int:
        body = {"target": target, "problem": problem}
        return (await client.post(f"{OPEN}/feedback", json=body)).status_code

    assert await report("systems/orders", "已经改了") == 200
    assert await report("company/pay", "x") == 404
    assert await report("systems/orders", "问 13800138000") == 422
    (row,) = (await db_session.scalars(select(KnowledgeFeedback))).all()
    assert (row.user_id, row.bot_id, row.page) == (member.id, None, "systems/orders")


async def test_an_admin_decides_who_can_search(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    admin = await login_as(client, db_session, role="platform_admin")
    await seed(db_session, admin.id)
    await db_session.commit()

    async def save(**body: Any) -> httpx.Response:
        return await client.put(f"{ADMIN}/settings", json=body)

    before = (await client.get(ADMIN)).json()["data"]
    assert before["readers"] == {
        "mode": "off",
        "bot_keys": [],
        "topics": [],
        "members_can_browse": False,
    }
    assert [bot["bot_key"] for bot in before["candidates"]] == ["lead"]
    assert {bot["bot_key"] for bot in before["reader_candidates"]} == {"lead", "alpha"}
    # 选了「指定员工」却一个都没选，等于谁都查不了：直接说清楚。
    assert (await save(readers="selected")).status_code == 422
    assert (await save(reader_bots=["nobody"])).status_code == 422
    assert (await save(reader_topics=["nope"])).status_code == 422
    saved = await save(
        readers="selected", reader_bots=["alpha"], reader_topics=["roles"], members_can_browse=True
    )
    readers = saved.json()["data"]["readers"]
    assert readers == {
        "mode": "selected",
        "bot_keys": ["alpha"],
        "topics": ["roles"],
        "members_can_browse": True,
    }
    policy = await access.policy(db_session)
    bots = {bot.bot_key: bot for bot in await db_session.scalars(select(Bot))}
    assert policy.allows(bots["alpha"]) and not policy.allows(bots["lead"])
    # 关掉时留着名单，再开不用重选。
    assert (await save(readers="off")).json()["data"]["readers"]["bot_keys"] == ["alpha"]
    log = (
        await db_session.scalars(
            select(AuditLog).where(AuditLog.action == "knowledge.settings.update")
        )
    ).all()
    assert any("readers" in (row.diff or {}) for row in log)


async def test_feedback_is_handled_and_usage_is_counted(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    admin = await login_as(client, db_session, role="platform_admin")
    lead = await seed(db_session, admin.id)
    rows = [
        KnowledgeFeedback(bot_id=lead.id, problem="缺换货流程"),
        KnowledgeFeedback(user_id=admin.id, target="a", page="a", problem="写错了"),
    ]
    db_session.add_all(rows)
    for query, found, opened in (
        ("换货", [], []),
        ("换货", [], []),
        (tools.HIDDEN, [], []),
        ("退货", ["a"], ["a"]),
    ):
        db_session.add(
            KnowledgeQuery(bot_id=lead.id, task_id=1, query=query, pages=found, opened=opened)
        )
    await db_session.commit()
    listed = (await client.get(f"{ADMIN}/feedback", params={"status": "open"})).json()["data"]
    assert [(item["bot"], item["user"], item["problem"]) for item in listed["items"]] == [
        (None, admin.display_name, "写错了"),
        (lead.name, None, "缺换货流程"),
    ]
    done = await client.post(f"{ADMIN}/feedback/{rows[0].id}", json={"status": "resolved"})
    assert done.json()["data"]["handled_by"] == admin.display_name
    left = (await client.get(f"{ADMIN}/feedback", params={"status": "open"})).json()["data"]
    assert left["total"] == 1
    back = await client.post(f"{ADMIN}/feedback/{rows[0].id}", json={"status": "open"})
    assert back.json()["data"]["handled_by"] is None
    missing = await client.post(f"{ADMIN}/feedback/999999", json={"status": "open"})
    assert missing.status_code == 404

    usage = (await client.get(f"{ADMIN}/usage")).json()["data"]
    assert (usage["searches"], usage["tasks"], usage["missed"], usage["opened"]) == (4, 1, 3, 1)
    assert usage["missed_queries"] == [{"query": "换货", "count": 2}]
    assert usage["bots"] == [{"name": lead.name, "count": 4}]


async def test_releasing_a_page_also_allows_the_words_in_its_text(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    await login_as(client, db_session, role="platform_admin")
    await content(db_engine)
    await put(db_session, access.WEB_KEY, True)
    await put(db_session, access.KEYWORDS_KEY, ["薪资", "绩效"])
    page = await db_session.scalar(
        select(KnowledgePage).where(KnowledgePage.path == "systems/orders")
    )
    assert page is not None
    body = {"hidden": False}
    released = await client.post(f"{ADMIN}/pages/{page.id}/visibility", json=body)
    assert released.json()["data"]["visibility"] == "released"
    shown = (await client.get(f"{OPEN}/page?path=systems/orders")).json()["data"]
    assert "薪资另算" in shown["content"]
    # 放开之后新出现的词照样挡，页面本身不受影响。
    tree = {"docs/systems/orders.md": "# 订单系统\n\n- 薪资另算\n- 绩效另算\n"}
    await pages.sync(make_session_factory(db_engine), tree, ("薪资", "绩效"))
    shown = (await client.get(f"{OPEN}/page?path=systems/orders")).json()["data"]
    assert "薪资另算" in shown["content"] and "绩效" not in shown["content"]
