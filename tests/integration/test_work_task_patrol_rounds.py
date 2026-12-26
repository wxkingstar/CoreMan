"""巡检什么时候叫、什么时候不叫：结果没交回来的兜底、隔层还有 AI 在做的、等额度的、一轮叫几件。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update

from coreman.core.bus import tasks
from coreman.core.db.models import Task, WorkTask, WorkTaskEvent, WorkTaskRun
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import patrol
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import Decider, _age, _finish_runs, _use


async def _delegated(db_session, monkeypatch: pytest.MonkeyPatch):
    """牵头的派给员工一件事，停下等它的结果。返回 (bob, 员工们, 这一轮, 牵头的事, 子任务)。"""
    lead, _, _, bob, staff, turn, _, row = await _group(db_session, monkeypatch)
    child = await _given(db_session, row, lead, turn, {"type": "bot", "id": str(staff[0].id)})
    await _waits(db_session, row, lead, turn)
    return bob, staff, turn, row, child


async def _given(db_session, row: WorkTask, bot, turn, assignee: dict, **more) -> WorkTask:
    args = {"title": "改页面", "brief": "两步提交", "assignee": assignee, **more}
    made = await _use(db_session, row, bot, turn, "create_task", args)
    assert made.get("code"), made
    return await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))


async def _waits(db_session, row: WorkTask, bot, turn) -> None:
    assert (await _use(db_session, row, bot, turn, "wait_for", {}))["ok"]
    await _finish_runs(db_session, row)
    await db_session.commit()


async def _patrols(db_session, row: WorkTask) -> list[str]:
    """巡检给这件事排的、还没开始的几轮，返回说明。"""
    found = await db_session.scalars(
        select(Task)
        .where(Task.session_key == f"work:{row.code}", Task.status == "queued")
        .order_by(Task.id)
    )
    return [t.payload["work_note"] for t in found if t.payload.get("work_trigger") == "patrol"]


async def _tick(db_session) -> int:
    woke = await patrol.tick(db_session, utcnow())
    await db_session.commit()
    return woke


@pytest.mark.parametrize("also", [False, True], ids=["only_subtasks", "and_a_release"])
async def test_a_result_that_was_never_handed_back_wakes_the_lead(
    db_session, monkeypatch: pytest.MonkeyPatch, also: bool
):
    """在等的子任务做完了、交回那一次却丢了：没有别的会再来叫它，由巡检兜底。同时还在等别的事
    发生的也一样叫：那件事可能很久以后才有。"""
    _, _, _, row, child = await _delegated(db_session, monkeypatch)
    if also:
        event = {"key": "deployed:o/r", "what": "测试环境发布", "since": utcnow().isoformat()}
        row.waiting_on = {**row.waiting_on, "events": [event]}
    child.status, child.waiting_on = "done", None
    await _finish_runs(db_session, child)
    await _age(db_session, child, 11)
    # 刚停下的先等等：多半正在交回。
    await _age(db_session, row, 5)
    await db_session.commit()
    assert await _tick(db_session) == 0 and await _patrols(db_session, row) == []

    await _age(db_session, row, 11)
    await db_session.commit()
    assert await _tick(db_session) == 1
    [note] = await _patrols(db_session, row)
    assert f"{row.code} 在等的子任务都已经有结果，却没有交回你" in note


@pytest.mark.parametrize(
    ("below", "woken"),
    [
        (["bot"], True),
        (["human", "bot"], True),
        (["human"], False),
        (["human", "finished"], False),
        (["finished"], True),
    ],
    ids=["ai", "both", "people", "people_and_finished", "all_finished"],
)
async def test_what_a_subtask_waits_for_decides_whether_to_review_it(
    db_session, monkeypatch: pytest.MonkeyPatch, below: list[str], woken: bool
):
    """员工停下等的是自己派出去的下一层：下一层有一件还在 AI 手里就照常复盘，没做完的全在人手里才
    不催；都做完了却没人接着往下做的，也要复盘。"""
    bob, staff, turn, row, child = await _delegated(db_session, monkeypatch)
    given = {
        "bot": {"assignee": {"type": "bot", "id": str(staff[1].id)}},
        "human": {
            "assignee": {"type": "human", "id": str(bob.id)},
            "human_only": "要他本人联系",
            "human_reason": "account",
        },
    }
    given["finished"] = given["bot"]
    helper = staff[0]
    under = [await _given(db_session, child, helper, turn, **given[kind]) for kind in below]
    await _waits(db_session, child, helper, turn)
    assert set(child.waiting_on["codes"]) == {one.code for one in under}
    for kind, one in zip(below, under, strict=True):
        if kind == "finished":
            one.status, one.waiting_on = "done", None
    for one in (row, child, *under):
        await _age(db_session, one, 11)
    await db_session.commit()

    assert await _tick(db_session) == int(woken)
    notes = await _patrols(db_session, row)
    assert len(notes) == int(woken) and all(child.code in note for note in notes)


@pytest.mark.parametrize("kind", ["quota", "queue"])
async def test_a_lead_out_of_quota_or_queued_is_not_woken(
    db_session, monkeypatch: pytest.MonkeyPatch, kind: str
):
    """停着等额度恢复的、排着到时间才重来的一轮的，叫了也跑不成：到点由平台接着做，巡检不叫、也
    不往经过里记。"""
    lead, _, _, _, _, _, _, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    if kind == "quota":
        waiting = {"kind": "retry", "reason": "quota", "human_text": "等额度恢复"}
    else:
        waiting = {"kind": "queue", "human_text": "排队等下一轮开始"}
        redo = tasks.NewTask(
            bot_id=lead.id,
            kind="chat",
            session_key=f"work:{row.code}",
            payload={tasks.REDO_KEY: True},
            run_after=utcnow() + timedelta(hours=1),
        )
        await tasks.enqueue(db_session, redo)
    row.status, row.waiting_on = "waiting", waiting
    await _age(db_session, row, 60)
    await db_session.commit()
    assert await _tick(db_session) == 0
    await db_session.refresh(row)
    assert row.waiting_on == waiting and await _patrols(db_session, row) == []
    seen = await db_session.scalars(
        select(WorkTaskEvent.id).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == patrol.KIND
        )
    )
    assert list(seen) == []


async def test_a_disabled_lead_costs_no_judgement(db_session, monkeypatch: pytest.MonkeyPatch):
    """牵头的员工停用了，叫不起来：每次巡检也不为它问一遍判断模型。重新启用后照常问、照常叫。"""
    lead, _, _, _, staff, turn, _, row = await _group(db_session, monkeypatch)
    child = await _given(db_session, row, lead, turn, {"type": "bot", "id": str(staff[0].id)})
    await _waits(db_session, row, lead, turn)
    for one in (row, child):
        await _age(db_session, one, 11)
    lead.enabled = False
    await db_session.commit()
    decider = Decider(0.9)
    assert await patrol.tick(db_session, utcnow(), decider) == 0
    assert decider.calls == 0 and await _patrols(db_session, row) == []

    lead.enabled = True
    await db_session.commit()
    assert await patrol.tick(db_session, utcnow(), decider) == 1
    assert decider.calls == 1


async def test_one_round_wakes_at_most_twenty(db_session, monkeypatch: pytest.MonkeyPatch):
    """积压了很多件时分几轮叫，不一下子把调度员的队排满；排在后面的下一轮接着叫，不会漏。"""
    lead, _, alice, _, _, _, _, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "in_progress", None
    rows = [row]
    for n in range(20):
        one = WorkTask(
            title=f"目标{n}",
            status="in_progress",
            platform="feishu",
            chat_id=row.chat_id,
            tracked=True,
            dispatcher_bot_id=lead.id,
            assignee_bot_id=lead.id,
            requester_user_id=alice.id,
            principal_user_id=alice.id,
            claimed_at=utcnow(),
        )
        db_session.add(one)
        rows.append(one)
    await db_session.flush()
    for one in rows:
        one.created_at = utcnow() - timedelta(minutes=11)
    await _age(db_session, row, 11)
    await db_session.commit()

    assert await _tick(db_session) == 20
    left = [one for one in rows if not await _patrols(db_session, one)]
    assert len(left) == 1
    assert await _tick(db_session) == 1
    assert await _patrols(db_session, left[0])


async def test_a_lead_waiting_on_a_person_is_not_shown_the_same_news_twice_in_half_an_hour(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """停下等人时，刚巡检过的先不为子任务的动静再叫，满半小时才叫。"""
    lead, _, _, _, staff, turn, _, row = await _group(db_session, monkeypatch)
    child = await _given(db_session, row, lead, turn, {"type": "bot", "id": str(staff[0].id)})
    await _finish_runs(db_session, row)
    await _finish_runs(db_session, child)
    row.status, row.waiting_on = "waiting", {"kind": "human", "human_text": "等确认口径"}
    long_ago = utcnow() - timedelta(hours=2)
    await db_session.execute(
        update(WorkTaskRun).where(WorkTaskRun.work_task_id == row.id).values(started_at=long_ago)
    )
    await _age(db_session, row, 120)
    await _age(db_session, child, 40)
    # 巡检过、判断模型说不用叫的那一次。
    patrol._record(db_session, row, "看过了", woke=False)
    await db_session.flush()
    seen = await db_session.scalar(select(WorkTaskEvent).where(WorkTaskEvent.kind == patrol.KIND))
    seen.created_at = utcnow() - timedelta(minutes=25)
    await db_session.commit()
    assert await _tick(db_session) == 0 and await _patrols(db_session, row) == []

    seen.created_at = utcnow() - timedelta(minutes=31)
    await db_session.commit()
    assert await _tick(db_session) == 1
    [note] = await _patrols(db_session, row)
    assert child.code in note and "等确认口径" in note
