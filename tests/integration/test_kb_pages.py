"""Wiki 同步进数据库：编号稳定、内容跟着变、管理员定的可见状态不被改回去。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.db.models import (
    Bot,
    KnowledgeCitation,
    KnowledgeItem,
    KnowledgePage,
    KnowledgeStatement,
)
from coreman.core.db.session import make_session_factory
from coreman.core.kb import pages, runner
from tests.integration.test_kb_runner import (
    LEAD_DIR,
    NOW,
    model,  # noqa: F401 假的模型
    node,  # noqa: F401 假的节点
    seed,
)

WORDS = ("财务",)


async def seed_items(engine: AsyncEngine, count: int) -> list[int]:
    await seed(engine)
    async with make_session_factory(engine)() as session:
        lead = (await session.execute(select(Bot).where(Bot.bot_key == "lead"))).scalar_one()
        rows = [
            KnowledgeItem(
                bot_id=lead.id,
                kind="role",
                topic="分工",
                text=f"第 {n} 条",
                source_kind="task",
                source_ref="T-1",
                status="compiled",
            )
            for n in range(count)
        ]
        session.add_all(rows)
        await session.commit()
        return [row.id for row in rows]


async def state(engine: AsyncEngine) -> dict[str, tuple[int, set[int]]]:
    """每一句的原文 → （编号，引用的条目）。"""
    async with make_session_factory(engine)() as session:
        rows = (await session.execute(select(KnowledgeStatement))).scalars().all()
        links = (await session.execute(select(KnowledgeCitation))).scalars().all()
        return {
            row.text: (row.id, {link.item_id for link in links if link.statement_id == row.id})
            for row in rows
        }


async def page(engine: AsyncEngine, path: str) -> KnowledgePage:
    async with make_session_factory(engine)() as session:
        return (
            await session.execute(select(KnowledgePage).where(KnowledgePage.path == path))
        ).scalar_one()


async def test_statements_keep_their_ids_across_syncs(db_engine: AsyncEngine) -> None:
    a, b, c = await seed_items(db_engine, 3)
    factory = make_session_factory(db_engine)
    tree = {
        "docs/a.md": f"# 甲\n- 一（K-{a}）\n- 二（K-{b}，K-99999）\n- 没有来源\n",
        "docs/b.md": f"# 乙\n- 三（K-{c}）\n",
    }

    first = await pages.sync(factory, tree, WORDS)
    assert (first["pages"], first["statements"], first["added"]) == (2, 4, 4)
    assert first["unknown_items"] == [99999]
    before, stamp = await state(db_engine), (await page(db_engine, "a")).updated_at
    assert before[f"- 二（K-{b}，K-99999）"][1] == {b}

    # 同样的内容再来一次：什么都不动。
    again = await pages.sync(factory, tree, WORDS)
    assert (again["added"], again["changed"], again["removed"]) == (0, 0, 0)
    assert await state(db_engine) == before
    assert (await page(db_engine, "a")).updated_at == stamp

    # 前面插一句、改一句的措辞、删一句、整页删掉。
    tree = {"docs/a.md": f"# 甲\n- 新的\n- 一（K-{a}）\n- 二改了说法（K-{b}）\n"}
    third = await pages.sync(factory, tree, WORDS)
    assert (third["added"], third["changed"], third["removed"]) == (1, 1, 1)
    assert third["pages_removed"] == 1
    after = await state(db_engine)
    assert after[f"- 一（K-{a}）"] == before[f"- 一（K-{a}）"]
    assert after[f"- 二改了说法（K-{b}）"] == before[f"- 二（K-{b}，K-99999）"]
    assert set(after) == {"- 新的", f"- 一（K-{a}）", f"- 二改了说法（K-{b}）"}
    async with factory() as session:
        texts = (
            await session.execute(
                select(KnowledgeStatement.text).order_by(KnowledgeStatement.position)
            )
        ).scalars()
        assert list(texts)[0] == "- 新的"


async def test_repeated_sentences_stay_separate(db_engine: AsyncEngine) -> None:
    (a,) = await seed_items(db_engine, 1)
    factory = make_session_factory(db_engine)
    tree = {"docs/a.md": f"- 同一句（K-{a}）\n- 同一句（K-{a}）\n"}
    await pages.sync(factory, tree, WORDS)
    again = await pages.sync(factory, tree, WORDS)
    assert again["statements"] == 2 and again["added"] == again["removed"] == 0


async def test_what_an_admin_decided_about_a_page_survives(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    tree = {
        "docs/a.md": "# 财务口径\n- 一\n",
        "docs/b.md": "# 乙\n- 财务来定\n",
        "docs/c.md": "# 丙\n- 一\n",
    }

    async def look(words: tuple[str, ...] = WORDS) -> dict[str, str]:
        await pages.sync(factory, tree, words)
        async with factory() as session:
            rows = (await session.execute(select(KnowledgePage))).scalars()
            return {row.path: row.visibility for row in rows}

    # 标题带敏感词的扣下；只在正文提到的不扣，但记下来。
    assert await look() == {"a": "held", "b": "visible", "c": "visible"}
    assert (await page(db_engine, "b")).mentions == ["财务"]
    async with factory() as session:
        for path, value in (("a", "released"), ("c", "hidden")):
            await session.execute(
                update(KnowledgePage).where(KnowledgePage.path == path).values(visibility=value)
            )
        await session.commit()
    assert await look() == {"a": "released", "b": "visible", "c": "hidden"}
    # 放开过的页又带上了别的敏感词：重新扣下。
    tree["docs/a.md"] = "# 财务口径\n## 绩效\n- 一\n"
    assert await look((*WORDS, "绩效")) == {"a": "held", "b": "visible", "c": "hidden"}


async def test_an_empty_wiki_does_not_wipe_the_pages(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    await pages.sync(factory, {"docs/a.md": "- 一\n"}, WORDS)
    with pytest.raises(pages.EmptyWiki):
        await pages.sync(factory, {"AGENTS.md": "# 新换的调度员"}, WORDS)
    assert set(await state(db_engine)) == {"- 一"}


async def test_every_run_publishes_the_wiki(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)

    report = await runner.run(factory, store, NOW)

    assert report["status"] == "ok" and report["published"]["statements"] >= 6
    found = await state(db_engine)
    (text,) = [text for text in found if "K-1）" in text]
    assert text in model.node.files[LEAD_DIR]["docs/roles.md"] and found[text][1] == {1}

    # 清除：标上之后马上看不到，清除回合做完、同步之后库里也没有了。
    async with factory() as session:
        await session.execute(
            update(KnowledgeItem).where(KnowledgeItem.id == 1).values(status="purged")
        )
        await session.commit()
        shown = await session.execute(select(KnowledgeStatement.text).where(pages.readable()))
        assert text not in shown.scalars().all()
    await store.set(runner.PURGE_KEY, True)
    done = await runner.cleanup(factory, store, NOW + timedelta(hours=1))
    assert done is not None and done["published"]["removed"] >= 1
    assert text not in await state(db_engine)

    # 同步出错不算这次运行失败，写在记录里。
    async def broken(*_: object) -> None:
        raise pages.EmptyWiki("读不到")

    monkeypatch.setattr(pages, "sync", broken)
    later = await runner.run(factory, store, NOW + timedelta(days=1))
    assert later["status"] == "ok" and later["published"] == {"error": "读不到"}
