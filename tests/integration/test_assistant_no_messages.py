"""不授权消息的个人助理：开通时两种选法、冷启动少问、盯消息休息；之后开启消息再把那几步补上。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import (
    cold_start,
    compiling,
    delivery_checks,
    jobs,
    message_range,
    provisioning,
    settings,
)
from coreman.core.assistants.kinds import COLD_START_KIND, SUBTASK_KIND
from coreman.core.db.models import (
    AssistantInbox,
    AssistantSettings,
    FeishuPersonalGrant,
    Task,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import permissions
from coreman.core.timeutils import utcnow
from tests.integration import test_assistant_cold_start_tick as cold
from tests.integration import test_assistant_message_range as ranges
from tests.integration import test_assistant_provisioning as opening
from tests.integration.lifecycle_helpers import (
    CIPHER,
    FakeMessenger,
    click_event,
    flow_of,
)
from tests.integration.lifecycle_helpers import tick as lifecycle_tick
from tests.integration.shift_helpers import last_sent, tasks_of
from tests.integration.watch_helpers import (
    Watched,
    assistant,
    inbox_rows,
    install,
    primed,
    watch_row,
)
from tests.integration.watch_helpers import tick as watch_tick

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")
feishu = cold.feishu


def offer_token(messenger: FakeMessenger) -> str:
    """开通卡片上两个按钮共用的令牌。"""
    (_, card) = messenger.cards[-1]
    buttons = [item for item in card["body"]["elements"] if item.get("tag") == "button"]
    values = [button["behaviors"][0]["value"] for button in buttons]
    assert [value["assistant"] for value in values] == ["provision_no_messages", "provision"]
    assert values[0]["token"] == values[1]["token"]
    return str(values[0]["token"])


def choose(token: str, message_id: str, action: str) -> dict[str, Any]:
    raw = click_event(token, message_id)
    raw["event"]["action"]["value"]["assistant"] = action
    return raw


async def opened(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, action: str
) -> tuple[FeishuPersonalGrant, FakeMessenger]:
    """本人在开通卡片上点了 `action`，一路走到飞书授权完成。"""
    _, auth = opening.install(monkeypatch)

    async def app_scopes(*_: Any, **_kw: Any) -> list[str]:
        return [*ranges.APP_SCOPES, "mail:user_mailbox.message:readonly", "calendar:calendar:read"]

    monkeypatch.setattr(permissions, "app_user_scopes", app_scopes)
    _, owner, inbound, messenger = await opening.offered(db_engine, db_session)
    factory = make_session_factory(db_engine)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None
    raw = choose(offer_token(messenger), flow.offer_message_id, action)
    assert await inbound.accept(raw) == "provision_started"
    for _ in range(3):  # 建记录与密钥、节点上建目录、发起授权
        await lifecycle_tick(factory, messenger)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "await_grant" and flow.bot_id is not None
    grant = await db_session.get(FeishuPersonalGrant, (flow.bot_id, owner.id))
    assert grant is not None and grant.status == "pending"
    auth.approve()
    await opening.poll_now(db_session)
    await lifecycle_tick(factory, messenger, later=10)
    await db_session.refresh(grant)
    return grant, messenger


async def test_opening_without_messages_asks_feishu_for_no_message_permission(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    grant, messenger = await opened(db_engine, db_session, monkeypatch, "provision_no_messages")
    assert (grant.message_range, grant.authorization_level) == ("none", "all")
    assert grant.requested_scopes
    assert not [s for s in grant.requested_scopes if permissions.is_message_scope(s)]
    assert "mail:user_mailbox.message:readonly" in grant.requested_scopes
    assert "不申请任何消息权限" in str(messenger.cards[-1][1])
    assert messenger.texts[-1][1] == provisioning.welcome_text("none")


async def test_opening_with_messages_is_what_it_was(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    grant, messenger = await opened(db_engine, db_session, monkeypatch, "provision")
    assert (grant.message_range, grant.authorization_level) == ("all", "all")
    assert [s for s in grant.requested_scopes if permissions.is_message_scope(s)]
    assert messenger.texts[-1][1] == provisioning.welcome_text()


async def test_an_unknown_choice_opens_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    opening.install(monkeypatch)
    _, owner, inbound, messenger = await opening.offered(db_engine, db_session)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None
    raw = choose(offer_token(messenger), flow.offer_message_id, "provision_everything")
    assert await inbound.accept(raw) != "provision_started"
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "offered"


# ---- 冷启动 ------------------------------------------------------------------------------------


async def messages(
    session: AsyncSession, who_bot: Any, chosen: str, status: str = "connected"
) -> None:
    grant = await session.get(
        FeishuPersonalGrant, (who_bot.id, who_bot.owner_id), populate_existing=True
    )
    assert grant is not None
    grant.message_range, grant.status = chosen, status
    await session.commit()


async def test_cold_start_without_messages_asks_two_questions_and_reads_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession, feishu: cold.Feishu
) -> None:
    factory = make_session_factory(db_engine)
    bot, _ = await cold.begun(db_session)
    await messages(db_session, bot, "none")

    async def go() -> dict[str, int]:
        return await cold_start.tick(factory, CIPHER, utcnow())

    # 口吻样本要读本人发出的消息：不做，直接到第一题。
    assert await go() == {"not_applicable": 1}
    assert await go() == {"asked": 1}
    sent = await last_sent(db_session, bot)
    assert sent is not None and "1/2" in str(sent.payload["card"])
    await cold.reply(db_session, bot, "people", {"answer": ["上级是李四"]})
    assert await go() == {"asked": 1}
    sent = await last_sent(db_session, bot)
    assert sent is not None and "2/2" in str(sent.payload["card"])
    # 答完第二题就结束：重点群与工作时段都与看消息有关，不问。
    await cold.reply(db_session, bot, "duties", None)
    row = await cold.row_of(db_session, bot)
    assert row.cold_start_done_at is not None and row.cold_start_outcome == "completed"
    assert row.cold_start_messages_at is None
    sent = await last_sent(db_session, bot)
    assert sent is not None
    assert sent.payload["markdown"] == cold_start.done_text(row, "completed", messages=False)
    assert "你没有授权消息" in sent.payload["markdown"]
    assert await cold.cards(db_session, bot) == 3
    assert await go() == {}
    assert feishu.calls == [] and await tasks_of(db_session, bot, COLD_START_KIND) == []


async def finished_without_messages(session: AsyncSession) -> Any:
    """不授权消息做完了冷启动的一位助理。"""
    bot, _ = await cold.begun(session)
    await messages(session, bot, "none")
    row = await cold.row_of(session, bot)
    assert await cold_start.complete(session, bot, row, "completed", utcnow())
    await session.commit()
    return bot


async def test_turning_messages_on_later_asks_the_rest_once(
    db_engine: AsyncEngine, db_session: AsyncSession, feishu: cold.Feishu
) -> None:
    factory = make_session_factory(db_engine)
    bot = await finished_without_messages(db_session)
    before = await cold.cards(db_session, bot)

    async def go() -> dict[str, int]:
        return await cold_start.tick(factory, CIPHER, utcnow())

    assert await go() == {}
    # 本人改了范围、还没点授权：样本拉不到，先不补问。
    await messages(db_session, bot, "all", "pending")
    assert await go() == {}
    await messages(db_session, bot, "all")
    # 授权完成之后的下一次循环：从口吻样本开始，只补与看消息有关的几步。
    assert await go() == {"voice_queued": 1}
    assert len(await tasks_of(db_session, bot, COLD_START_KIND)) == 1
    # 身边的人、职责第一次问过了，直接到重点群。
    assert await go() == {"asked": 1}
    sent = await last_sent(db_session, bot)
    assert sent is not None and "报价群" in str(sent.payload["card"])
    assert "1/2" in str(sent.payload["card"])
    await cold.reply(db_session, bot, "focus", {"focus": ["oc_team"]})
    assert await go() == {"asked": 1}
    await cold.reply(
        db_session, bot, "hours", {"hours": ["09:30-19:00"], "timezone": ["Asia/Shanghai"]}
    )
    row = await cold.row_of(db_session, bot)
    assert row.cold_start_done_at is not None and row.cold_start_messages_at is not None
    assert settings.view(row, utcnow())["focus_chats"] == ["oc_team"]
    sent = await last_sent(db_session, bot)
    assert sent is not None
    assert sent.payload["markdown"] == cold_start.done_text(row, "completed", again=True)
    assert sent.payload["markdown"].startswith(cold_start.HEADS_AGAIN["completed"])
    # 两张卡片加一条结束语；补过一次就不再补。
    assert await cold.cards(db_session, bot) == before + 3
    assert await go() == {}
    assert feishu.calls == ["collect", "groups"]


async def test_those_who_already_did_the_whole_cold_start_are_not_asked_again(
    db_engine: AsyncEngine, db_session: AsyncSession, feishu: cold.Feishu
) -> None:
    bot, _ = await cold.begun(db_session)
    row = await cold.row_of(db_session, bot)
    assert await cold_start.complete(db_session, bot, row, "skipped", utcnow())
    await db_session.commit()
    assert (await cold.row_of(db_session, bot)).cold_start_messages_at is not None
    assert await cold_start.tick(make_session_factory(db_engine), CIPHER, utcnow()) == {}
    # 这样的人关掉消息再打开，也不重问。
    await messages(db_session, bot, "none")
    await messages(db_session, bot, "all")
    assert await cold_start.tick(make_session_factory(db_engine), CIPHER, utcnow()) == {}
    assert feishu.calls == []


# ---- 盯消息与降档 ------------------------------------------------------------------------------


async def test_the_watch_rests_and_calls_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who = await assistant(db_session)
    await messages(db_session, who.bot, "none")
    api = install(monkeypatch)
    base = utcnow().replace(microsecond=0)
    await primed(db_session, who, base - timedelta(days=1), head=["oc_team"])
    api.chats = [ranges.TEAM]
    api.say("oc_team", "om_team", base - timedelta(minutes=1))
    await watch_tick(make_session_factory(db_engine), base)
    row = await watch_row(db_session, who)
    assert (row.state, row.last_error, row.failures) == ("idle", "messages_not_granted", 0)
    assert api.hits == [] and await inbox_rows(db_session, who) == []


async def boxed(session: AsyncSession, who: Watched, mid: str, kind: str) -> None:
    session.add(
        AssistantInbox(
            bot_id=who.bot.id,
            kind=kind,
            level="immediate",
            chat_id="oc_li" if kind == "message" else who.chat_id,
            message_id=mid,
            message_at=utcnow(),
            summary_enc={"text": "周五能给报价吗？"},
        )
    )
    await session.commit()


async def test_turning_messages_off_drops_what_was_collected(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who = await assistant(db_session)
    _, revoked = ranges.authorizing(monkeypatch, who)
    base = utcnow().replace(microsecond=0)
    await primed(db_session, who, base - timedelta(days=1), head=["oc_team", "oc_li"])
    await boxed(db_session, who, "om_li", "message")
    await boxed(db_session, who, "followup:1", "reminder")
    url = await message_range.change(db_session, CIPHER, who.bot, "none")
    await db_session.commit()
    assert url.startswith("https://accounts.feishu.cn/")
    grant = await ranges.grant_row(db_session, who)
    assert (grant.message_range, grant.status) == ("none", "pending")
    assert not [s for s in grant.requested_scopes if permissions.is_message_scope(s)]
    # 含消息权限的旧令牌当场作废。
    assert [tokens["access_token"] for tokens in revoked] == [who.token]
    row = await watch_row(db_session, who)
    assert row.cursor_enc == {} and row.head_enc is None
    # 攒下的消息不再交回；到期的提醒不是消息，照常交回。
    states = {
        str(item.message_id): (item.status, item.void_code)
        for item in await inbox_rows(db_session, who)
    }
    assert states["om_li"] == ("void", "messages_off")
    assert states["followup:1"][0] != "void"
    assert message_range.view(grant)["message_range"] == "none"


async def test_delivery_checks_do_not_read_feishu(db_session: AsyncSession) -> None:
    who = await assistant(db_session)
    prefs = await db_session.get(AssistantSettings, who.bot.id)
    assert prefs is not None
    assert await delivery_checks.reader(db_session, CIPHER, who.bot, prefs) is not None
    await messages(db_session, who.bot, "none")
    assert await delivery_checks.reader(db_session, CIPHER, who.bot, prefs) is None


# ---- 每日整理 ----------------------------------------------------------------------------------


async def subtask_of(
    session: AsyncSession, who: Watched, origin: str
) -> tuple[Task, FeishuPersonalGrant]:
    await jobs.spawn(
        session, who.bot, title="整理", brief="把今天的事整理进知识库", origin=origin, report=False
    )
    await session.commit()
    task = await session.scalar(
        select(Task)
        .where(Task.bot_id == who.bot.id, Task.kind == SUBTASK_KIND)
        .order_by(Task.id.desc())
    )
    assert task is not None
    return task, await ranges.grant_row(session, who)


async def test_only_the_platforms_own_compile_goes_without_feishu(db_session: AsyncSession) -> None:
    who = await assistant(db_session)
    task, grant = await subtask_of(db_session, who, "system")
    # 授权了消息的人：每日整理照旧带读类工具。
    assert not await compiling.offline(db_session, who.bot, task, grant)
    await messages(db_session, who.bot, "none")
    grant = await ranges.grant_row(db_session, who)
    assert await compiling.offline(db_session, who.bot, task, grant)
    # 助理自己派的子任务源自本人交代的事，照常带。
    own, grant = await subtask_of(db_session, who, "assistant")
    assert not await compiling.offline(db_session, who.bot, own, grant)
    assert not await compiling.offline(db_session, who.bot, task, None)
