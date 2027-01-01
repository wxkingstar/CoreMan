"""代表人锁定（开发类任务固定技术负责人）时，别人的话、别人开的工不借代表人的身份；没开口的人，
别人替他答了、调度员替他记了完成，也不借他的身份。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from coreman.core.db.models import BotAllowedUser, WorkTask, WorkTaskEvent, WorkTaskRun
from coreman.core.systems_catalog import work_writes
from coreman.core.work_tasks import agent_tools, execute, flow, results, service, wakeups
from tests.integration.test_work_task_events_together import _says
from tests.integration.test_work_task_github_hooks import _turns
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_people import _person
from tests.integration.test_work_task_waits import _call, _child, _lead

SAID = "顺便把旧表删掉"


async def _stopped(s, row: WorkTask) -> None:
    """停下来等代表人。"""
    await _finish_runs(s.db, row)
    row.status, row.ask = "waiting", None
    row.waiting_on = {"kind": "human", "user_id": str(s.bob.id), "human_text": "要人定"}
    await s.db.commit()


async def _ready(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    assert s.row.principal_pinned and s.row.principal_user_id == s.bob.id
    s.carol = await _person(s.db, "carol")
    await _stopped(s, s.row)
    return s


async def _asks(s, person) -> WorkTask:
    """派给 `person` 的一件事。"""
    made = await _call(
        s,
        "ask_human",
        question="按天还是按周？",
        options=["按天", "按周"],
        context="x",
        must="only_he",
        to_user_id=str(person.id),
    )
    child = await s.db.scalar(select(WorkTask).where(WorkTask.code == made.get("code")))
    assert child is not None, made
    return child


async def test_a_bystanders_comment_on_the_lead_is_only_discussed(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await _says(s, SAID, s.carol)
    (turn,) = await _turns(s.db, s.row)
    assert turn.user_id == s.carol.id and turn.payload["platform_user_id"] == "ou_carol"
    assert turn.payload["work_mode"] == "discussion"
    assert turn.payload["work_speakers"] == [str(s.carol.id)]
    assert "act_as" not in turn.payload["work_triggered_by"]
    assert SAID in turn.payload["work_note"] and s.row.principal_user_id == s.bob.id
    # 代表人接着说的另排一轮照常做，不并进讨论里。
    await _says(s, "接着做", s.bob)
    first, second = await _turns(s.db, s.row)
    assert (first.id, second.user_id) == (turn.id, s.bob.id)
    assert "work_mode" not in second.payload and SAID not in second.payload["work_note"]


async def test_a_bystander_outside_the_allowed_list_is_still_heard(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    s.db.add(BotAllowedUser(bot_id=s.lead.id, user_id=s.bob.id))
    await s.db.commit()
    await _says(s, SAID, s.carol)
    (turn,) = await _turns(s.db, s.row)
    assert turn.payload["work_mode"] == "discussion"


async def test_a_discussion_does_not_take_what_others_must_act_on(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    child.status, child.summary = "done", "改好了"
    results.store(s.row, str(child.code))
    await _stopped(s, s.row)
    await _says(s, SAID, s.carol)
    (turn,) = await _turns(s.db, s.row)
    assert f"### {child.code}" not in turn.payload["work_note"]
    assert child.code in results.stored(s.row)


async def test_the_requirement_owner_speaks_as_herself(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await _says(s, "改成三步", s.alice)
    (turn,) = await _turns(s.db, s.row)
    assert turn.user_id == s.alice.id and "work_mode" not in turn.payload
    assert turn.payload["work_triggered_by"]["act_as"] == str(s.alice.id)
    assert s.row.principal_user_id == s.bob.id


async def test_a_comment_on_a_subtask_runs_as_whoever_wrote_it(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    assert child.principal_pinned
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    await s.db.commit()
    (turn,) = await _turns(s.db, child)
    by = turn.payload["work_triggered_by"]
    assert turn.user_id == s.carol.id and by["act_as"] == str(s.carol.id)
    assert child.principal_user_id == s.bob.id
    # 没人问他，是他自己补的话：不能借这件事写业务系统。
    assert await work_writes.refused(s.db, child, s.carol.id, turn.payload)

    # 断了平台自动重来，还是他的身份，记号也还在。
    s.db.add(
        WorkTaskRun(
            work_task_id=child.id,
            chat_task_id=turn.id,
            bot_id=child.assignee_bot_id,
            principal_user_id=s.bob.id,
            session_key=turn.session_key,
            trigger="comment",
            triggered_by=by,
            status="running",
        )
    )
    await _stopped(s, child)
    assert await wakeups._restart(s.db, child, trigger="retry", note="接着做")
    (again,) = await _turns(s.db, child)
    assert again.user_id == s.carol.id
    assert await work_writes.refused(s.db, child, s.carol.id, again.payload)


async def test_words_on_a_subtask_reach_the_lead_as_discussion(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child = await _asks(s, s.carol)
    await _stopped(s, s.row)
    assert await execute.tell_parent(s.db, child, s.carol, SAID)
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    assert turn.user_id == s.carol.id and turn.payload["work_mode"] == "discussion"


async def test_starting_a_task_runs_as_whoever_started_it(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    s.row.status, s.row.claimed_at, s.row.waiting_on = "todo", None, None
    await s.db.commit()
    await execute.drive_start(s.db, s.row, s.alice)
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    assert turn.user_id == s.alice.id and s.row.principal_user_id == s.bob.id
    assert turn.payload["work_triggered_by"]["act_as"] == str(s.alice.id)


@pytest.mark.parametrize("spoke", [True, False])
async def test_a_question_closed_for_someone_lends_only_who_spoke(db_session, monkeypatch, spoke):
    """调度员把问 carol 的记成完成：她在这一轮里说了话才以她的身份交回。"""
    s = await _ready(db_session, monkeypatch)
    child = await _asks(s, s.carol)
    if spoke:
        await _stopped(s, s.row)
        await _says(s, "按天", s.carol)
        (s.turn,) = await _turns(s.db, s.row)
    made = await _call(s, "resolve_task", code=child.code, result="按天")
    assert made["ok"], made
    await s.db.refresh(child)
    assert child.status == "done"
    assert await flow._answered_by(s.db, child) == (s.carol.id if spoke else None)
    user = await flow._answerer(s.db, s.row, [child])
    assert (user.id if user else None) == (s.carol.id if spoke else None)


async def test_done_clicked_for_someone_counts_as_the_one_who_clicked(db_session, monkeypatch):
    """派给 carol 的事，需求负责人 alice 替她点了「已完成」：是 alice 答的，不是 carol。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    child.assignee_bot_id, child.assignee_user_id = None, s.carol.id
    service.human_event(
        s.db, child, s.alice, "delivered", "alice代carol已完成", {"by": str(s.alice.id)}
    )
    child.status = "done"
    await s.db.commit()
    assert await flow._answered_by(s.db, child) == s.alice.id


async def test_old_records_without_a_speaker_lend_nobody(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child = await _asks(s, s.carol)
    child.status = "done"
    s.db.add(
        WorkTaskEvent(
            work_task_id=child.id,
            kind="done",
            actor_type="bot",
            actor_id=str(s.lead.id),
            human_text="按答复记为完成",
            agent_detail={"result": "按天"},
        )
    )
    await s.db.commit()
    assert await flow._answered_by(s.db, child) is None
    assert agent_tools._spoke(None, child) == {}
