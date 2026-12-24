"""任务卡片私聊发不出去、因为发卡的员工对他不可见：由调度员补发一次，再不行就记下来并告诉派活的人。"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from coreman.core.bus import outbox
from coreman.core.db.models import (
    Bot,
    InboundEvent,
    OutboxItem,
    Setting,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuError
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import cards, due, reach, service, waiting_digest
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.integration.test_feishu_transport import FakeAPI, seed
from tests.integration.test_work_task_cards import BASE, _click, _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_waiting_digest import TEN, _ask
from tests.integration.worker_helpers import build_ctx, seed_bot

BLIND = "Feishu 230013: Bot has NO availability to this user."


async def _dispatcher(db_session, name: str = "小调") -> Bot:
    bot = Bot(
        bot_key=f"d-{uuid.uuid4().hex[:6]}",
        platform="feishu",
        name=name,
        group_role="dispatcher",
        created_by=(await db_session.scalar(select(User.id).limit(1))),
        model="vllm/test",
        working_dir="/d",
        credentials_enc="unused",
    )
    db_session.add(bot)
    await db_session.flush()
    return bot


async def _asked(db_session, *, dispatcher: bool = True):
    """alice 派给 bob 一件事，卡由通知员工私聊发给 bob。"""
    bot, _, _ = await seed_bot(db_session)
    bot.platform, bot.name = "feishu", "小工"
    lead = await _dispatcher(db_session) if dispatcher else None
    alice, bob = await _person(db_session, "alice"), await _person(db_session, "bob")
    db_session.add(Setting(key=cards.NOTIFIER_SETTING, value=str(bot.id)))
    row = await service.create(
        db_session, alice, title="整理供应商名单", assignee=service.Assignee("human", bob.id)
    )
    await cards.sync(
        db_session, row, before_ask=None, before_status="", actor_id=alice.id, base_url=BASE
    )
    await db_session.commit()
    return bot, lead, alice, bob, row


async def _sends(db_session, user: str) -> list[OutboxItem]:
    return list(
        await db_session.scalars(
            select(OutboxItem)
            .where(OutboxItem.kind == "send", OutboxItem.target["user_id"].astext == f"ou_{user}")
            .order_by(OutboxItem.id)
            .execution_options(populate_existing=True)
        )
    )


async def _fail(db_session, item: OutboxItem, error: str = BLIND) -> None:
    item.status, item.last_error = "failed", error
    await db_session.commit()


async def _events(db_session, row: WorkTask, kind: str = reach.EVENT) -> list[WorkTaskEvent]:
    return list(
        await db_session.scalars(
            select(WorkTaskEvent).where(
                WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == kind
            )
        )
    )


async def _tick(db_session) -> int:
    done = await reach.tick(db_session, utcnow(), BASE)
    await db_session.commit()
    return done


async def test_the_dispatcher_sends_the_same_card_and_the_answer_counts(db_session, db_engine):
    """从网关拒收走到调度员补发、对方在补发的卡上点、那张卡改成结果。"""
    bot, _row, generation = await seed(db_session)
    bot.name = "小工"
    lead = await _dispatcher(db_session)
    alice, bob = await _person(db_session, "alice"), await _person(db_session, "bob")
    db_session.add(Setting(key=cards.NOTIFIER_SETTING, value=str(bot.id)))
    row = await service.create(
        db_session, alice, title="整理供应商名单", assignee=service.Assignee("human", bob.id)
    )
    await cards.sync(
        db_session, row, before_ask=None, before_status="", actor_id=alice.id, base_url=BASE
    )
    await db_session.commit()

    class Blind(FakeAPI):
        async def call(self, method, path, **kwargs):
            if path.startswith("/open-apis/im/v1/messages"):
                raise FeishuError(230013)
            return await super().call(method, path, **kwargs)

    transport = FeishuTransport(
        make_session_factory(db_engine),
        Blind(),
        bot_id=bot.id,
        instance_id="old",
        generation=generation,
    )
    await transport.consume_one()

    assert await _tick(db_session) == 1
    first, again = await _sends(db_session, "bob")
    assert first.status == "failed" and first.bot_id == bot.id
    assert again.bot_id == lead.id and again.status == "pending"
    assert again.payload["card"] == first.payload["card"]
    # 只补一次。
    assert await _tick(db_session) == 0
    assert len(await _sends(db_session, "bob")) == 2
    assert not await _events(db_session, row)

    again.status = "sent"
    again.payload = {**again.payload, "_feishu_message_id": "om_card"}
    await db_session.commit()
    ask_id = row.ask["id"]
    assert await _click(db_session, lead, row, user="bob", level=f"{ask_id}:accept") == "answered"
    closed = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-task:{row.id}:ask:{ask_id}:closed")
    )
    assert closed.bot_id == lead.id and closed.target["message_id"] == "om_card"


async def test_a_click_on_the_resent_card_is_routed_by_the_bot_that_sent_it(db_session, db_engine):
    """回调进的是调度员：出站记录、发卡的员工、问的人都对得上，走到同一个问题。"""
    bot, lead, _, bob, row = await _asked(db_session)
    (first,) = await _sends(db_session, "bob")
    await _fail(db_session, first)
    await _tick(db_session)
    again = (await _sends(db_session, "bob"))[-1]
    again.status = "sent"
    again.payload = {**again.payload, "_feishu_message_id": "om_card"}
    inbound = InboundEvent(
        bot_id=lead.id,
        platform="feishu",
        platform_msg_id="action:accept",
        kind="card_action",
        chat_type="group",
        chat_id="oc_dm_bob",
        sender_platform_user_id="ou_bob",
        payload={},
        reply_context={"chat_id": "oc_dm_bob", "message_id": "om_card"},
    )
    db_session.add(inbound)
    await db_session.flush()
    task = Task(
        bot_id=lead.id,
        kind="card_action",
        status="running",
        inbound_event_id=inbound.id,
        dedupe_key="click",
        payload={
            "card_action": {
                "task_id": cards.card_task_id(row),
                "event_key": cards.EVENT_KEY,
                "level": f"{row.ask['id']}:accept",
                "selected": {},
            }
        },
    )
    db_session.add(task)
    await db_session.commit()
    await CardActionHandler().run(build_ctx(db_engine, task))
    fresh = await db_session.get(WorkTask, row.id, populate_existing=True)
    assert fresh.status == "in_progress" and fresh.assignee_user_id == bob.id


async def test_nobody_can_reach_him_so_the_requester_is_told_once(db_session):
    bot, lead, alice, bob, row = await _asked(db_session)
    (first,) = await _sends(db_session, "bob")
    await _fail(db_session, first)
    await _tick(db_session)
    await _fail(db_session, (await _sends(db_session, "bob"))[-1])
    assert await _tick(db_session) == 1

    (event,) = await _events(db_session, row)
    assert event.human_text.startswith("bob没收到这张卡：")
    assert "小工" in event.human_text and "小调" in event.human_text
    assert "可用范围" in event.human_text and "230013" not in event.human_text
    (told,) = await _sends(db_session, "alice")
    assert "bob没收到这张卡" in str(told.payload["card"])
    assert reach.MARK not in told.payload

    # 同一件事同一个人：截止提醒也发不到，不再说第二遍，也不再补发。
    row.due_at = utcnow() + timedelta(hours=1)
    await db_session.flush()
    await due._remind(db_session, row, "明天到期", "due_soon", BASE, utcnow())
    await db_session.commit()
    await _fail(db_session, (await _sends(db_session, "bob"))[-1])
    assert await _tick(db_session) == 1
    assert len(await _events(db_session, row)) == 1
    assert len(await _sends(db_session, "alice")) == 1


async def test_without_a_dispatcher_it_is_told_right_away(db_session):
    _, _, _, _, row = await _asked(db_session, dispatcher=False)
    (first,) = await _sends(db_session, "bob")
    await _fail(db_session, first)
    await _tick(db_session)
    assert len(await _sends(db_session, "bob")) == 1
    assert len(await _events(db_session, row)) == 1 and await _sends(db_session, "alice")


async def test_other_failures_and_old_cards_are_left_alone(db_session):
    """网络、限流用完了重试次数的，和升级之前发出去的（没有记号的），都不走补发。"""
    _, _, _, _, row = await _asked(db_session)
    (first,) = await _sends(db_session, "bob")
    await _fail(db_session, first, "Feishu 11232: rate limited")
    assert await _tick(db_session) == 0
    first.payload = {k: v for k, v in first.payload.items() if k != reach.MARK}
    await _fail(db_session, first)
    assert await _tick(db_session) == 0
    assert len(await _sends(db_session, "bob")) == 1 and not await _events(db_session, row)


async def test_an_answered_question_is_not_sent_again(db_session):
    _, _, _, bob, row = await _asked(db_session)
    (first,) = await _sends(db_session, "bob")
    await _fail(db_session, first)
    await service.answer(db_session, row, bob, ask_id=row.ask["id"], option="accept")
    await db_session.commit()
    await _tick(db_session)
    assert len(await _sends(db_session, "bob")) == 1 and not await _events(db_session, row)


async def test_later_cards_start_with_the_bot_that_reaches_him(db_session):
    bot, lead, alice, bob, row = await _asked(db_session)
    assert (await cards.sender(db_session, row, to=bob.id)).id == bot.id
    (first,) = await _sends(db_session, "bob")
    await _fail(db_session, first)
    assert (await cards.sender(db_session, row, to=bob.id)).id == lead.id
    # 只影响给他发的：给别人发照旧。
    assert (await cards.sender(db_session, row, to=alice.id)).id == bot.id
    # 后来又发成了（管理员把他加进了可用范围）：用回原来的。
    await outbox.add(
        db_session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key="later",
        target={"user_id": "ou_bob"},
        payload={"text": "在吗"},
    )
    (await _sends(db_session, "bob"))[-1].status = "sent"
    await db_session.commit()
    assert (await cards.sender(db_session, row, to=bob.id)).id == bot.id
    # 谁都发不到：还是交给原来那个，由补发那一步去说清楚。
    await _fail(db_session, (await _sends(db_session, "bob"))[-1])
    await outbox.add(
        db_session,
        bot_id=lead.id,
        platform="feishu",
        kind="send",
        dedupe_key="lead",
        target={"user_id": "ou_bob"},
        payload={"text": "在吗"},
    )
    await _fail(db_session, (await _sends(db_session, "bob"))[-1])
    assert (await cards.sender(db_session, row, to=bob.id)).id == bot.id


async def test_the_ai_that_asked_is_woken_with_the_reason(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """AI 派给他的事：告诉在等结果的上级 AI，不去打扰提出人。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    question = await _ask(db_session, row, lead, turn, carol)
    # 这件事不在群里：问题私聊发给他。
    row.chat_id = None
    row.status, row.waiting_on = "waiting", {"kind": "task", "codes": [question.code]}
    await cards.sync(
        db_session, question, before_ask=None, before_status="", actor_id=None, base_url=BASE
    )
    await db_session.commit()
    (sent,) = await _sends(db_session, "carol")
    await _fail(db_session, sent)
    before = set(await db_session.scalars(select(Task.id)))
    await _tick(db_session)
    assert len(await _events(db_session, question)) == 1
    (woken,) = [
        t for t in await db_session.scalars(select(Task)) if t.id not in before and t.kind == "chat"
    ]
    assert woken.bot_id == row.assignee_bot_id and woken.payload["work_task_id"] == row.id
    note = woken.payload["work_note"]
    assert "carol没收到这张卡" in note and question.code in note and "退货口径按哪个" in note


async def test_the_morning_digest_falls_back_too(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    question = await _ask(db_session, row, lead, turn, carol)
    other = await _dispatcher(db_session, "小通")
    db_session.add(Setting(key=cards.NOTIFIER_SETTING, value=str(other.id)))
    await waiting_digest.tick(db_session, TEN, BASE)
    await db_session.commit()
    (item,) = await _sends(db_session, "carol")
    await _fail(db_session, item)
    await _tick(db_session)
    again = (await _sends(db_session, "carol"))[-1]
    assert again.bot_id == other.id and "等你处理" in json.dumps(
        again.payload["card"], ensure_ascii=False
    )
    await _fail(db_session, again)
    await _tick(db_session)
    assert len(await _events(db_session, question)) == 1
