"""排队的消息合成一轮处理；等太久的先发卡片确认。"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, tasks
from coreman.core.chat import busy_choice
from coreman.core.db.models import Bot, InboundEvent, OutboxItem, Task
from coreman.core.feishu_docs import resume
from coreman.core.i18n.messages import msg
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import run
from tests.integration.worker_helpers import build_ctx, seed_bot


async def _say(
    session: AsyncSession,
    bot: Bot,
    text: str | None = "",
    *,
    user: str = "zs",
    chat: str = "group",
    parts: list[dict] | None = None,
) -> Task:
    task = await _ask(session, bot, text, user=user, chat=chat, parts=parts)
    assert task is not None
    return task


async def _ask(
    session: AsyncSession,
    bot: Bot,
    text: str | None = "",
    *,
    user: str = "zs",
    chat: str = "group",
    parts: list[dict] | None = None,
) -> Task | None:
    mid = f"m-{uuid.uuid4()}"
    message = InboundMessage(
        platform=bot.platform,
        bot_id=bot.id,
        kind="message",
        chat_type="group",
        chat_id=chat,
        sender={"platform_user_id": user},
        message_id=mid,
        parts=parts or [{"type": "text", "text": text}],
        reply_context={"chat_id": chat, "chat_type": "group", "message_id": mid},
    )
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    task = await enqueue_inbound(session, snapshot, message, lease_generation=1)
    await session.commit()
    return task


async def _click(
    engine: AsyncEngine,
    session: AsyncSession,
    bot: Bot,
    target: Task,
    key: str,
    *,
    message_id: str = "",
) -> None:
    message = InboundMessage(
        platform=bot.platform,
        bot_id=bot.id,
        kind="card_action",
        chat_type="group",
        chat_id="group",
        sender={"platform_user_id": "zs"},
        message_id=f"a-{uuid.uuid4()}",
        card_action={
            "task_id": busy_choice.card_task_id(target.id),
            "card_type": "button_interaction",
            "event_key": key,
        },
        reply_context={
            "chat_id": "group",
            "chat_type": "group",
            "req_id": "r1",
            **({"message_id": message_id} if message_id else {}),
        },
    )
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    assert await enqueue_inbound(session, snapshot, message, lease_generation=1)
    await session.commit()
    claimed = await _claim(session, "fast")
    assert claimed
    await CardActionHandler().run(build_ctx(engine, claimed))


async def _claim(session: AsyncSession, lane: str = "normal") -> Task | None:
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    claimed = await tasks.claim(session, lane=lane, instance_id="worker-test")
    await session.commit()
    return claimed


async def _done(session: AsyncSession, task: Task) -> None:
    await tasks.finish(session, task.id, status="succeeded")
    await session.commit()


async def _age(session: AsyncSession, task: Task, minutes: int) -> None:
    await session.execute(
        update(InboundEvent)
        .where(InboundEvent.id == task.inbound_event_id)
        .values(received_at=datetime.now(UTC) - timedelta(minutes=minutes))
    )
    await session.commit()


async def _row(session: AsyncSession, task: Task) -> Task:
    row = await session.get(Task, task.id, populate_existing=True)
    assert row is not None
    return row


def _sent(relay: FakeRelay) -> str:
    return json.dumps(relay.requests[-1], ensure_ascii=False)


async def test_queued_messages_become_one_turn(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "先做这个")
    second = await _say(db_session, bot, "现在什么进展")
    third = await _say(db_session, bot, "现在什么进展")
    fourth = await _say(db_session, bot, "推荐码也删除")
    await _done(db_session, first)

    claimed = await _claim(db_session)
    assert claimed and claimed.id == second.id
    relay = FakeRelay("normal")
    await run(db_engine, claimed, relay)

    assert len(relay.requests) == 1
    sent = _sent(relay)
    assert "现在什么进展" in sent and "推荐码也删除" in sent and "以最新的为准" in sent
    for merged in (third, fourth):
        row = await _row(db_session, merged)
        assert (row.status, row.error_code) == ("cancelled", "merged")
        assert row.result == {"merged_into": second.id}
    assert (await _row(db_session, second)).status == "succeeded"
    assert await _claim(db_session) is None


async def test_a_single_queued_message_is_left_as_it_was(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "先做这个")
    await _say(db_session, bot, "接着做那个")
    await _done(db_session, first)
    relay = FakeRelay("normal")
    claimed = await _claim(db_session)
    assert claimed
    await run(db_engine, claimed, relay)
    assert "以最新的为准" not in _sent(relay)


async def test_someone_elses_message_is_not_run_with_this_persons_identity(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "先做这个")
    second = await _say(db_session, bot, "第二条")
    other = await _say(db_session, bot, "别人的话", user="ls")
    after = await _say(db_session, bot, "第三条")
    await _done(db_session, first)
    relay = FakeRelay("normal")
    claimed = await _claim(db_session)
    assert claimed and claimed.id == second.id
    await run(db_engine, claimed, relay)
    assert "别人的话" not in _sent(relay) and "第三条" not in _sent(relay)
    assert (await _row(db_session, other)).status == "queued"
    assert (await _row(db_session, after)).status == "queued"


async def test_an_attachment_stays_for_its_own_turn(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "先做这个")
    await _say(db_session, bot, "第二条")
    image = await _say(db_session, bot, parts=[{"type": "image", "ref": {"url": "x"}}])
    await _done(db_session, first)
    claimed = await _claim(db_session)
    assert claimed
    await run(db_engine, claimed, FakeRelay("normal"))
    assert (await _row(db_session, image)).status == "queued"


async def _held(
    engine: AsyncEngine, session: AsyncSession, bot: Bot
) -> tuple[Task, Task, FakeRelay]:
    first = await _say(session, bot, "先做这个")
    second = await _say(session, bot, "现在什么进展")
    third = await _say(session, bot, "推荐码也删除")
    await _age(session, second, 25)
    await _done(session, first)
    relay = FakeRelay("normal")
    claimed = await _claim(session)
    assert claimed and claimed.id == second.id
    await run(engine, claimed, relay)
    return second, third, relay


async def test_a_stale_batch_asks_first_and_does_not_start(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    head, third, relay = await _held(db_engine, db_session, bot)

    assert relay.requests == []
    row = await _row(db_session, head)
    assert row.status == "queued" and row.payload["stale_hold"] is True
    assert row.run_after > datetime.now(UTC) + timedelta(hours=1)
    assert (await _row(db_session, third)).error_code == "merged"
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"task:{head.id}:stale_hold:%"))
    )
    assert card is not None
    text = json.dumps(card.payload["card"], ensure_ascii=False)
    assert "现在什么进展" in text and "推荐码也删除" in text
    assert await _claim(db_session) is None


async def test_resume_runs_the_whole_batch_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    head, _third, relay = await _held(db_engine, db_session, bot)
    await _click(db_engine, db_session, bot, head, busy_choice.RESUME)

    claimed = await _claim(db_session)
    assert claimed and claimed.id == head.id
    await run(db_engine, claimed, relay)
    assert len(relay.requests) == 1
    sent = _sent(relay)
    assert "25 分钟前" in sent and "推荐码也删除" in sent
    assert (await _row(db_session, head)).status == "succeeded"


async def test_drop_cancels_without_running(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    head, _third, relay = await _held(db_engine, db_session, bot)
    await _click(db_engine, db_session, bot, head, busy_choice.DROP)
    row = await _row(db_session, head)
    assert (row.status, row.error_code) == ("cancelled", "user_dropped")
    assert await _claim(db_session) is None
    assert relay.requests == []


async def test_a_new_message_counts_as_the_answer(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    head, _third, relay = await _held(db_engine, db_session, bot)
    newest = await _say(db_session, bot, "改成只删飞书导入")

    claimed = await _claim(db_session)
    assert claimed and claimed.id == head.id
    await run(db_engine, claimed, relay)
    assert "改成只删飞书导入" in _sent(relay) and "推荐码也删除" in _sent(relay)
    assert (await _row(db_session, newest)).error_code == "merged"


async def test_unanswered_hold_expires(db_engine: AsyncEngine, db_session: AsyncSession) -> None:
    bot, _r, _c = await seed_bot(db_session)
    head, _third, relay = await _held(db_engine, db_session, bot)
    await db_session.execute(
        update(Task).where(Task.id == head.id).values(run_after=datetime.now(UTC))
    )
    await db_session.commit()
    claimed = await _claim(db_session)
    assert claimed and claimed.id == head.id
    await run(db_engine, claimed, relay)
    row = await _row(db_session, head)
    assert (row.status, row.error_code) == ("cancelled", "stale_expired")
    assert relay.requests == []


async def _expire(
    engine: AsyncEngine, session: AsyncSession, head: Task, relay: FakeRelay, *, times: int = 1
) -> list[OutboxItem]:
    """等确认的那条到期又被认领，收尾跑 `times` 遍；返回收尾新排的出站项。"""
    before = await session.scalar(select(func.max(OutboxItem.id))) or 0
    await session.execute(
        update(Task).where(Task.id == head.id).values(run_after=datetime.now(UTC))
    )
    await session.commit()
    claimed = await _claim(session)
    assert claimed and claimed.id == head.id
    for _ in range(times):
        await run(engine, claimed, relay)
    row = await _row(session, head)
    assert (row.status, row.error_code) == ("cancelled", "stale_expired")
    return list(
        await session.scalars(
            select(OutboxItem).where(OutboxItem.id > before).order_by(OutboxItem.id)
        )
    )


async def test_an_expired_hold_tells_the_sender_in_the_chat(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """到期作废不能悄悄取消：往原会话回一句已经取消、还要的话重新发。"""
    bot, _r, _c = await seed_bot(db_session)
    head, _third, relay = await _held(db_engine, db_session, bot)

    added = await _expire(db_engine, db_session, head, relay)

    # 企微的卡只能在点击的回调里改：到期时只发这一句，不排改卡。
    assert [(i.kind, i.dedupe_key, i.target, i.payload) for i in added] == [
        (
            "send",
            f"{head.id}:send:stale_expired",
            {"chat_id": "group"},
            {"markdown": msg("busy_stale_expired")},
        )
    ]


async def test_an_expired_hold_on_feishu_quotes_the_message_and_closes_its_cards(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """飞书上引用原消息回这一句；问过这条消息的卡换成「已经取消」，不留能点的按钮。"""
    bot, _r, _c = await seed_bot(db_session)
    bot.platform = "feishu"
    await db_session.commit()
    head, _third, relay = await _held(db_engine, db_session, bot)
    # 飞书只能改已经发出去的卡：模拟网关发送成功，回填平台消息 id。
    cards = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.kind == "send").order_by(OutboxItem.id)
        )
    )
    # 两张都指着这条消息：刚排队时的「上一条还在处理」和等太久之后的「还要处理吗」。
    assert [c.dedupe_key for c in cards] == [
        f"inbound:{head.inbound_event_id}:busy",
        f"task:{head.id}:stale_hold:1",
    ]
    for card, mid in zip(cards, ("om-offer", "om-stale"), strict=True):
        card.status = "sent"
        card.payload = {**card.payload, "_feishu_message_id": mid}
    await db_session.commit()

    notice, *closed = await _expire(db_engine, db_session, head, relay)

    asked = head.payload["message"]["message_id"]
    assert (notice.kind, notice.target) == ("send", {"chat_id": "group", "message_id": asked})
    assert notice.payload == {"text": msg("busy_stale_expired"), "_reply": True}
    card_id = busy_choice.card_task_id(head.id)
    assert [(i.kind, i.target) for i in closed] == [
        ("card_update", {"message_id": mid, "chat_id": "group", "task_id": card_id})
        for mid in ("om-offer", "om-stale")
    ]
    # 和到期之后再去点这张卡换上的是同一张。
    gone = busy_choice.result_card(
        "feishu", card_id, title=msg("busy_gone_title"), desc=msg("busy_gone_desc")
    )
    assert [i.payload for i in closed] == [{"card": gone}, {"card": gone}]


async def test_an_expired_hold_is_told_only_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """同一条的到期收尾重复执行，告知和改卡都不发第二遍。"""
    bot, _r, _c = await seed_bot(db_session)
    bot.platform = "feishu"
    await db_session.commit()
    head, _third, relay = await _held(db_engine, db_session, bot)
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"task:{head.id}:stale_hold:%"))
    )
    card.status = "sent"
    card.payload = {**card.payload, "_feishu_message_id": "om-stale"}
    await db_session.commit()

    added = await _expire(db_engine, db_session, head, relay, times=2)

    assert [i.kind for i in added] == ["send", "card_update"]


async def test_an_expired_platform_turn_stays_silent(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """平台安排的一轮（载荷带 origin）没有人在等这一句。"""
    bot, _r, _c = await seed_bot(db_session)
    head, _third, relay = await _held(db_engine, db_session, bot)
    row = await _row(db_session, head)
    row.payload = {**row.payload, "origin": "observe"}
    await db_session.commit()

    assert await _expire(db_engine, db_session, head, relay) == []


async def test_a_hold_does_not_block_other_people(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    await _held(db_engine, db_session, bot)
    other = await _say(db_session, bot, "别人的新问题", user="ls")
    claimed = await _claim(db_session)
    assert claimed and claimed.id == other.id


async def test_choosing_to_wait_skips_the_question(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "先做这个")
    second = await _say(db_session, bot, "接着做第二批")
    await _click(db_engine, db_session, bot, second, busy_choice.WAIT)
    await _age(db_session, second, 25)
    await _done(db_session, first)
    relay = FakeRelay("normal")
    claimed = await _claim(db_session)
    assert claimed and claimed.id == second.id
    await run(db_engine, claimed, relay)
    assert len(relay.requests) == 1


def test_progress_says_how_long_it_has_been_quiet() -> None:
    text = busy_choice.progress_text(
        status="running",
        seconds=2460,
        thinking_md="🔧 a",
        reply_text="",
        quiet_seconds=1800,
    )
    assert "30 分 0 秒" in text and "没有新动作" in text


async def test_a_resume_task_is_not_merged_into_an_earlier_head(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    relay = FakeRelay()
    head = await _say(db_session, bot, "第一条")
    resumed = await _say(db_session, bot, "原来那条")
    resumed.payload = {**resumed.payload, resume.PAYLOAD_KEY: "wait-1", "serialize_session": True}
    await db_session.commit()
    claimed = await _claim(db_session)
    assert claimed and claimed.id == head.id
    await run(db_engine, claimed, relay)
    row = await _row(db_session, resumed)
    assert row.status == "queued" and row.error_code is None
    assert row.payload[resume.PAYLOAD_KEY] == "wait-1"
    assert "原来那条" not in _sent(relay)


async def test_a_resume_task_does_not_gather_later_messages(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    relay = FakeRelay()
    head = await _say(db_session, bot, "原来那条")
    head.payload = {**head.payload, resume.CONFIRM_RESULT_KEY: "已确认"}
    await db_session.commit()
    later = await _say(db_session, bot, "后来一条")
    claimed = await _claim(db_session)
    assert claimed and claimed.id == head.id
    await run(db_engine, claimed, relay)
    assert (await _row(db_session, later)).error_code is None
