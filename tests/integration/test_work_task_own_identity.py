"""代表人锁定（开发类任务固定技术负责人）时，别人的话、别人开的工不借代表人的身份；没开口的人，
别人替他答了、调度员替他记了完成，也不借他的身份。"""

from __future__ import annotations

import pytest
from sqlalchemy import delete, select

from coreman.core.chat import dispatch
from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    OutboxItem,
    Task,
    UserIdentity,
    UserReached,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
)
from coreman.core.systems_catalog import work_writes
from coreman.core.work_tasks import (
    agent_tools,
    control,
    delivery,
    execute,
    flow,
    folding,
    people,
    results,
    service,
    tools,
    turns,
    wakeups,
)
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
    assert await flow.said_by(s.db, child) == (s.carol.id if spoke else None)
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
    assert await flow.said_by(s.db, child) == s.alice.id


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
    assert await flow.said_by(s.db, child) is None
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
    assert await flow.said_by(s.db, child) is None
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
    assert child.status == "waiting" and await flow.said_by(s.db, child) == s.carol.id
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
    assert await flow.said_by(s.db, child) == s.alice.id


async def _continue(s, row: WorkTask) -> Task:
    """bob 点了「继续推进」、他那一轮开始了：只有他那一轮。"""
    for stopped in await _turns(s.db, row):
        stopped.status = "cancelled"
    bot = await s.db.get(Bot, row.assignee_bot_id)
    await control.resume(s.db, row, s.bob, bot, where="任务页")
    await s.db.commit()
    (his,) = await _left(s, row)
    s.row = row
    await _opens(s, his)
    await s.db.refresh(row)
    assert await _left(s, row) == [] and his.user_id == s.bob.id
    return his


async def _asked(s) -> list[str]:
    """私聊里请谁再说一次。"""
    sent = await s.db.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("%:say_again")).order_by(OutboxItem.id)
    )
    return [str(item.target["recipient_user_id"]) for item in sent]


async def _reminder(s) -> str:
    """请他再说一次的那条写了什么。"""
    item = await s.db.scalar(select(OutboxItem).where(OutboxItem.dedupe_key.like("%:say_again")))
    return item.payload["markdown"]


async def _reached(s, person) -> None:
    s.db.add(
        UserReached(bot_id=s.lead.id, user_id=person.id, platform_chat_id=f"oc_{person.login_name}")
    )
    await s.db.commit()


@pytest.mark.parametrize("running", [True, False])
async def test_words_stopped_by_a_pause_are_asked_for_again(db_session, monkeypatch, running):
    """carol 补的话还没做完就暂停了：不并进代表人那一轮，继续后私聊请她再说一次。"""
    s = await _ready(db_session, monkeypatch)
    await _reached(s, s.carol)
    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    await s.db.commit()
    if running:
        (hers,) = await _turns(s.db, child)
        s.row = child
        await _opens(s, hers, s.carol)
    await _pause(s, child)
    assert await _asked(s) == []
    his = await _continue(s, child)
    assert SAID not in his.payload["work_note"]
    # 他那一轮正在做，这时她说话任务还接不了：做完再请。
    assert await _asked(s) == []
    await _ends(s, his, f"{child.code} 完成：两步")
    assert (child.status, child.summary) == ("done", "两步")
    assert await _asked(s) == [str(s.carol.id)] and "say_again" not in child.delivery
    assert "已经交付" in await _reminder(s)


async def test_a_discussion_stopped_by_a_pause_is_asked_for_again(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await _reached(s, s.carol)
    await _says(s, SAID, s.carol)
    await _pause(s, s.row)
    his = await _continue(s, s.row)
    assert SAID not in his.payload["work_note"] and "work_mode" not in his.payload
    await _ends(s, his, "接着推。")
    assert await _asked(s) == [str(s.carol.id)]
    assert "再说一次" in await _reminder(s)


async def test_the_principals_own_words_still_join_the_continued_turn(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await _says(s, "接着做第二步", s.bob)
    await _pause(s, s.row)
    his = await _continue(s, s.row)
    assert "接着做第二步" in his.payload["work_note"] and await _asked(s) == []


async def test_withdrawn_words_are_not_asked_for_again(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await _reached(s, s.carol)
    await _says(s, SAID, s.carol)
    await _pause(s, s.row)

    async def withdrawn(*_):
        return True

    monkeypatch.setattr(turns, "_withdrawn", withdrawn)
    await _ends(s, await _continue(s, s.row), "接着推。")
    assert await _asked(s) == []


async def test_github_news_her_turn_carried_is_not_lost(db_session, monkeypatch):
    """她那一轮带着平台告诉它的动静：她的话不并，动静照样交给继续推进那一轮。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    assert await execute.resume(s.db, child, s.carol, SAID)
    (hers,) = await _turns(s.db, child)
    hers.payload = {**hers.payload, turns.SAID_KEY: [{"news": "PR 有冲突"}]}
    await s.db.commit()
    await _pause(s, child)
    his = await _continue(s, child)
    assert "PR 有冲突" in his.payload["work_note"] and SAID not in his.payload["work_note"]


async def test_an_answer_stopped_by_a_pause_comes_back_as_hers(db_session, monkeypatch):
    """carol 答了问她的、那一轮还没做就暂停了：不用她重说，继续后仍以她的身份交回。"""
    s = await _ready(db_session, monkeypatch)
    await _reached(s, s.carol)
    child = await _asks(s, s.carol)
    await _stopped(s, s.row)
    s.row.waiting_on = {"kind": "task", "codes": [child.code], "human_text": "等答复"}
    before = child.ask, child.status
    option = child.ask["options"][0]["key"]
    await execute.answer(
        s.db, child, s.carol, ask_id=child.ask["id"], option=option, text="", channel="web"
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
    (hers,) = await _turns(s.db, s.row)
    assert hers.user_id == s.carol.id
    await _pause(s, s.row)
    his = await _continue(s, s.row)
    assert child.code not in str(his.payload["work_triggered_by"]) and await _asked(s) == []
    await _ends(s, his, "接着推。")
    (again,) = [t for t in await _left(s, s.row) if t.id != his.id]
    assert again.user_id == s.carol.id and child.code in again.payload["work_note"]


async def _comment_on(s, person, **how) -> tuple[WorkTask, Task]:
    """他补的话带起来的一轮，还排着。"""
    child = await _child(s)
    await _stopped(s, child)
    await execute._hand_back(s.db, child, person, SAID, **how)
    await s.db.commit()
    (turn,) = await _turns(s.db, child)
    return child, turn


async def test_the_reminder_waits_until_the_task_can_take_her_words(db_session, monkeypatch):
    """bob 那一轮停在等人批准，她补话接不了：先不请，能接了再请。"""
    s = await _ready(db_session, monkeypatch)
    await _reached(s, s.carol)
    child, _ = await _comment_on(s, s.carol)
    await _pause(s, child)
    await _continue(s, child)
    child.status, child.ask = "waiting", {"id": "a", "kind": "approve", "holds": True}
    await turns.ask_again(s.db, child, "")
    assert await _asked(s) == [] and child.delivery["say_again"]
    child.ask, child.waiting_on = None, {"kind": "human", "human_text": "要人定"}
    await turns.ask_again(s.db, child, "")
    assert await _asked(s) == [str(s.carol.id)] and "say_again" not in child.delivery


async def test_a_discussion_with_the_principal_asks_everyone_again(db_session, monkeypatch):
    """讨论里也有代表人自己的话：一起没留下，一起请。"""
    s = await _ready(db_session, monkeypatch)
    for person in (s.carol, s.bob):
        await _reached(s, person)
    await _says(s, SAID, s.carol)
    (turn,) = await _turns(s.db, s.row)
    turn.payload = {**turn.payload, "work_speakers": [str(s.carol.id), str(s.bob.id)]}
    await s.db.commit()
    await _pause(s, s.row)
    await _ends(s, await _continue(s, s.row), "接着推。")
    assert sorted(await _asked(s)) == sorted([str(s.carol.id), str(s.bob.id)])


@pytest.mark.parametrize("trigger", ["comment", "resume"])
async def test_what_was_already_written_reaches_the_continued_turn(
    db_session, monkeypatch, trigger
):
    """她点了确认卡、平台已经执行，续接的一轮照搬了原来那轮的载荷：结果交给继续推进那一轮，不请她
    重说，免得再写一遍。"""
    s = await _ready(db_session, monkeypatch)
    await _reached(s, s.carol)
    await _says(s, SAID, s.carol)
    (hers,) = await _turns(s.db, s.row)
    kept = {k: v for k, v in hers.payload.items() if k not in ("work_mode", "work_speakers")}
    kept |= {turns.WORDS_KEY: [str(s.carol.id)], "work_trigger": trigger}
    hers.payload = {**kept, next(iter(turns.RESULTS)): "已写入 3 条"}
    await s.db.commit()
    await _pause(s, s.row)
    his = await _continue(s, s.row)
    assert "已写入 3 条" in his.payload["work_note"]
    await _ends(s, his, "接着推。")
    assert await _asked(s) == []


async def test_everyone_in_the_batch_is_asked_again(db_session, monkeypatch):
    """群里一批话有需求负责人的、也有代表人的，以需求负责人的身份做：停下后两个人都请。"""
    s = await _ready(db_session, monkeypatch)
    for person in (s.alice, s.bob):
        await _reached(s, person)
    await _says(s, SAID, s.alice)
    (hers,) = await _turns(s.db, s.row)
    event = hers.inbound_event_id
    hers.status = "cancelled"
    await dispatch.hand_off(
        s.db,
        s.row,
        event_id=event,
        requester_pid=hers.payload["platform_user_id"],
        note="bob：旧字段先保留\nalice：导出加分页",
        dedupe="batch",
        act_as=(str(s.alice.id), "alice"),
        spoke=[str(s.bob.id), str(s.alice.id)],
    )
    await s.db.commit()
    await _pause(s, s.row)
    his = await _continue(s, s.row)
    assert "旧字段先保留" not in his.payload["work_note"]
    await _ends(s, his, "接着推。")
    assert sorted(await _asked(s)) == sorted([str(s.alice.id), str(s.bob.id)])


async def test_his_own_words_in_the_group_are_not_set_apart(db_session, monkeypatch):
    """代表人自己也是需求负责人：他在群里说的照旧和别的合在一轮。"""
    s = await _ready(db_session, monkeypatch)
    await _says(s, "先看一下", s.bob)
    (his,) = await _turns(s.db, s.row)
    event, pid = his.inbound_event_id, his.payload["platform_user_id"]
    his.status = "cancelled"
    me = (str(s.bob.id), "bob")
    await dispatch.hand_off(
        s.db, s.row, event_id=event, requester_pid=pid, note="x", dedupe="me", act_as=me
    )
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    assert turns.WORDS_KEY not in turn.payload


async def test_words_folded_into_a_withdrawn_message_are_asked_for(db_session, monkeypatch):
    """第一句撤回了，后来并进同一轮的第二句没有撤回：仍请他再说一次。"""
    s = await _ready(db_session, monkeypatch)
    await _reached(s, s.alice)
    await _says(s, "第一句", s.alice)
    await _says(s, "第二句", s.alice)
    (_,) = await _turns(s.db, s.row)
    await _pause(s, s.row)

    async def withdrawn(*_):
        return True

    monkeypatch.setattr(turns, "_withdrawn", withdrawn)
    await _ends(s, await _continue(s, s.row), "接着推。")
    assert await _asked(s) == [str(s.alice.id)]


async def test_what_the_platform_put_first_outlives_her_words(db_session, monkeypatch):
    """她那一轮最前面平台交代的一段，暂停后仍交给继续推进那一轮。"""
    s = await _ready(db_session, monkeypatch)
    await _says(s, SAID, s.alice)
    (hers,) = await _turns(s.db, s.row)
    folding.head(hers, "你上一轮刚交付过：做好了")
    await s.db.commit()
    await _pause(s, s.row)
    note = (await _continue(s, s.row)).payload["work_note"]
    assert "你上一轮刚交付过" in note and SAID not in note


@pytest.mark.parametrize("lead", [True, False])
async def test_an_answer_goes_with_the_turn_when_nobody_would_call_again(
    db_session, monkeypatch, lead
):
    """答复那一轮并进过别的事，或任务不牵头（放回去没人再叫）：都交给继续推进那一轮。"""
    s = await _ready(db_session, monkeypatch)
    row = s.row if lead else await _child(s)
    await _stopped(s, row)
    await execute._hand_back(s.db, row, s.alice, "只做第一步", answered=True)
    (hers,) = await _turns(s.db, row)
    extra = {turns.ORIGINAL_KEY: "只做第一步"} if lead else {}
    hers.payload = {**hers.payload, "work_trigger": "resume", **extra}
    await s.db.commit()
    await _pause(s, row)
    assert "只做第一步" in (await _continue(s, row)).payload["work_note"]


async def test_later_words_do_not_jump_ahead_of_an_earlier_change(db_session, monkeypatch):
    """先补一句、再改要求、又补一句：第三句排在改要求之后。"""
    s = await _ready(db_session, monkeypatch)
    await _says(s, "一一", s.alice)
    await people._tell(s.db, s.row, s.alice, "二二")
    await _says(s, "三三", s.alice)
    notes = [str(turn.payload["work_note"]) for turn in await _turns(s.db, s.row)]
    assert [next(w for w in ("一一", "二二", "三三") if w in note) for note in notes] == [
        "一一",
        "二二",
        "三三",
    ]


@pytest.mark.parametrize("how", ["answered", "approved", "trying"])
async def test_a_clicked_answer_is_not_casual_words(db_session, monkeypatch, how):
    """她答了任务自己的卡：卡已经收走，答复交给继续推进那一轮。"""
    s = await _ready(db_session, monkeypatch)
    await _reached(s, s.carol)
    child, _ = await _comment_on(s, s.carol, **{how: True})
    await _pause(s, child)
    his = await _continue(s, child)
    assert SAID in his.payload["work_note"]
    await _ends(s, his, f"{child.code} 完成：两步")
    assert await _asked(s) == []


async def test_changed_requirements_reach_the_continued_turn(db_session, monkeypatch):
    """需求负责人在任务页改了要求：要求已经改了，继续推进那一轮要看得到。"""
    s = await _ready(db_session, monkeypatch)
    child = await _child(s)
    await _stopped(s, child)
    child.requester_user_id = s.alice.id
    await people._tell(s.db, child, s.alice, "alice改了要求：只做第一步")
    await s.db.commit()
    await _pause(s, child)
    his = await _continue(s, child)
    assert "只做第一步" in his.payload["work_note"]


async def test_casual_words_do_not_join_an_answer(db_session, monkeypatch):
    """她答了卡，又随口补了一句：各排各的，暂停时只有补的那句要重说。"""
    s = await _ready(db_session, monkeypatch)
    await _reached(s, s.carol)
    child, _ = await _comment_on(s, s.carol, answered=True)
    child.requester_user_id = s.carol.id
    await execute._hand_back(s.db, child, s.carol, "再看看日志")
    await s.db.commit()
    first, second = await _turns(s.db, child)
    assert turns.WORDS_KEY not in first.payload and second.payload[turns.WORDS_KEY]
    await _pause(s, child)
    his = await _continue(s, child)
    assert SAID in his.payload["work_note"] and "再看看日志" not in his.payload["work_note"]


async def test_casual_words_redone_after_a_break_are_still_casual(db_session, monkeypatch):
    """她补的那一轮断了重来、这时暂停：仍是她随口说的，不并进代表人那一轮。"""
    s = await _ready(db_session, monkeypatch)
    child, hers = await _comment_on(s, s.carol)
    await _ran(s, child, hers)
    hers.status = "failed"
    child.status = "waiting"
    child.waiting_on = {"kind": "retry", "turns": [hers.id], "human_text": "等重来"}
    await s.db.commit()
    assert await wakeups._redo_lost(s.db, child, trigger="retry", head="断了", detail={})
    await s.db.commit()
    again = (await _turns(s.db, child))[-1]
    assert again.id != hers.id and again.user_id == s.carol.id and again.payload[turns.WORDS_KEY]
    await _pause(s, child)
    assert SAID not in (await _continue(s, child)).payload["work_note"]


async def test_a_cancelled_task_asks_nobody(db_session, monkeypatch):
    """继续后又取消了：不再请人重说。"""
    s = await _ready(db_session, monkeypatch)
    await _reached(s, s.carol)
    await _says(s, SAID, s.carol)
    await _pause(s, s.row)
    his = await _continue(s, s.row)
    await service.cancel(s.db, s.row, s.bob, "不做了")
    await s.db.commit()
    await _ends(s, his, "停了", "stopped")
    assert s.row.status == "cancelled" and await _asked(s) == []


async def test_words_of_several_people_are_not_folded_into_one_speaker(db_session, monkeypatch):
    """几个人的话那一轮断了，后面排着其中一人的一轮：不并，免得漏请别人。"""
    s = await _ready(db_session, monkeypatch)
    child, hers = await _comment_on(s, s.carol)
    assert await turns._folds_into(s.db, hers, hers)
    hers.payload = {**hers.payload, turns.WORDS_KEY: [str(s.bob.id), str(s.carol.id)]}
    assert not await turns._folds_into(s.db, hers, hers)
    # 断了并进排着的一轮时，说话的人合起来。
    child.requester_user_id = s.carol.id
    hers.status = "running"
    await s.db.commit()
    await execute._hand_back(s.db, child, s.carol, "再看看日志")
    await s.db.commit()
    assert await turns.merge(s.db, child, hers)
    (later,) = [turn for turn in await _turns(s.db, child) if turn.id != hers.id]
    assert later.payload[turns.WORDS_KEY] == [str(s.bob.id), str(s.carol.id)]
    assert SAID in later.payload["work_note"]


@pytest.mark.parametrize("status", ["running", "failed", "queued"])
async def test_an_answer_half_done_says_so(db_session, monkeypatch, status):
    """答复那一轮已经在做、断了等重来时暂停：继续后告诉员工先核对，不重复做。"""
    s = await _ready(db_session, monkeypatch)
    await _says(s, SAID, s.alice)
    (hers,) = await _turns(s.db, s.row)
    note = "### T-9 查一下\n好\n" + turns.RESULT_END.format("T-9")
    drop = (turns.WORDS_KEY, turns.OTHERS_KEY, turns.ORIGINAL_KEY)
    kept = {k: v for k, v in hers.payload.items() if k not in drop}
    hers.payload = {**kept, "work_trigger": "resume", "work_note": note}
    hers.status = status
    await turns.keep(s.db, s.row, hers)
    assert ("做到一半" in str(s.row.delivery)) is (status != "queued") and "T-9" in str(
        s.row.delivery
    )


@pytest.mark.parametrize(
    "by", ["carol", "carol_in_chat", "carol_in_batch", "for_her", "closed_by_lead"]
)
async def test_work_is_handed_out_as_her_only_if_she_answered(db_session, monkeypatch, by):
    """问过 carol 的卡：她自己答的才能以她的身份派活；别人代答、调度员记成完成的不行。"""
    s = await _ready(db_session, monkeypatch)
    child = await _asks(s, s.carol)
    if by == "carol_in_batch":
        # 和代表人同一批说的，那一轮以代表人的身份做。
        s.turn.payload = {**s.turn.payload, turns.HEARD_KEY: [str(s.bob.id), str(s.carol.id)]}
    if by == "carol_in_chat":
        await _stopped(s, s.row)
        await _says(s, "按天", s.carol)
        (s.turn,) = await _turns(s.db, s.row)
    if by.startswith("c") and by != "carol":
        made = await _call(s, "resolve_task", code=child.code, result="按天")
        assert made["ok"], made
    else:
        who = s.carol if by == "carol" else s.alice
        child.status, child.ask = "done", None
        service.human_event(s.db, child, who, "answer", "按天", {"by": str(who.id)})
    await s.db.commit()
    found = await delivery.approver(s.db, s.row, str(s.carol.id), himself=True)
    hers = by.startswith("carol")
    assert (found.id if found else None) == (s.carol.id if hers else None)
