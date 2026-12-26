"""所有者私聊里发「授权范围」「托管设置」「上班 / 下班」：平台当场回卡片或说明，不交给模型；

别人发的没有卡片。卡片过期、设置存不下时说明原因，已有的设置不动。
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import settings
from coreman.core.db.models import OutboxItem, User, UserIdentity
from coreman.core.feishu_personal import service as personal
from coreman.core.timeutils import utcnow
from coreman.runtime.worker import assistant_range, assistant_scope
from tests.integration.lifecycle_helpers import CIPHER
from tests.integration.shift_helpers import last_sent, say
from tests.integration.test_assistant_message_range import LI, TEAM, authorizing, grant_row
from tests.integration.test_assistant_scope_card import CHOICES, _inbound, _submit
from tests.integration.watch_helpers import Watched, assistant, install

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


async def from_owner(
    engine: AsyncEngine, session: AsyncSession, who: Watched, text: str
) -> tuple[Any, dict[str, Any]]:
    """所有者在与助理的私聊里发这句话：返回任务结果与发回私聊的内容；模型没被调用。"""
    done, relay = await say(engine, session, who.bot, text, sender=who.pid, chat_id=who.chat_id)
    assert done.status == "succeeded" and relay.requests == []
    sent = await last_sent(session, who.bot)
    assert sent is not None and sent.target == {"chat_id": who.chat_id}
    return done.result, sent.payload


def buttons(card: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in card["body"]["elements"] if item["tag"] == "button"]


async def replaced_with(session: AsyncSession, who: Watched) -> str:
    """点完之后原地换上的那张卡片里的文字。"""
    row = await session.scalar(
        select(OutboxItem).where(OutboxItem.bot_id == who.bot.id, OutboxItem.kind == "card_update")
    )
    assert row is not None and row.target["message_id"] == "om_card"
    return str(row.payload["card"]["body"]["elements"][0]["content"])


@pytest.mark.parametrize("word", ["授权范围", "托管设置"])
async def test_someone_else_gets_no_card(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, word: str
) -> None:
    api = install(monkeypatch)
    api.chats = [TEAM]
    who = await assistant(db_session)
    # 平台认得出的同事，只是不是这位助理的所有者。
    colleague = User(login_name="lisi", display_name="李四", source="sync")
    db_session.add(colleague)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=colleague.id, platform="feishu", platform_user_id="lisi"))
    await db_session.commit()
    done, relay = await say(db_engine, db_session, who.bot, word, sender="lisi", chat_id="oc_lisi")
    assert done.status == "succeeded"
    assert str((done.result or {}).get("assistant")).endswith("_not_owner")
    assert relay.requests == [] and api.hits == []
    assert await last_sent(db_session, who.bot) is None


# ---- 授权范围 --------------------------------------------------------------------


@pytest.mark.parametrize("word", ["授权范围", " /授权范围 "])
async def test_the_owner_gets_the_range_card(
    db_engine: AsyncEngine, db_session: AsyncSession, word: str
) -> None:
    who = await assistant(db_session)
    grant = await grant_row(db_session, who)
    grant.message_range = "group"
    await db_session.commit()
    result, sent = await from_owner(db_engine, db_session, who, word)
    assert result == {"assistant": "range_offered"}
    # 现在的范围写在说明里，按钮只给另外几种。
    assert "- **只群聊**（现在）" in sent["card"]["body"]["elements"][0]["content"]
    assert [item["text"]["content"] for item in buttons(sent["card"])] == [
        "全部会话",
        "只单聊",
        "不读消息",
    ]


async def test_the_range_card_offers_to_renew_an_expired_authorization(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who = await assistant(db_session)
    authorizing(monkeypatch, who)
    grant = await grant_row(db_session, who)
    grant.status, grant.token_enc = "expired", None
    await db_session.commit()
    _, sent = await from_owner(db_engine, db_session, who, "授权范围")
    card = sent["card"]
    assert "你的飞书授权现在没有生效" in card["body"]["elements"][0]["content"]
    renew = buttons(card)[0]
    assert renew["text"]["content"] == "按现在的范围重新授权（全部会话）"
    # 发出去的卡片点得动：绑定的正是这条记录与发卡片的这一轮。
    ctx: Any = SimpleNamespace(cipher=CIPHER)
    value = renew["behaviors"][0]["value"]
    clicked = await assistant_range.handle(db_session, ctx, who.bot, _inbound(who), value)
    assert clicked == "range_changed"


async def test_an_expired_range_card_changes_nothing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who = await assistant(db_session)
    _, revoked = authorizing(monkeypatch, who)
    issued = time.time() - assistant_range.TTL_SECONDS - 60
    card = assistant_range.card(CIPHER, who.bot.id, 7, issued, "all")
    ctx: Any = SimpleNamespace(cipher=CIPHER)
    value = buttons(card)[0]["behaviors"][0]["value"]
    assert (
        await assistant_range.handle(db_session, ctx, who.bot, _inbound(who), value)
        == "range_expired"
    )
    await db_session.commit()
    grant = await grant_row(db_session, who)
    assert (grant.message_range, grant.status) == ("all", "connected") and revoked == []
    assert await replaced_with(db_session, who) == assistant_range.EXPIRED


# ---- 托管设置 --------------------------------------------------------------------


async def test_the_owner_gets_the_chat_scope_card_and_can_submit_it(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = install(monkeypatch)
    who = await assistant(db_session)
    api.chats = [{"chat_id": who.chat_id, "chat_mode": "p2p"}, TEAM, LI]
    grant = await grant_row(db_session, who)
    grant.scopes = grant.requested_scopes = [*grant.scopes, "im:chat.members:read"]

    async def http(method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        # 单聊没有名字：飞书的成员接口给出两个人，所有者自己排在前面。
        if url == f"{personal.BASE}/im/v1/chats/oc_li/members":
            both = [(who.open_id, "张三"), ("ou_li", "李四")]
            items = [{"member_id": open_id, "name": name} for open_id, name in both]
            return {"code": 0, "data": {"items": items}}
        return await api.http(method, url, **kwargs)

    monkeypatch.setattr(personal, "_http", http)
    await settings.update(db_session, who.bot.id, now=utcnow(), ignored_chats=["oc_li"])
    await db_session.commit()
    result, sent = await from_owner(db_engine, db_session, who, "托管设置")
    assert result == {"assistant": "scope_offered"}
    select_box = sent["card"]["body"]["elements"][1]["elements"][0]
    # 单聊写对方的名字；所有者与助理的私聊不在其中；已经不托管的会话照样列出来，并预先勾上。
    assert [item["text"]["content"] for item in select_box["options"]] == [
        "群：项目群",
        "单聊：李四",
    ]
    assert select_box["selected_values"] == ["oc_li"]
    assert await _submit(db_session, who, sent["card"], ["oc_team"]) == "scope_saved"
    row = await settings.get(db_session, who.bot.id)
    assert row.ignored_chats_enc == ["oc_team"]


@pytest.mark.parametrize("reason", ["not_authorized", "feishu_refuses", "no_chats", "stopping"])
async def test_the_owner_is_told_when_the_chats_cannot_be_listed(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    api = install(monkeypatch)
    who = await assistant(db_session)
    api.chats = [] if reason == "no_chats" else [TEAM]
    if reason == "not_authorized":
        (await grant_row(db_session, who)).status = "expired"
    elif reason == "feishu_refuses":
        api.limited = {"/im/v1/chats": 30}
    elif reason == "stopping":
        who.bot.assistant_state = "deprovisioning"
    await db_session.commit()
    result, sent = await from_owner(db_engine, db_session, who, "/托管设置")
    assert result == {"assistant": "scope_list_failed"}
    [said] = sent["card"]["body"]["elements"]
    assert said["content"] == assistant_scope.LIST_FAILED
    # 没有授权、正在停用时不去碰他的飞书。
    assert bool(api.hits) == (reason in ("feishu_refuses", "no_chats"))


@pytest.mark.parametrize(
    ("problem", "said"),
    [
        ("too_many_chats", f"勾选的会话超过上限（{settings.MAX_IGNORED} 个），请少选一些。"),
        ("chat_in_both_lists", assistant_scope.ERRORS["chat_in_both_lists"]),
    ],
)
async def test_a_selection_that_cannot_be_saved_says_why(
    db_session: AsyncSession, problem: str, said: str
) -> None:
    who = await assistant(db_session)
    await settings.update(
        db_session, who.bot.id, now=utcnow(), ignored_chats=["oc_li"], focus_chats=["oc_team"]
    )
    row = await settings.get(db_session, who.bot.id)
    card = assistant_scope.card(CIPHER, who.bot.id, 7, time.time(), row, CHOICES)
    picked = (
        [f"oc_{index}" for index in range(settings.MAX_IGNORED + 1)]
        if problem == "too_many_chats"
        else ["oc_team"]
    )
    assert await _submit(db_session, who, card, picked) == f"scope_{problem}"
    await db_session.commit()
    assert await replaced_with(db_session, who) == said
    kept = settings.view(await settings.get(db_session, who.bot.id), utcnow())
    assert (kept["ignored_chats"], kept["focus_chats"]) == (["oc_li"], ["oc_team"])


# ---- 暂停使用期间的上下班 -----------------------------------------------------------


@pytest.mark.parametrize("word", ["上班", "下班"])
async def test_clocking_in_or_out_while_paused_explains_how_to_resume(
    db_engine: AsyncEngine, db_session: AsyncSession, word: str
) -> None:
    who = await assistant(db_session, shift=None)
    prefs = await settings.get(db_session, who.bot.id)
    prefs.paused_at = utcnow()
    await db_session.commit()
    result, sent = await from_owner(db_engine, db_session, who, word)
    assert result == {"assistant": "shift_paused"}
    assert "已暂停使用" in sent["markdown"] and "打开即可恢复" in sent["markdown"]
    # 既没有说成「已上班」，也没有记下临时切换。
    assert "已上班" not in sent["markdown"] and "已下班" not in sent["markdown"]
    await db_session.refresh(prefs)
    assert (prefs.shift_override, prefs.shift_override_until, prefs.worked_on) == (None, None, None)
    assert prefs.paused_at is not None
