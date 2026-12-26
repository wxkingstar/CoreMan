"""卡片编译器自身出错时，对话回复和主动消息第一次发送就能把全文送到，不靠反复重试。"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

import coreman.core.feishu_cards.compile as compile_module
from coreman.core.bus import outbox
from coreman.core.db.models import FeishuDelivery, OutboxItem, TaskStream
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from tests.integration.test_feishu_transport import (
    RICH_ANSWER,
    FakeAPI,
    card_puts,
    finish,
    seed,
    tags_of,
)

pytestmark = pytest.mark.usefixtures("runtime_settings")

ANSWER = f"{RICH_ANSWER}\n\n正文最后一句。"


@pytest.fixture(autouse=True)
def _broken_compiler(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args, **_kwargs):
        raise RuntimeError("compiler bug")

    monkeypatch.setattr(compile_module, "_compile", broken)
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)


def assert_whole_answer(card) -> None:
    body = json.dumps(card["body"], ensure_ascii=False)
    # 图表画不成了，但图里的数和前后的话都要在。
    assert "chart" not in tags_of(card) and "```card" not in body
    assert all(word in body for word in ("GMV 比上周", "近 3 天", "正文最后一句。"))


async def test_chat_reply_is_delivered_on_the_first_try(db_session, db_engine):
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.round()
    await finish(factory, row, ANSWER)
    await transport.round()
    [final] = card_puts(api)
    assert_whole_answer(final)
    async with factory() as session:
        assert (await session.get(TaskStream, row.task_id)).finish_pushed_at is not None
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert (delivery.failures, delivery.fallback) == (0, False)


async def test_proactive_message_is_delivered_on_the_first_try(db_session, db_engine):
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    async with factory() as session:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="cron:1",
            target={"chat_id": "oc1"},
            payload={"markdown": ANSWER},
        )
        await session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.consume_one()
    [sent] = [b for _, path, b in api.calls if path == "/open-apis/im/v1/messages"]
    assert sent["msg_type"] == "interactive"
    assert_whole_answer(json.loads(sent["content"]))
    async with factory() as session:
        item = await session.scalar(select(OutboxItem).where(OutboxItem.dedupe_key == "cron:1"))
        assert (item.status, item.last_error) == ("sent", None)
