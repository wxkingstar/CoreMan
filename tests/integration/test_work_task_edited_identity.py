"""别人编辑自己的群消息、撤回后重发：和他在群里说的一样，不借代表人的身份。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from coreman.core.db.models import InboundEvent, UserIdentity, WorkTaskEvent, WorkTaskMessage
from coreman.core.systems_catalog import work_writes
from coreman.core.work_tasks import sources, turns
from coreman.core.work_tasks.service import now
from tests.integration.test_work_task_events_together import _says
from tests.integration.test_work_task_github_hooks import _turns
from tests.integration.test_work_task_own_identity import (
    _asked,
    _continue,
    _left,
    _only,
    _pause,
    _reached,
    _ready,
)
from tests.integration.test_work_task_waits import _ends

NEW = "导出改成全部字段"


async def _pid(s, person) -> str:
    return await s.db.scalar(
        select(UserIdentity.platform_user_id).where(
            UserIdentity.user_id == person.id, UserIdentity.platform == "feishu"
        )
    )


async def _sent(s, pid: str, text: str, name: str, at=None) -> InboundEvent:
    event = InboundEvent(
        bot_id=s.lead.id,
        platform="feishu",
        platform_msg_id=name,
        kind="message",
        chat_type="group",
        chat_id=s.row.chat_id,
        sender_platform_user_id=pid,
        payload={"parts": [{"type": "text", "text": text}]},
        reply_context={"chat_id": s.row.chat_id, "message_id": name},
        received_at=at or now() - timedelta(minutes=10),
    )
    s.db.add(event)
    await s.db.flush()
    return event


async def _message(s, pid: str) -> WorkTaskMessage:
    await sources.remember(s.db, s.row, await _sent(s, pid, "加个导出", "om_old"))
    await s.db.commit()
    return await s.db.scalar(select(WorkTaskMessage).where(WorkTaskMessage.message_id == "om_old"))


async def _edit(s, mark: WorkTaskMessage) -> None:
    await sources.edited(s.db, s.row, mark, NEW, "")
    await s.db.commit()


async def _resend(s, mark: WorkTaskMessage, pid: str) -> None:
    await sources.recalled(s.db, s.row, mark, now(), "")
    await _sent(s, pid, NEW, "om_new", now())
    for stopped in await _turns(s.db, s.row):
        stopped.status = "cancelled"
    await sources.review(s.db, s.row, mark, "")
    await s.db.commit()


async def test_an_edit_by_the_requirement_owner_runs_as_her(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await _edit(s, await _message(s, await _pid(s, s.alice)))
    (turn,) = await _turns(s.db, s.row)
    assert turn.user_id == s.alice.id and NEW in turn.payload["work_note"]
    assert turn.payload["work_triggered_by"]["act_as"] == str(s.alice.id)
    assert turn.payload[turns.WORDS_KEY] == [str(s.alice.id)]


@pytest.mark.parametrize("who", ["carol", "owner_not_allowed", "stranger"])
async def test_an_edit_by_anyone_else_is_only_discussed(db_session, monkeypatch, who):
    s = await _ready(db_session, monkeypatch)
    if who == "stranger":
        s.row.requester_user_id = None  # 发起人也认不出：这一轮记不到谁名下
    person = {"carol": s.carol, "owner_not_allowed": s.alice}.get(who)
    if who == "owner_not_allowed":
        await _only(s, s.bob)
    await _edit(s, await _message(s, await _pid(s, person) if person else "ou_stranger"))
    (turn,) = await _turns(s.db, s.row)
    assert turn.payload["work_mode"] == "discussion" and NEW in turn.payload["work_note"]
    assert turn.payload["work_speakers"] == ([str(person.id)] if person else [])
    # 这时又暂停：不并进代表人继续推进那一轮。
    await _pause(s, s.row)
    assert NEW not in (await _continue(s, s.row)).payload["work_note"]


async def test_the_principals_own_edit_still_runs_as_him(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await _edit(s, await _message(s, await _pid(s, s.bob)))
    (turn,) = await _turns(s.db, s.row)
    assert turn.user_id == s.bob.id and "work_mode" not in turn.payload
    assert NEW in turn.payload["work_note"] and turns.WORDS_KEY not in turn.payload


async def test_an_edit_while_paused_is_asked_for_again(db_session, monkeypatch):
    """停着时 carol 改了自己的消息：继续那一轮不照做，之后请她再说一次。"""
    s = await _ready(db_session, monkeypatch)
    await _reached(s, s.carol)
    mark = await _message(s, await _pid(s, s.carol))
    await _pause(s, s.row)
    await _edit(s, mark)
    his = await _continue(s, s.row)
    assert NEW not in his.payload["work_note"]
    await _ends(s, his, "接着推。")
    assert await _asked(s) == [str(s.carol.id)] and "say_again" not in s.row.delivery
    told = await s.db.scalars(
        select(WorkTaskEvent.human_text).where(WorkTaskEvent.human_text.contains(NEW))
    )
    assert all("以这版为准" not in text for text in told)
    # 之后又停一次、又改一次：再请一次。
    await _pause(s, s.row)
    await _edit(s, mark)
    await _ends(s, await _continue(s, s.row), "接着推。")
    assert await _asked(s) == [str(s.carol.id)] * 2


async def test_an_edit_withdrawn_while_paused_is_not_asked_for(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await _reached(s, s.carol)
    mark = await _message(s, await _pid(s, s.carol))
    await _pause(s, s.row)
    await _edit(s, mark)
    await sources.recalled(s.db, s.row, mark, now(), "")
    await _ends(s, await _continue(s, s.row), "接着推。")
    assert await _asked(s) == []


async def test_a_strangers_words_beside_the_principals_are_not_kept(db_session, monkeypatch):
    """代表人和认不出的人在同一批里说话：名单上只有代表人，暂停后也不并进代表人那一轮。"""
    s = await _ready(db_session, monkeypatch)
    await _reached(s, s.bob)
    await _says(s, NEW, s.carol)
    (turn,) = await _turns(s.db, s.row)
    turn.payload = {**turn.payload, "work_speakers": [str(s.bob.id)]}
    await s.db.commit()
    await _pause(s, s.row)
    his = await _continue(s, s.row)
    assert NEW not in his.payload["work_note"]
    await _ends(s, his, "接着推。")
    assert await _asked(s) == [str(s.bob.id)]


@pytest.mark.parametrize("who", ["alice", "carol"])
async def test_a_resend_leaves_his_unfinished_work_to_him(db_session, monkeypatch, who):
    """别人撤回后重发：代表人停下前没做完的仍以代表人的身份接着做，重发的内容另排。"""
    s = await _ready(db_session, monkeypatch)
    person = getattr(s, who)
    await _says(s, "接着做第二步", s.bob)
    pid = await _pid(s, person)
    await _resend(s, await _message(s, pid), pid)
    his, hers = await _left(s, s.row)
    assert his.user_id == s.bob.id and "接着做第二步" in his.payload["work_note"]
    assert NEW not in his.payload["work_note"]
    event = await s.db.get(InboundEvent, his.inbound_event_id)
    assert NEW not in str(event.payload)
    assert hers.user_id == person.id and NEW in hers.payload["work_note"]
    assert "接着做第二步" not in hers.payload["work_note"]
    assert (hers.payload.get("work_mode") == "discussion") is (who == "carol")
    assert s.row.waiting_on["kind"] == "queue"


async def test_his_own_resend_stays_one_turn(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await _says(s, "接着做第二步", s.bob)
    pid = await _pid(s, s.bob)
    await _resend(s, await _message(s, pid), pid)
    (his,) = await _left(s, s.row)
    assert his.user_id == s.bob.id
    assert NEW in his.payload["work_note"] and "接着做第二步" in his.payload["work_note"]


async def _loose(db_session, monkeypatch):
    """代表人没锁定的群任务，现在的代表人是 bob。"""
    s = await _ready(db_session, monkeypatch)
    s.row.principal_pinned = False
    await s.db.commit()
    return s


@pytest.mark.parametrize("who", ["alice", "carol"])
async def test_an_edit_runs_as_whoever_edited(db_session, monkeypatch, who):
    """代表人没锁定：谁改的就以谁的身份做；原本推进不了这件事的，仍然不能借它写业务系统。"""
    s = await _loose(db_session, monkeypatch)
    person = getattr(s, who)
    await _edit(s, await _message(s, await _pid(s, person)))
    (turn,) = await _turns(s.db, s.row)
    assert turn.user_id == person.id and NEW in turn.payload["work_note"]
    assert s.row.principal_user_id == person.id and "work_mode" not in turn.payload
    refused = await work_writes.refused(s.db, s.row, person.id, turn.payload)
    assert refused is (who == "carol")


@pytest.mark.parametrize("who", ["not_allowed", "stranger"])
async def test_an_edit_by_someone_it_cannot_work_for_is_only_noted(db_session, monkeypatch, who):
    s = await _loose(db_session, monkeypatch)
    if who == "not_allowed":
        await _only(s, s.bob)
    pid = await _pid(s, s.carol) if who == "not_allowed" else "ou_stranger"
    await _edit(s, await _message(s, pid))
    assert await _turns(s.db, s.row) == [] and s.row.principal_user_id == s.bob.id
    told = await s.db.scalars(
        select(WorkTaskEvent.human_text).where(WorkTaskEvent.human_text.contains(NEW))
    )
    assert len(list(told)) == 1


async def test_a_loose_edit_while_paused_is_asked_for_again(db_session, monkeypatch):
    s = await _loose(db_session, monkeypatch)
    await _reached(s, s.carol)
    mark = await _message(s, await _pid(s, s.carol))
    await _pause(s, s.row)
    await _edit(s, mark)
    his = await _continue(s, s.row)
    assert his.user_id == s.bob.id and NEW not in his.payload["work_note"]
    await _ends(s, his, "接着推。")
    assert await _asked(s) == [str(s.carol.id)]


async def test_a_loose_resend_leaves_his_unfinished_work_to_him(db_session, monkeypatch):
    s = await _loose(db_session, monkeypatch)
    await _says(s, "接着做第二步", s.bob)
    pid = await _pid(s, s.carol)
    await _resend(s, await _message(s, pid), pid)
    his, hers = await _left(s, s.row)
    assert his.user_id == s.bob.id and "接着做第二步" in his.payload["work_note"]
    assert NEW not in his.payload["work_note"]
    assert hers.user_id == s.carol.id and NEW in hers.payload["work_note"]
    assert "接着做第二步" not in hers.payload["work_note"]


async def test_what_he_left_is_not_done_as_whoever_resent(db_session, monkeypatch):
    """代表人这时用不了这位员工：他没做完的不并进重发的人那一轮，记一条请他再说。"""
    s = await _loose(db_session, monkeypatch)
    await _says(s, "接着做第二步", s.bob)
    await _only(s, s.alice)
    pid = await _pid(s, s.alice)
    await _resend(s, await _message(s, pid), pid)
    (hers,) = await _left(s, s.row)
    assert hers.user_id == s.alice.id and NEW in hers.payload["work_note"]
    assert "接着做第二步" not in hers.payload["work_note"]


async def test_what_he_left_stays_when_nobody_can_go_on(db_session, monkeypatch):
    """代表人、重发的人都用不了这位员工：没做完的留着，继续时还在。"""
    s = await _loose(db_session, monkeypatch)
    await _says(s, "接着做第二步", s.bob)
    await _only(s, s.alice)
    pid = await _pid(s, s.carol)
    await _resend(s, await _message(s, pid), pid)
    assert await _left(s, s.row) == []
    assert "接着做第二步" in str(s.row.delivery["github_wake"])
