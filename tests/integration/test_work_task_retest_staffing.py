"""上线前的复测派给谁：挑人时跳过不合适的；没人可派时叫牵头的员工安排，它正忙、停着、叫不起来时怎么办。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select, update

from coreman.core.db.models import BotAllowedUser, Task, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import retest
from tests.integration.test_work_task_delivery import PR, REPORT
from tests.integration.test_work_task_retest import STEP, _retests, _staff, _work
from tests.integration.test_work_task_ship import MERGE_CARD
from tests.integration.test_work_task_ship_github import Case, _case, _push

# ---- 平台自己挑人 ----


@pytest.mark.parametrize(
    "why",
    ["fine", "only_principal", "wrote_it", "leads", "no_help", "disabled", "not_allowed"],
)
async def test_the_first_reviewer_is_passed_over_when_he_cannot_retest(
    db_session, monkeypatch: pytest.MonkeyPatch, why: str
):
    """出评审报告的排在最前；但写过这个改动的、牵头的、不接协作的、停用的、代表人用不了的都不派，
    改派后面合适的那位：派给他们结论交不上来，只会白等到超时。"""
    case = await _case(db_session, monkeypatch, [STEP])
    first, second = await _staff(case, "e0"), await _staff(case, "e1")
    if why == "leads":
        first = case.lead
    await _work(case, first, "评审退货页面", REPORT)
    await _work(case, second, "回归退货页面", PR)
    if why == "wrote_it":
        await _work(case, first, "改退货页面", PR)
    elif why == "no_help":
        first.accept_bot_help = False
    elif why == "disabled":
        first.enabled = False
    elif why == "not_allowed":
        assert case.row.principal_user_id == case.bob.id
        db_session.add(BotAllowedUser(bot_id=first.id, user_id=case.alice.id))
    elif why == "only_principal":
        # 看的是代表人能不能用，不是提出人。
        assert case.row.requester_user_id == case.alice.id
        db_session.add(BotAllowedUser(bot_id=first.id, user_id=case.bob.id))
    await db_session.commit()
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()

    [child] = await _retests(case, question)
    chosen = first if why in ("fine", "only_principal") else second
    assert child.assignee_bot_id == chosen.id
    assert f"{chosen.name}正在测试环境复测（{child.code}）" in question.waiting_on["human_text"]


# ---- 没人可派，叫牵头的安排 ----


async def _nobody_to_send(db_session, monkeypatch: pytest.MonkeyPatch) -> tuple[Case, WorkTask]:
    """点了「合并并上线」，这件事里没有评审、测试过它的；平台还没走到复测这一步。"""
    case = await _case(db_session, monkeypatch, [STEP])
    await _work(case, await _staff(case, "e0"), "改退货页面", PR)
    case.github.pushes = [_push()]
    return case, await case.approve(MERGE_CARD, "ship_ok")


async def _asked_to_arrange(case: Case) -> list[str]:
    """为了安排复测叫牵头的员工起来的几轮，返回说明。"""
    found = await case.db.scalars(
        select(Task).where(Task.session_key == f"work:{case.row.code}").order_by(Task.id)
    )
    return [t.payload["work_note"] for t in found if t.payload.get("work_trigger") == "retest"]


async def _written_down(case: Case, question: WorkTask) -> list[str]:
    """牵头那件事的经过里，为这次复测记的几条。"""
    found = await case.db.scalars(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == case.row.id, WorkTaskEvent.kind == "comment")
        .order_by(WorkTaskEvent.id)
    )
    mine = [e for e in found if (e.agent_detail or {}).get("child") == question.code]
    assert all(f"verifies 填 {question.code}" in e.agent_detail["text"] for e in mine)
    return [e.human_text for e in mine]


@pytest.mark.parametrize("busy", ["running", "queued"])
async def test_a_busy_employee_is_asked_once_it_is_free(
    db_session, monkeypatch: pytest.MonkeyPatch, busy: str
):
    """这件事由普通员工做、正忙着别的一轮：先不叫，也不能当成叫过了；它空下来再叫，只叫一次。"""
    case, question = await _nobody_to_send(db_session, monkeypatch)
    row, waiting = case.row, case.row.waiting_on
    row.dispatcher_bot_id = None
    row.status = "in_progress" if busy == "running" else "waiting"
    row.waiting_on = None if busy == "running" else {"kind": "queue", "human_text": "排队等下一轮"}
    await db_session.commit()
    for _ in range(2):
        await case.tick(20)
        assert await _asked_to_arrange(case) == [] and question.status == "waiting"
    assert await _written_down(case, question) == []

    row.status, row.waiting_on = "waiting", waiting
    await db_session.commit()
    for _ in range(2):
        await case.tick(20)
        [note] = await _asked_to_arrange(case)
        assert "上线前要有人在测试环境复测" in note and f"verifies 填 {question.code}" in note
    assert "等牵头的 AI 员工安排测试环境复测" in question.waiting_on["human_text"]


@pytest.mark.parametrize("busy", ["running", "queued"])
async def test_a_busy_dispatcher_is_asked_right_away(
    db_session, monkeypatch: pytest.MonkeyPatch, busy: str
):
    """牵头的是调度员：它手上常常一直有事，不等它空下来，马上排在后面叫，只叫一次。"""
    case, question = await _nobody_to_send(db_session, monkeypatch)
    row = case.row
    assert row.dispatcher_bot_id == row.assignee_bot_id
    row.status = "in_progress" if busy == "running" else "waiting"
    row.waiting_on = None if busy == "running" else {"kind": "queue", "human_text": "排队等下一轮"}
    await db_session.commit()
    for _ in range(2):
        await case.tick(20)
        [note] = await _asked_to_arrange(case)
        assert f"verifies 填 {question.code}" in note


async def test_a_card_the_lead_is_waiting_on_is_not_washed_away(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """牵头的手里有张等人确认的卡，另排一轮它就作废：不叫，只记进经过，下一轮看得到。"""
    case, question = await _nobody_to_send(db_session, monkeypatch)
    ask = {"id": "a1", "kind": "confirm", "question": "可以验收了吗", "options": []}
    case.row.ask, waiting = ask, case.row.waiting_on
    await db_session.commit()
    await case.tick()
    assert await _asked_to_arrange(case) == []
    assert (case.row.ask, case.row.waiting_on) == (ask, waiting)
    assert await _written_down(case, question) == [f"{question.code} 上线前要安排测试环境复测"]
    # 记一次就够，不是每次看一眼都记。
    await case.tick(20)
    assert len(await _written_down(case, question)) == 1


async def test_a_pause_that_lands_while_looking_for_a_tester_is_kept(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """平台正在挑人时有人点了暂停：不叫醒牵头的把暂停冲掉，记进经过，继续推进后看得到。"""
    paused = {"kind": "paused", "human_text": "alice暂停了"}
    latest = retest._latest

    async def pause_first(session: Any, question_id: int, commits: dict[str, str]) -> Any:
        parent = select(WorkTask.parent_id).where(WorkTask.id == question_id).scalar_subquery()
        await session.execute(
            update(WorkTask)
            .where(WorkTask.id == parent)
            .values(status="waiting", waiting_on=paused)
            .execution_options(synchronize_session=False)
        )
        return await latest(session, question_id, commits)

    case, question = await _nobody_to_send(db_session, monkeypatch)
    monkeypatch.setattr(retest, "_latest", pause_first)
    await case.tick()
    assert await _asked_to_arrange(case) == []
    assert (case.row.status, case.row.waiting_on) == ("waiting", paused)
    assert await _written_down(case, question) == [f"{question.code} 上线前要安排测试环境复测"]


async def test_a_lead_that_cannot_be_woken_finds_it_in_its_story(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """牵头的员工停用了、叫不起来：记进经过，不能不留痕迹；一小时没有结论照样停下、不上线。"""
    case, question = await _nobody_to_send(db_session, monkeypatch)
    case.lead.enabled = False
    waiting = case.row.waiting_on
    await db_session.commit()
    await case.tick()
    assert await _asked_to_arrange(case) == [] and case.row.waiting_on == waiting
    assert await _written_down(case, question) == [f"{question.code} 上线前要安排测试环境复测"]
    assert "等牵头的 AI 员工安排测试环境复测" in question.waiting_on["human_text"]
    await case.tick(retest.LIMIT.total_seconds() + 30)
    assert question.status == "done" and case.github.sent("/dispatches") == []
