"""平台自己回的话、自己发的提醒：问进度直接回、太长的消息当场作罢、提醒引用不了时改成直接发。"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import outbox
from coreman.core.db.models import Bot, OutboxItem, Task
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.core.platforms.feishu import FeishuError
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from tests.integration.test_busy_merge import _claim
from tests.integration.test_feishu_transport import (
    FakeAPI,
    _long_done_item,
    _no_call_spacing,
    _reply_card,
    seed,
)
from tests.integration.worker_helpers import seed_bot

# 沿用的夹具：替身接口不限频，不用等调用间隔。
__all__ = ["_no_call_spacing"]

pytestmark = pytest.mark.usefixtures("runtime_settings")

MESSAGES = "/open-apis/im/v1/messages"


# ---- 正在做时问「到哪了」 --------------------------------------------------------------------


async def say(
    session: AsyncSession, bot: Bot, *parts: dict[str, Any], quote: str | None = None
) -> tuple[Task | None, str]:
    """群里 @ 它说一句；`quote` 是引用的那条消息。返回建出来的任务和这条消息的编号。"""
    mid = f"om_{uuid.uuid4().hex}"
    context = {"chat_id": "oc_group", "chat_type": "group", "message_id": mid}
    message = InboundMessage(
        platform="feishu",
        bot_id=bot.id,
        kind="message",
        chat_type="group",
        chat_id="oc_group",
        sender={"platform_user_id": "alice"},
        message_id=mid,
        parts=list(parts),
        reply_context={**context, "parent_id": quote},
    )
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    task = await enqueue_inbound(session, snapshot, message, lease_generation=1)
    await session.commit()
    return task, mid


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


async def working(session: AsyncSession) -> Bot:
    """员工正在做 alice 交代的事。"""
    bot, _, _ = await seed_bot(session)
    bot.platform = "feishu"
    await session.commit()
    task, _ = await say(session, bot, text("查一下订单"))
    claimed = await _claim(session)
    assert task is not None and claimed is not None and claimed.id == task.id
    return bot


async def progress(session: AsyncSession) -> list[OutboxItem]:
    query = select(OutboxItem).where(OutboxItem.dedupe_key.like("%:progress"))
    return list(await session.scalars(query))


async def test_the_progress_answer_quotes_the_question(db_session: AsyncSession) -> None:
    bot = await working(db_session)
    task, asked = await say(db_session, bot, text("到哪了？"))
    assert task is None
    [answer] = await progress(db_session)
    assert msg("progress_asked_tail") in answer.payload["text"]
    # 群里同时有好几个人说话，引用原话才看得出在回谁。
    assert answer.target == {"chat_id": "oc_group", "message_id": asked}
    assert answer.payload["_reply"] is True


@pytest.mark.parametrize("kind", ["image", "video"])
async def test_asking_with_an_attachment_still_reaches_the_ai(
    db_session: AsyncSession, kind: str
) -> None:
    bot = await working(db_session)
    attachment = {
        "type": kind,
        "ref": {"message_id": "om_shot", "file_key": "key_1", "type": kind},
    }
    task, _ = await say(db_session, bot, text("到哪了？"), attachment)
    assert await progress(db_session) == []
    assert task is not None
    parts = task.payload["message"]["parts"]
    assert [p["type"] for p in parts] == ["text", kind]
    assert parts[1]["ref"]["file_key"] == "key_1"


async def test_asking_about_a_quoted_message_still_reaches_the_ai(db_session: AsyncSession) -> None:
    """引用同事的话问「到哪了」，问的是那条消息里的事，不是手上这一轮。"""
    bot = await working(db_session)
    task, _ = await say(db_session, bot, text("到哪了？"), quote="om_from_bob")
    assert await progress(db_session) == []
    assert task is not None
    assert task.payload["message"]["reply_context"]["parent_id"] == "om_from_bob"


# ---- 飞书拒收的消息 --------------------------------------------------------------------------


class StrictFeishu(FakeAPI):
    """像飞书一样不收超过 30 KB 的消息，也不让引用已经撤回的消息。"""

    recalled = ""

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = kwargs.get("json") or {}
        if self.recalled and path == f"{MESSAGES}/{self.recalled}/reply":
            self.calls.append((method, path, body))
            raise FeishuError(230011)
        if path == MESSAGES and len(body["content"].encode()) > 30_000:
            self.calls.append((method, path, body))
            raise FeishuError(230025)
        return await super().call(method, path, **kwargs)  # type: ignore[no-any-return]

    def sent(self) -> list[tuple[str, dict[str, Any]]]:
        return [(p, b) for m, p, b in self.calls if m == "POST" and p.startswith(MESSAGES)]


async def test_a_message_too_long_for_feishu_is_dropped_without_holding_up_the_rest(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), StrictFeishu()
    # 同一轮对话的消息按先后发：前面那条没有结论，后面的就得等。
    first, after = f"{row.task_id}:send:0", f"{row.task_id}:send:1"
    # 上限按字节算：这段中文只有一万一千字，写成 UTF-8 是三万多字节；九千字的没超，照常发。
    for key, body in ((first, "长" * 11_000), (after, "下一条" * 3_000)):
        await outbox.add(
            db_session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key=key,
            target={"chat_id": "oc_group"},
            payload={"markdown": body, "_mention_user_id": "alice"},
        )
    await db_session.commit()
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )

    while await transport.consume_one():
        pass

    async with factory() as session:
        rows = (await session.scalars(select(OutboxItem).order_by(OutboxItem.id))).all()
        assert [(r.dedupe_key, r.status, r.attempts) for r in rows] == [
            (first, "failed", 1),
            (after, "sent", 0),
        ]
        assert "too large" in (rows[0].last_error or "")
    # 超长的那条没有去打飞书，排在后面的马上就发出去了。
    [(_, sent)] = api.sent()
    assert "下一条" in sent["content"]


async def test_done_message_is_sent_on_its_own_when_the_reply_card_was_recalled(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """提醒本来引用这一轮的回复卡片；卡片被撤回、引用不了时直接发，不能当成已经提醒过。"""
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), StrictFeishu()
    api.recalled = "om_r9"
    await _reply_card(factory, bot, row.task_id, "om_r9")
    await _long_done_item(factory, bot, group=False, task_id=row.task_id)
    transport = FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation
    )

    while await transport.consume_one():
        pass

    (quoted, first), (plain, second) = api.sent()
    assert (quoted, plain) == (f"{MESSAGES}/om_r9/reply", MESSAGES)
    assert second["receive_id"] == "oc_g1"
    for body in (first, second):
        assert "133 秒" in json.dumps(json.loads(body["content"]), ensure_ascii=False)
    async with factory() as session:
        item = (await session.scalars(select(OutboxItem))).one()
        assert (item.status, item.attempts) == ("sent", 0)
