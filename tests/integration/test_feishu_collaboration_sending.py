"""求助消息从飞书网关发给 AI 员工、发给同事：发之前核对还算不算数，发完登记消息编号。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert, select
from sqlalchemy import update as sa_update

from coreman.core.bus import instances, leases, outbox, tasks
from coreman.core.chat import bot_collaboration, human_collaboration
from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    BotCollaboration,
    BotCollaborationRoute,
    HumanCollaboration,
    OutboxItem,
)
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from coreman.runtime.worker.chat.human_collaboration import final_transition
from coreman.runtime.worker.chat.models import Verdict
from tests.integration.test_bot_collaboration import setup as asked_a_bot
from tests.integration.test_feishu_transport import FakeAPI
from tests.integration.test_human_collaboration import register
from tests.integration.test_human_collaboration import setup as with_a_colleague
from tests.integration.worker_helpers import build_ctx

pytestmark = pytest.mark.usefixtures("runtime_settings")


@pytest.fixture(autouse=True)
def _no_call_spacing(monkeypatch):
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)


async def _gateway(session, engine, bot) -> tuple[FeishuTransport, FakeAPI]:
    await instances.register(
        session, instance_id="gw", service="gateway-feishu", version="test", capacity=None
    )
    await leases.ensure_rows(session, "feishu")
    lease = await leases.acquire(session, bot_id=bot.id, platform="feishu", instance_id="gw")
    await session.commit()
    api = FakeAPI()
    transport = FeishuTransport(
        make_session_factory(engine),
        api,
        bot_id=bot.id,
        instance_id="gw",
        generation=lease.generation,
    )
    return transport, api


async def _notice(session, bot) -> None:
    """排在后面的一条普通通知：前面那条不发，也不能挡住它。"""
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key="notice",
        target={"chat_id": "group"},
        payload={"text": "notice"},
    )


def _sent(api: FakeAPI) -> list[tuple[str, str]]:
    """发出的消息：(接口路径, 内容)。"""
    return [(path, body["content"]) for _, path, body in api.calls if "msg_type" in body]


async def _item(session, item_id: int) -> OutboxItem:
    item = await session.get(OutboxItem, item_id, populate_existing=True)
    await session.commit()
    return item


# ---- 向另一个 AI 员工求助 ------------------------------------------------------------


async def _queued_question(session, engine):
    source, target, actor, route, _task, row = await asked_a_bot(session)
    await bot_collaboration.send_message(session, row, route)
    await _notice(session, source)
    await session.commit()
    transport, api = await _gateway(session, engine, source)
    return SimpleNamespace(
        source=source, target=target, actor=actor, route=route, row=row, item=row.request_outbox_id
    ), (transport, api)


async def test_live_question_to_another_bot_is_sent_with_a_real_mention(db_session, db_engine):
    asked, (transport, api) = await _queued_question(db_session, db_engine)
    await transport.round()
    (_, question), (_, notice) = _sent(api)
    assert json.loads(question)["zh_cn"]["content"] == [
        [{"tag": "at", "user_id": "ob"}],
        [{"tag": "md", "text": "库存多少?"}],
    ]
    assert "notice" in notice
    item = await _item(db_session, asked.item)
    assert item.status == "sent" and item.payload["_feishu_message_id"] == "om_1"


async def _end(session, asked, how: str) -> None:
    """求助已经排进出站箱之后，它不再算数的几种情形。"""
    this_one = BotCollaboration.id == asked.row.id
    if how == "cancelled":
        change = sa_update(BotCollaboration).where(this_one).values(status="cancelled")
    elif how == "expired":
        past = datetime.now(UTC) - timedelta(seconds=1)
        change = sa_update(BotCollaboration).where(this_one).values(expires_at=past)
    elif how == "deleted":
        change = delete(BotCollaboration).where(this_one)
    elif how == "route_off":
        change = (
            sa_update(BotCollaborationRoute)
            .where(BotCollaborationRoute.id == asked.route.id)
            .values(enabled=False)
        )
    elif how == "peer_refuses":
        change = sa_update(Bot).where(Bot.id == asked.target.id).values(accept_bot_help=False)
    else:  # 对方只给别人用
        change = insert(BotAllowedUser).values(
            bot_id=asked.target.id, user_id=asked.target.created_by
        )
    await session.execute(change)
    await session.commit()


@pytest.mark.parametrize(
    "ended", ["cancelled", "expired", "route_off", "peer_refuses", "asker_not_allowed", "deleted"]
)
async def test_question_to_another_bot_is_dropped_once_it_no_longer_stands(
    db_session, db_engine, ended
):
    """喊停、过期、授权没了：还排着的求助不再发到群里 @ 对方，后面的照发。"""
    asked, (transport, api) = await _queued_question(db_session, db_engine)
    await _end(db_session, asked, ended)
    await transport.round()
    [(_, content)] = _sent(api)
    assert "notice" in content
    item = await _item(db_session, asked.item)
    assert item.status == "skipped" and item.last_error


# ---- 向同事求助 --------------------------------------------------------------


async def _queued_ask(session, engine):
    """提问人那一轮正常结束，求助已经排进出站箱、还没发出。"""
    bot, origin, helper, _partner, task = await with_a_colleague(session)
    row = await register(session, task, origin, helper)
    await final_transition(
        session,
        build_ctx(engine, task),
        SimpleNamespace(intake=SimpleNamespace(chat_type="group")),
        Verdict("success", "succeeded", None, None, ""),
    )
    await tasks.finish(session, task.id, status="succeeded")
    await session.commit()
    transport, api = await _gateway(session, engine, bot)
    return bot, row, transport, api


async def _phase(session, row, phase: str) -> OutboxItem:
    key = f"human-collaboration:{row.id}:{phase}"
    item = await session.scalar(
        select(OutboxItem)
        .where(OutboxItem.dedupe_key == key)
        .execution_options(populate_existing=True)
    )
    await session.commit()
    return item


async def test_sent_ask_and_reminder_are_recorded_so_replies_are_recognised(db_session, db_engine):
    """问题和提醒一发出就登记消息编号：同事马上引用回复，也认得出是在答这一条。"""
    bot, row, transport, api = await _queued_ask(db_session, db_engine)
    await transport.round()
    [(_, ask)] = _sent(api)
    content = json.loads(ask)["zh_cn"]["content"]
    assert content[0] == [{"tag": "at", "user_id": "expert-id"}]
    assert "A 仓的可用库存口径是什么？" in content[1][0]["text"]
    await db_session.refresh(row)
    assert (row.request_message_id, row.reminder_message_id) == ("om_1", None)

    await human_collaboration.tick(db_session, datetime.now(UTC) + timedelta(hours=3))
    await db_session.commit()
    await transport.round()
    path, remind = _sent(api)[-1]
    assert path.endswith("/messages/om_1/reply") and "还在等你的答复" in remind
    await db_session.refresh(row)
    assert (row.request_message_id, row.reminder_message_id) == ("om_1", "om_2")

    # 提问人喊停：问题和提醒之外的收尾通知照样要告诉同事。
    await human_collaboration.stop_for(db_session, bot.id, "group", "asker-id")
    await db_session.commit()
    await transport.round()
    path, closed = _sent(api)[-1]
    assert path.endswith("/messages/om_1/reply") and "无需再回复" in closed
    assert (await _phase(db_session, row, "closed")).status == "sent"


@pytest.mark.parametrize("ended", ["cancelled", "answered", "deleted"])
async def test_colleague_is_not_asked_once_the_matter_is_over(db_session, db_engine, ended):
    bot, row, transport, api = await _queued_ask(db_session, db_engine)
    await _notice(db_session, bot)
    ask = HumanCollaboration
    if ended == "deleted":
        await db_session.execute(delete(ask).where(ask.id == row.id))
    else:
        await db_session.execute(sa_update(ask).where(ask.id == row.id).values(status=ended))
    await db_session.commit()
    await transport.round()
    [(_, content)] = _sent(api)
    assert "notice" in content
    assert (await _phase(db_session, row, "ask")).status == "skipped"


async def test_colleague_is_not_reminded_once_the_matter_is_over(db_session, db_engine):
    _bot, row, transport, api = await _queued_ask(db_session, db_engine)
    await transport.round()
    await human_collaboration.tick(db_session, datetime.now(UTC) + timedelta(hours=3))
    await db_session.execute(
        sa_update(HumanCollaboration)
        .where(HumanCollaboration.id == row.id)
        .values(status="answered")
    )
    await db_session.commit()
    await transport.round()
    assert len(_sent(api)) == 1  # 只有最初的问题
    assert (await _phase(db_session, row, "remind")).status == "skipped"
