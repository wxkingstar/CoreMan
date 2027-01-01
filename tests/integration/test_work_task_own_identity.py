"""代表人锁定（开发类任务固定技术负责人）时，别人的话、别人开的工不借代表人的身份；没开口的人，
别人替他答了、调度员替他记了完成，也不借他的身份。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import delete, select

from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    CredentialRequest,
    Task,
    User,
    UserIdentity,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
)
from coreman.core.personal_credentials import service as credentials
from coreman.core.systems_catalog import work_writes
from coreman.core.work_tasks import (
    agent_tools,
    control,
    execute,
    flow,
    github_hooks,
    people,
    results,
    service,
    tools,
    turns,
    wakeups,
)
from coreman.core.work_tasks.service import now
from coreman.runtime.worker import work_task_control_cards
from tests.integration.test_work_task_events_together import _says
from tests.integration.test_work_task_github_hooks import _turns
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_people import _person
from tests.integration.test_work_task_waits import _call, _child, _ends, _lead, _opens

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


async def _ran(s, row: WorkTask, turn: Task) -> None:
    """这一轮开始过。"""
    s.db.add(
        WorkTaskRun(
            work_task_id=row.id,
            chat_task_id=turn.id,
            bot_id=row.assignee_bot_id,
            principal_user_id=s.bob.id,
            session_key=turn.session_key,
            trigger=turn.payload["work_trigger"],
            triggered_by=turn.payload["work_triggered_by"],
            status="running",
        )
    )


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
    await _ran(s, child, turn)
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


async def _only(s, *people) -> None:
    """牵头的调度员、做子任务的员工都只给这几位用。"""
    for bot in (s.lead, s.staff):
        for person in people:
            s.db.add(BotAllowedUser(bot_id=bot.id, user_id=person.id))
    await s.db.commit()


async def _question_below(s, child: WorkTask, person) -> WorkTask:
    """做子任务的员工问 `person` 的一件。"""
    asked = WorkTask(
        title="问：按天还是按周？",
        status="todo",
        source="agent",
        requester_bot_id=child.assignee_bot_id,
        principal_user_id=child.principal_user_id,
        principal_pinned=True,
        assignee_user_id=person.id,
        parent_id=child.id,
        root_id=child.root_id,
        depth=child.depth + 1,
    )
    s.db.add(asked)
    await s.db.commit()
    return asked


async def test_words_of_someone_who_cannot_use_the_employee_still_arrive(db_session, monkeypatch):
    """他用不了上级那位员工：和答了卡片一样，话照样送到并写明是谁说的，不能一直存着挡住交付。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    asked = await _question_below(s, child, s.carol)
    await _stopped(s, child)
    await _only(s, s.bob)
    assert await execute.tell_parent(s.db, asked, s.carol, SAID)
    await s.db.commit()
    (turn,) = await _turns(s.db, child)
    assert SAID in turn.payload["work_note"] and "不是代表人说的" in turn.payload["work_note"]
    assert not results.speakers(child)


async def test_a_discussion_needs_no_feishu_account_of_the_speaker(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await s.db.execute(delete(UserIdentity).where(UserIdentity.user_id == s.carol.id))
    await s.db.commit()
    await _says(s, SAID, s.carol)
    (turn,) = await _turns(s.db, s.row)
    assert turn.payload["work_mode"] == "discussion"
    assert turn.payload["work_speakers"] == [str(s.carol.id)]


async def test_the_employee_is_told_whose_words_they_are(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await _says(s, SAID, s.carol)
    (turn,) = await _turns(s.db, s.row)
    told = await _opens(s, turn)
    assert "代表人看过后" not in told and f"carol（{s.carol.id}）" in told

    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    await s.db.commit()
    (turn,) = await _turns(s.db, child)
    s.row = child
    told = await _opens(s, turn)
    assert "这一轮是carol看过后补充的话，不是代表人说的" in told


async def test_a_file_from_a_bystander_lends_no_right_to_write(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    for row in (child, s.row):
        await people._tell(s.db, row, s.carol, "carol在任务页传了附件", files=True)
    await s.db.commit()
    (turn,) = await _turns(s.db, child)
    assert turn.user_id == s.carol.id
    assert await work_writes.refused(s.db, child, s.carol.id, turn.payload)
    (turn,) = await _turns(s.db, s.row)
    assert turn.payload["work_mode"] == "discussion"


async def test_granting_access_does_not_turn_words_into_an_answer(db_session, monkeypatch):
    """她补了话，员工请她授权，她点了同意：接着做的还是那句话，照旧不能写业务系统。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    await s.db.commit()
    (turn,) = await _turns(s.db, child)
    await _ran(s, child, turn)
    await _stopped(s, child)
    assert await wakeups._restart(s.db, child, trigger="feishu", note="同意了", user=s.carol)
    (again,) = await _turns(s.db, child)
    assert again.user_id == s.carol.id
    assert await work_writes.refused(s.db, child, s.carol.id, again.payload)


async def test_words_do_not_join_the_turn_that_carries_an_answer(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    asked = await _question_below(s, child, s.carol)
    await _stopped(s, child)
    bot = await s.db.get(Bot, child.assignee_bot_id)
    by = {"children": ["T-900"]}
    await execute.start(
        s.db, child, bot=bot, trigger="resume", triggered_by=by, note="按天", as_user=s.carol
    )
    await s.db.commit()
    assert await execute.tell_parent(s.db, asked, s.carol, SAID)
    await s.db.commit()
    answer, words = await _turns(s.db, child)
    assert SAID not in answer.payload["work_note"] and SAID in words.payload["work_note"]
    assert not await work_writes.refused(s.db, child, s.carol.id, answer.payload)
    assert await work_writes.refused(s.db, child, s.carol.id, words.payload)


async def test_answering_one_question_does_not_answer_another(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child = await _asks(s, s.carol)
    turn = Task(
        bot_id=s.lead.id,
        kind="chat",
        user_id=s.carol.id,
        payload={
            "work_task_id": s.row.id,
            "work_trigger": "resume",
            "work_triggered_by": {"children": ["T-900"], "act_as": str(s.carol.id)},
        },
    )
    assert agent_tools._spoke(turn, child) == {}
    turn.payload = {**turn.payload, "work_trigger": "dispatch"}
    assert agent_tools._spoke(turn, child) == {flow.SPOKE: str(s.carol.id)}


async def test_a_chat_start_needs_a_principal_who_can_use_the_employee(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    s.row.status, s.row.claimed_at, s.row.waiting_on = "todo", None, None
    await _only(s, s.alice)
    cap = tools.Capability(s.turn.id, s.lead.id, s.alice.id, "chat", private=True)
    out = await tools.start_task(s.db, s.lead, cap, {"codes": [s.row.code]})
    (result,) = out["results"]
    assert not result["started"] and "可用名单" in result["reason"], out


async def test_an_answer_does_not_join_the_turn_of_his_own_words(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    asked = await _question_below(s, child, s.carol)
    await _stopped(s, child)
    assert await execute.tell_parent(s.db, asked, s.carol, SAID)
    await s.db.commit()
    bot = await s.db.get(Bot, child.assignee_bot_id)
    by = {"children": ["T-900"]}
    await execute.start(
        s.db, child, bot=bot, trigger="resume", triggered_by=by, note="按天", as_user=s.carol
    )
    await s.db.commit()
    words, answer = await _turns(s.db, child)
    assert await work_writes.refused(s.db, child, s.carol.id, words.payload)
    assert not await work_writes.refused(s.db, child, s.carol.id, answer.payload)
    # 补话那一轮断了，也不并进答复那一轮。
    assert not await turns.merge(s.db, child, words)


async def test_only_who_manages_it_reaches_an_employee_he_cannot_use(db_session, monkeypatch):
    """验收人改了要求，照样告诉员工、写明是谁改的；旁人补的话不借代表人的身份，只留在经过里。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    await _only(s, s.bob)
    assert not await execute.resume(s.db, child, s.carol, SAID)
    assert await _turns(s.db, child) == []
    child.reviewer_user_id = s.carol.id
    await s.db.commit()
    await people._tell(s.db, child, s.carol, "carol在任务页改了这件事")
    await s.db.commit()
    (turn,) = await _turns(s.db, child)
    assert turn.user_id == s.bob.id and "不是代表人说的" in turn.payload["work_note"]


async def _pause(s, row: WorkTask) -> None:
    await work_task_control_cards.pause(s.db, row, s.bob, reason="先停一下")
    await s.db.commit()


async def _left(s, row: WorkTask) -> list[Task]:
    """排着、没被停掉的几轮。"""
    return [turn for turn in await _turns(s.db, row) if turn.cancel_requested_at is None]


async def _continue(s, row: WorkTask) -> list[Task]:
    """bob 点了「继续推进」、他那一轮开始了：返回他那一轮和后面排着的。"""
    bot = await s.db.get(Bot, row.assignee_bot_id)
    await control.resume(s.db, row, s.bob, bot, where="任务页")
    await s.db.commit()
    (his,) = await _left(s, row)
    s.row = row
    await _opens(s, his)
    await s.db.refresh(row)
    return [his, *await _left(s, row)]


async def test_words_stopped_by_a_pause_are_not_lent_the_principal(db_session, monkeypatch):
    """carol 补的话还没做完就暂停了：继续之后仍是她的一轮，不并进代表人那一轮。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    await s.db.commit()
    await _pause(s, child)
    his, hers = await _continue(s, child)
    assert hers.user_id == s.carol.id and SAID in hers.payload["work_note"]
    assert await work_writes.refused(s.db, child, s.carol.id, hers.payload)
    assert his.user_id == s.bob.id and SAID not in his.payload["work_note"]
    assert "github_wake" not in (child.delivery or {})


@pytest.mark.parametrize("fate", ["said", "lost", "error"])
async def test_a_bystanders_turn_does_not_replace_the_delivery(db_session, monkeypatch, fate):
    """代表人那一轮交付了，carol 那一轮只回一句、断线、报错，都照他交付的算。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    await s.db.commit()
    await _pause(s, child)
    his, hers = await _continue(s, child)
    await _ends(s, his, f"{child.code} 完成：页面改成两步")
    await s.db.refresh(child)
    assert child.status not in ("done", "review")
    await _opens(s, hers, s.carol)
    if fate == "said":
        await _ends(s, hers, "好的，旧表先留着。")
    elif fate == "error":
        await _ends(s, hers, "模型报错", "error", error_code="claude_error")
    else:
        await _ends(s, hers, "断了", "error", error_code="RelayError")
        (again,) = [t for t in await _left(s, child) if t.id != hers.id]
        await _opens(s, again, s.carol)
        await _ends(s, again, "好的，旧表先留着。")
    await s.db.refresh(child)
    assert child.status == "done" and child.summary == "页面改成两步"


async def test_pausing_twice_loses_nothing(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    await s.db.commit()
    await _pause(s, child)
    bot = await s.db.get(Bot, child.assignee_bot_id)
    await control.resume(s.db, child, s.bob, bot, where="任务页")  # 还没开始又暂停了
    await s.db.commit()
    await _pause(s, child)
    await _continue(s, child)
    # 开始之后再暂停、再继续，还是她的，也没有丢。
    await _pause(s, child)
    his, hers = await _continue(s, child)
    assert hers.user_id == s.carol.id and SAID in hers.payload["work_note"]
    assert SAID not in his.payload["work_note"]


async def test_the_principals_own_words_still_join_the_continued_turn(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await _says(s, "接着做第二步", s.bob)
    await _pause(s, s.row)
    (turn,) = await _continue(s, s.row)
    assert turn.user_id == s.bob.id and "接着做第二步" in turn.payload["work_note"]


async def test_a_discussion_stopped_by_a_pause_stays_a_discussion(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await _says(s, SAID, s.carol)
    await _pause(s, s.row)
    (his,) = await _continue(s, s.row)
    await _ends(s, his, "接着推。")
    (hers,) = [t for t in await _left(s, s.row) if t.id != his.id]
    assert hers.payload["work_mode"] == "discussion" and SAID in hers.payload["work_note"]
    assert hers.payload["work_speakers"] == [str(s.carol.id)]
    assert "work_mode" not in his.payload and SAID not in his.payload["work_note"]


async def test_a_failed_continue_keeps_what_was_said(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    await s.db.commit()
    await _pause(s, child)
    bot = await s.db.get(Bot, child.assignee_bot_id)
    bot.enabled = False
    await s.db.commit()
    with pytest.raises(service.WorkTaskError):
        await control.resume(s.db, child, s.bob, bot, where="任务页")
    await s.db.commit()
    assert await _left(s, child) == []
    bot.enabled = True
    await s.db.commit()
    _, hers = await _continue(s, child)
    assert hers.user_id == s.carol.id and SAID in hers.payload["work_note"]


async def test_words_kept_for_another_employee_are_stored_as_hers(db_session, monkeypatch):
    """暂停之后换了员工：原来那一轮不能照原样再排，当成她说的话另排，不进代表人那一轮。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    await s.db.commit()
    await _pause(s, child)
    child.assignee_bot_id = s.lead.id
    await s.db.commit()
    his, hers = [t for t in await _continue(s, child) if t.bot_id == s.lead.id]
    assert his.user_id == s.bob.id and SAID not in his.payload["work_note"]
    assert hers.user_id == s.carol.id and SAID in hers.payload["work_note"]
    assert await work_writes.refused(s.db, child, s.carol.id, hers.payload)
    assert not results.speakers(child)


async def test_an_edit_made_while_paused_runs_as_who_made_it(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    child.reviewer_user_id = s.carol.id
    await _stopped(s, child)
    await _pause(s, child)
    await people._tell(s.db, child, s.carol, "carol在任务页改了这件事：改成三步")
    await s.db.commit()
    his, hers = await _continue(s, child)
    assert his.user_id == s.bob.id and "改成三步" not in his.payload["work_note"]
    assert hers.user_id == s.carol.id and "改成三步" in hers.payload["work_note"]
    assert hers.payload["work_trigger"] == "edited" and not results.speakers(child)


async def test_his_own_words_on_a_card_come_back_as_him(db_session, monkeypatch):
    """派给 carol 的事，她在卡上选「其他」写了话：以她的身份交回，不是代表人说的。"""
    s = await _ready(db_session, monkeypatch)
    made = await _call(
        s,
        "create_task",
        title="给一份旧表清单",
        brief="列出来",
        assignee={"type": "human", "id": str(s.carol.id)},
        human_reason="account",
        human_only="要她本人的账号",
    )
    child = await s.db.scalar(select(WorkTask).where(WorkTask.code == made.get("code")))
    assert child is not None, made
    await _finish_runs(s.db, s.row)
    s.row.status, s.row.waiting_on = "in_progress", None
    await s.db.commit()
    assert await flow._answered_by(s.db, child) is None
    before = child.ask, child.status
    await execute.answer(
        s.db,
        child,
        s.carol,
        ask_id=child.ask["id"],
        option=service.OTHER,
        text=SAID,
        channel="web",
    )
    await flow.settle(
        s.db,
        child,
        before_ask=before[0],
        before_status=before[1],
        actor_id=s.carol.id,
        base_url="https://example.com",
    )
    await s.db.commit()
    assert child.status == "waiting" and await flow._answered_by(s.db, child) == s.carol.id
    (turn,) = await _turns(s.db, s.row)
    assert turn.user_id == s.carol.id and SAID in turn.payload["work_note"]
    assert turn.payload["work_triggered_by"]["act_as"] == str(s.carol.id)


@pytest.mark.parametrize("option", ["decline", service.UNNEEDED, service.TRY_AI])
async def test_the_last_to_answer_the_card_is_the_one_who_spoke(db_session, monkeypatch, option):
    """carol 写过「其他」，之后换成 alice 在卡上答：算 alice 的，不算 carol 的。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    child.assignee_bot_id, child.status = None, "waiting"
    child.assignee_user_id = s.alice.id if option == service.TRY_AI else None
    for person, kind in ((s.carol, "answer"), (s.alice, f"accept_{option}")):
        service.human_event(s.db, child, person, kind, "x", {"text": SAID})
        await s.db.flush()
    assert await flow._answered_by(s.db, child) == s.alice.id


async def test_a_managers_edit_while_paused_is_not_reduced_to_discussion(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    s.row.reviewer_user_id = s.carol.id
    await _pause(s, s.row)
    await people._tell(s.db, s.row, s.carol, "carol在任务页改了这件事：改成三步")
    await s.db.commit()
    (his,) = await _continue(s, s.row)
    await _ends(s, his, "看过了。")
    (hers,) = await _turns(s.db, s.row)
    assert hers.user_id == s.carol.id and "work_mode" not in hers.payload


async def test_a_bystander_who_cannot_use_the_new_employee_does_not_borrow(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    await _only(s, s.bob)
    # 存的时候就看得出交不出去：不存，免得挡着交付。
    await execute.store_words(s.db, child, s.carol, SAID)
    assert not results.speakers(child)
    # 存下之后才被移出名单的。
    results.say_on(child, s.carol, SAID)
    assert not await execute.pass_words(s.db, child, s.carol.id)
    await s.db.commit()
    assert await _turns(s.db, child) == [] and not results.speakers(child)
    last = await s.db.scalar(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == child.id)
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    assert SAID in last.human_text


async def test_a_resumed_form_turn_keeps_its_limits_after_a_pause(db_session, monkeypatch):
    """她补了话，又按员工的请求填了凭证：续接的那一轮被暂停、再继续，仍不能写业务系统。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    await s.db.commit()
    (turn,) = await _turns(s.db, child)
    turn.status = "succeeded"
    form = Task(
        bot_id=child.assignee_bot_id,
        kind=turns.APPROVAL_KIND,
        user_id=s.carol.id,
        session_key=turn.session_key,
        status="queued",
        payload={"platform_user_id": "ou_carol"},
    )
    s.db.add(form)
    await s.db.commit()
    assert await work_writes.refused(s.db, child, s.carol.id, form.payload)
    assert await turns.again(s.db, child, form, head="x")
    await s.db.commit()
    again = [t for t in await _turns(s.db, child) if t.kind == "chat"][-1]
    assert again.user_id == s.carol.id
    assert await work_writes.refused(s.db, child, s.carol.id, again.payload)


async def test_a_discussion_moved_to_another_employee_loses_nobody(db_session, monkeypatch):
    """讨论里有几个人的话，换了员工：算用得了新员工的那位说的，都用不了才写明了交给代表人。"""
    s = await _ready(db_session, monkeypatch)
    for person in (s.alice, s.carol, s.bob):
        s.db.add(BotAllowedUser(bot_id=s.lead.id, user_id=person.id))
    await s.db.commit()
    both = [str(s.alice.id), str(s.carol.id), str(s.bob.id)]
    await turns._as_words(s.db, s.row, both, SAID)
    assert results.speakers(s.row) == [s.carol.id]  # 需求负责人的话会照着做，不能算她的
    results.told(s.row, s.carol.id)
    await s.db.execute(
        delete(BotAllowedUser).where(BotAllowedUser.user_id.in_([s.alice.id, s.carol.id]))
    )
    await s.db.commit()
    await turns._as_words(s.db, s.row, both, SAID)
    assert results.speakers(s.row) == [s.bob.id]
    assert "不是代表人说的" in results.words(s.row, s.bob.id)
    results.told(s.row, s.bob.id)
    await turns._as_words(s.db, s.row, [str(s.bob.id)], SAID)  # 本来就是代表人自己说的
    assert results.words(s.row, s.bob.id) == SAID


async def test_losing_access_during_the_pause_does_not_block_the_delivery(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    await s.db.commit()
    await _pause(s, child)
    await _only(s, s.bob)
    (his,) = await _continue(s, child)
    assert not results.speakers(child)
    await _ends(s, his, f"{child.code} 完成：做好了")
    await s.db.refresh(child)
    assert child.status == "done" and child.summary == "做好了"


async def test_an_edit_and_a_comment_are_handed_over_apart(db_session, monkeypatch):
    """carol 能管这件事：改的要求照着做，在子任务上说的话仍只进讨论。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    child.reviewer_user_id = s.row.reviewer_user_id = s.carol.id
    await _pause(s, s.row)
    await people._tell(s.db, s.row, s.carol, "carol在任务页改了这件事：改成三步")
    assert await execute.tell_parent(s.db, child, s.carol, "按钮换成蓝色")
    await s.db.commit()
    (his,) = await _continue(s, s.row)
    await _ends(s, his, "看过了。")
    talk, edit = await _turns(s.db, s.row)
    assert talk.payload["work_mode"] == "discussion" and "蓝色" in talk.payload["work_note"]
    assert "三步" not in talk.payload["work_note"]
    assert "work_mode" not in edit.payload and "三步" in edit.payload["work_note"]
    assert "蓝色" not in edit.payload["work_note"]


async def _woken_by_github(s, *, held: bool, codes: tuple[str, ...] = ()) -> tuple[WorkTask, Task]:
    """carol 补的话被暂停停下，任务不在暂停了；GitHub 有动静，以 bob 的身份另叫了一轮。`codes`：
    那一轮开始时在等这几件子任务。"""
    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    await s.db.commit()
    await _pause(s, child)
    for stopped in await _turns(s.db, child):
        stopped.status = "cancelled"
    if held:
        service.ask_approve(child, s.bob.id, "删表")
    else:
        child.waiting_on = {"kind": "human", "user_id": str(s.bob.id), "human_text": "卡住了"}
    await s.db.commit()
    github_hooks._queue(child, now(), "PR 有冲突")
    await s.db.commit()
    assert await github_hooks._lead_wakes(s.db, now(), github_hooks.Config()) == 1
    await s.db.refresh(child)
    (his,) = await _left(s, child)
    assert "PR 有冲突" in his.payload["work_note"] and SAID not in his.payload["work_note"]
    if codes:
        child.waiting_on = {"kind": "task", "codes": list(codes), "human_text": "等子任务"}
    s.row = child
    await _opens(s, his)
    await s.db.refresh(child)
    assert service.holds(child) == held
    return child, his


async def test_github_news_does_not_sweep_away_what_she_said(db_session, monkeypatch):
    """继续的那一轮没跑成，她的话还留着：GitHub 有动静另叫一轮，也照样交出去。"""
    s = await _ready(db_session, monkeypatch)
    child, _ = await _woken_by_github(s, held=False)
    (hers,) = await _left(s, child)
    assert hers.user_id == s.carol.id and SAID in hers.payload["work_note"]


@pytest.mark.parametrize("option", ["approve", "decline"])
async def test_her_words_wait_for_his_answer(db_session, monkeypatch, option):
    """等 bob 批准时先不排她的话，免得她随口一句抢在他答复前面算成交付；他答复后那一轮开始再排。"""
    s = await _ready(db_session, monkeypatch)
    child, his = await _woken_by_github(s, held=True)
    assert not await _left(s, child) and turns.has_apart(child)
    await _ends(s, his, "冲突解决了。")
    assert service.holds(child) and not await _left(s, child)
    await execute.answer(
        s.db, child, s.bob, ask_id=child.ask["id"], option=option, text="先别删", channel="web"
    )
    await s.db.commit()
    (answered,) = await _left(s, child)
    assert answered.user_id == s.bob.id
    await _opens(s, answered)
    (hers,) = await _left(s, child)
    assert hers.user_id == s.carol.id and SAID in hers.payload["work_note"]
    await _ends(s, answered, f"{child.code} 完成：按你说的办了")
    await _opens(s, hers, s.carol)
    await _ends(s, hers, "好的，知道了。")
    assert (child.status, child.summary) == ("done", "按你说的办了")


@pytest.mark.parametrize("fate", ["said", "lost", "error"])
async def test_a_delivery_while_held_still_hands_over_her_words(db_session, monkeypatch, fate):
    """等批准时 bob 的一轮直接交付了：先处理她的话，他交付的留着，任务不卡在排队。"""
    s = await _ready(db_session, monkeypatch)
    child, his = await _woken_by_github(s, held=True)
    await _ends(s, his, f"{child.code} 完成：不用删了")
    assert child.status == "waiting" and not child.ask and not turns.has_apart(child)
    (hers,) = await _left(s, child)
    assert hers.user_id == s.carol.id and SAID in hers.payload["work_note"]
    await _opens(s, hers, s.carol)
    if fate == "said":
        await _ends(s, hers, "好的，知道了。")
    elif fate == "error":
        await _ends(s, hers, "模型报错", "error", error_code="claude_error")
    else:
        await _ends(s, hers, "断了", "error", error_code="RelayError")
        assert await wakeups._restart(s.db, child, trigger="retry", note="接着做")
        await s.db.commit()
        (again,) = [t for t in await _left(s, child) if t.id != hers.id]
        await _opens(s, again, s.carol)
        await _ends(s, again, "好的，知道了。")
    assert (child.status, child.summary) == ("done", "不用删了")


async def test_her_words_wait_for_the_subtasks(db_session, monkeypatch):
    """不牵头的在等子任务：先不排她的话，免得她随口一句抢在子任务结果前面算成交付。"""
    s = await _ready(db_session, monkeypatch)
    child, _ = await _woken_by_github(s, held=False, codes=("T-999",))
    assert flow.waiting_for_children(child)
    assert not await _left(s, child) and turns.has_apart(child)


@pytest.mark.parametrize("fate", ["said", "error"])
async def test_two_people_stopped_by_a_pause_do_not_undo_each_other(db_session, monkeypatch, fate):
    """暂停前两个人都补了话：前一位那一轮交付的留着，后一位随口一句、报错都不顶掉。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    child.reviewer_user_id = s.carol.id
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.alice, "按钮改成蓝色")
    assert await execute.resume(s.db, child, s.carol, "辛苦了")
    await s.db.commit()
    await _pause(s, child)
    his, first, second = await _continue(s, child)
    assert [first.user_id, second.user_id] == [s.alice.id, s.carol.id]
    await _ends(s, his, f"{child.code} 完成：页面改成两步")
    await _opens(s, first, s.alice)
    await _ends(s, first, f"{child.code} 完成：按钮也改成蓝色了")
    assert child.status == "waiting"
    await _opens(s, second, s.carol)
    if fate == "said":
        await _ends(s, second, "不客气。")
    else:
        await _ends(s, second, "模型报错", "error", error_code="claude_error")
    assert (child.status, child.summary) == ("done", "按钮也改成蓝色了")


async def test_a_result_written_without_the_format_is_not_replaced(db_session, monkeypatch):
    """代表人那一轮没写「T-x 完成」、直接写了结果：carol 那一轮随口一句也不顶掉。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, "辛苦了")
    await s.db.commit()
    await _pause(s, child)
    his, hers = await _continue(s, child)
    await _ends(s, his, "页面改成两步，已经部署测试")
    await _opens(s, hers, s.carol)
    await _ends(s, hers, "不客气。")
    assert (child.status, child.summary) == ("done", "页面改成两步，已经部署测试")


async def _two_waiting(s) -> tuple[WorkTask, Task, Task, Task]:
    """暂停前 alice、carol 各补了话，继续之后：bob 在跑的一轮、排着的她们两轮。"""
    child = await _child(s)
    child.reviewer_user_id = s.carol.id
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.alice, "按钮改成蓝色")
    assert await execute.resume(s.db, child, s.carol, "辛苦了")
    await s.db.commit()
    await _pause(s, child)
    his, first, second = await _continue(s, child)
    return child, his, first, second


@pytest.mark.parametrize("status", ["error", "stopped"])
async def test_his_failure_is_not_covered_by_a_passing_remark(db_session, monkeypatch, status):
    """代表人那一轮没做成：后面别人随口一句不算交付，照旧停下等人。"""
    s = await _ready(db_session, monkeypatch)
    child, his, first, second = await _two_waiting(s)
    await _ends(s, his, "模型报错", status, error_code="claude_error")
    for turn, who in ((first, s.alice), (second, s.carol)):
        await _opens(s, turn, who)
        await _ends(s, turn, "不客气。")
    assert child.status == "waiting" and "模型报错" in child.waiting_on["human_text"]
    assert not (child.delivery or {}).get("unsettled")


async def test_a_lost_turn_is_awaited_even_if_the_last_one_fails(db_session, monkeypatch):
    """代表人那一轮断了还没重来：alice 交付、carol 报错都不算有了结果，等他那一轮做完。"""
    s = await _ready(db_session, monkeypatch)
    child, his, first, second = await _two_waiting(s)
    await _ends(s, his, "断了", "error", error_code="RelayError")
    (again,) = [t for t in await _left(s, child) if t.id not in (his.id, first.id, second.id)]
    await _opens(s, first, s.alice)
    await _ends(s, first, f"{child.code} 完成：按钮改成蓝色了")
    await _opens(s, second, s.carol)
    await _ends(s, second, "模型报错", "error", error_code="claude_error")
    assert child.status == "waiting" and child.waiting_on["kind"] == "queue"
    await _opens(s, again)
    await _ends(s, again, f"{child.code} 完成：都做好了")
    assert (child.status, child.summary) == ("done", "都做好了")


async def _form(s, row: WorkTask, turn: Task, person, key: str = "API_KEY") -> CredentialRequest:
    """`turn` 这一轮给 `person` 发的凭证表单。"""
    form = CredentialRequest(
        origin_task_id=turn.id,
        user_id=person.id,
        bot_id=row.assignee_bot_id,
        origin_kind="chat",
        origin_chat_id=f"work:{row.code}",
        origin_chat_type="single",
        fields=[{"key": key, "label": "k", "secret": True}],
        save=True,
        expires_at=now() + timedelta(hours=1),
    )
    s.db.add(form)
    await s.db.commit()
    return form


async def _fills(s, form: CredentialRequest, person) -> None:
    values = {form.fields[0]["key"]: "k-778899"}
    filled = await credentials.submit(s.db, s.cipher, form.id, actor_id=person.id, values=values)
    assert filled.status == "saved"
    await s.db.commit()


async def test_an_open_form_still_holds_the_delivery(db_session, monkeypatch):
    """代表人那一轮发了凭证表单、只回了一句：他在别人那一轮跑着时填完，轮到时以他的身份接着做完。"""
    s = await _ready(db_session, monkeypatch)
    child, his, first, second = await _two_waiting(s)
    form = await _form(s, child, his, s.bob)
    await _ends(s, his, "请先填一下表单。")
    assert child.delivery["unsettled"]["waiting"]
    await _opens(s, first, s.alice)
    await _fills(s, form, s.bob)
    await _ends(s, first, "不客气。")
    await _opens(s, second, s.carol)
    await _ends(s, second, "不客气。")
    (resumed,) = [t for t in await _left(s, child) if t.id not in (his.id, first.id, second.id)]
    assert resumed.user_id == s.bob.id and "API_KEY" in resumed.payload["work_note"]
    await _opens(s, resumed)
    await _ends(s, resumed, f"{child.code} 完成：接好了")
    assert (child.status, child.summary) == ("done", "接好了")


@pytest.mark.parametrize("ending", ["error", "stuck"])
async def test_an_edit_does_not_cover_his_failure(db_session, monkeypatch, ending):
    """只有暂停期间 carol 改了要求：代表人那一轮没做成，她那一轮随口一句也不算交付。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    child.reviewer_user_id = s.carol.id
    await _stopped(s, child)
    await _pause(s, child)
    await people._tell(s.db, child, s.carol, "carol把要求改成三步")
    await s.db.commit()
    his, hers = await _continue(s, child)
    assert hers.user_id == s.carol.id and "三步" in hers.payload["work_note"]
    if ending == "error":
        await _ends(s, his, "缺权限", "error", error_code="claude_error")
    else:
        await _ends(s, his, f"{child.code} 卡住：缺权限")
    await _opens(s, hers, s.carol)
    await _ends(s, hers, "不客气。")
    assert child.status == "waiting" and "缺权限" in child.waiting_on["human_text"]


async def test_an_edit_during_the_pause_does_not_undo_the_delivery(db_session, monkeypatch):
    """暂停前 alice 补了话、暂停期间 carol 改了要求：等 carol 那轮也做完才交付，结论是 alice 的。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    child.reviewer_user_id = s.carol.id
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.alice, "按钮改成蓝色")
    await s.db.commit()
    await _pause(s, child)
    await people._tell(s.db, child, s.carol, "carol把要求改成三步")
    await s.db.commit()
    his, hers, last = await _continue(s, child)
    await _ends(s, his, f"{child.code} 完成：两步")
    await _opens(s, hers, s.alice)
    await _ends(s, hers, f"{child.code} 完成：按钮也改成蓝色了")
    assert child.status == "waiting"
    assert last.user_id == s.carol.id and "三步" in last.payload["work_note"]
    await _opens(s, last, s.carol)
    await _ends(s, last, "已经是三步了。")
    assert (child.status, child.summary) == ("done", "按钮也改成蓝色了")


async def test_the_platforms_own_words_are_not_hers(db_session, monkeypatch):
    """她的消息撤回了：平台写在她那一轮前面的「你上一轮刚交付过」不当成她说的话再交一次。"""
    s = await _ready(db_session, monkeypatch)
    child, his, first, second = await _two_waiting(s)
    await _ends(s, his, f"{child.code} 完成：两步")
    await s.db.refresh(first)
    assert "刚交付过" in first.payload["work_note"]

    async def withdrawn(*_):
        return True

    monkeypatch.setattr(turns, "_withdrawn", withdrawn)
    await turns.keep(s.db, child, first)
    assert not turns.has_apart(child)


async def _edited_while_paused(s) -> tuple[WorkTask, Task, Task]:
    """暂停期间 carol 改了要求，继续之后：bob 在跑的一轮、排着的她那一轮。"""
    child = await _child(s)
    child.reviewer_user_id = s.carol.id
    await _stopped(s, child)
    await _pause(s, child)
    await people._tell(s.db, child, s.carol, "carol把要求改成三步")
    await s.db.commit()
    his, hers = await _continue(s, child)
    return child, his, hers


async def test_a_form_filled_within_the_turn_is_not_lost(db_session, monkeypatch):
    """代表人那一轮还没结束他就填了表单：不拿「请先填一下」当结果，轮到时接着做。"""
    s = await _ready(db_session, monkeypatch)
    child, his, hers = await _edited_while_paused(s)
    await _fills(s, await _form(s, child, his, s.bob), s.bob)
    await _ends(s, his, "请先填一下表单。")
    await _opens(s, hers, s.carol)
    await _ends(s, hers, "不客气。")
    (resumed,) = [t for t in await _left(s, child) if t.id not in (his.id, hers.id)]
    assert child.status == "waiting" and resumed.user_id == s.bob.id
    assert resumed.payload["work_trigger"] == "credential"


async def test_only_the_form_still_open_is_waited_for(db_session, monkeypatch):
    """同一轮发了两张表单、只填了第一张：照旧等第二张。"""
    s = await _ready(db_session, monkeypatch)
    child, his, hers = await _edited_while_paused(s)
    await _fills(s, await _form(s, child, his, s.bob), s.bob)
    await _form(s, child, his, s.bob, "OTHER_KEY")
    await _ends(s, his, "请先填一下表单。")
    await _opens(s, hers, s.carol)
    await _ends(s, hers, "不客气。")
    assert child.waiting_on["credential"]["keys"] == ["OTHER_KEY"]
    assert not [t for t in await _left(s, child) if t.id not in (his.id, hers.id)]


@pytest.mark.parametrize("late", [False, True])
async def test_filling_a_form_does_not_lend_the_right_to_write(db_session, monkeypatch, late):
    """旁人自己补的话要他填凭证：填完接着做的一轮照旧不能写业务系统，中间有没有别人的一轮都一样。"""
    s = await _ready(db_session, monkeypatch)
    dave = await _person(s.db, "dave")
    child = await _child(s)
    child.reviewer_user_id = s.carol.id
    await _stopped(s, child)
    assert await execute.resume(s.db, child, dave, SAID)
    await s.db.commit()
    await _pause(s, child)
    await people._tell(s.db, child, s.carol, "carol把要求改成三步")
    await s.db.commit()
    his, first, second = await _continue(s, child)
    assert [first.user_id, second.user_id] == [dave.id, s.carol.id]
    for stopped in await _turns(s.db, child):
        if stopped.cancel_requested_at is not None:
            stopped.status = "cancelled"
    await _ends(s, his, "看过了。")
    await _opens(s, first, dave)
    form = await _form(s, child, first, dave)
    await _ends(s, first, "请先填一下表单。")
    await _opens(s, second, s.carol)
    if not late:
        await _fills(s, form, dave)
    await _ends(s, second, "不客气。")
    if late:
        await _fills(s, form, dave)
    (resumed,) = [t for t in await _left(s, child) if t.id not in (his.id, first.id, second.id)]
    assert resumed.user_id == dave.id
    assert await work_writes.refused(s.db, child, dave.id, resumed.payload)


async def test_an_edit_survives_a_delivery_while_held(db_session, monkeypatch):
    """等批准时暂停、carol 改了要求：之后代表人的一轮直接交付，她改的也要先处理。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    child.reviewer_user_id = s.carol.id
    await _stopped(s, child)
    service.ask_approve(child, s.bob.id, "删表")
    await _pause(s, child)
    await people._tell(s.db, child, s.carol, "carol把要求改成三步")
    bot = await s.db.get(Bot, child.assignee_bot_id)
    await control.resume(s.db, child, s.bob, bot, where="任务页")
    github_hooks._queue(child, now(), "PR 有冲突")
    await s.db.commit()
    assert await github_hooks._lead_wakes(s.db, now(), github_hooks.Config()) == 1
    await s.db.refresh(child)
    assert service.holds(child)
    (his,) = await _left(s, child)
    s.row = child
    await _opens(s, his)
    await _ends(s, his, f"{child.code} 完成：不用删了")
    (hers,) = await _left(s, child)
    assert hers.user_id == s.carol.id and "三步" in hers.payload["work_note"]
    await _opens(s, hers, s.carol)
    await _ends(s, hers, "已经是三步了。")
    assert (child.status, child.summary) == ("done", "不用删了")


@pytest.mark.parametrize("ending", ["done", "error"])
async def test_words_on_a_subtask_do_not_cover_his_turn(db_session, monkeypatch, ending):
    """暂停期间 alice 改了要求、carol 在下级事上说了话：两人那两轮都做完才收尾，结论还在。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    asked = await _question_below(s, child, s.carol)
    await _stopped(s, child)
    await _pause(s, child)
    await people._tell(s.db, child, s.alice, "alice把要求改成三步")
    await execute.tell_parent(s.db, asked, s.carol, SAID)
    await s.db.commit()
    his, first, second = await _continue(s, child)
    assert {first.user_id, second.user_id} == {s.alice.id, s.carol.id}
    if ending == "done":
        await _ends(s, his, f"{child.code} 完成：三步都好了")
    else:
        await _ends(s, his, "缺权限", "error", error_code="claude_error")
    for turn in (first, second):
        assert child.status == "waiting"
        await _opens(s, turn, await s.db.get(User, turn.user_id))
        await _ends(s, turn, "不客气。")
    if ending == "done":
        assert (child.status, child.summary) == ("done", "三步都好了")
    else:
        assert child.status == "waiting" and "缺权限" in child.waiting_on["human_text"]


@pytest.mark.parametrize("ending", ["done", "error"])
async def test_words_added_after_continuing_do_not_cover_his_turn(db_session, monkeypatch, ending):
    """继续之后代表人那一轮还在跑，又有人补了话：等最后一轮也做完才收尾，他的结论还在。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    child.reviewer_user_id = s.carol.id
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.alice, "按钮改成蓝色")
    await s.db.commit()
    await _pause(s, child)
    his, first = await _continue(s, child)
    assert await execute.resume(s.db, child, s.carol, "辛苦了")
    await s.db.commit()
    (last,) = [t for t in await _left(s, child) if t.id not in (his.id, first.id)]
    if ending == "done":
        await _ends(s, his, f"{child.code} 完成：两步")
    else:
        await _ends(s, his, "缺权限", "error", error_code="claude_error")
    for turn, who in ((first, s.alice), (last, s.carol)):
        assert child.status == "waiting"
        await _opens(s, turn, who)
        await _ends(s, turn, "不客气。")
    if ending == "done":
        assert (child.status, child.summary) == ("done", "两步")
    else:
        assert child.status == "waiting" and "缺权限" in child.waiting_on["human_text"]


async def test_two_failing_edits_do_not_take_turns_forever(db_session, monkeypatch):
    """暂停期间两个人改了要求，两人那两轮都报错：停下等人，不轮着一直重排。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    child.reviewer_user_id = s.carol.id
    await _stopped(s, child)
    await _pause(s, child)
    await people._tell(s.db, child, s.carol, "carol把要求改成三步")
    await people._tell(s.db, child, s.alice, "alice把按钮改成蓝色")
    await s.db.commit()
    his, *_ = await _continue(s, child)
    await _ends(s, his, f"{child.code} 完成：两步")
    ran = {his.id}
    for _ in range(8):
        found = [t for t in await _left(s, child) if t.id not in ran]
        if not found:
            break
        await _opens(s, found[0], await s.db.get(User, found[0].user_id))
        await _ends(s, found[0], "模型报错", "error", error_code="claude_error")
        ran.add(found[0].id)
    assert len(ran) == 3 and child.status == "waiting" and child.waiting_on["kind"] == "human"


async def test_a_lead_waiting_for_a_form_is_not_talked_over(db_session, monkeypatch):
    """牵头的：代表人那一轮发了表单，停下的讨论先留着，不让任务忘了在等他填。"""
    s = await _ready(db_session, monkeypatch)
    await _says(s, SAID, s.carol)
    await _pause(s, s.row)
    (his,) = await _continue(s, s.row)
    await _form(s, s.row, his, s.bob)
    await _ends(s, his, "请先填一下表单。")
    assert s.row.waiting_on["credential"] and turns.has_apart(s.row)
    assert not [t for t in await _left(s, s.row) if t.id != his.id]


@pytest.mark.parametrize("mine", [True, False])
async def test_a_recheck_keeps_who_was_waiting(db_session, monkeypatch, mine):
    """登记了等审批之后又有别人的一轮：到点复查仍以登记那一轮的身份做。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    await s.db.commit()
    await _pause(s, child)
    his, hers = await _continue(s, child)
    if not mine:
        await _ends(s, his, "看过了。")
        await _opens(s, hers, s.carol)
    await wakeups.wait_approval(s.db, child, what="批退款", bot_id=s.staff.id, now=now())
    if mine:
        await _ends(s, his, "在等审批。")
        await _opens(s, hers, s.carol)
        await _ends(s, hers, "不客气。")
    else:
        await _ends(s, hers, "在等审批。")
        assert await execute.resume(s.db, child, s.bob, "进展怎么样")  # 之后又有代表人的一轮
        await s.db.commit()
        (more,) = [t for t in await _left(s, child) if t.id not in (his.id, hers.id)]
        await _opens(s, more)
        await _ends(s, more, "还在等审批。")
    assert child.waiting_on["kind"] == "approval"
    later = now() + timedelta(hours=3)
    assert await wakeups._recheck_approval(s.db, child, later, "")
    again = (await _left(s, child))[-1]
    assert again.payload["work_trigger"] == "approval"
    assert again.user_id == (s.bob.id if mine else s.carol.id)
    refused = await work_writes.refused(s.db, child, again.user_id, again.payload)
    assert refused == (not mine)
