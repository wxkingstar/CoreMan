"""旁听记录带着群聊原文：谁能看、能不能拿到别的员工的记录，以及筛选、翻页与按群汇总。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, BotMember, GroupObserveDecision, User
from tests.api.conftest import login_as, login_existing
from tests.integration.worker_helpers import seed_bot

START = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)


async def _bots(session: AsyncSession) -> tuple[Bot, Bot]:
    """两位飞书员工，分属两个人。"""
    mine, _, _ = await seed_bot(session)
    mine.platform = "feishu"
    neighbour = User(login_name="neighbour", display_name="另一位创建者")
    session.add(neighbour)
    await session.flush()
    other = Bot(
        bot_key="other_bot",
        name="另一位员工",
        platform="feishu",
        created_by=neighbour.id,
        relay_server_id=mine.relay_server_id,
        model=mine.model,
        working_dir="/data/skills/other_bot",
        credentials_enc="unused",
    )
    session.add(other)
    await session.commit()
    return mine, other


def _decision(bot: Bot, *, chat: str, outcome: str, minute: int, text: str) -> GroupObserveDecision:
    return GroupObserveDecision(
        bot_id=bot.id,
        chat_id=chat,
        mode="shadow",
        outcome=outcome,
        state={"recent_messages": [{"sender": "群友", "text": text}]},
        created_at=START + timedelta(minutes=minute),
    )


async def _save(session: AsyncSession, *rows: GroupObserveDecision) -> list[int]:
    # 逐条落库：编号按先后递增，翻页就靠它。
    for row in rows:
        session.add(row)
        await session.flush()
    await session.commit()
    return [row.id for row in rows]


async def _login_owner(client: httpx.AsyncClient, session: AsyncSession, bot: Bot) -> None:
    owner = await session.get(User, bot.created_by)
    assert owner is not None
    await login_existing(client, session, owner)


def _url(bot: Bot, suffix: str = "") -> str:
    return f"/api/admin/bots/{bot.id}/group-observe/decisions{suffix}"


async def _review(session: AsyncSession, decision_id: int) -> str | None:
    return await session.scalar(
        select(GroupObserveDecision.review).where(GroupObserveDecision.id == decision_id)
    )


@pytest.mark.parametrize("role", ["member", "ai_committee", "platform_admin"])
async def test_only_the_employees_admins_read_and_mark_the_records(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    bot, _ = await _bots(db_session)
    [decision_id] = await _save(
        db_session, _decision(bot, chat="oc_a", outcome="interject", minute=0, text="合同金额待定")
    )
    # 平台管理角色也不例外：记录里是群里的原话。
    await login_as(client, db_session, role=role)
    listed = await client.get(_url(bot))
    marked = await client.patch(_url(bot, f"/{decision_id}"), json={"review": "should_not"})
    assert (listed.status_code, marked.status_code) == (403, 403)
    assert "合同金额待定" not in listed.text + marked.text
    assert await _review(db_session, decision_id) is None

    await _login_owner(client, db_session, bot)
    assert "合同金额待定" in (await client.get(_url(bot))).text
    marked = await client.patch(_url(bot, f"/{decision_id}"), json={"review": "should_not"})
    assert marked.status_code == 200 and marked.json()["data"]["review"] == "should_not"

    # 被加为协作管理员的普通成员同样能看能标。
    helper = await login_as(client, db_session, login_name="helper")
    db_session.add(BotMember(bot_id=bot.id, user_id=helper.id))
    await db_session.commit()
    assert "合同金额待定" in (await client.get(_url(bot))).text
    marked = await client.patch(_url(bot, f"/{decision_id}"), json={"review": None})
    assert marked.status_code == 200 and await _review(db_session, decision_id) is None


async def test_records_of_another_employee_are_not_reachable_by_number(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    mine, other = await _bots(db_session)
    own_id, foreign_id = await _save(
        db_session,
        _decision(mine, chat="oc_a", outcome="interject", minute=0, text="自己群里的话"),
        _decision(other, chat="oc_b", outcome="interject", minute=1, text="别人群里的话"),
    )
    await _login_owner(client, db_session, mine)
    # 编号是连着的整数，猜得到：地址是自己的员工、编号是别人的，按不存在处理。
    reply = await client.patch(_url(mine, f"/{foreign_id}"), json={"review": "should"})
    assert reply.status_code == 404
    assert "别人群里的话" not in reply.text
    assert await _review(db_session, foreign_id) is None
    own = await client.patch(_url(mine, f"/{own_id}"), json={"review": "should"})
    assert own.status_code == 200 and await _review(db_session, own_id) == "should"

    listed = (await client.get(_url(mine))).json()["data"]
    assert [item["id"] for item in listed["items"]] == [own_id]
    assert [chat["chat_id"] for chat in listed["chats"]] == ["oc_a"]


async def test_only_outcomes_that_meant_speaking_count_as_would_speak(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """该说话但被否决、让给别人或没发成的也算；没打算说的一律不算。"""
    bot, _ = await _bots(db_session)
    speaking = [
        "interject",
        "sent",
        "vetoed",
        "failed",
        "yielded",
        "would_intervene",
        "alert_intervene",
    ]
    silent = ["below_threshold", "busy", "refused", "error", "muted", "alert_duplicate"]
    await _save(
        db_session,
        *(
            _decision(bot, chat="oc_a", outcome=outcome, minute=minute, text=outcome)
            for minute, outcome in enumerate([*speaking, *silent])
        ),
    )
    await _login_owner(client, db_session, bot)
    for would_speak, expected in ((True, speaking), (False, silent)):
        reply = await client.get(_url(bot), params={"would_speak": would_speak})
        data = reply.json()["data"]
        assert {item["outcome"] for item in data["items"]} == set(expected)
        assert {item["would_speak"] for item in data["items"]} == {would_speak}
        assert [chat["would_speak"] for chat in data["chats"]] == [len(speaking)]


async def test_records_filter_by_group_page_back_and_count_per_group(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, _ = await _bots(db_session)
    a1, a2, b1, a3, b2 = await _save(
        db_session,
        _decision(bot, chat="oc_a", outcome="below_threshold", minute=0, text="a1"),
        _decision(bot, chat="oc_a", outcome="interject", minute=1, text="a2"),
        _decision(bot, chat="oc_b", outcome="busy", minute=2, text="b1"),
        _decision(bot, chat="oc_a", outcome="refused", minute=3, text="a3"),
        # 开启发言后真的发出去的，也算「会插话」。
        _decision(bot, chat="oc_b", outcome="sent", minute=4, text="b2"),
    )
    await _login_owner(client, db_session, bot)

    async def page(**params: Any) -> tuple[list[int], list[dict[str, Any]]]:
        reply = await client.get(_url(bot), params=params)
        assert reply.status_code == 200, reply.text
        data = reply.json()["data"]
        return [item["id"] for item in data["items"]], data["chats"]

    assert (await page())[0] == [b2, a3, b1, a2, a1]
    assert (await page(chat_id="oc_a"))[0] == [a3, a2, a1]
    assert (await page(would_speak=True))[0] == [b2, a2]
    assert (await page(would_speak=False, chat_id="oc_a"))[0] == [a3, a1]

    # 用上一页最后一条的编号往前翻：不重复、不漏。
    first, _ = await page(limit=2)
    second, _ = await page(limit=2, before_id=first[-1])
    third, _ = await page(limit=2, before_id=second[-1])
    assert (first, second, third) == ([b2, a3], [b1, a2], [a1])
    assert (await page(chat_id="oc_b", before_id=b2))[0] == [b1]

    # 下拉框里的次数按全部记录算，不跟着筛选变；最近有动静的群排前面。
    for chats in ((await page())[1], (await page(chat_id="oc_a", limit=1))[1]):
        assert [(c["chat_id"], c["total"], c["would_speak"]) for c in chats] == [
            ("oc_b", 2, 1),
            ("oc_a", 3, 1),
        ]
        assert [datetime.fromisoformat(c["last_at"]) for c in chats] == [
            START + timedelta(minutes=4),
            START + timedelta(minutes=3),
        ]
