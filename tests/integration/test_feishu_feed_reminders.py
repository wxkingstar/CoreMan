"""飞书消息列表里的提醒：群里的确认卡提醒发起人、「等你处理」、长任务的预览与置顶跟着走。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from coreman.core import feishu_open
from coreman.core.bus import outbox, streams, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import liveness
from coreman.core.db.models import Bot, FeishuDelivery, InboundEvent, OutboxItem
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuError
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from tests.integration.test_feishu_transport import (
    ChatAndMessage,
    FakeAPI,
    NotCreatedYet,
    _long_running,
    finish,
    seed,
)

pytestmark = pytest.mark.usefixtures("runtime_settings")
FEED = "/open-apis/im/v2/app_feed_card"
PIN = "/open-apis/im/v2/feed_cards/bot_time_sentive"


@pytest.fixture(autouse=True)
def _no_call_spacing(monkeypatch):
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)


def _transport(factory, api, bot, generation) -> FeishuTransport:
    return FeishuTransport(factory, api, bot_id=bot.id, instance_id="old", generation=generation)


def _feed_updates(api):
    """改写消息流卡片的请求，一次一张。"""
    return [b["feed_cards"][0] for m, p, b in api.calls if m == "PUT" and p == f"{FEED}/batch"]


async def _queue(factory, bot, key, target, payload):
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key=key,
            target=target,
            payload=payload,
        )
        await session.commit()


async def _status(factory, key):
    async with factory() as session:
        return await session.scalar(select(OutboxItem.status).where(OutboxItem.dedupe_key == key))


# ---- 群里的确认卡 --------------------------------------------------------------


async def _asked_by(session, bot, user_id: str) -> int:
    """某人在群里发一条消息引出的任务。"""
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"om_ask_{user_id}",
        kind="message",
        chat_type="group",
        chat_id="oc_g1",
        sender_platform_user_id=user_id,
        payload={},
        reply_context={},
    )
    session.add(event)
    await session.flush()
    task = await tasks.enqueue(
        session, NewTask(bot_id=bot.id, kind="chat", payload={}, inbound_event_id=event.id)
    )
    await session.commit()
    return task.id


def _confirm_card(ref: str) -> dict:
    """要发起人点的定时任务确认卡（`personal_schedules` 发的那种，目标里只有会话）。"""
    value = {"task_id": ref, "event_key": "personal_schedule", "level": "confirm:s1"}
    return {
        "schema": "2.0",
        "task_id": ref,
        "header": {"title": {"tag": "plain_text", "content": "确认创建定时任务"}},
        "body": {
            "elements": [{"tag": "button", "behaviors": [{"type": "callback", "value": value}]}]
        },
    }


async def test_group_confirm_card_reminds_the_person_who_asked(db_session, db_engine):
    bot, _row, generation = await seed(db_session)
    await _asked_by(db_session, bot, "u_other")
    origin = await _asked_by(db_session, bot, "u_asker")
    factory, api = make_session_factory(db_engine), NotCreatedYet()
    card = _confirm_card(f"personal:{origin}")
    await _queue(factory, bot, "confirm", {"chat_id": "oc_g1"}, {"card": card})
    await _transport(factory, api, bot, generation).round()
    [created] = [b for m, p, b in api.calls if m == "POST" and p == FEED]
    assert created["user_ids"] == ["u_asker"]
    feed_card = created["app_feed_card"]
    assert feed_card["biz_id"] == feishu_open.chat_biz("oc_g1")
    assert feed_card["status_label"] == {"text": "待确认", "type": "danger"}
    assert feed_card["preview"] == "确认创建定时任务"
    assert "&u=u_asker&s=" in feed_card["link"]["link"]  # 点开就删，签名只认他本人


@pytest.mark.parametrize("unknown", ["another_bot", "not_a_message_task"])
async def test_confirm_card_of_unknown_origin_reminds_nobody(db_session, db_engine, unknown):
    """查不出发起人（任务是别的机器人的，或卡片编号不是消息任务）：卡照发，不去提醒错的人。"""
    bot, _row, generation = await seed(db_session)
    owner = bot
    if unknown == "another_bot":
        owner = Bot(
            bot_key="demo-bot",
            platform="feishu",
            name="demo-bot",
            created_by=bot.created_by,
            model="m",
            working_dir="/d2",
            credentials_enc="unused",
        )
        db_session.add(owner)
        await db_session.flush()
    origin = await _asked_by(db_session, owner, "u_asker")
    ref = f"personal:{origin}" if unknown == "another_bot" else f"batch:{origin}"
    factory, api = make_session_factory(db_engine), FakeAPI()
    await _queue(factory, bot, "confirm", {"chat_id": "oc_g1"}, {"card": _confirm_card(ref)})
    await _transport(factory, api, bot, generation).round()
    assert await _status(factory, "confirm") == "sent"
    assert not [path for _, path, _ in api.calls if path.startswith(FEED)]


# ---- 「等你处理」 --------------------------------------------------------------

PENDING = {
    "_pending_feed": {
        "user": "u1",
        "message_id": "om_r9",
        "question": "按哪个口径算？",
        "code": "T-12",
    }
}


async def test_waiting_for_someone_rings_him_with_a_link_to_the_question(db_session, db_engine):
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), ChatAndMessage()
    await _queue(factory, bot, "pending", {"chat_id": "oc_g1", "user_id": "u1"}, PENDING)
    await _transport(factory, api, bot, generation).round()
    [entry] = _feed_updates(api)
    card = entry["app_feed_card"]
    assert entry["user_id"] == "u1" and card["biz_id"] == feishu_open.chat_biz("oc_g1")
    assert card["title"] == "AI 员工：等你处理"
    assert card["preview"] == "按哪个口径算？（T-12）"
    assert card["status_label"] == {"text": "等你处理", "type": "danger"}
    assert "103" in entry["update_fields"]  # 提醒一次，不是静悄悄地改
    # 点开定位到那张进展卡，并带上「点开就删」的签名。
    link = card["link"]["link"]
    assert link.startswith("http://localhost/api/feishu/open?chat=oc_g1&pos=272&b=")
    assert "&u=u1&s=" in link
    assert await _status(factory, "pending") == "sent"
    assert not [path for _, path, _ in api.calls if path == "/open-apis/im/v1/messages"]


async def test_waiting_reminder_is_still_made_when_the_position_is_unreadable(
    db_session, db_engine
):
    """读不到进展卡的位置：照样新建卡片并响一声，点开只进群。"""
    bot, _row, generation = await seed(db_session)

    class Unreadable(NotCreatedYet):
        async def call(self, method, path, **kwargs):
            if method == "GET":
                raise FeishuError(230002)
            return await super().call(method, path, **kwargs)

    factory, api = make_session_factory(db_engine), Unreadable()
    await _queue(factory, bot, "pending", {"chat_id": "oc_g1", "user_id": "u1"}, PENDING)
    await _transport(factory, api, bot, generation).round()
    [created] = [b for m, p, b in api.calls if m == "POST" and p == FEED]
    assert created["user_ids"] == ["u1"]
    assert created["app_feed_card"]["notify"] == {"close_notify": False}
    link = created["app_feed_card"]["link"]["link"]
    assert "chat=oc_g1" in link and "pos=" not in link
    assert await _status(factory, "pending") == "sent"


# ---- 长任务 --------------------------------------------------------------


async def _doing(factory, row, label: str) -> None:
    async with factory() as session:
        activity = {"at": liveness.iso(datetime.now(UTC)), "label": label}
        await streams.update(session, row.task_id, activity=activity)
        await session.commit()


async def test_running_card_preview_follows_the_last_action(db_session, db_engine):
    """群里的长任务：列表里那张「进行中」跟着最后动作改预览，只改预览；没变就不再请求。"""
    bot, row, generation = await seed(db_session)
    await _long_running(db_session, row, "group")
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = _transport(factory, api, bot, generation)
    await _doing(factory, row, "读文件：订单说明")
    await transport.round()
    [made] = _feed_updates(api)
    assert made["app_feed_card"]["preview"] == "⏳ 读文件：订单说明"
    await _doing(factory, row, "运行命令：跑测试")
    await transport.round()
    await transport.round()
    assert _feed_updates(api)[1:] == [
        {
            "app_feed_card": {
                "biz_id": feishu_open.chat_biz("oc_g1"),
                "preview": "⏳ 运行命令：跑测试",
            },
            "user_id": "u1",
            "update_fields": ["3"],
        }
    ]


async def test_preview_that_cannot_be_updated_does_not_hold_back_the_reply(db_session, db_engine):
    """列表卡片只是锦上添花：飞书不让改预览时，回复照常往下写，不算投递失败。"""
    bot, row, generation = await seed(db_session)
    await _long_running(db_session, row, "group")

    class PreviewRefused(FakeAPI):
        async def call(self, method, path, **kwargs):
            result = await super().call(method, path, **kwargs)
            cards = (kwargs.get("json") or {}).get("feed_cards")
            if method == "PUT" and cards and cards[0]["update_fields"] == ["3"]:
                raise FeishuError(230001)
            return result

    factory, api = make_session_factory(db_engine), PreviewRefused()
    transport = _transport(factory, api, bot, generation)
    await _doing(factory, row, "读文件：订单说明")
    await transport.round()
    await _doing(factory, row, "运行命令：跑测试")
    async with factory() as session:
        await streams.update(session, row.task_id, pending_text="查到一半")
        await session.commit()
    await transport.round()
    assert len(_feed_updates(api)) == 2
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert (delivery.failures, delivery.retry_at) == (0, None)
    written = [b["content"] for _, p, b in api.calls if p.endswith("/elements/answer/content")]
    assert written[-1] == "查到一半"


async def test_pin_is_lifted_when_the_same_person_asks_again(db_session, db_engine):
    """私聊做完置顶之后：别人来问不动它，本人再来问就取消，不等 6 小时。"""
    bot, row, generation = await seed(db_session)
    await _long_running(db_session, row, "single")
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = _transport(factory, api, bot, generation)
    await transport.round()
    await finish(factory, row, "做完了")
    await transport.round()

    def pins():
        return [(b["user_ids"], b["time_sensitive"]) for _, p, b in api.calls if p == PIN]

    assert pins() == [(["u1"], True)]

    async def asks(user_id: str, tag: str = "") -> None:
        async with factory() as session:
            task = await tasks.enqueue(session, NewTask(bot_id=bot.id, kind="chat", payload={}))
            await streams.create(
                session,
                task_id=task.id,
                bot_id=bot.id,
                platform="feishu",
                stream_id=f"s-{user_id}{tag}",
                reply_context={
                    "chat_id": f"oc_{user_id}",
                    "message_id": f"om_{user_id}",
                    "chat_type": "single",
                    "requester_user_id": user_id,
                },
                lease_generation=generation,
                running_since=datetime.now(UTC) - timedelta(seconds=1),
            )
            await session.commit()
        await transport.round()

    await asks("u2")
    assert pins() == [(["u1"], True)]
    await asks("u1")
    assert pins() == [(["u1"], True), (["u1"], False)]
    # 已经取消过：接着再问不再重复请求。
    await asks("u1", "again")
    assert len(pins()) == 2
