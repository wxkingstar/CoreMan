"""该提醒谁、卡没送到怎么说、一轮断了或收尾时别把还在等的弄丢：几处只在边角情形才走到的分支。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.db.models import (
    Bot,
    CredentialRequest,
    InboundEvent,
    OutboxItem,
    Task,
    User,
    WorkTaskEvent,
    WorkTaskRun,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import nudges, reach
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_nudges import _progress_card_sent
from tests.integration.test_work_task_people import _staged
from tests.integration.test_work_task_reach import _events as _unreached
from tests.integration.test_work_task_reach import _sends, _unseen
from tests.integration.test_work_task_reach import _tick as _reach_tick
from tests.integration.test_work_task_recover import (
    SAID,
    _asked,
    _begin,
    _group_message,
    _lead_waits,
    _reap,
    _run_of,
)
from tests.integration.test_work_task_stuck import _fresh, _queued, _started
from tests.integration.test_work_task_waiting_digest import _ask
from tests.integration.test_work_task_waits import _ends, _lead, _opens, _speaks, _turns

# ---- 「等你处理」：他看不到、点进去是空的，都不提醒 ----


async def _reminded(db_session) -> list[dict]:
    """给人发过的「等你处理」。"""
    items = await db_session.scalars(
        select(OutboxItem)
        .where(OutboxItem.dedupe_key.like("pending-feed:%"))
        .order_by(OutboxItem.id)
    )
    return [item.payload["_pending_feed"] for item in items]


def _spoke(lead: Bot, name: str) -> InboundEvent:
    """他在群 oc_ops 里说过一句。"""
    return InboundEvent(
        bot_id=lead.id,
        platform="feishu",
        platform_msg_id=f"om_{name}",
        kind="message",
        chat_type="group",
        chat_id="oc_ops",
        sender_platform_user_id=f"ou_{name}",
        sender_open_id=f"ou_open_{name}",
        payload={},
        reply_context={"chat_id": "oc_ops"},
    )


async def test_someone_who_cannot_see_the_question_in_the_group_is_not_sent_there(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """他没在这个群里说过话、群也不是调度员建的：问题私聊发给他，进展卡上没有，不能提醒他去看。"""
    lead, _, alice, bob, _, turn, _, row = await _group(db_session, monkeypatch)
    # 代表人在群里说过话，看得到；被问的那位看不到，以被问的为准。
    row.chat_id, row.principal_user_id = "oc_ops", alice.id
    db_session.add(_spoke(lead, "alice"))
    await _ask(db_session, row, lead, turn, bob)
    await _progress_card_sent(db_session, row)
    assert await nudges.pending_tick(db_session, utcnow()) == 0
    assert await _reminded(db_session) == []

    # 他在群里开口了：问题画到卡上，这时才提醒。
    db_session.add(_spoke(lead, "bob"))
    await db_session.flush()
    assert await nudges.pending_tick(db_session, utcnow()) == 1
    [shown] = await _reminded(db_session)
    assert shown["user"] == "ou_bob" and shown["message_id"] == "om_progress"


@pytest.mark.parametrize("waits_for", ["answer", "words"])
async def test_nobody_is_pointed_to_a_progress_card_that_is_not_out_yet(
    db_session, monkeypatch: pytest.MonkeyPatch, waits_for: str
):
    """进展卡还在排队、没有消息号：提醒点开没有东西可看，等卡发出去再提醒。"""
    lead, _, _, bob, _, turn, _, row = await _group(db_session, monkeypatch)
    if waits_for == "answer":
        await _ask(db_session, row, lead, turn, bob)
    else:
        row.status, row.ask = "waiting", None
        row.waiting_on = {"kind": "human", "user_id": str(bob.id), "human_text": "等补充价目表"}
    await db_session.flush()
    assert await nudges.pending_tick(db_session, utcnow()) == 0
    assert await _reminded(db_session) == []

    await _progress_card_sent(db_session, row)
    assert await nudges.pending_tick(db_session, utcnow()) == 1
    [shown] = await _reminded(db_session)
    assert shown["user"] == "ou_bob" and shown["message_id"] == "om_progress"


async def test_someone_without_a_chat_account_is_skipped(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """等的人没有绑定聊天账号：没法给他发，跳过，不排一条没有收件人的。"""
    _, _, _, _, _, _, _, row = await _group(db_session, monkeypatch)
    dora = User(login_name="dora", display_name="dora")
    db_session.add(dora)
    await db_session.flush()
    row.status, row.ask = "waiting", None
    row.waiting_on = {"kind": "human", "user_id": str(dora.id), "human_text": "等补充价目表"}
    await _progress_card_sent(db_session, row)
    assert await nudges.pending_tick(db_session, utcnow()) == 0
    assert await _reminded(db_session) == []


# ---- 卡没送到：上级叫不起来的记下来，一张出错不挡后面的 ----


async def test_a_parent_that_cannot_be_woken_keeps_the_reason_in_its_story(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """上级 AI 停用了、叫不起来：记进它的经过，恢复后的下一轮看得到，不能悄悄丢掉。"""
    row, (question,), woken = await _unseen(db_session, monkeypatch, "问一")
    lead = await db_session.get(Bot, row.assignee_bot_id)
    lead.enabled = False
    await db_session.commit()
    waiting = row.waiting_on
    assert await _reach_tick(db_session) == 1
    await db_session.refresh(row)
    assert await woken() == [] and (row.status, row.waiting_on) == ("waiting", waiting)
    [event] = await _unreached(db_session, row)
    assert event.human_text.startswith(f"{question.code}：carol没收到这张卡")
    assert "不要当作已经通知到他" in event.agent_detail["note"]
    # 已经交给它了：同一个人的别的卡再送不到，不重复说。
    [told] = await _unreached(db_session, question)
    assert told.agent_detail["told"] == "ai"
    history = await work._history(db_session, row)
    assert history is not None and "carol没收到这张卡" in history
    # 说过一次就够了：之后的巡查不重复记。
    assert await _reach_tick(db_session) == 0
    assert len(await _unreached(db_session, row)) == 1


async def test_one_broken_record_does_not_hold_up_the_other_cards(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """排在前面的一条记录坏了：后面的照常说；坏的那条不算处理过，修好后下一轮再来。"""
    row, (first, second), woken = await _unseen(db_session, monkeypatch, "问一", "问二")
    broken, _ = await _sends(db_session, "carol")
    good = broken.payload
    marker = {**good[reach.MARK], "user_id": "不是编号"}
    broken.payload = {**good, reach.MARK: marker}
    await db_session.commit()
    assert await _reach_tick(db_session) == 1
    notes = " ".join(turn.payload["work_note"] for turn in await woken())
    assert second.code in notes and first.code not in notes
    assert len(await _unreached(db_session, second)) == 1
    assert await _unreached(db_session, first) == []

    await db_session.refresh(broken)
    assert "done" not in broken.payload[reach.MARK]
    broken.payload = good
    await db_session.commit()
    assert await _reach_tick(db_session) == 1
    assert len(await _unreached(db_session, first)) == 1


# ---- 牵头的一轮收尾时后面又排着一轮 ----


@pytest.mark.parametrize(
    ("how", "sent"), [("write", "写操作确认卡"), ("form", "凭证表单")], ids=["write", "form"]
)
async def test_the_lead_is_told_its_card_is_still_out(
    db_session, monkeypatch: pytest.MonkeyPatch, how: str, sent: str
):
    """牵头的这一轮发了卡等人点，期间又有人补话：后面那一轮知道卡还有效，不当成做完、也不再发一张。"""
    s = await _lead(db_session, monkeypatch)
    await _speaks(s, "先把价格改了")
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    if how == "write":
        _staged(s, turn)
    else:
        s.db.add(
            CredentialRequest(
                origin_task_id=turn.id,
                user_id=s.alice.id,
                bot_id=s.lead.id,
                origin_kind="chat",
                origin_chat_id=f"work:{s.row.code}",
                origin_chat_type="single",
                fields=[{"key": "API_KEY", "label": "k", "secret": True}],
                expires_at=utcnow() + timedelta(hours=1),
            )
        )
    await _speaks(s, "标题也改一下")
    await _ends(s, turn, "提交了，等你处理。")
    (after,) = await _turns(s.db, s.row)
    note = after.payload["work_note"]
    assert f"你上一轮发出的{sent}还没人处理，仍然有效" in note
    # 牵头的要自己写明还缺什么；不能告诉它「不用改就照上一轮的办」。
    assert "没处理之前不算做完" in note and "就在回复第一行写「还缺：…」" in note
    assert "平台照上一轮的办" not in note and "交付过" not in note
    assert note.index(sent) < note.index("标题也改一下")


async def test_the_lead_hears_of_both_its_delivery_and_its_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """这一轮既交付了、又有卡没人点：两样都要告诉后面那一轮。"""
    s = await _lead(db_session, monkeypatch)
    await _speaks(s, "先把价格改了")
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    _staged(s, turn)
    await _speaks(s, "标题也改一下")
    await _ends(s, turn, f"{s.row.code} 完成：价格改好了")
    (after,) = await _turns(s.db, s.row)
    note = after.payload["work_note"]
    assert "你上一轮刚交付过：价格改好了" in note
    assert "你上一轮发出的写操作确认卡还没人处理，仍然有效" in note


async def test_the_lead_is_not_told_about_a_card_it_never_sent(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    s = await _lead(db_session, monkeypatch)
    await _speaks(s, "先把价格改了")
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await _speaks(s, "标题也改一下")
    await _ends(s, turn, "改好了。")
    (after,) = await _turns(s.db, s.row)
    assert "还没人处理" not in after.payload["work_note"]


# ---- 插进来的一轮断了：原来在等的不变 ----


async def _cards(db_session) -> set[str]:
    return set(await db_session.scalars(select(OutboxItem.dedupe_key)))


async def test_a_stopped_turn_leaves_the_wait_for_subtasks_alone(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """牵头的在等子任务，有人补了一句排了一轮，被点了停止后工作进程又没了：照旧等子任务的结果，不改成
    「卡住了」、不发要人处理的卡。"""
    _, _, _, bob, row, child = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    turn = await _begin(db_session, row, keep=True)
    waiting, before = row.waiting_on, await _cards(db_session)
    assert waiting["codes"] == [child.code]
    await tasks.request_cancel(db_session, turn.id, "user")
    await db_session.commit()
    await _reap(db_session, turn)

    row = await _fresh(db_session, row)
    assert (row.status, row.waiting_on, row.ask) == ("waiting", waiting, None)
    assert (await _run_of(db_session, turn)).status == "cancelled"
    assert await _queued(db_session, row) == []
    failed = select(WorkTaskEvent.id).where(
        WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "failed"
    )
    assert await db_session.scalar(failed) is None
    assert await _cards(db_session) - before <= {f"{turn.id}:send:lost"}


async def test_a_direct_message_lost_before_it_opened_leaves_the_task_alone(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """有人在群里直接找它说了一句，还没开始就断了：平台请他重发，任务照旧，也不另外替他重来一遍。"""
    bot, row, first, _, bob, _ = await _started(db_session)
    first.status = "succeeded"
    await _group_message(db_session, row, bot)
    (turn,) = await _queued(db_session, row)
    turn.user_id, turn.payload = bob.id, {"platform_user_id": "ou_b", "serialize_session": True}
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    now = await _reap(db_session, turn)

    row = await _fresh(db_session, row)
    assert (row.status, row.waiting_on, row.ask) == ("in_progress", None, None)
    runs = select(WorkTaskRun.id).where(WorkTaskRun.chat_task_id == turn.id)
    assert await db_session.scalar(runs) is None
    assert await _queued(db_session, row) == []
    lost = await db_session.scalar(select(Task).where(Task.id == turn.id))
    assert lost.status == "failed" and lost.finished_at <= now + timedelta(minutes=1)
