"""任务卡片私聊发不出去、因为发卡的员工对他不可见：由调度员补发一次，再不行就记下来并告诉派活的人。"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select, update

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
from coreman.core.work_tasks import cards, due, progress, reach, service, waiting_digest
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from coreman.runtime.worker.card_actions import CardActionHandler
from coreman.runtime.worker.chat import work
from tests.integration.test_feishu_transport import FakeAPI, seed
from tests.integration.test_work_task_cards import BASE, _click, _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_waiting_digest import TEN, _ask
from tests.integration.test_work_task_waiting_digest import _click as _park
from tests.integration.worker_helpers import build_ctx, seed_bot, waits_for_lock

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
    await _finish_runs(db_session, row)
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
    # 这件事不在群里：他只有私聊看得到。
    row.chat_id = None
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


@pytest.mark.parametrize("by", ["digest", "due"])
async def test_a_reminder_he_missed_does_not_say_he_cannot_see_the_group_card(
    db_session, monkeypatch: pytest.MonkeyPatch, by: str
):
    """问题画在群里的进展卡上，他在群里看得到、点得了：只是汇总、截止提醒私聊发不到，不说他没收到，
    也不叫醒牵头的调度员换人。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    question = await _ask(db_session, row, lead, turn, bob)
    row.status, row.waiting_on = "waiting", {"kind": "task", "codes": [question.code]}
    await db_session.commit()
    assert await progress.shows_ask(db_session, question, bob.id)
    if by == "digest":
        await waiting_digest.tick(db_session, TEN, BASE)
    else:
        question.due_at = utcnow() + timedelta(hours=1)
        await due._remind(db_session, question, "明天到期", "due_soon", BASE, utcnow())
    await db_session.commit()
    (item,) = [i for i in await _sends(db_session, "bob") if reach.MARK in i.payload]
    before = set(await db_session.scalars(select(Task.id)))
    await _fail(db_session, item)
    assert await _tick(db_session) == 1
    assert not await _events(db_session, question)
    assert set(await db_session.scalars(select(Task.id))) == before


async def test_parking_from_the_resent_digest_still_works(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """汇总卡由别的员工代发：点「先放着」照样认得是哪位调度员牵头的事，不会说「没有在等你的了」。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    question = await _ask(db_session, row, lead, turn, alice)
    other = await _dispatcher(db_session, "小通")
    out, _ = await _park(db_session, other, cipher, "alice", question.id)
    assert out == "work_task_paused"
    await db_session.refresh(row)
    assert progress.is_paused(row)


async def _unseen(db_session, monkeypatch, *questions: str):
    """牵头的调度员私聊问了 carol，卡都没送到。返回 (上级任务, 问题们, 之后新排的回合)。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    asked = [await _ask(db_session, row, lead, turn, carol, q) for q in questions]
    await _finish_runs(db_session, row)
    row.chat_id, row.ask = None, None
    row.status, row.waiting_on = "waiting", {"kind": "task", "codes": [q.code for q in asked]}
    for one in asked:
        await cards.sync(
            db_session, one, before_ask=None, before_status="", actor_id=None, base_url=BASE
        )
    await db_session.commit()
    for item in await _sends(db_session, "carol"):
        await _fail(db_session, item)
    before = set(await db_session.scalars(select(Task.id)))

    async def woken() -> list[Task]:
        found = await db_session.scalars(select(Task).where(Task.kind == "chat"))
        return [t for t in found if t.id not in before]

    return row, asked, woken


async def test_the_ai_hears_about_every_question_he_never_got(db_session, monkeypatch):
    """每一件都要说：不说它就一直等一个不会来的回答。"""
    row, (first, second), woken = await _unseen(db_session, monkeypatch, "问一", "问二")
    await _tick(db_session)
    await _tick(db_session)
    notes = " ".join(t.payload["work_note"] for t in await woken())
    assert first.code in notes and second.code in notes
    lines = [e.human_text for e in await _events(db_session, row, "claimed")]
    assert not [one for one in lines if one.startswith("在子任务上")]


async def test_a_busy_ai_is_told_once_its_round_ends(db_session, monkeypatch):
    """问完人那一轮常常还没停，卡就被拒收了：等它停下来再说，不能丢。"""
    row, (question,), woken = await _unseen(db_session, monkeypatch, "问一")
    # 不是牵头的调度员：正在做的时候不能另排一轮。
    waiting, row.dispatcher_bot_id, row.status = row.waiting_on, None, "in_progress"
    row.waiting_on = None
    await db_session.commit()
    assert await _tick(db_session) == 0
    await db_session.refresh(row)
    await db_session.refresh(question)
    assert await woken() == [] and not await _events(db_session, question)
    row.status, row.waiting_on = "waiting", waiting
    await db_session.commit()
    assert await _tick(db_session) == 1
    assert len(await woken()) == 1 and len(await _events(db_session, question)) == 1


@pytest.mark.parametrize("held", ["paused", "asking"])
async def test_a_held_parent_only_gets_a_line_in_its_story(db_session, monkeypatch, held: str):
    """暂停着的不叫醒；自己有卡在等人批准的也不叫醒，不能把那张卡冲掉。下一轮从经过里看得到。"""
    row, (question,), woken = await _unseen(db_session, monkeypatch, "问一")
    if held == "paused":
        row.waiting_on = {"kind": "paused", "human_text": "先停一停"}
    else:
        row.ask = {"id": "a1", "kind": "confirm", "question": "可以合并吗", "options": []}
    await db_session.commit()
    ask = row.ask
    assert await _tick(db_session) == 1
    await db_session.refresh(row)
    assert await woken() == [] and row.ask == ask
    history = await work._history(db_session, row)
    assert history is not None and "carol没收到这张卡" in history and question.code in history


@pytest.mark.parametrize("holder", ["bob", "carol"])
async def test_the_person_in_charge_is_told_when_there_is_no_ai_above(
    db_session, monkeypatch, holder: str
):
    """整件事已经转交给人负责：没有上级 AI，告诉负责的人；没收到的就是他自己时，告诉提出人。经过里
    记的是真的告诉了谁。"""
    row, (question,), woken = await _unseen(db_session, monkeypatch, "问一")
    row.assignee_bot_id = None
    row.assignee_user_id = await db_session.scalar(
        select(User.id).where(User.display_name == holder)
    )
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    already = len(await _sends(db_session, "bob")), len(await _sends(db_session, "alice"))
    assert await _tick(db_session) == 1
    told = "bob" if holder == "bob" else "alice"
    sent = await _sends(db_session, told)
    assert len(sent) == already[told == "alice"] + 1
    assert "carol没收到这张卡" in str(sent[-1].payload["card"])
    (event,) = await _events(db_session, question)
    assert event.agent_detail["told"] == "holder" and await woken() == []


async def test_nobody_told_is_not_recorded_as_told(db_session):
    """自己派给自己的：没有别人可告诉，不记成说过了；同样的话也不反复记。"""
    _, _, alice, bob, row = await _asked(db_session, dispatcher=False)
    row.requester_user_id = bob.id
    (first,) = await _sends(db_session, "bob")
    await _fail(db_session, first)
    await _tick(db_session)
    (event,) = await _events(db_session, row)
    assert event.agent_detail["told"] == ""
    await reach.record(db_session, row, bob, "bob没收到这张卡", BASE)
    assert len(await _events(db_session, row)) == 1


async def test_only_recent_failures_decide_who_sends(db_session):
    """发成功的记录只留几天，失败的留得更久：老的失败不再算数，不然早就恢复了也一直绕开它。"""
    bot, _, _, bob, row = await _asked(db_session)
    (first,) = await _sends(db_session, "bob")
    first.created_at = utcnow() - timedelta(days=8)
    await _fail(db_session, first)
    assert (await cards.sender(db_session, row, to=bob.id)).id == bot.id


@pytest.mark.parametrize("waiting", ["subtasks", "words"])
async def test_an_unreached_card_does_not_undo_a_pause(
    db_engine, db_session, monkeypatch, waiting: str
):
    """有人正在点「暂停」、还没提交时平台处理没送到的卡：等到锁以后按暂停办。"""
    row, _, woken = await _unseen(db_session, monkeypatch, "问一")
    if waiting == "words":
        row.waiting_on = {"kind": "human", "human_text": "等补充价目表"}
        await db_session.commit()
    paused = {"kind": "paused", "human_text": "alice暂停了"}
    factory = make_session_factory(db_engine)

    async def sweep() -> None:
        async with factory() as session:
            assert await reach.tick(session, utcnow(), BASE) == 1
            await session.commit()

    async with factory() as clicking:
        await clicking.execute(
            update(WorkTask)
            .where(WorkTask.id == row.id)
            .values(status="waiting", waiting_on=paused)
        )
        async with waits_for_lock(clicking, sweep()):
            await clicking.commit()
    await db_session.refresh(row)
    assert row.waiting_on == paused and await woken() == []
