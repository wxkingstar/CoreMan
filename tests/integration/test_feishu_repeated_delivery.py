"""飞书这一侧同一件事走到两次：该发的只发一份，换一条消息、换一轮回复时又各有各的。

发布交接时新旧网关会先后收尾同一轮回复；同一群里几个人、几个机器人会同时有消息在排队。
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from coreman.core.bus import leases, streams, tasks
from coreman.core.chat import busy_choice, liveness
from coreman.core.db.models import (
    Bot,
    FeishuDelivery,
    FeishuSentMessage,
    OutboxItem,
    Task,
    TaskStream,
)
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from tests.integration.lockstep import at_once
from tests.integration.test_feishu_received_reaction import (
    ReactionAPI,
    _added,
    _bot,
    _message,
    _receive,
)
from tests.integration.test_feishu_transport import FakeAPI, MembersAPI, seed
from tests.integration.worker_helpers import seed_bot

pytestmark = pytest.mark.usefixtures("runtime_settings")

CHOICE = {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": "请选择"}]}}


@pytest.fixture(autouse=True)
def _no_call_spacing(monkeypatch):
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)


# ---- 收尾 ------------------------------------------------------------------


async def _finished_turn(session, bot, generation, answer: str, *, plain: bool) -> TaskStream:
    """群里做完的一轮，带一张待选卡；`plain` 表示卡片发不出去、已改走普通消息，又被中断。"""
    task = await tasks.enqueue(session, tasks.NewTask(bot_id=bot.id, kind="chat", payload={}))
    await streams.create(
        session,
        task_id=task.id,
        bot_id=bot.id,
        platform="feishu",
        stream_id=f"s{task.id}",
        reply_context={
            "chat_id": "oc1",
            "message_id": f"om_in{task.id}",
            "chat_type": "group",
            "requester_user_id": "u_asker",
        },
        lease_generation=generation,
        running_since=datetime.now(UTC),
    )
    if plain:
        session.add(FeishuDelivery(task_id=task.id, bot_id=bot.id, fallback=True))
    await streams.complete(
        session,
        task.id,
        final_text=answer,
        pending_card=CHOICE,
        activity=liveness.interrupted_activity({}, liveness.REASON_WORKER_LOST) if plain else None,
    )
    await session.commit()
    row = await streams.get(session, task.id)
    session.expunge(row)
    return row


async def _queued(factory) -> list[tuple[str, str]]:
    """出站箱里要发的内容：类别 + 正文，按入队顺序。"""
    async with factory() as session:
        items = (await session.scalars(select(OutboxItem).order_by(OutboxItem.id))).all()
    found = []
    for item in items:
        text = item.payload.get("markdown", "")
        if "card" in item.payload:
            found.append(("choice", json.dumps(item.payload["card"], ensure_ascii=False)))
        elif "_mention_user_id" in item.payload:
            found.append(("interrupted", text))
        elif item.payload.get("_plain"):
            found.append(("answer", text))
        else:
            found.append(("mentions", str(sorted(item.payload["_mention_open_ids"]))))
    return found


@pytest.mark.parametrize("plain", [False, True], ids=["card", "plain"])
async def test_two_gateways_finishing_the_same_reply_send_each_part_once(
    db_session, db_engine, plain
):
    """交接时两个网关都取到了这一轮：续文、选择卡、点名提醒、中断提醒都只有一份。"""
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), MembersAPI()
    answer = "说明。" * 9000 + "全文完" if plain else "@小吴 @陈小明 请核对"

    def gateway():
        return FeishuTransport(
            factory, api, bot_id=bot.id, instance_id="old", generation=generation
        )

    first = await _finished_turn(db_session, bot, generation, answer, plain=plain)
    old, new = gateway(), gateway()
    await old.push(first)
    once = await _queued(factory)
    kinds = [kind for kind, _ in once]
    if plain:
        parts = [text for kind, text in once if kind == "answer"]
        assert len(parts) > 1 and "".join(parts) == answer
        assert kinds == ["answer"] * len(parts) + ["choice", "interrupted"]
    else:
        assert kinds == ["choice", "mentions"]
    await new.push(first)
    assert await _queued(factory) == once

    # 下一轮一模一样的回复是另一件事，照样全部发出。
    second = await _finished_turn(db_session, bot, generation, answer, plain=plain)
    await new.push(second)
    assert await _queued(factory) == once + once


# ---- 卡片序号与正文存档 ----------------------------------------------------


async def test_updates_to_one_card_at_the_same_moment_get_different_sequences(
    db_session, db_engine
):
    """回复按钮置灰和推流会同时改一张卡：序号重复的那次更新飞书不认，改动就丢了。"""
    bot, row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)
    transport = FeishuTransport(
        factory, FakeAPI(), bot_id=bot.id, instance_id="old", generation=generation
    )
    db_session.add(FeishuDelivery(task_id=row.task_id, bot_id=bot.id, sequence=4))
    await db_session.commit()
    taken = await at_once(
        db_engine,
        select(FeishuDelivery).where(FeishuDelivery.task_id == row.task_id),
        transport.sequence(row.task_id),
        transport.sequence(row.task_id),
    )
    assert taken == [5, 6]


async def test_quoting_a_message_reads_its_latest_text(db_session, db_engine):
    """同一条消息的正文存过一次又变了（先占位、后定稿）：存档换成最新的，别的消息不受影响。"""
    bot, _row, generation = await seed(db_session)
    factory = make_session_factory(db_engine)
    transport = FeishuTransport(
        factory, FakeAPI(), bot_id=bot.id, instance_id="old", generation=generation
    )
    await transport.remember("om_a", "oc1", "正在整理")
    await transport.remember("om_b", "oc1", "另一条")
    await transport.remember("om_a", "oc1", "整理好了：共 12 件", work_code="T-7")
    async with factory() as session:
        stored = (
            await session.execute(
                select(
                    FeishuSentMessage.message_id,
                    FeishuSentMessage.text,
                    FeishuSentMessage.work_code,
                )
            )
        ).all()
    # 任务编号也跟着定稿补上：有人回复这条消息，靠它续进那个任务。
    assert {mid: (text, code) for mid, text, code in stored} == {
        "om_a": ("整理好了：共 12 件", "T-7"),
        "om_b": ("另一条", None),
    }


# ---- 入站 ------------------------------------------------------------------


def _said(bot, text: str, *, user: str, chat: str, chat_type: str) -> InboundMessage:
    mid = f"om_{uuid.uuid4().hex}"
    return InboundMessage(
        platform="feishu",
        bot_id=bot.id,
        kind="message",
        chat_type=chat_type,
        chat_id=chat,
        sender={"platform_user_id": user},
        message_id=mid,
        mentions_bot=chat_type == "group",
        parts=[{"type": "text", "text": text}],
        reply_context={"chat_id": chat, "chat_type": chat_type, "message_id": mid},
    )


async def _deliver(session, bot, message) -> Task | None:
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    task = await enqueue_inbound(session, snapshot, message, lease_generation=1)
    await session.commit()
    return task


async def _feishu_bot(session) -> Bot:
    bot, _relay, _cipher = await seed_bot(session)
    bot.platform = "feishu"
    await session.commit()
    return bot


async def test_everyone_waiting_behind_another_person_is_told_once(db_session):
    """群里排在别人后面的每条消息都回一句「先做完手上的」；平台重推同一条不再回。"""
    bot = await _feishu_bot(db_session)

    def said(text, user):
        return _said(bot, text, user=user, chat="oc_group", chat_type="group")

    assert await _deliver(db_session, bot, said("导出订单", "u1")) is not None
    # 同一个人又说一条也要回：每条都是单独的一件事。
    waiting = [said("查库存", "u2"), said("查退货", "u3"), said("查物流", "u2")]
    for message in (*waiting, *waiting):
        await _deliver(db_session, bot, message)
    items = (await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id))).all()
    told = [i.target["message_id"] for i in items if i.payload.get("text") == msg("group_queued")]
    assert told == [m.message_id for m in waiting]


async def test_each_follow_up_refreshes_the_busy_card_once(db_session):
    """接着发的每一条都把「上一条还在处理」的卡刷成此刻的排队数；平台重推同一条不再刷。"""
    bot = await _feishu_bot(db_session)

    def said(text):
        return _said(bot, text, user="u1", chat="u1", chat_type="single")

    first = await _deliver(db_session, bot, said("找一下脚本"))
    now = datetime.now(UTC)
    await db_session.execute(update(Task).where(Task.id == first.id).values(status="running"))
    db_session.add(
        TaskStream(
            task_id=first.id,
            bot_id=bot.id,
            platform="feishu",
            stream_id="s1",
            reply_context={},
            lease_generation=1,
            running_since=now - timedelta(minutes=8),
            activity={"at": now.isoformat(), "label": "写回复", "step": "整理结果"},
        )
    )
    await db_session.commit()
    second = await _deliver(db_session, bot, said("再查一下库存"))
    offers = await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))
    offer = next(i for i in offers if i.payload.get("card"))
    assert offer.payload["card"]["task_id"] == busy_choice.card_task_id(second.id)
    offer.status = "sent"
    offer.payload = {**offer.payload, "_feishu_message_id": "om_card"}
    await db_session.commit()

    follow_ups = [said("在吗"), said("人呢")]
    for message in (*follow_ups, *follow_ups):
        await _deliver(db_session, bot, message)
    updates = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    shown = [
        (i.target["message_id"], i.payload["card"]["body"]["elements"][0]["content"])
        for i in updates
    ]
    assert [mid for mid, _ in shown] == ["om_card", "om_card"]
    for (_, text), ahead in zip(shown, (2, 3), strict=True):
        assert text.endswith(msg("busy_refresh_ahead", n=ahead))


async def test_both_bots_mentioned_in_one_message_react_to_it(db_session, db_engine):
    """一条群消息同时 @ 两个机器人：两个都在原消息上打「处理中」，平台重推不多打。"""
    bot, generation = await _bot(db_session)
    other = Bot(
        bot_key="demo-bot-2",
        platform="feishu",
        name="demo-bot-2",
        created_by=bot.created_by,
        model="vllm/test",
        working_dir="/d",
        credentials_enc="unused",
    )
    db_session.add(other)
    await db_session.flush()
    await leases.ensure_rows(db_session, "feishu")
    lease = await leases.acquire(db_session, bot_id=other.id, platform="feishu", instance_id="gw")
    await db_session.commit()
    factory = make_session_factory(db_engine)
    for target, held in ((bot, generation), (other, lease.generation)):
        api = ReactionAPI()
        message = _message(target, chat_type="group", mentions_bot=True)
        for _ in range(2):
            await _receive(factory, target, message)
        await FeishuTransport(
            factory, api, bot_id=target.id, instance_id="gw", generation=held
        ).round()
        assert len(_added(api)) == 1
