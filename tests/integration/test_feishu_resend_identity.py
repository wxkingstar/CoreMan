"""飞书发消息超时重试：消息其实已经送到时，重试必须让飞书认出是同一条，不能再多一条。"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from coreman.core.bus import leases, outbox
from coreman.core.chat import bot_collaboration
from coreman.core.db.models import BotCollaboration, FeishuDelivery, OutboxItem
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuError
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from tests.integration import test_bot_collaboration as peers
from tests.integration.test_feishu_transport import FakeAPI, seed

pytestmark = pytest.mark.usefixtures("runtime_settings")

GROUP = {"chat_id": "oc1"}
QUOTE = {"chat_id": "oc1", "message_id": "om_q"}
CARD = {"title": "请选择", "task_id": "x"}
TIMEOUT = -1  # FeishuClient 把请求超时、断线都报成 -1


@pytest.fixture(autouse=True)
def _no_call_spacing(monkeypatch):
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)


class LostReply(FakeAPI):
    """第 `lose` 次发消息已经送达，只是回应在路上丢了。

    `messages` 与飞书一样按 uuid 归并，它的条数就是用户看到几条消息；`refuse` 里的消息类型
    直接拒收（不会出现在会话里）。
    """

    def __init__(self, *, lose=1, refuse=None):
        super().__init__()
        self.lose, self.refuse = lose, refuse or {}
        self.sent = []

    async def call(self, method, path, **kwargs):
        body = kwargs.get("json") or {}
        sending = method == "POST" and (
            path == "/open-apis/im/v1/messages" or path.endswith("/reply")
        )
        if sending and body["msg_type"] in self.refuse:
            raise FeishuError(self.refuse[body["msg_type"]])
        result = await super().call(method, path, **kwargs)
        if sending:
            self.sent.append(body["uuid"])
            if len(self.sent) == self.lose:
                raise FeishuError(TIMEOUT, "transport or response failure")
        return result


def _transport(factory, api, bot, generation, instance="old"):
    return FeishuTransport(factory, api, bot_id=bot.id, instance_id=instance, generation=generation)


async def _successor(factory, api, bot, generation):
    """发送途中换了网关：重试由新实例、新一代租约来做，防重复不能靠旧进程的内存或身份。"""
    async with factory() as session:
        await leases.release(session, bot_id=bot.id, instance_id="old", generation=generation)
        lease = await leases.acquire(session, bot_id=bot.id, platform="feishu", instance_id="new")
        await session.commit()
        return _transport(factory, api, bot, lease.generation, "new")


async def _queue(factory, bot, items):
    async with factory() as session:
        for key, target, payload in items:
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


async def _due(factory):
    """退避到点。"""
    async with factory() as session:
        await session.execute(
            update(OutboxItem).values(not_before=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()


async def _item(factory):
    async with factory() as session:
        return await session.scalar(select(OutboxItem))


SENDS = {
    "markdown": (GROUP, {"markdown": "今日汇总"}, {}, 1),
    "plain_text": (GROUP, {"markdown": "今日汇总", "_plain": True}, {}, 1),
    "card": (GROUP, {"card": CARD}, {}, 1),
    "refused_card_as_text": (
        GROUP,
        {"card": CARD, "_fallback_markdown": "请回复编号选择"},
        {"interactive": 230099},
        1,
    ),
    "refused_markdown_card_as_text": (GROUP, {"markdown": "今日汇总"}, {"interactive": 230099}, 1),
    "short_reply": (QUOTE, {"text": "我看一下。", "_reply": True}, {}, 1),
    "reply_card": (QUOTE, {"card": CARD, "_reply": True}, {}, 1),
    "direct_card": ({"user_id": "human"}, {"card": CARD}, {}, 1),
    "unreachable_direct_card": (
        {"user_id": "human"},
        {"card": CARD, "_dm_fallback": {"chat_id": "oc1", "user_id": "human", "text": "请私聊"}},
        {"interactive": 230013},
        1,
    ),
    "ask_a_colleague": (QUOTE, {"markdown": "请确认", "_mention_user_id": "human"}, {}, 1),
    "mention_readers": (GROUP, {"markdown": "请查看", "_mention_open_ids": ["ou_1"]}, {}, 1),
    "file": (QUOTE, {"_file": {"file_key": "file_v3_a", "name": "a.csv"}}, {}, 1),
    "video": (
        QUOTE,
        {"_file": {"file_key": "file_v3_v", "name": "demo.mp4", "media": "video"}},
        {},
        1,
    ),
    "session_reset_in_group": (
        QUOTE,
        {"_new_session": {"single": False, "label": "新会话", "hint": ""}},
        {},
        1,
    ),
    "session_reset_as_text": (
        GROUP,
        {"_new_session": {"single": True, "label": "新会话"}, "text": "会话已重置"},
        {"system": 230099},
        1,
    ),
    # 分成几条的：第一条已经确认、第二条没等到回应，重试时两条都不能多。
    "long_markdown": (GROUP, {"markdown": "甲" * 12_000}, {}, 2),
    "long_plain_text": (GROUP, {"markdown": "甲" * 12_000, "_plain": True}, {}, 2),
}


@pytest.mark.parametrize("name", SENDS)
async def test_a_delivered_message_is_not_repeated_after_a_timeout(db_session, db_engine, name):
    target, payload, refuse, lose = SENDS[name]
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), LostReply(lose=lose, refuse=refuse)
    await _queue(factory, bot, [("notice:1", target, payload)])

    assert await _transport(factory, api, bot, generation).consume_one()
    item = await _item(factory)
    assert (item.status, item.attempts) == ("pending", 1)
    assert len(api.sent) == lose == len(api.messages)

    await _due(factory)
    assert await (await _successor(factory, api, bot, generation)).consume_one()
    assert (await _item(factory)).status == "sent"
    assert api.sent[lose : 2 * lose] == api.sent[:lose]
    # 分段的后面几段是重试时第一次发，其余的一条都不多。
    assert len(api.messages) == len(set(api.sent)) == len(api.sent) - lose


async def test_an_ask_to_another_bot_is_not_repeated_after_a_timeout(db_session, db_engine):
    a, _b, _actor, route, _task, row = await peers.setup(db_session)
    await bot_collaboration.send_message(db_session, row, route)
    await db_session.commit()
    factory, api = make_session_factory(db_engine), LostReply()

    async def leased():
        return None

    def transport():
        return FeishuTransport(
            factory, api, bot_id=a.id, instance_id="old", generation=1, lease_fence=leased
        )

    assert await transport().consume_one()
    assert (await _item(factory)).status == "pending"
    await _due(factory)
    assert await transport().consume_one()
    assert len(api.sent) == 2 and len(api.messages) == 1
    # 求助账本认的就是会话里那一条，对方的回复才对得上。
    async with factory() as session:
        ledger = await session.get(BotCollaboration, row.id)
        item = await session.get(OutboxItem, ledger.request_outbox_id)
        assert item.status == "sent"
        assert item.payload["_feishu_message_id"] == list(api.messages.values())[0]


async def test_the_streaming_card_is_not_repeated_after_a_timeout(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), LostReply()

    await _transport(factory, api, bot, generation).round()
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert delivery.message_id is None and delivery.failures == 1
        delivery.retry_at = None  # 退避到点
        await session.commit()

    await (await _successor(factory, api, bot, generation)).round()
    assert len(api.sent) == 2 and len(api.messages) == 1
    assert [p for _, p, _ in api.calls].count("/open-apis/cardkit/v1/cards") == 1
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert delivery.message_id == list(api.messages.values())[0]


async def test_two_notices_with_the_same_text_are_two_messages(db_session, db_engine):
    """防重复按条目认，不按内容认：两条一样的提醒都要送到。"""
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    same = {"text": "到点了", "_reply": True}
    await _queue(factory, bot, [("remind:1", QUOTE, same), ("remind:2", QUOTE, same)])
    transport = _transport(factory, api, bot, generation)
    assert await transport.consume_one() and await transport.consume_one()
    assert len(api.messages) == 2
