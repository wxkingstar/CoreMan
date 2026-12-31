"""平台保管知识库之后，管理员在网页上改内容：改句、确认、撤下、并页、撤销、待处理、换正本。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import (
    AuditLog,
    Bot,
    KnowledgeCitation,
    KnowledgeItem,
    KnowledgePage,
    KnowledgeStatement,
    Setting,
)
from coreman.core.db.session import make_session_factory
from coreman.core.kb import access, chats, clues, compiler, export, notify, pages, registry, search
from tests.api.conftest import login_as
from tests.api.test_knowledge_admin import BASE, seed


class Site:
    """已经切到平台的知识库，和登录了的管理员。"""

    def __init__(self, client: httpx.AsyncClient, session: AsyncSession, engine: AsyncEngine):
        self.client, self.session = client, session
        self.factory = make_session_factory(engine)
        self.items: list[int] = []

    async def page(self, path: str) -> dict[str, Any]:
        response = await self.client.get(f"{BASE}/page", params={"path": path})
        assert response.status_code == 200, response.text
        return response.json()["data"]  # type: ignore[no-any-return]

    async def line(self, path: str, text: str) -> dict[str, Any]:
        return next(row for row in (await self.page(path))["statements"] if row["text"] == text)

    async def change(self, path: str, line: str, action: str, **values: Any) -> httpx.Response:
        page = await self.page(path)
        row = next(row for row in page["statements"] if row["text"] == line)
        body = {"version": page["version"], "action": action, **values}
        return await self.client.patch(f"{BASE}/statements/{row['id']}", json=body)

    async def index(self) -> search.Index:
        async with self.factory() as session:
            return await search.index(session, chats.DEFAULT_KEYWORDS)


async def put(session: AsyncSession, key: str, value: Any) -> None:
    session.add(Setting(key=key, value=value))
    await session.commit()


@pytest.fixture
async def site(client, db_session, db_engine) -> Site:
    admin = await login_as(client, db_session, role="platform_admin")
    lead = await seed(db_session, admin.id)
    out = Site(client, db_session, db_engine)
    items = [
        KnowledgeItem(
            bot_id=lead.id,
            kind="process",
            topic="退款",
            text="x",
            source_kind=kind,
            source_ref=ref,
            status="compiled",
            occurred_on=date(2026, 12, 1),
        )
        for kind, ref in (("rules", "rules:alpha"), ("group", "group:feishu:oc:2026-12-20"))
    ]
    db_session.add_all(items)
    await db_session.commit()
    out.items = [item.id for item in items]
    a, b = out.items
    await pages.sync(
        out.factory,
        {
            "docs/systems/refund.md": f"# 退款系统\n\n## 规则\n\n- 三天到账（规则文档 甲，K-{a}）\n"
            f"- （待确认）五天到账（群聊 2026-12-20，K-{b}）\n\n"
            f"| 步骤 | 谁 |\n|---|---|\n| 审核 | 甲 |\n",
            "docs/playbooks/refund.md": f"# 怎么退款\n\n- 先查订单（规则文档 甲，K-{a}）\n",
        },
        chats.DEFAULT_KEYWORDS,
    )
    await compiler.prepare(out.factory)
    return out


async def switched(site: Site) -> None:
    await site.client.put(f"{BASE}/settings", json={"bot_key": "lead", "readers": "all"})
    response = await site.client.post(f"{BASE}/source", json={"to": "platform"})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["source"] == "platform"


async def test_nothing_can_be_edited_before_the_switch(site: Site) -> None:
    page = await site.page("systems/refund")
    assert page["editable"] is False

    response = await site.change("systems/refund", "三天到账", "confirm")

    assert response.status_code == 409 and "切换" in response.json()["message"]
    # 没把知识库开放给承接员工之前也不能切：切完它就查不到了。
    response = await site.client.post(f"{BASE}/source", json={"to": "platform"})
    assert response.status_code == 409 and "开放给承接员工" in response.json()["message"]


async def test_only_managers_can_edit(site: Site, client, db_session) -> None:
    await switched(site)
    await login_as(client, db_session, role="team_lead")
    for method, path, body in (
        ("post", "/source", {"to": "workspace"}),
        ("post", "/pages/1/statements", {"version": 1, "text": "一句话"}),
        ("patch", "/pages/1", {"version": 1}),
        ("patch", "/statements/1", {"version": 1, "action": "confirm"}),
        ("post", "/revisions/1/undo", None),
        ("get", "/revisions", None),
        ("get", "/todo", None),
        ("get", "/compare", None),
    ):
        response = await client.request(method, BASE + path, json=body)
        assert response.status_code == 403, path


async def test_editing_a_sentence_and_undoing_it(site: Site) -> None:
    await switched(site)
    assert (await site.page("systems/refund"))["editable"] is True

    response = await site.change("systems/refund", "三天到账", "edit", text="退款两天到账")

    assert response.status_code == 200, response.text
    line = await site.line("systems/refund", "退款两天到账")
    assert line["origin"] == "human" and line["status"] == "current"
    # 原来的来源还在，人改过的算有依据，查得到。
    index = await site.index()
    (hit,) = [
        found for section in index.sections for found in section.lines if "两天到账" in found.text
    ]
    assert hit.backed and hit.on == datetime.now(UTC).date() and f"K-{site.items[0]}" in hit.text

    listed = await site.client.get(f"{BASE}/revisions", params={"path": "systems/refund"})
    latest = listed.json()["data"]["items"][0]
    assert (latest["action"], latest["before"], latest["after"]) == (
        "edit",
        "三天到账",
        "退款两天到账",
    )
    assert latest["user"] and latest["undoable"]
    undone = await site.client.post(f"{BASE}/revisions/{latest['id']}/undo")
    assert undone.status_code == 200, undone.text
    line = await site.line("systems/refund", "三天到账")
    assert line["origin"] == "compiled"
    # 同一处不能撤两次。
    again = await site.client.post(f"{BASE}/revisions/{latest['id']}/undo")
    assert again.status_code == 409
    actions = (await site.session.scalars(select(AuditLog.action))).all()
    assert {
        "knowledge.source.switch",
        "knowledge.statement.edit",
        "knowledge.revision.undo",
    } <= set(actions)


async def test_an_outdated_page_is_not_overwritten(site: Site) -> None:
    await switched(site)
    page = await site.page("systems/refund")
    row = page["statements"][0]
    url = f"{BASE}/statements/{row['id']}"
    body = {"version": page["version"], "action": "confirm"}
    assert (await site.client.patch(url, json=body)).status_code == 200
    late = await site.client.patch(url, json={**body, "action": "withdraw"})
    assert late.status_code == 409 and "刷新" in late.json()["message"]


async def test_withdrawing_and_restoring(site: Site) -> None:
    await switched(site)
    await site.change("systems/refund", "三天到账", "withdraw", reason="不对了")

    page = await site.page("systems/refund")
    assert "三天到账" not in page["content"] and page["counts"]["current"] == 1
    assert "三天到账" not in str([s.lines for s in (await site.index()).sections])

    await site.change("systems/refund", "三天到账", "restore")
    assert "三天到账" in (await site.page("systems/refund"))["content"]


async def test_what_a_person_writes_is_checked(site: Site) -> None:
    await switched(site)
    page = await site.page("systems/refund")
    url = f"{BASE}/pages/{page['id']}/statements"

    bad = await site.client.post(
        url, json={"version": page["version"], "text": "找 someone@example.com 办"}
    )
    assert bad.status_code == 422 and "邮箱" in bad.json()["message"]
    good = await site.client.post(
        url, json={"version": page["version"], "section": "规则", "text": "节假日必须顺延"}
    )
    assert good.status_code == 200, good.text
    line = await site.line("systems/refund", "节假日必须顺延")
    assert line["section"] == "规则" and line["origin"] == "human"
    # 人写的规矩不用再确认。
    assert "节假日必须顺延" in str([s.lines for s in (await site.index()).sections])


async def test_renaming_and_merging_pages(site: Site) -> None:
    await switched(site)
    small, big = await site.page("playbooks/refund"), await site.page("systems/refund")
    renamed = await site.client.patch(
        f"{BASE}/pages/{big['id']}", json={"version": big["version"], "title": "退款"}
    )
    assert renamed.status_code == 200
    merged = await site.client.patch(
        f"{BASE}/pages/{small['id']}",
        json={"version": small["version"], "merge_into": "systems/refund"},
    )
    assert merged.status_code == 200, merged.text

    # 旧路径打开的是新页。
    page = await site.page("playbooks/refund")
    assert page["path"] == "systems/refund" and page["title"] == "退款"
    assert "先查订单" in page["content"]
    listed = (await site.client.get(f"{BASE}/pages")).json()["data"]["items"]
    assert [row["path"] for row in listed] == ["systems/refund"]
    await put(site.session, access.WEB_KEY, True)
    seen = await site.client.get("/api/knowledge/page", params={"path": "playbooks/refund"})
    assert seen.json()["data"]["path"] == "systems/refund"


async def test_the_todo_list_shows_both_sides(site: Site) -> None:
    await switched(site)
    three = await site.line("systems/refund", "三天到账")
    five = await site.line("systems/refund", "五天到账")
    await site.session.execute(
        update(KnowledgeStatement)
        .where(KnowledgeStatement.id == five["id"])
        .values(disputes=three["id"])
    )
    await site.session.commit()

    data = (await site.client.get(f"{BASE}/todo")).json()["data"]

    assert data["total"] == 1 and data["editable"] and data["feedback"] == 0 and data["held"] == 0
    (row,) = data["items"]
    assert row["text"] == "五天到账" and row["sources"] == "群聊 2026-12-20"
    assert row["against"] == {"id": three["id"], "text": "三天到账", "sources": "规则文档 甲"}
    await site.change("systems/refund", "五天到账", "confirm")
    assert (await site.client.get(f"{BASE}/todo")).json()["data"]["total"] == 0


async def test_the_shadow_can_be_read_but_not_changed(site: Site) -> None:
    (shadow,) = (
        await site.client.get(f"{BASE}/pages", params={"edition": "shadow", "topic": "systems"})
    ).json()["data"]["items"]
    live = await site.page("systems/refund")
    assert shadow["id"] != live["id"]
    page = await site.client.get(
        f"{BASE}/page", params={"path": "systems/refund", "edition": "shadow"}
    )
    assert page.json()["data"]["editable"] is False
    hide = await site.client.post(f"{BASE}/pages/{shadow['id']}/visibility", json={"hidden": True})
    assert hide.status_code == 404
    data = (await site.client.get(f"{BASE}/compare")).json()["data"]
    assert data["live"]["pages"] == data["shadow"]["pages"] == 2 and data["only_shadow"] == []


async def test_switching_back(site: Site) -> None:
    await switched(site)
    await site.change("systems/refund", "三天到账", "edit", text="退款两天到账")
    response = await site.client.post(f"{BASE}/source", json={"to": "workspace"})
    assert response.status_code == 200
    page = await site.page("systems/refund")
    assert "三天到账" in page["content"] and page["editable"] is False


async def test_undoing_a_replacement_brings_the_old_one_back(site: Site) -> None:
    await switched(site)
    from coreman.core.kb import editions

    async with site.factory() as session:
        book = await editions.load(session, "live")
        editor = editions.Editor(session, book, {}, date(2026, 12, 31), [])
        row = next(r for r in book.statements.values() if "三天到账" in r.text)
        item = await session.get(KnowledgeItem, site.items[1])
        assert item is not None
        await editor.supersede(row, "一天到账", [item])
        await editor.finish()
        await session.commit()
    listed = (await site.client.get(f"{BASE}/revisions")).json()["data"]["items"]
    replaced = next(row for row in listed if row["action"] == "supersede")

    response = await site.client.post(f"{BASE}/revisions/{replaced['id']}/undo")

    assert response.status_code == 200, response.text
    assert (await site.line("systems/refund", "三天到账"))["status"] == "current"
    assert (await site.line("systems/refund", "一天到账"))["status"] == "withdrawn"


async def test_export_and_the_dispatcher_table(site: Site) -> None:
    async with site.factory() as session:
        assert await export.files(session) is None
    await switched(site)
    async with site.factory() as session:
        await session.execute(
            update(KnowledgePage)
            .where(KnowledgePage.path == "playbooks/refund")
            .values(visibility="hidden")
        )
        await session.execute(
            update(Bot).where(Bot.bot_key == "alpha").values(description="查订单、做退款")
        )
        await session.commit()
        files = await export.files(session)
        table = await registry.routes(session)
    assert files is not None and set(files) == {"knowledge/systems/refund.md", "knowledge/index.md"}
    text = files["knowledge/systems/refund.md"]
    assert text.startswith("# 退款系统") and "- （待确认）五天到账" in text
    assert "- 订单助手：查订单、做退款" in table and "调度员：" not in table
    assert "不要再读" in table and len(table) <= registry.ROUTES_CHARS + 60


async def test_clues_only_point_at_well_founded_pages(site: Site) -> None:
    policy = access.Policy(mode="all")
    index = await site.index()
    found = clues.note(index, "客户问退款几天到账", policy)
    assert found is not None and "systems/refund" in found and "五天到账" not in found
    assert len(found) < 500
    assert clues.note(index, "完全无关的天气", policy) is None
    # 没有依据的内容不拿来指路。
    await site.session.execute(update(KnowledgeItem).values(confidence="inferred"))
    await site.session.execute(update(KnowledgePage).values(updated_at=datetime.now(UTC)))
    await site.session.commit()
    assert clues.note(await site.index(), "客户问退款几天到账", policy) is None


async def test_the_weekly_list_is_sent_only_after_the_switch(site: Site) -> None:
    async with site.factory() as session:
        assert await notify.todo_text(session) is None
    await switched(site)
    async with site.factory() as session:
        text = await notify.todo_text(session)
    assert text is not None and "1 句待确认" in text


async def test_a_purged_sentence_cannot_be_brought_back(site: Site) -> None:
    await switched(site)
    row = await site.line("systems/refund", "三天到账")
    await site.change("systems/refund", "三天到账", "confirm")
    await site.client.post(f"{BASE}/items/purge", json={"ids": [site.items[0]]})

    page = await site.page("systems/refund")
    assert row["id"] not in {line["id"] for line in page["statements"]}
    body = {"version": page["version"], "action": "restore"}
    response = await site.client.patch(f"{BASE}/statements/{row['id']}", json=body)
    assert response.status_code == 409
    listed = (await site.client.get(f"{BASE}/revisions")).json()["data"]["items"]
    assert all(
        entry["before"] is None and not entry["undoable"]
        for entry in listed
        if entry["statement"] == f"S-{row['id']}"
    )
    links = await site.session.scalars(
        select(KnowledgeCitation).where(KnowledgeCitation.item_id == site.items[0])
    )
    assert links.first() is None


async def test_hiding_a_page_survives_switching_both_ways(site: Site) -> None:
    async def visible() -> set[str]:
        return set((await site.index()).pages)

    page = await site.page("systems/refund")
    await site.client.post(f"{BASE}/pages/{page['id']}/visibility", json={"hidden": True})
    await switched(site)
    assert await visible() == {"playbooks/refund"}
    other = await site.page("playbooks/refund")
    await site.client.post(f"{BASE}/pages/{other['id']}/visibility", json={"hidden": True})
    await site.client.post(f"{BASE}/source", json={"to": "workspace"})
    assert await visible() == set()


async def test_a_hidden_page_cannot_be_merged_into_an_open_one(site: Site) -> None:
    await switched(site)
    page = await site.page("playbooks/refund")
    path = f"{BASE}/pages/{page['id']}"
    await site.client.post(f"{path}/visibility", json={"hidden": True})
    page = await site.page("playbooks/refund")
    body = {"version": page["version"], "merge_into": "systems/refund"}
    response = await site.client.patch(path, json=body)
    assert response.status_code == 409 and "公开" in response.json()["message"]


async def test_retiring_can_be_undone_after_the_page_is_gone(site: Site) -> None:
    await switched(site)
    from coreman.core.kb import changes, upkeep

    async with site.factory() as session:
        editor = await upkeep.fresh(session, "live", [], today=date(2026, 12, 31), keywords=[])
        rows = {pages.plain(row.text): row for row in editor.book.statements.values()}
        small = editor.book.pages["playbooks/refund"]
        extra = await editor.add(small, "", "只是当时的过程", [])
        await upkeep.regroup(
            editor,
            upkeep.Job("playbooks/refund", "", True),
            [
                changes.Op("move", s=(rows["先查订单"].id,), page="systems/refund", section="规则"),
                changes.Op("retire", s=(extra.id,)),
            ],
        )
        await session.commit()
    line = await site.line("systems/refund", "只是当时的过程")
    assert line["status"] == "superseded"
    listed = (await site.client.get(f"{BASE}/revisions")).json()["data"]["items"]
    retired = next(row for row in listed if row["action"] == "retire")
    response = await site.client.post(f"{BASE}/revisions/{retired['id']}/undo")
    assert response.status_code == 200, response.text
    assert (await site.line("systems/refund", "只是当时的过程"))["status"] == "current"


async def test_hiding_brings_back_what_the_trial_copy_moved_elsewhere(site: Site) -> None:
    from coreman.core.kb import changes, upkeep

    async with site.factory() as session:
        editor = await upkeep.fresh(session, "shadow", [], today=date(2026, 12, 31), keywords=[])
        rows = {pages.plain(row.text): row for row in editor.book.statements.values()}
        await upkeep.regroup(
            editor,
            upkeep.Job("playbooks/refund", "", True),
            [changes.Op("move", s=(rows["先查订单"].id,), page="systems/refund", section="规则")],
        )
        await session.commit()
    path = f"{BASE}/pages/{(await site.page('playbooks/refund'))['id']}/visibility"

    async def shadow() -> dict[str, dict[str, Any]]:
        listed = await site.client.get(f"{BASE}/pages", params={"edition": "shadow"})
        return {row["path"]: row for row in listed.json()["data"]["items"]}

    assert set(await shadow()) == {"systems/refund"}
    await site.client.post(path, json={"hidden": True})
    found = await shadow()
    assert found["playbooks/refund"]["visibility"] == "hidden"
    assert found["systems/refund"]["visibility"] == "visible"
    await site.client.post(path, json={"hidden": False})
    assert (await shadow())["playbooks/refund"]["visibility"] == "released"
    await site.client.post(path, json={"hidden": True})
    await switched(site)
    assert "先查订单" not in str([s.lines for s in (await site.index()).sections])


async def test_releasing_does_not_cover_words_only_the_trial_copy_has(site: Site) -> None:
    from coreman.core.kb import upkeep

    async with site.factory() as session:
        editor = await upkeep.fresh(
            session, "shadow", [], today=date(2026, 12, 31), keywords=chats.DEFAULT_KEYWORDS
        )
        page = editor.book.pages["systems/refund"]
        await editor.add(page, "财务", "这一段只有影子版有", [])
        await editor.finish()
        assert page.visibility == "held"
        await session.commit()
    live = await site.page("systems/refund")
    await site.client.post(f"{BASE}/pages/{live['id']}/visibility", json={"hidden": False})
    await switched(site)
    assert (await site.page("systems/refund"))["visibility"] == "held"
