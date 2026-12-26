"""点飞书卡片当场看到的提示，和点了之后有没有排给 worker：从平台推来的点击原文一路走到落库。

另有建议追问落在续卡上时的到期置灰。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select, update

from coreman.core.chat import background_runs, stream_stop
from coreman.core.db.models import (
    Bot,
    BotMember,
    InboundEvent,
    OutboxItem,
    Task,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import batch
from coreman.runtime.gateway_feishu.cards import background_panel, stop_button
from coreman.runtime.gateway_feishu.channel import card_toast
from tests.integration.test_background_runs import OWNER, bg_task, feishu_bot, feishu_task, make_run
from tests.integration.test_feishu_card_interactions import (
    _answered,
    click,
    click_event,
    reply_values,
    walk,
)
from tests.integration.test_feishu_transport import FakeAPI
from tests.integration.test_work_task_progress import (
    _mark_sent,
    _person,
    _progress_items,
    _setup,
    _subtask,
    _tool,
)


@pytest.fixture(autouse=True)
def _no_call_spacing(monkeypatch):
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)


async def _queued(session) -> int:
    stmt = select(func.count()).select_from(Task).where(Task.kind == "card_action")
    return await session.scalar(stmt) or 0


# ---------------------------------------------------------------- 群里的任务提问卡


async def test_only_the_asked_person_on_the_live_card_gets_through(db_session, db_engine):
    lead, helper, _, root = await _setup(db_session)
    await _person(db_session, "bob")
    await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口文档"))
    (first,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, first, "om_first")
    question = {
        "question": "退货单作废还是放宽校验？",
        "options": ["作废", "放宽"],
        "context": "两种做法对账不一样",
        "must": "only_he",
    }
    asked = await _tool(db_session, root, lead, "ask_human", question)
    assert "code" in asked
    card = (await _progress_items(db_session, root))[-1]
    await _mark_sent(db_session, card, "om_card")
    value = reply_values(card.payload["card"])[0]
    factory = make_session_factory(db_engine)

    async def answer(event_id, user, message_id="om_card"):
        raw = click_event(value, message_id, user_id=user, event_id=event_id, chat_id="oc_group")
        return (await click(factory, lead, raw))[0]

    # 不是被问的人：当场说清楚，不排任务（worker 也不会理它）。
    assert await answer("e1", "ou_bob") == "not_asked"
    # 点的卡在发出记录里找不到（早就换成新卡了）：指路去最新的卡片，也不排任务。
    assert await answer("e2", "ou_alice", "om_gone") == "card_stale"
    assert await _queued(db_session) == 0
    assert not await db_session.scalar(
        select(InboundEvent.id).where(InboundEvent.kind == "card_action")
    )
    assert await answer("e3", "ou_alice") == "work_task_answer"
    assert await _queued(db_session) == 1


# ---------------------------------------------------------------- 后台任务与批量任务


async def test_background_stop_answers_who_may_stop_and_whether_it_is_too_late(
    db_session, db_engine
):
    bot, relay = await feishu_bot(db_session)
    admin = User(login_name="admin", display_name="管理员")
    db_session.add(admin)
    await db_session.flush()
    db_session.add_all(
        [
            BotMember(bot_id=bot.id, user_id=admin.id),
            UserIdentity(user_id=admin.id, platform="feishu", platform_user_id="ou_admin"),
        ]
    )
    run = await make_run(db_session, bot, relay)
    factory = make_session_factory(db_engine)
    value = reply_values(background_panel(background_runs.view(run)))[-1]

    async def stop(event_id, user):
        raw = click_event(value, "om_card", user_id=user, event_id=event_id, chat_id="oc_chat")
        return (await click(factory, bot, raw))[0]

    assert await stop("e1", OWNER) == "background_stop"
    assert await stop("e2", "ou_admin") == "background_stop"
    assert await stop("e3", "ou_stranger") == "background_stop_denied"
    # 别的员工的后台任务，这个员工认不出：不答复停没停。
    other = Bot(
        bot_key="other-bot",
        platform="feishu",
        name="other-bot",
        created_by=admin.id,
        model="m",
        working_dir="/d",
        credentials_enc="unused",
    )
    db_session.add(other)
    await db_session.commit()
    raw = click_event(value, "om_card", user_id=OWNER, event_id="e5", chat_id="oc_chat")
    assert (await click(factory, other, raw))[0] is None
    await background_runs.end(db_session, run, "finished")
    await db_session.commit()
    assert await stop("e4", OWNER) == "background_stop_late"
    # 提示只是提示：真正的核对和停止都交给 worker。
    assert await _queued(db_session) == 5


async def test_stopping_a_turn_inside_the_background_process_asks_first(db_session, db_engine):
    """并进后台进程的那一轮：停它会连后台一起停，先提示去弹出的卡片上确认。"""
    bot, relay = await feishu_bot(db_session)
    run = await make_run(db_session, bot, relay)
    turn = await feishu_task(db_session, bot, "进展如何", chat_type="group", claim=False)
    turn.payload = {**turn.payload, "live_join": run.id}
    await db_session.commit()
    factory = make_session_factory(db_engine)
    value = stop_button(turn.id)["behaviors"][0]["value"]

    async def stop(event_id, value):
        raw = click_event(value, "om_turn", user_id=OWNER, event_id=event_id, chat_id="oc_chat")
        return (await click(factory, bot, raw))[0]

    assert await stop("e1", value) == "live_stop_confirm"
    # 在确认卡上点的：不再问第二遍。
    assert await stop("e2", {**value, "level": stream_stop.CONFIRMED}) == "stream_stop"
    # 后台阶段已经收尾（快照里还留着没更新的项），或里面的事都做完了：停的只是这一轮。
    run.state = "finished"
    await db_session.commit()
    assert await stop("e4", value) == "stream_stop"
    run.state = "running"
    run.tasks = [bg_task("a", "completed"), bg_task("b", "completed")]
    await db_session.commit()
    assert await stop("e3", value) == "stream_stop"


async def test_retrying_failed_batch_items_says_where_the_result_will_be(db_session, db_engine):
    bot, _relay = await feishu_bot(db_session)
    factory = make_session_factory(db_engine)
    value = {
        "task_id": "personal:1",
        "event_key": batch.CARD_EVENT,
        "level": f"{batch.RETRY}:00000000-0000-0000-0000-000000000001",
    }
    outcome, _ = await click(factory, bot, click_event(value, "om_card", user_id=OWNER))
    assert card_toast(outcome)["content"] == "正在重试，结果会更新在这张卡片上"
    assert await _queued(db_session) == 1


# ---------------------------------------------------------------- 建议追问


@pytest.mark.usefixtures("runtime_settings")
async def test_followups_on_a_continuation_card_are_disabled_when_they_expire(
    db_session, db_engine
):
    """答案长到分成几张卡：追问落在最后一张，到期置灰的也是那一张，不是主卡。"""
    api = FakeAPI()
    long = "\n\n".join(f"## 第 {i} 节\n\n" + "很长的说明。" * 800 for i in range(6))
    questions = '```card:followups\n{"questions": ["按品类拆开看", "和上周比呢"]}\n```'
    _bot, row, factory, transport = await _answered(
        db_session, db_engine, api, answer=f"{long}\n\n{questions}"
    )
    async with factory() as session:
        last = await session.scalar(
            select(OutboxItem)
            .where(OutboxItem.dedupe_key.like(f"{row.task_id}:more:%"))
            .order_by(OutboxItem.id.desc())
            .limit(1)
        )
        asked = [v["text"] for v in reply_values(last.payload["card"])]
        assert asked == ["按品类拆开看", "和上周比呢"]
        await session.execute(
            update(OutboxItem)
            .where(OutboxItem.dedupe_key == f"{row.task_id}:followups-expire")
            .values(not_before=datetime.now(UTC))
        )
        await session.commit()
    api.calls.clear()
    await transport.round()
    [(method, path, body)] = api.calls
    assert (method, path) == (
        "PATCH",
        f"/open-apis/im/v1/messages/{last.payload['_feishu_message_id']}",
    )
    patched = json.loads(body["content"])
    assert [n["elements"][0]["content"] for n in walk(patched) if n.get("disabled")] == asked
    # 其余内容原样留着。
    assert "第 5 节" in body["content"]
    async with factory() as session:
        stored = await session.get(OutboxItem, last.id)
        assert stored.payload["card"] == patched
