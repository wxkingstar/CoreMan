"""知识库读群对话的范围随群的变化走：变成外部群、移出黑名单、积压、太短、过了保留期的日子。"""

from __future__ import annotations

import uuid
from datetime import datetime, time, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.db.models import (
    Bot,
    ChatLog,
    GroupObserveDecision,
    InboundEvent,
    KnowledgeChat,
    KnowledgeQuery,
    Task,
)
from coreman.core.db.session import make_session_factory
from coreman.core.kb import chats, extract, runner
from coreman.core.settings_store import SettingsStore
from tests.integration.test_kb_runner import (
    CIPHER,
    LONG,
    NOW,
    YESTERDAY,
    group_info,  # noqa: F401 假的群信息
    model,  # noqa: F401 假的模型
    node,  # noqa: F401 假的节点
    seed,
    seed_groups,
    spoken,
)

# 群对话按知识库设置的时区（默认上海）分日子。NOW 是当地 11-29 凌晨，YESTERDAY 是 11-28 下午。
DAY = timedelta(days=1)
# 一天的话够多才值得读，这一段单独一条就够。
TALK = LONG * 2


async def say(
    engine: AsyncEngine,
    chat: str,
    at: datetime,
    text: str = TALK,
    who: tuple[str, ...] = ("u1",),
    bot_key: str = "lead",
) -> None:
    """群里说了一段话，由 `bot_key` 这位员工收到。"""
    async with make_session_factory(engine)() as session:
        bot = (await session.execute(select(Bot).where(Bot.bot_key == bot_key))).scalar_one()
        for index, sender in enumerate(who):
            session.add(
                InboundEvent(
                    bot_id=bot.id,
                    platform="feishu",
                    platform_msg_id=f"om_{uuid.uuid4().hex}",
                    kind="message",
                    chat_type="group",
                    chat_id=chat,
                    sender_platform_user_id=sender,
                    payload=spoken(text, sender),
                    reply_context={},
                    received_at=at + timedelta(minutes=index),
                )
            )
        await session.commit()


def group_calls(model) -> list[str]:  # noqa: F811
    """这次交给抽取的群对话材料，一批一份。"""
    return [
        call["content"]
        for call in model.of(extract.SYSTEM_PROMPT)
        if "一个工作群在" in call["content"]
    ]


async def progress(store: SettingsStore) -> dict[str, str]:
    return await store.get(runner.CURSOR_PREFIX + "group") or {}


async def states(engine: AsyncEngine) -> dict[str, str]:
    rows = await runner.chat_rows(make_session_factory(engine))
    return {row["chat_id"]: row["state"] for row in rows}


async def caught_up(engine: AsyncEngine, model) -> SettingsStore:  # noqa: F811
    """别的来源都已经读完，之后只剩群对话；节点能删会话记录，群对话可以读。"""
    store = await seed(engine)
    model.node.session_purge = 1
    assert (await runner.run(make_session_factory(engine), store, NOW))["status"] == "ok"
    model.calls.clear()
    return store


@pytest.mark.parametrize(
    ("now_is", "state", "skipped"),
    [
        # 原来就有一个外部群、一个群名敏感的群，加上刚变的这个是两个。
        (chats.Info(name="订单对接", external=True, humans=3), "external", 2),
        (chats.Info(name="薪酬讨论", external=False, humans=3), "sensitive_name", 2),
        # 员工被移出群，查不到了：不能沿用上次「可以读」的结论。
        (None, "unknown", 1),
    ],
    ids=["external", "renamed", "unknown"],
)
async def test_a_group_that_no_longer_qualifies_is_not_read_any_more(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    group_info,  # noqa: F811
    now_is: chats.Info | None,
    state: str,
    skipped: int,
) -> None:
    store = await seed(db_engine)
    await seed_groups(db_engine)
    factory = make_session_factory(db_engine)
    model.node.session_purge = 1
    assert "group" in (await runner.run(factory, store, NOW, cipher=CIPHER))["sources"]
    # 第二天群里照常说话，但群的情况已经变了。
    await say(db_engine, "oc_group", NOW + timedelta(hours=8), who=("u1", "u2"))
    group_info["oc_group"] = now_is
    model.calls.clear()

    report = await runner.run(factory, store, NOW + 2 * DAY, cipher=CIPHER)

    assert "group" not in report["sources"] and group_calls(model) == []
    assert report["notes"][f"group_skipped_{state}"] == skipped
    assert (await states(db_engine))["oc_group"] == state
    assert await progress(store) == {"feishu:oc_group": "2026-11-28"}


async def test_group_facts_are_asked_for_once_a_day(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    group_info,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = await seed(db_engine)
    await seed_groups(db_engine)
    factory = make_session_factory(db_engine)
    model.node.session_purge = 1
    asked: list[str] = []
    answer = chats.lookup

    async def lookup(cipher: Any, bot: Any, chat_id: str) -> chats.Info | None:
        asked.append(chat_id)
        return await answer(cipher, bot, chat_id)

    monkeypatch.setattr(chats, "lookup", lookup)
    await runner.run(factory, store, NOW, cipher=CIPHER)
    assert sorted(asked) == ["oc_ext", "oc_group", "oc_hr", "oc_solo"]
    asked.clear()
    await say(db_engine, "oc_group", NOW + timedelta(hours=8), who=("u1", "u2"))

    # 不到 24 小时：沿用上次的结论，不再调飞书。
    soon = await runner.run(factory, store, NOW + timedelta(hours=23), cipher=CIPHER)
    assert asked == [] and soon["sources"]["group"]["units"] == 1
    assert soon["notes"]["group_skipped_external"] == 1

    # 满一天：还有没读的日子的群（这三个一直没读）重查一次。
    await runner.run(factory, store, NOW + timedelta(hours=24), cipher=CIPHER)
    assert sorted(asked) == ["oc_ext", "oc_hr", "oc_solo"]


async def test_group_facts_are_asked_as_an_employee_who_is_in_the_group(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = await caught_up(db_engine, model)
    factory = make_session_factory(db_engine)
    asked: list[tuple[str, str]] = []

    async def lookup(cipher: Any, bot: Any, chat_id: str) -> chats.Info:
        asked.append((chat_id, bot.bot_key))
        return chats.Info(name="订单对接", external=False, humans=3)

    monkeypatch.setattr(chats, "lookup", lookup)
    # 群里先后有调度员和一位已停用的员工；订单助手最近在别的群里说过话。
    await say(db_engine, "oc_group", YESTERDAY, who=("u1", "u2"))
    await say(db_engine, "oc_group", YESTERDAY + timedelta(hours=1), bot_key="gone")
    await say(db_engine, "oc_other", YESTERDAY + timedelta(hours=2), who=("u1", "u2"))
    await say(
        db_engine, "oc_other", YESTERDAY + timedelta(hours=3), who=("u1", "u2"), bot_key="alpha"
    )

    report = await runner.run(factory, store, NOW, cipher=CIPHER)

    # 停用的员工和不在群里的员工都查不到这个群的信息。
    assert sorted(asked) == [("oc_group", "lead"), ("oc_other", "alpha")]
    assert report["sources"]["group"]["units"] == 2


async def test_dialogs_after_leaving_the_blacklist_are_read_again(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    group_info,  # noqa: F811
) -> None:
    store = await seed(db_engine)
    await seed_groups(db_engine)
    factory = make_session_factory(db_engine)
    model.node.session_purge = 1
    await runner.run(factory, store, NOW, cipher=CIPHER)
    assert await runner.exclude_chat(factory, store, "feishu", "oc_group") == 1
    await say(db_engine, "oc_group", NOW + timedelta(hours=8), f"拉黑期间说的。{TALK}")

    zone = (await runner.load_config(store)).zone
    earliest = datetime.now(zone).date()
    assert await runner.include_chat(factory, store, "feishu", "oc_group") is True
    latest = datetime.now(zone).date()

    async with factory() as session:
        chat = await session.get(KnowledgeChat, ("feishu", "oc_group"))
        assert chat is not None and chat.scan_from is not None
        # 从哪天放出来按真实日期记，后面的日子都从它往后数。
        freed = chat.scan_from
    assert earliest <= freed <= latest
    noon = datetime.combine(freed, time(12), tzinfo=zone)
    await say(db_engine, "oc_group", noon, f"放出来当天说的。{TALK}")
    await say(db_engine, "oc_group", noon + DAY, f"放出来之后说的。{TALK}")
    model.calls.clear()

    report = await runner.run(factory, store, noon + 2 * DAY, cipher=CIPHER)

    assert report["sources"]["group"] == {"units": 1, "batches": 1}
    (text,) = group_calls(model)
    assert "放出来之后说的" in text
    assert "拉黑期间说的" not in text and "放出来当天说的" not in text
    assert await progress(store) == {"feishu:oc_group": (freed + DAY).isoformat()}
    assert (await states(db_engine))["oc_group"] == "scanning"


async def test_a_backlog_is_read_day_by_day_and_reported_as_unfinished(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    group_info,  # noqa: F811
) -> None:
    store = await caught_up(db_engine, model)
    factory = make_session_factory(db_engine)
    for index, word in enumerate(("第一天", "第二天", "第三天")):
        await say(
            db_engine, "oc_group", YESTERDAY + index * DAY, f"{word}定的。{TALK}", ("u1", "u2")
        )
    # 首次全量还没跑完：读完全部积压才算结束。
    await store.set(runner.COLD_KEY, True)
    at = NOW + 3 * DAY

    seen: list[tuple[bool, bool, dict[str, str]]] = []
    for turn, word in enumerate(("第一天", "第二天", "第三天")):
        model.calls.clear()
        report = await runner.run(
            factory, store, at + timedelta(hours=turn), limit=1, cipher=CIPHER
        )
        (text,) = group_calls(model)
        assert f"{word}定的" in text and report["sources"]["group"]["batches"] == 1
        seen.append((report["more"], await store.get(runner.COLD_KEY), await progress(store)))

    assert seen == [
        (True, True, {"feishu:oc_group": "2026-11-28"}),
        (True, True, {"feishu:oc_group": "2026-11-29"}),
        (False, False, {"feishu:oc_group": "2026-11-30"}),
    ]


async def test_a_day_with_hardly_a_word_is_passed_over(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    group_info,  # noqa: F811
) -> None:
    store = await caught_up(db_engine, model)
    factory = make_session_factory(db_engine)
    await say(db_engine, "oc_group", YESTERDAY, "好的", ("u1", "u2"))

    report = await runner.run(factory, store, NOW, cipher=CIPHER)

    # 几句寒暄不值得起一轮抽取，但这一天算读过了。
    assert report["notes"]["group_days_thin"] == 1 and "group" not in report["sources"]
    assert model.calls == [] and report["more"] is False
    assert await progress(store) == {"feishu:oc_group": "2026-11-28"}
    again = await runner.run(factory, store, NOW + timedelta(hours=1), cipher=CIPHER)
    assert "group_days_thin" not in again["notes"]


async def test_a_day_whose_messages_expired_is_told_from_the_chat_log(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    group_info,  # noqa: F811
) -> None:
    store = await caught_up(db_engine, model)
    factory = make_session_factory(db_engine)
    long_ago = YESTERDAY - 100 * DAY
    await say(db_engine, "oc_group", YESTERDAY, who=("u1", "u2"))
    async with factory() as session:
        alpha = (await session.execute(select(Bot).where(Bot.bot_key == "alpha"))).scalar_one()
        session.add_all(
            [
                ChatLog(
                    bot_id=alpha.id,
                    bot_key="alpha",
                    platform="feishu",
                    user_name="王小明",
                    chat_type="group",
                    chat_id="oc_group",
                    message_type="text",
                    message_content=f"退款超过七天归谁定？{TALK}",
                    response_content="超过七天的由运营负责人定。",
                    status="success",
                    request_at=at,
                    response_at=at + timedelta(minutes=1),
                )
                for at in (long_ago, YESTERDAY + timedelta(minutes=5))
            ]
        )
        await session.commit()

    report = await runner.run(factory, store, NOW, cipher=CIPHER)

    assert report["sources"]["group"]["units"] == 2
    old, recent = group_calls(model)
    # 入站消息早就清掉了：问的那句从对话记录里补上，否则只剩没头没尾的回答。
    assert "2026-08-20 这一天" in old
    assert "王小明：退款超过七天归谁定？" in old
    assert old.index("归谁定") < old.index("AI 员工「订单助手」：超过七天的由运营负责人定")
    # 入站消息还在的日子不补，免得同一句话出现两遍。
    assert "归谁定" not in recent and "AI 员工「订单助手」：超过七天的" in recent


async def test_a_group_where_only_one_person_ever_spoke_counts_as_solo(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    group_info,  # noqa: F811
) -> None:
    store = await caught_up(db_engine, model)
    factory = make_session_factory(db_engine)
    group_info["oc_quiet"] = chats.Info(name="值班记录", external=False, humans=5)
    await say(db_engine, "oc_quiet", YESTERDAY, who=("u1", "u1"))

    # 飞书说群里有 5 个人，但说过话的只有一位：和他单独跟员工说话一样，不读。
    report = await runner.run(factory, store, NOW, cipher=CIPHER)
    assert report["notes"]["group_skipped_solo"] == 1 and "group" not in report["sources"]
    assert (await states(db_engine))["oc_quiet"] == "solo" and await progress(store) == {}

    # 有第二个人开口之后就是普通的群：从他开口起读，之前一个人说的不补。
    await say(db_engine, "oc_quiet", NOW + timedelta(hours=7), "只有我在时说的" + TALK)
    await say(db_engine, "oc_quiet", NOW + timedelta(hours=8), "来了" + TALK, who=("u2",))
    await say(db_engine, "oc_quiet", NOW + timedelta(hours=9), "一起定的" + TALK)
    model.calls.clear()
    await runner.run(factory, store, NOW + 2 * DAY, cipher=CIPHER)
    (told,) = group_calls(model)
    assert "来了" in told and "一起定的" in told and "只有我在时说的" not in told
    assert await progress(store) == {"feishu:oc_quiet": "2026-11-29"}


async def turn(
    engine: AsyncEngine, event: InboundEvent, at: datetime, answer: str, *, private: bool = False
) -> None:
    """订单助手答了 `event` 这句话：这一轮 `at` 开始。"""
    async with make_session_factory(engine)() as session:
        alpha = (await session.execute(select(Bot).where(Bot.bot_key == "alpha"))).scalar_one()
        task = Task(bot_id=alpha.id, kind="chat", payload={}, inbound_event_id=event.id)
        session.add(task)
        await session.flush()
        session.add(
            ChatLog(
                bot_id=alpha.id,
                bot_key="alpha",
                platform="feishu",
                platform_user_id=event.sender_platform_user_id,
                chat_type="group",
                chat_id=event.chat_id,
                message_type="text",
                message_content="问",
                response_content=answer,
                status="success",
                request_at=at,
                response_at=at,
                task_id=task.id,
                private=private,
            )
        )
        await session.commit()


async def heard(engine: AsyncEngine, words: str) -> InboundEvent:
    """群里说过的那句 `words`。"""
    async with make_session_factory(engine)() as session:
        rows = (await session.execute(select(InboundEvent))).scalars()
        (found,) = [row for row in rows if words in chats.message_text(row.payload)]
        session.expunge(found)
        return found


@pytest.mark.parametrize("noticed", ["private_turn", "judged", "dispatched"])
async def test_what_was_said_while_alone_again_is_never_read(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    group_info,  # noqa: F811
    noticed: str,
) -> None:
    """多人群退到只剩一个人，后来又进了人：那段时间的不读，前后照读。"""
    store = await caught_up(db_engine, model)
    factory = make_session_factory(db_engine)
    hour = timedelta(hours=1)
    begin = YESTERDAY - 4 * hour
    await say(db_engine, "oc_group", begin, "最早一个人" + TALK)
    await say(db_engine, "oc_group", begin + hour, "大家都在" + TALK, who=("u2",))
    await say(db_engine, "oc_group", begin + 2 * hour, "私下问的" + TALK)
    await say(db_engine, "oc_group", begin + 2.5 * hour, "私下又说一句" + TALK)
    await say(db_engine, "oc_group", begin + 3 * hour, "又来人了" + TALK, who=("u3",))
    await say(db_engine, "oc_group", begin + 4 * hour, "公开说的" + TALK)
    asked = await heard(db_engine, "私下问的")
    if noticed == "private_turn":
        await turn(db_engine, asked, begin + 2 * hour, "私下答的", private=True)
        # 续接的一轮到大家都在时才开始：不能连累后面公开说的。
        await turn(db_engine, asked, begin + 4.5 * hour, "私下续的", private=True)
    else:
        # 调度员判断过群里只有一个人：判断结果收尾时已经改写，标记还在。
        mark = (
            GroupObserveDecision(
                bot_id=asked.bot_id,
                chat_id="oc_group",
                event_id=asked.id,
                mode="on",
                outcome="dispatch_reply",
                state={"solo": True},
            )
            if noticed == "judged"
            else Task(
                bot_id=asked.bot_id,
                kind="chat",
                payload={"origin": "dispatch", "solo": True},
                inbound_event_id=asked.id,
            )
        )
        async with factory() as session:
            session.add(mark)
            await session.commit()
    # 排在后面、进了人才开始答的一轮：答的仍是私下说的那句。
    await turn(db_engine, await heard(db_engine, "私下又说一句"), begin + 3.5 * hour, "排队后答的")
    await turn(db_engine, await heard(db_engine, "公开说的"), begin + 4.1 * hour, "公开答的")

    await runner.run(factory, store, NOW, cipher=CIPHER)

    (told,) = group_calls(model)
    for read in ("大家都在", "又来人了", "公开说的", "公开答的"):
        assert read in told
    for kept in ("最早一个人", "私下问的", "私下又说一句", "私下答的", "私下续的", "排队后答的"):
        assert kept not in told


async def test_only_real_people_speaking_end_the_time_alone(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    group_info,  # noqa: F811
) -> None:
    """平台代写的开工消息不算有人开口；同一句话别的员工晚些才收到，按最早的一份算。"""
    store = await caught_up(db_engine, model)
    factory = make_session_factory(db_engine)
    minute = timedelta(minutes=1)
    await say(db_engine, "oc_group", YESTERDAY, "一个人说的" + TALK)
    await say(db_engine, "oc_group", YESTERDAY + 5 * minute, "代写的开工" + TALK, who=("u9",))
    await say(db_engine, "oc_group", YESTERDAY + 10 * minute, "还是一个人" + TALK)
    await say(db_engine, "oc_group", YESTERDAY + 20 * minute, "第二个人来了" + TALK, who=("u2",))
    await say(db_engine, "oc_group", YESTERDAY + 25 * minute, "还是一个人" + TALK, bot_key="alpha")
    async with factory() as session:
        rows = list((await session.execute(select(InboundEvent))).scalars())
        for row in rows:
            words = chats.message_text(row.payload)
            if "代写的开工" in words:
                row.platform_msg_id = f"work:{uuid.uuid4().hex}"
            elif "还是一个人" in words:
                row.platform_msg_id = "om_same"
        await session.commit()

    await runner.run(factory, store, NOW, cipher=CIPHER)

    (told,) = group_calls(model)
    assert "第二个人来了" in told
    assert "一个人说的" not in told and "还是一个人" not in told


async def test_what_the_dispatcher_says_is_not_evidence(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    group_info,  # noqa: F811
) -> None:
    store = await caught_up(db_engine, model)
    factory = make_session_factory(db_engine)
    await say(db_engine, "oc_group", YESTERDAY, who=("u1", "u2"))
    async with factory() as session:
        for row in (await session.execute(select(Bot))).scalars().all():
            if row.bot_key not in ("lead", "alpha"):
                continue
            for at in (YESTERDAY - 100 * DAY, YESTERDAY + timedelta(minutes=5)):
                session.add(
                    ChatLog(
                        bot_id=row.id,
                        bot_key=row.bot_key,
                        platform="feishu",
                        user_name="王小明",
                        chat_type="group",
                        chat_id="oc_group",
                        message_type="text",
                        message_content=f"问 {row.bot_key}：{TALK}",
                        response_content=f"{row.bot_key} 的回答",
                        status="success",
                        request_at=at,
                        response_at=at + timedelta(minutes=1),
                    )
                )
        await session.commit()

    await runner.run(factory, store, NOW, cipher=CIPHER)

    old, recent = group_calls(model)
    for text in (old, recent):
        assert "alpha 的回答" in text and "lead 的回答" not in text
    # 人问调度员的话照样读：那是人说的。
    assert "王小明：问 lead" in old


async def test_a_reply_that_drew_on_the_knowledge_base_is_not_evidence(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    group_info,  # noqa: F811
) -> None:
    store = await caught_up(db_engine, model)
    factory = make_session_factory(db_engine)
    await say(db_engine, "oc_group", YESTERDAY, who=("u1", "u2"))
    turns: list[tuple[str, list[str], list[str] | None]] = [
        ("没查过", [], None),
        ("搜到了", ["knowledge_search"], ["systems/orders"]),
        ("没搜到", ["knowledge_search"], []),
        ("直接读页", ["mcp__coreman_systems__knowledge_read"], None),
        ("读页的另一种叫法", ["coreman_systems_knowledge_read"], None),
        ("只报了错", ["knowledge_report"], None),
    ]
    async with factory() as session:
        alpha = (await session.execute(select(Bot).where(Bot.bot_key == "alpha"))).scalar_one()
        for number, (name, tools, found) in enumerate(turns, start=1):
            at = YESTERDAY + timedelta(minutes=number)
            session.add(
                ChatLog(
                    bot_id=alpha.id,
                    bot_key="alpha",
                    platform="feishu",
                    user_name="王小明",
                    chat_type="group",
                    chat_id="oc_group",
                    task_id=number,
                    message_type="text",
                    message_content="问",
                    response_content=f"回答：{name}。",
                    tools_used=tools,
                    status="success",
                    request_at=at,
                    response_at=at,
                )
            )
            if found is not None:
                session.add(
                    KnowledgeQuery(bot_id=alpha.id, task_id=number, query="退货", pages=found)
                )
        await session.commit()

    await runner.run(factory, store, NOW, cipher=CIPHER)

    (text,) = group_calls(model)
    kept = [name for name, _, _ in turns if f"回答：{name}。" in text]
    assert kept == ["没查过", "没搜到", "只报了错"]
    assert TALK in text
