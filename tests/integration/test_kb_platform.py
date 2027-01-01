"""平台自己编译的那一份：改动清单怎么落、依据强弱怎么把关、失效、清除、整理和切换。"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.db.models import (
    Bot,
    KnowledgeItem,
    KnowledgePage,
    KnowledgeRevision,
    KnowledgeStatement,
)
from coreman.core.db.session import make_session_factory
from coreman.core.kb import changes, compiler, editions, extract, pages, runner, search, upkeep
from tests.integration.test_kb_runner import (
    ALPHA_DIR,
    ALPHA_RULES,
    LEAD_DIR,
    NOW,
    model,  # noqa: F401 假的模型
    node,  # noqa: F401 假的节点
    seed,
)

TODAY = date(2026, 12, 31)
WORDS = ("财务",)


async def add_items(engine: AsyncEngine, *specs: dict[str, Any]) -> list[int]:
    async with make_session_factory(engine)() as session:
        lead = await session.scalar(select(Bot).where(Bot.bot_key == "lead"))
        assert lead is not None
        rows = [
            KnowledgeItem(
                **{
                    "bot_id": lead.id,
                    "kind": "process",
                    "topic": "退款",
                    "text": f"第 {n} 条",
                    "source_kind": "rules",
                    "source_ref": "rules:alpha",
                    "status": "compiled",
                    "occurred_on": date(2026, 12, 1),
                    **spec,
                }
            )
            for n, spec in enumerate(specs)
        ]
        session.add_all(rows)
        await session.commit()
        return [row.id for row in rows]


class Desk:
    """影子版和按顺序给好的模型回复。"""

    def __init__(self, engine: AsyncEngine, store: Any, bot: Bot) -> None:
        self.factory = make_session_factory(engine)
        self.store, self.bot = store, bot
        self.asked: list[tuple[str, str]] = []
        self.replies: list[Any] = []
        self.today = TODAY

    def job(self, edition: str = editions.SHADOW) -> compiler.Job:
        async def ask(system: str, content: str) -> str:
            self.asked.append((system, content))
            reply = self.replies.pop(0) if self.replies else []
            if isinstance(reply, Exception):
                raise reply
            if callable(reply):
                reply = await reply(content)
            return reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)

        return compiler.Job(
            self.factory,
            self.store,
            self.bot,
            edition,
            self.today,
            WORDS,
            None,
            ask,  # type: ignore[arg-type]
        )

    async def rows(self, edition: str = editions.SHADOW) -> dict[str, KnowledgeStatement]:
        """去掉来源的句 → 那一行。"""
        async with self.factory() as session:
            found = await session.execute(
                select(KnowledgeStatement)
                .join(KnowledgePage, KnowledgePage.id == KnowledgeStatement.page_id)
                .where(KnowledgePage.edition == edition)
                .order_by(KnowledgeStatement.page_id, KnowledgeStatement.position)
            )
            return {pages.plain(row.text): row for row in found.scalars()}

    async def item(self, item_id: int) -> KnowledgeItem:
        async with self.factory() as session:
            row = await session.get(KnowledgeItem, item_id)
            assert row is not None
            return row

    async def search(self) -> search.Index:
        async with self.factory() as session:
            return await search.index(session, WORDS)


@pytest.fixture
async def desk(db_engine: AsyncEngine) -> Desk:
    store = await seed(db_engine)
    await runner.configure(make_session_factory(db_engine), store, readers="all")
    async with make_session_factory(db_engine)() as session:
        bot = await session.scalar(select(Bot).where(Bot.bot_key == "lead"))
        assert bot is not None
    return Desk(db_engine, store, bot)


async def start(desk: Desk, tree: dict[str, str]) -> None:
    await pages.sync(desk.factory, {f"docs/{k}.md": v for k, v in tree.items()}, WORDS)
    assert await compiler.prepare(desk.factory) is not None


async def test_clone_splits_tables_and_drops_the_unconfirmed_mark(desk: Desk, db_engine) -> None:
    a, b, c = await add_items(db_engine, {}, {}, {})
    await start(
        desk,
        {
            "systems/退款": "# 退款\n\n> 「（待确认）」表示未必上线\n\n"
            f"| 步骤 | 谁做 |\n|---|---|\n| 审核（K-{a}） | 甲 |\n| 打款（K-{b}） | 乙 |\n\n"
            f"- （待确认）自动退款（T-1，K-{c}）\n"
        },
    )

    rows = await desk.rows()

    assert list(rows) == ["步骤：审核；谁做：甲", "步骤：打款；谁做：乙", "自动退款"]
    assert rows["自动退款"].status == "unconfirmed"
    # 每行只带自己的依据；已经在页里的条目不再编一遍。
    async with desk.factory() as session:
        book = await editions.load(session, editions.SHADOW)
        assert [book.cites[row.id] for row in rows.values()] == [{a}, {b}, {c}]
    assert {(await desk.item(value)).placed for value in (a, b, c)} == {"done"}
    assert await compiler.prepare(desk.factory) is None


def op(kind: str, item: int, **values: Any) -> dict[str, Any]:
    return {"op": kind, "items": [f"K-{item}"], **values}


async def test_each_change_lands_and_is_recorded(desk: Desk, db_engine) -> None:
    (old,) = await add_items(db_engine, {})
    await start(desk, {"systems/退款": f"# 退款\n\n## 规则\n\n- 退款原路退回（来源，K-{old}）\n"})
    before = await desk.rows()
    row = before["退款原路退回"]
    cite, better, extra, fresh, junk = await add_items(
        db_engine, *[{"status": "pending"} for _ in range(5)]
    )
    desk.replies = [
        [
            op("cite", cite, s=f"S-{row.id}"),
            op("revise", better, s=f"S-{row.id}", text="退款原路退回，三天到账"),
            op("add", extra, page="systems/退款", section="规则", text="部分退款也走这里"),
            {"op": "new_page", "page": "playbooks/对账", "title": "对账", "summary": "怎么对账"},
            op("add", fresh, page="playbooks/对账", section="", text="对账由订单助手做"),
            op("skip", junk, reason="一次性的"),
        ]
    ]
    job = desk.job()

    await compiler.place(job)

    rows = await desk.rows()
    assert list(rows) == ["退款原路退回，三天到账", "部分退款也走这里", "对账由订单助手做"] or set(
        rows
    ) == {"退款原路退回，三天到账", "部分退款也走这里", "对账由订单助手做"}
    changed = rows["退款原路退回，三天到账"]
    assert changed.id == row.id
    assert {f"K-{n}" for n in (old, cite, better)} <= set(
        changed.text.replace("）", "，").split("，")
    )
    assert rows["部分退款也走这里"].section == "## 规则"
    assert [(await desk.item(n)).placed for n in (cite, better, extra, fresh, junk)] == [
        "done",
        "done",
        "done",
        "done",
        "skipped",
    ]
    # 影子版不动条目在旧流程里的状态，也不动大家看到的那一份。
    assert (await desk.item(extra)).status == "pending"
    assert list(await desk.rows(editions.LIVE)) == ["退款原路退回"]
    assert set((await desk.search()).pages) == {"systems/退款"}
    assert job.report()["placed"] == 4 and job.report()["skipped"] == 1
    assert "新增 2 句" in job.summary() and "改写 1 句" in job.summary()
    async with desk.factory() as session:
        history = (
            await session.execute(select(KnowledgeRevision).order_by(KnowledgeRevision.id))
        ).scalars()
        actions = [(r.action, r.page) for r in history]
    assert ("revise", "systems/退款") in actions and ("new_page", "playbooks/对账") in actions


WEAK = {"source_kind": "group", "source_ref": "group:feishu:oc:2026-12-30", "status": "pending"}


@pytest.mark.parametrize(
    ("have", "new", "want"),
    [
        # 群聊推翻不了规则文档：另记一条待确认的不同说法。
        ({}, {**WEAK, "occurred_on": TODAY}, "dispute"),
        # 同样是规则文档，新的取代旧的，旧的取代不了新的。
        ({}, {"status": "pending", "occurred_on": TODAY}, "supersede"),
        ({}, {"status": "pending", "occurred_on": date(2026, 11, 1)}, "dispute"),
        # 文档可以改正群聊里的说法。
        ({**WEAK, "status": "compiled"}, {"status": "pending"}, "supersede"),
        # 推断出来的谁也取代不了。
        ({}, {"status": "pending", "confidence": "inferred", "occurred_on": TODAY}, "dispute"),
    ],
)
async def test_weaker_evidence_cannot_replace_stronger(
    desk: Desk, db_engine, have: dict[str, Any], new: dict[str, Any], want: str
) -> None:
    (old,) = await add_items(db_engine, have)
    await start(desk, {"systems/退款": f"# 退款\n- 三天到账（来源，K-{old}）\n"})
    row = (await desk.rows())["三天到账"]
    (item,) = await add_items(db_engine, new)
    desk.replies = [[op("supersede", item, s=f"S-{row.id}", text="五天到账", reason="改了")]]

    await compiler.place(desk.job())

    rows = await desk.rows()
    if want == "supersede":
        assert rows["三天到账"].status == "superseded"
        assert rows["三天到账"].superseded_by == rows["五天到账"].id
        assert rows["五天到账"].status == "current"
    else:
        assert rows["三天到账"].status == "current"
        assert rows["五天到账"].status == "unconfirmed"
        assert rows["五天到账"].disputes == row.id


async def test_a_sentence_written_by_a_person_is_never_changed(desk: Desk, db_engine) -> None:
    (old,) = await add_items(db_engine, {})
    await start(desk, {"systems/退款": f"# 退款\n- 三天到账（来源，K-{old}）\n"})
    async with desk.factory() as session:
        await session.execute(update(KnowledgeStatement).values(origin="human"))
        await session.commit()
    row = (await desk.rows())["三天到账"]
    one, two = await add_items(db_engine, *[{"status": "pending", "occurred_on": TODAY}] * 2)
    desk.replies = [
        [
            op("supersede", one, s=f"S-{row.id}", text="五天到账"),
            op("revise", two, s=f"S-{row.id}", text="三天到账，节假日顺延"),
        ]
    ]

    await compiler.place(desk.job())

    rows = await desk.rows()
    assert rows["三天到账"].text == row.text and rows["三天到账"].status == "current"
    assert rows["五天到账"].status == "unconfirmed"
    assert rows["三天到账，节假日顺延"].status == "current"


async def test_rules_heard_in_a_chat_wait_for_confirmation(desk: Desk, db_engine) -> None:
    await start(desk, {"systems/退款": "# 退款\n- 开头\n"})
    rule, plain = await add_items(db_engine, WEAK, WEAK)
    desk.replies = [
        [
            op("add", rule, page="systems/退款", text="退款必须主管审批"),
            op("add", plain, page="systems/退款", text="退款由订单助手处理"),
        ]
    ]
    job = desk.job()

    await compiler.place(job)

    rows = await desk.rows()
    assert rows["退款必须主管审批"].status == "unconfirmed"
    assert rows["退款由订单助手处理"].status == "current"
    assert job.downgraded == 1


async def test_bad_answers_are_asked_again_then_given_up(desk: Desk, db_engine) -> None:
    await start(desk, {"systems/退款": "# 退款\n- 开头\n"})
    good, bad = await add_items(db_engine, {"status": "pending"}, {"status": "pending"})
    page = {"page": "systems/退款"}
    broken = [
        op("add", good, text="合格的一句", **page),
        op("add", bad, text="联系 someone@example.com 处理", **page),
    ]
    desk.replies = [broken, broken]

    await compiler.place(desk.job())

    # 第二次还不合格：合格的那句照写，另一条留到下次。
    assert len(desk.asked) == 2 and "邮箱" in desk.asked[1][1]
    assert "合格的一句" in await desk.rows()
    left = await desk.item(bad)
    assert left.placed is None and left.place_attempts == 1
    for _ in range(2):
        desk.replies = ["不是 JSON", "还不是"]
        await compiler.place(desk.job())
    assert (await desk.item(bad)).placed == "failed"
    desk.asked.clear()
    await compiler.place(desk.job())
    assert desk.asked == []


async def test_replacing_too_much_at_once_is_refused(desk: Desk, db_engine) -> None:
    olds = await add_items(db_engine, *[{} for _ in range(8)])
    lines = "\n".join(f"- 第{n}类退款三天到账（来源，K-{item}）" for n, item in enumerate(olds))
    await start(desk, {"systems/退款": f"# 退款\n{lines}\n"})
    rows = list((await desk.rows()).values())
    news = await add_items(
        db_engine,
        *[
            {"status": "pending", "text": f"第{n}类退款五天到账", "occurred_on": TODAY}
            for n in range(8)
        ],
    )
    many = [
        op("supersede", item, s=f"S-{row.id}", text="退款五天到账")
        for item, row in zip(news, rows, strict=True)
    ]
    desk.replies = [many, many]

    await compiler.place(desk.job())

    assert "太多了" in desk.asked[1][1]
    assert {row.status for row in (await desk.rows()).values()} == {"current"}


async def test_an_edit_made_meanwhile_is_not_overwritten(desk: Desk, db_engine) -> None:
    (old,) = await add_items(db_engine, {})
    await start(desk, {"systems/退款": f"# 退款\n- 三天到账（来源，K-{old}）\n"})
    row = (await desk.rows())["三天到账"]
    (item,) = await add_items(db_engine, {"status": "pending", "text": "退款到账"})
    answer = [op("revise", item, s=f"S-{row.id}", text="三天到账，顺延")]

    async def edited(_: str) -> str:
        async with desk.factory() as session:
            await session.execute(update(KnowledgePage).values(version=KnowledgePage.version + 1))
            await session.commit()
        return json.dumps(answer, ensure_ascii=False)

    desk.replies = [edited, answer]

    await compiler.place(desk.job())

    assert len(desk.asked) == 2
    assert "三天到账，顺延" in await desk.rows()


async def test_sentences_follow_their_evidence(desk: Desk, db_engine) -> None:
    gone, kept, human = await add_items(
        db_engine,
        {"source_parts": ["AGENTS.md#aaa"]},
        {"source_parts": ["AGENTS.md#aaa", "AGENTS.md#bbb"]},
        {"source_parts": ["AGENTS.md#aaa"]},
    )
    await start(
        desk,
        {
            "systems/退款": f"# 退款\n- 只有旧段说过（来源，K-{gone}）\n"
            f"- 新段也说（来源，K-{kept}）\n"
            f"- 人写的（来源，K-{human}）\n"
        },
    )
    async with desk.factory() as session:
        await session.execute(
            update(KnowledgeStatement)
            .where(KnowledgeStatement.text.contains("人写的"))
            .values(origin="human")
        )
        await session.commit()

    # 没读全的员工不在里面，什么都不判断。
    await compiler.lapse(desk.job(), {})
    assert {row.status for row in (await desk.rows()).values()} == {"current"}

    await compiler.lapse(desk.job(), {"alpha": frozenset({"bbb"})})

    rows = await desk.rows()
    assert rows["只有旧段说过"].status == "unconfirmed" and rows["只有旧段说过"].lost_on == TODAY
    assert rows["新段也说"].status == "current" and rows["人写的"].status == "current"
    # 正本还在工作目录：条目本身不动，大家查到的不受影响。
    item = await desk.item(gone)
    assert item.lapsed and item.status == "compiled"

    # 换了写法又出现：补上新依据就恢复。
    (again,) = await add_items(db_engine, {"status": "pending"})
    desk.replies = [[op("cite", again, s=f"S-{rows['只有旧段说过'].id}")]]
    await compiler.place(desk.job())
    back = (await desk.rows())["只有旧段说过"]
    assert back.status == "current" and back.lost_on is None

    async with desk.factory() as session:
        await session.execute(
            update(KnowledgeItem).where(KnowledgeItem.id == again).values(status="retracted")
        )
        await session.commit()
    await compiler.lapse(desk.job(), {})
    desk.today = TODAY + timedelta(days=30)
    await compiler.lapse(desk.job(), {})
    assert (await desk.rows())["只有旧段说过"].status == "withdrawn"


async def test_purging_removes_the_text_everywhere(desk: Desk, db_engine) -> None:
    secret, other, shared = await add_items(db_engine, {}, {}, {})
    await start(
        desk,
        {
            "systems/退款": f"# 退款\n- 甲的安排（T-1，K-{secret}）和乙的安排（T-2，K-{other}）\n"
            f"- 两处都说过（T-1，K-{secret}；T-2，K-{shared}）\n"
        },
    )
    async with desk.factory() as session:
        book = await editions.load(session, editions.SHADOW)
        editor = editions.Editor(session, book, {}, TODAY, WORDS)
        first = next(iter(book.statements.values()))
        editor.change(first, "doubt", "甲的安排有疑问", status="unconfirmed")
        await editor.finish()
        await session.commit()

    assert await runner.purge_items(desk.factory, desk.store, [secret]) == 1

    async with desk.factory() as session:
        shown = [
            row.text
            for row in (
                await session.execute(
                    select(KnowledgeStatement)
                    .join(KnowledgePage, KnowledgePage.id == KnowledgeStatement.page_id)
                    .where(KnowledgePage.edition == editions.SHADOW)
                    .order_by(KnowledgeStatement.position)
                )
            ).scalars()
        ]
        page = await session.scalar(
            select(KnowledgePage).where(KnowledgePage.edition == editions.SHADOW)
        )
        history = (await session.execute(select(KnowledgeRevision))).scalars().all()
    assert shown == ["", f"- 两处都说过（T-2，K-{shared}）"]
    assert page is not None and page.summary == ""
    assert all(row.before is None and "甲" not in row.reason for row in history)
    # 同一句里乙的那条没了着落，重新编；另一条不用。
    assert (await desk.item(other)).placed is None and (await desk.item(shared)).placed == "done"
    # 工作目录里的由清除回合去掉。
    assert await desk.store.get(runner.PURGE_KEY) is True


async def test_switching_over_and_back(desk: Desk, db_engine) -> None:
    (old,) = await add_items(db_engine, {})
    tree = {"systems/退款": f"# 退款\n- 三天到账（来源，K-{old}）\n"}
    with pytest.raises(runner.KnowledgeError, match="影子版"):
        await runner.switch_source(desk.factory, desk.store, "platform", NOW)
    await start(desk, tree)
    (extra,) = await add_items(db_engine, {"status": "pending"})
    desk.replies = [[op("add", extra, page="systems/退款", text="节假日顺延")]]
    await compiler.place(desk.job())

    await runner.switch_source(desk.factory, desk.store, "platform", NOW)

    assert set(await desk.rows(editions.LIVE)) == {"三天到账", "节假日顺延"}
    assert set(await desk.rows(editions.ARCHIVE)) == {"三天到账"}
    assert (await desk.item(extra)).status == "compiled"
    # 工作目录里的内容不再盖回来。
    assert await pages.sync(desk.factory, {"docs/x.md": "# 别的\n- 一\n"}, WORDS) == {}
    status = await runner.status(desk.factory, desk.store)
    assert status["platform"]["source"] == "platform" and status["platform"]["waiting"] == 0
    with pytest.raises(runner.KnowledgeError, match="已经在那边"):
        await runner.switch_source(desk.factory, desk.store, "platform", NOW)

    (late,) = await add_items(db_engine, {"status": "pending"})
    desk.replies = [[op("add", late, page="systems/退款", text="切换之后的")]]
    await compiler.place(desk.job(editions.LIVE))
    assert (await desk.item(late)).status == "compiled"

    await runner.switch_source(desk.factory, desk.store, "workspace", NOW + timedelta(days=1))

    assert set(await desk.rows(editions.LIVE)) == {"三天到账"}
    assert "切换之后的" in await desk.rows()
    # 工作目录里没有的，重新排队。
    assert (await desk.item(late)).status == "pending"


async def test_the_old_copy_is_kept_for_a_month(desk: Desk, db_engine) -> None:
    await start(desk, {"systems/退款": "# 退款\n- 三天到账\n"})
    await runner.switch_source(desk.factory, desk.store, "platform", NOW)
    async with desk.factory() as session:
        assert await editions.drop_archive(session, NOW + timedelta(days=29)) == 0
        assert await editions.drop_archive(session, NOW + timedelta(days=30)) == 1


async def test_repeats_are_merged_and_not_asked_twice(desk: Desk, db_engine) -> None:
    weak, strong, other, near = await add_items(
        db_engine, {**WEAK, "status": "compiled"}, {}, {}, {}
    )
    await start(
        desk,
        {
            "systems/退款": f"# 退款\n- 客户申请退款以后三天之内原路到账（群聊，K-{weak}）\n"
            f"- 海外订单开票只能走线下流程办理（来源，K-{other}）\n",
            "playbooks/退款": "# 怎么退款\n"
            f"- 客户申请退款以后三天之内原路到账户（来源，K-{strong}）\n"
            f"- 海外订单开票只能走线下流程处理（来源，K-{near}）\n",
        },
    )
    rows = await desk.rows()
    first = rows["客户申请退款以后三天之内原路到账"]
    second = rows["客户申请退款以后三天之内原路到账户"]
    desk.replies = [[{"op": "merge", "keep": f"S-{first.id}", "drop": [f"S-{second.id}"]}]]

    await compiler.tidy(desk.job())

    rows = await desk.rows()
    # 模型选了依据弱的那句，换成留依据强的。
    assert rows["客户申请退款以后三天之内原路到账"].superseded_by == second.id
    kept = rows["客户申请退款以后三天之内原路到账户"]
    assert kept.status == "current" and f"K-{weak}" in kept.text
    asked = [system for system, _ in desk.asked if system == upkeep.PAIRS_PROMPT]
    assert len(asked) == 1
    await compiler.tidy(desk.job())
    assert len([s for s, _ in desk.asked if s == upkeep.PAIRS_PROMPT]) == 1


async def test_decision_logs_are_folded_into_their_subjects(desk: Desk, db_engine) -> None:
    a, b, c, d = await add_items(db_engine, {}, {}, {}, {})
    await start(
        desk,
        {
            "decisions/2026-11": f"# 十一月\n- 退款改成三天到账（来源，K-{a}）\n"
            f"- 开了一次讨论会（来源，K-{b}）\n- 对账交给订单助手（来源，K-{c}）\n",
            "systems/退款": f"# 退款\n## 规则\n- 对账由订单助手负责（来源，K-{d}）\n- 二\n- 三\n",
        },
    )
    rows = await desk.rows()
    ids = {text: f"S-{row.id}" for text, row in rows.items()}
    desk.replies = [
        lambda _: _reply([]),  # 相似的句先问一轮
        [
            {
                "op": "move",
                "s": [ids["退款改成三天到账"]],
                "page": "systems/退款",
                "section": "规则",
            },
            {"op": "retire", "s": [ids["开了一次讨论会"]], "reason": "过程"},
            {"op": "merge", "keep": ids["对账由订单助手负责"], "drop": [ids["对账交给订单助手"]]},
        ],
        [{"op": "same", "s": ids["对账交给订单助手"]}],
    ]
    if not upkeep.similar(await _book(desk), set()):
        desk.replies.pop(0)

    await compiler.tidy(desk.job())

    rows = await desk.rows()
    moved = rows["退款改成三天到账"]
    assert moved.section == "## 规则" and moved.status == "current"
    assert rows["开了一次讨论会"].status == "superseded"
    assert f"K-{c}" in rows["对账由订单助手负责"].text
    async with desk.factory() as session:
        book = await editions.load(session, editions.SHADOW)
    assert set(book.pages) == {"systems/退款"}
    assert book.merged == {"decisions/2026-11": "systems/退款"}

    await runner.switch_source(desk.factory, desk.store, "platform", NOW)
    index = await desk.search()
    assert set(index.pages) == {"systems/退款"}
    assert index.merged == {"decisions/2026-11": "systems/退款"}


async def _reply(value: Any) -> str:
    return json.dumps(value)


async def _book(desk: Desk) -> editions.Book:
    async with desk.factory() as session:
        return await editions.load(session, editions.SHADOW)


async def test_recheck_against_the_architecture_document(desk: Desk, db_engine) -> None:
    wrong, talk, wait = await add_items(
        db_engine, {}, {**WEAK, "status": "compiled"}, {**WEAK, "status": "compiled"}
    )
    await start(
        desk,
        {
            "bots/订单助手": f"# 订单助手\n- 数据存在甲库（来源，K-{wrong}）\n"
            f"- 支持自动退款（群聊，K-{talk}）\n- （待确认）对接了物流（群聊，K-{wait}）\n"
        },
    )
    rows = await desk.rows()
    desk.replies = [
        [
            {"op": "contradict", "s": f"S-{rows['数据存在甲库'].id}", "text": "数据存在乙库"},
            {"op": "doubt", "s": f"S-{rows['支持自动退款'].id}"},
            {"op": "affirm", "s": f"S-{rows['对接了物流'].id}"},
        ]
    ]
    docs = {"alpha": ("订单助手", "# 架构\n\n数据存在乙库，对接物流。\n")}

    async def check() -> None:
        await compiler.recheck(desk.job(), docs, runner.recheck_order, runner.recheck_state)

    await check()

    rows = await desk.rows()
    assert rows["数据存在甲库"].status == "superseded"
    assert rows["数据存在乙库"].status == "current"
    assert rows["支持自动退款"].status == "unconfirmed"
    assert rows["对接了物流"].status == "current"
    # 文档没变就不再复核。
    asked = len(desk.asked)
    await check()
    assert len(desk.asked) == asked


@pytest.fixture
def scripted(model, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:  # noqa: F811
    """整个运行里，平台编译的几种回合都按「每条条目新增一句」回。"""
    seen: list[tuple[str, str]] = []
    original: Callable[..., Any] = model.run_round

    async def run_round(backend: Any, *, system_prompt: str, content: str, **rest: Any) -> str:
        if system_prompt == changes.PROMPT:
            seen.append((system_prompt, content))
            rows = [json.loads(line) for line in content.splitlines() if line.startswith('{"id"')]
            answer: list[dict[str, Any]] = [
                {"op": "new_page", "page": "company/新条目", "title": "新条目"}
            ]
            answer += [
                {"op": "add", "page": "company/新条目", "items": [row["id"]], "text": row["text"]}
                for row in rows
            ]
            return json.dumps(answer, ensure_ascii=False)
        if system_prompt in (upkeep.PAIRS_PROMPT, upkeep.RECHECK_PROMPT) or "要整理" in (
            system_prompt
        ):
            return "[]"
        return await original(backend, system_prompt=system_prompt, content=content, **rest)

    from coreman.core.kb import rounds

    monkeypatch.setattr(rounds, "run_round", run_round)
    return seen


async def test_a_run_keeps_the_shadow_next_to_the_live_copy(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    scripted,
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.configure(factory, store, shadow=True)

    first = await runner.run(factory, store, NOW)

    # 旧流程照常；影子版从它复制，没有剩下要编的。
    assert first["status"] == "ok" and first["compiled"] == 6
    assert first["shadow_started"]["pages"] == 1 and "shadow_error" not in first
    assert scripted == []

    model.node.files[ALPHA_DIR]["AGENTS.md"] = ALPHA_RULES + "\n## 发布\n发布走发布流程。\n"
    second = await runner.run(factory, store, NOW + timedelta(days=1))

    assert second["status"] == "ok" and second["compiled"] == 1
    (result,) = second["platform"]
    assert result["edition"] == "shadow" and result["placed"] == 1
    async with factory() as session:
        live = set(
            await session.scalars(select(KnowledgePage.path).where(KnowledgePage.edition == "live"))
        )
    assert "company/新条目" not in live


async def test_a_run_on_the_platform_leaves_the_workspace_alone(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    scripted,
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.configure(factory, store, shadow=True, readers="all")
    await runner.run(factory, store, NOW)
    await runner.switch_source(factory, store, "platform", NOW)
    before = dict(model.node.files[LEAD_DIR])
    model.node.files[ALPHA_DIR] = {"AGENTS.md": "# 订单助手\n\n## 发布\n发布走发布流程。\n"}

    report = await runner.run(factory, store, NOW + timedelta(days=1))

    assert report["status"] == "ok" and report["compiled"] == 1
    assert "published" not in report and "新增 1 句" in report["summary"]
    assert model.node.files[LEAD_DIR] == before
    async with factory() as session:
        rows = (
            await session.execute(
                select(KnowledgeStatement.status, KnowledgeStatement.lost_on)
                .join(KnowledgePage, KnowledgePage.id == KnowledgeStatement.page_id)
                .where(
                    KnowledgePage.edition == "live",
                    KnowledgeStatement.text.contains("规则文档 订单助手"),
                )
                .order_by(KnowledgeStatement.id)
            )
        ).all()
    # 原来的几段都删掉了：靠它们的那句失效，新的一句是现行的。
    assert [status for status, _ in rows] == ["unconfirmed", "current"]


async def test_a_failing_shadow_does_not_fail_the_run(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.configure(factory, store, shadow=True)

    async def broken(*_: Any) -> None:
        raise RuntimeError("坏了")

    monkeypatch.setattr(compiler, "prepare", broken)

    report = await runner.run(factory, store, NOW)

    assert report["status"] == "ok" and report["shadow_error"] == "坏了"


async def hide(desk: Desk, path: str, *editions_: str) -> None:
    async with desk.factory() as session:
        await session.execute(
            update(KnowledgePage)
            .where(KnowledgePage.path == path, KnowledgePage.edition.in_(editions_))
            .values(visibility="hidden")
        )
        await session.commit()


@pytest.mark.parametrize("checked", [[], "看不懂的回复"])
async def test_a_reason_is_moved_when_the_other_page_does_not_say_it(
    desk: Desk, db_engine, checked: Any
) -> None:
    a, b, c, d = await add_items(db_engine, {}, {}, {}, {})
    await start(
        desk,
        {
            "decisions/2026-11": "# 十一月\n"
            f"- 授权应用保持正式发布，因为测试状态的令牌七天失效（来源，K-{a}）\n"
            f"- 只申请只读权限（来源，K-{b}）\n",
            "systems/视频同步": f"# 视频同步\n## 授权\n- 同步只申请只读权限（来源，K-{c}）\n"
            f"- 二（来源，K-{d}）\n- 三\n",
        },
    )
    rows = await desk.rows()
    near = rows["同步只申请只读权限"]
    reason = rows["授权应用保持正式发布，因为测试状态的令牌七天失效"]
    plain = rows["只申请只读权限"]
    merge = {"op": "merge", "keep": f"S-{near.id}", "drop": [f"S-{reason.id}", f"S-{plain.id}"]}
    same = checked if isinstance(checked, str) else [{"op": "same", "s": f"S-{plain.id}"}]
    desk.replies = [[merge], same]
    if upkeep.similar(await _book(desk), set()):
        desk.replies.insert(0, [])

    await compiler.tidy(desk.job())

    asked = [content for system, content in desk.asked if system == upkeep.SAME_PROMPT]
    assert len(asked) == 1 and "七天失效" in asked[0]
    rows = await desk.rows()
    moved = rows["授权应用保持正式发布，因为测试状态的令牌七天失效"]
    assert moved.status == "current"
    assert (moved.page_id, moved.section) == (near.page_id, "## 授权")
    # 没核对出结果时，一句也不并掉。
    dropped = rows["只申请只读权限"]
    assert dropped.status == ("current" if isinstance(checked, str) else "superseded")
    book = await _book(desk)
    assert book.merged == {"decisions/2026-11": "systems/视频同步"}


async def test_hidden_pages_are_left_out_of_the_nightly_tidy(desk: Desk, db_engine) -> None:
    a, b = await add_items(db_engine, {}, {})
    same = "客户申请退款以后三天之内原路到账"
    await start(
        desk,
        {
            "decisions/2026-11": f"# 十一月\n- {same}（来源，K-{a}）\n",
            "systems/退款": f"# 退款\n- {same}户（来源，K-{b}）\n- 二\n- 三\n- 四\n",
        },
    )
    await hide(desk, "decisions/2026-11", editions.SHADOW)

    await compiler.tidy(desk.job())

    assert desk.asked == []
    # 反过来，整理别的页时也看不到隐藏页里的句。
    await hide(desk, "systems/退款", editions.SHADOW)
    book = await _book(desk)
    book.pages["decisions/2026-11"].visibility = "visible"
    (job,) = upkeep.jobs(book, set())
    mine, near = upkeep.page_view(book, job)
    assert near.statements == []
    assert "systems/退款" not in upkeep.page_content(book, job, mine, near)[1]
    raw = json.dumps([{"op": "move", "s": [f"S-{min(mine.ids)}"], "page": "systems/退款"}])
    assert upkeep.parse_page(raw, book, job, mine, near)[0] == []


async def test_nothing_is_written_from_an_item_purged_meanwhile(desk: Desk, db_engine) -> None:
    await start(desk, {"systems/退款": "# 退款\n- 一\n"})
    kept, secret = await add_items(
        db_engine, {"status": "pending"}, {"status": "pending", "text": "甲的安排"}
    )
    both = {
        "op": "add",
        "items": [f"K-{kept}", f"K-{secret}"],
        "page": "systems/退款",
        "text": "顺延，另有甲的安排",
    }

    async def purged(_: str) -> str:
        await runner.purge_items(desk.factory, desk.store, [secret])
        return json.dumps([both], ensure_ascii=False)

    desk.replies = [purged]
    await compiler.place(desk.job())

    assert list(await desk.rows()) == ["一"]
    assert (await desk.item(kept)).placed is None


async def test_a_page_merged_away_meanwhile_does_not_stop_the_run(desk: Desk, db_engine) -> None:
    await start(desk, {"systems/退款": "# 退款\n- 一\n", "playbooks/怎么退": "# 怎么退\n- 二\n"})
    (item, odd) = await add_items(db_engine, {"status": "pending"}, {"status": "pending"})
    answer = [
        op("add", item, page="playbooks/怎么退", text="先查订单再退"),
        op("add", odd, page="systems/退款", text="带\x00控制字符的一句"),
    ]

    async def merged(_: str) -> str:
        async with desk.factory() as session:
            book = await editions.load(session, editions.SHADOW)
            editor = editions.Editor(session, book, {}, TODAY, WORDS)
            editor.merge_page(book.pages["playbooks/怎么退"], book.pages["systems/退款"])
            await editor.finish()
            await session.commit()
        return json.dumps(answer, ensure_ascii=False)

    # 两条条目不提到那一页，模型是从目录里选的。
    desk.replies = [merged, answer]
    await compiler.place(desk.job())

    rows = await desk.rows()
    assert {"先查订单再退", "带控制字符的一句"} <= set(rows)
    assert rows["先查订单再退"].page_id == rows["一"].page_id
    # 目录里的页整个没了，也只是留到下次。
    (gone,) = await add_items(db_engine, {"status": "pending"})
    book = await _book(desk)
    with pytest.raises(editions.Conflict):
        await changes.target(editions.Editor(None, book, {}, TODAY, WORDS), "systems/没有", {})  # type: ignore[arg-type]
    assert (await desk.item(gone)).placed is None


async def test_what_was_never_confirmed_does_not_become_history(desk: Desk, db_engine) -> None:
    chat, newer = await add_items(
        db_engine,
        {**WEAK, "status": "compiled"},
        {**WEAK, "occurred_on": TODAY, "text": "审批"},
    )
    rule = "退款一律由张三审批"
    await start(desk, {"systems/退款": f"# 退款\n- （待确认）{rule}（群聊，K-{chat}）\n- 二\n"})
    row = (await desk.rows())[rule]
    desk.replies = [[op("supersede", newer, s=f"S-{row.id}", text="退款由李四处理")]]

    await compiler.place(desk.job())
    await runner.switch_source(desk.factory, desk.store, "platform", NOW)

    assert (await desk.rows(editions.LIVE))[rule].status == "withdrawn"
    assert "张三" not in str([s.lines for s in (await desk.search()).sections])


async def test_merging_never_loses_what_a_person_wrote_or_what_is_current(
    desk: Desk, db_engine
) -> None:
    a, b, c, d = await add_items(db_engine, {}, {**WEAK, "status": "compiled"}, {}, {})
    await start(
        desk,
        {
            "decisions/2026-11": f"# 十一月\n- 人写的（来源，K-{a}）\n- 现行的（来源，K-{c}）\n",
            "systems/退款": f"# 退款\n## 规则\n- 编译的（来源，K-{d}）\n"
            f"- （待确认）还没确认（群聊，K-{b}）\n- 二\n- 三\n",
        },
    )
    async with desk.factory() as session:
        await session.execute(
            update(KnowledgeStatement)
            .where(KnowledgeStatement.text.contains("人写的"))
            .values(origin="human")
        )
        await session.commit()
    rows = await desk.rows()
    book = await _book(desk)
    async with desk.factory() as session:
        editor = await upkeep.fresh(session, editions.SHADOW, [], today=TODAY, keywords=WORDS)
        await upkeep.regroup(
            editor,
            next(job for job in upkeep.jobs(book, set()) if job.whole),
            [
                changes.Op("merge", s=(rows["编译的"].id, rows["人写的"].id)),
                changes.Op("merge", s=(rows["还没确认"].id, rows["现行的"].id)),
            ],
        )
        await session.commit()

    after = await desk.rows()
    # 人写的留下，挪到那一页顶上；现行的换过来留下。
    for kept, dropped in (("人写的", "编译的"), ("现行的", "还没确认")):
        assert after[kept].status == "current" and after[kept].page_id == rows["编译的"].page_id
        assert after[kept].section == "## 规则"
        assert after[dropped].superseded_by == after[kept].id


async def test_a_table_is_not_replaced_by_a_sentence(desk: Desk, db_engine) -> None:
    table = "| 系统 | 归谁 |\n|---|---|\n| 订单 | 甲 |\n| 仓库 | 乙 |"
    await start(desk, {"systems/退款": f"# 退款\n\n{table}\n"})
    (row,) = (await desk.rows()).values()
    one, two = await add_items(db_engine, {"status": "pending"}, {"status": "pending"})
    desk.replies = [
        [
            op("revise", one, s=f"S-{row.id}", text="订单归甲负责"),
            op("supersede", two, s=f"S-{row.id}", text="仓库改归丙负责"),
        ]
    ]

    await compiler.place(desk.job())

    async with desk.factory() as session:
        editor = await upkeep.fresh(session, editions.SHADOW, [], today=TODAY, keywords=WORDS)
        said = next(r for r in editor.book.statements.values() if "归甲负责" in r.text)
        assert await upkeep.merge(editor, said.id, row.id) is None
    rows = await desk.rows()
    assert any(r.text.startswith("| 系统") and r.status == "current" for r in rows.values())
    assert rows["订单归甲负责"].status == "current"
    assert rows["仓库改归丙负责"].status == "unconfirmed"


async def test_the_trial_copy_never_holds_purged_text(desk: Desk, db_engine) -> None:
    secret, other = await add_items(db_engine, {}, {})
    tree = {
        "docs/systems/退款.md": f"# 退款\n- 甲的安排（T-1，K-{secret}）\n- 二（T-2，K-{other}）\n"
    }
    await pages.sync(desk.factory, tree, WORDS)
    await runner.purge_items(desk.factory, desk.store, [secret])

    await compiler.prepare(desk.factory)

    assert "甲的安排" in await desk.rows(editions.LIVE)  # 等清除回合
    assert "甲的安排" not in await desk.rows()


async def test_undone_text_is_purged_from_the_history_too(desk: Desk, db_engine) -> None:
    old, secret = await add_items(db_engine, {}, {})
    await start(desk, {"systems/退款": f"# 退款\n- 三天到账（来源，K-{old}）\n"})

    async def step(what: str) -> None:
        async with desk.factory() as session:
            book = await editions.load(session, editions.SHADOW)
            editor = editions.Editor(session, book, {}, TODAY, WORDS)
            (row,) = book.statements.values()
            if what == "revise":
                item = await session.get(KnowledgeItem, secret)
                assert item is not None
                await editor.revise(row, "三天到账，甲除外", [item])
            else:
                last = await session.scalar(
                    select(KnowledgeRevision).order_by(KnowledgeRevision.id.desc()).limit(1)
                )
                assert last is not None and last.before is not None
                await editor.undo(row, last.action, last.before)
            await editor.finish()
            await session.commit()

    await step("revise")
    await step("undo")
    await step("undo")
    # 撤销的撤销：内容回来，依据也要回来。
    async with desk.factory() as session:
        book = await editions.load(session, editions.SHADOW)
        assert next(iter(book.cites.values())) == {old, secret}
    await step("undo")

    await runner.purge_items(desk.factory, desk.store, [secret])

    assert list(await desk.rows()) == ["三天到账"]
    async with desk.factory() as session:
        history = (await session.execute(select(KnowledgeRevision))).scalars().all()
        assert history and "甲除外" not in str([(row.before, row.after) for row in history])
        book = await editions.load(session, editions.SHADOW)
        editor = editions.Editor(session, book, {}, TODAY, WORDS)
        (row,) = book.statements.values()
        with pytest.raises(editions.EditError, match="已经清除"):
            await editor.undo(
                row, "undo", {"text": f"- 甲（来源，K-{secret}）", "status": "current"}
            )
        # 从来没有过的编号不算清除。
        await editor.undo(row, "undo", {"text": "- 三天（来源，K-999999）", "status": "current"})


async def test_lapsed_evidence_counts_only_after_the_switch(desk: Desk, db_engine) -> None:
    (rule,) = await add_items(db_engine, {"source_parts": ["AGENTS.md#aaa"]})
    async with desk.factory() as session:
        await session.execute(update(KnowledgeItem).values(compiled_at=NOW - timedelta(days=9)))
        await session.commit()
    text = "退款必须先审批"
    await start(desk, {"systems/退款": f"# 退款\n- {text}（规则文档，K-{rule}）\n"})

    await compiler.lapse(desk.job(), {"alpha": frozenset()})

    # 大家查到的还是原来那样，只有影子版里失效。
    assert text in str([s.lines for s in (await desk.search()).sections])
    assert (await desk.rows())[text].status == "unconfirmed"
    await runner.switch_source(desk.factory, desk.store, "platform", NOW)
    item = await desk.item(rule)
    assert item.status == "retracted" and not item.lapsed
    assert text not in str([s.lines for s in (await desk.search()).sections])
    await runner.switch_source(desk.factory, desk.store, "workspace", NOW + timedelta(days=1))
    item = await desk.item(rule)
    assert item.status == "compiled" and item.lapsed
    assert text in str([s.lines for s in (await desk.search()).sections])
    # 清除过的不会因为来回切换又变回来。
    await runner.purge_items(desk.factory, desk.store, [rule])
    for to, days in (("platform", 2), ("workspace", 3)):
        await runner.switch_source(desk.factory, desk.store, to, NOW + timedelta(days=days))
    assert (await desk.item(rule)).status == "purged"
    assert text not in str([s.lines for s in (await desk.search()).sections])


async def test_rules_that_could_not_be_read_are_tried_again(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    scripted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.configure(factory, store, shadow=True)
    await runner.run(factory, store, NOW)
    model.node.files[ALPHA_DIR] = {"AGENTS.md": "# 订单助手\n\n## 发布\n发布走发布流程。\n"}
    original = runner.extract_batch

    async def unreadable(*_: Any, **__: Any) -> Any:
        raise extract.ParseError("不是 JSON")

    async def lapsed() -> int:
        async with factory() as session:
            return len((await session.scalars(select(KnowledgeItem.id).where(L))).all())

    L = KnowledgeItem.lapsed
    monkeypatch.setattr(runner, "extract_batch", unreadable)
    report = await runner.run(factory, store, NOW + timedelta(days=1))
    assert report["failed_batches"] >= 1 and await lapsed() == 0

    monkeypatch.setattr(runner, "extract_batch", original)
    report = await runner.run(factory, store, NOW + timedelta(days=2))
    assert report["extracted"] >= 1 and await lapsed() >= 1

    # 一直抽不出来的，试够了就不再等。
    text = "# 订单助手\n\n## 上线\n上线走上线流程。\n"
    model.node.files[ALPHA_DIR] = {"AGENTS.md": text}
    monkeypatch.setattr(runner, "extract_batch", unreadable)
    tried = []
    for day in range(3, 8):
        report = await runner.run(factory, store, NOW + timedelta(days=day))
        tried.append(report["failed_batches"])
    assert tried == [1, 1, 1, 0, 0]


async def test_a_corrected_answer_replaces_the_first_one(desk: Desk, db_engine) -> None:
    await start(desk, {"systems/退款": "# 退款\n- 一\n"})
    a, b, c = await add_items(db_engine, *[{"status": "pending"} for _ in range(3)])
    whole = {
        "op": "add",
        "items": [f"K-{a}", f"K-{b}", f"K-{c}"],
        "page": "systems/退款",
        "text": "三条合成一句",
    }
    desk.replies = [
        [op("add", a, page="systems/退款", text="第一条的话"), op("skip", b)],
        [whole],
    ]
    await compiler.place(desk.job())
    assert set(await desk.rows()) == {"一", "三条合成一句"}

    d, e = await add_items(db_engine, {"status": "pending"}, {"status": "pending"})
    # 重问反而更差：留第一次合格的部分。
    desk.replies = [[op("add", d, page="systems/退款", text="第四条的话")], "不是 JSON"]
    await compiler.place(desk.job())
    assert (await desk.item(d)).placed == "done" and (await desk.item(e)).placed is None
