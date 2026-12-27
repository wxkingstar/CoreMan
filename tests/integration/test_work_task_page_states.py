"""任务页上写的现状：看着在做其实没人在做的标出来；每一步后面写在等什么，取消的不算一步。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.chat.decider import Decision
from coreman.core.db.models import BackgroundRun, Task, WorkTask, WorkTaskRun
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import patrol, service, view
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _age, _finish_runs, _use
from tests.integration.test_work_task_progress import PLAN, _person, _setup, _subtask, _tool


async def _at_work(
    db_session, bot, person, row: WorkTask, *, run: dict[str, Any], turn: dict[str, Any]
) -> Task:
    """这件标着进行中；最近一次运行的记录和它对应的那一轮各是什么样。"""
    queued = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=bot.id, kind="chat", user_id=person.id, session_key=f"work:{row.code}"
        ),
    )
    for key, value in turn.items():
        setattr(queued, key, value)
    row.status, row.waiting_on = "in_progress", None
    db_session.add(
        WorkTaskRun(
            work_task_id=row.id,
            bot_id=bot.id,
            chat_task_id=queued.id,
            session_key=f"work:{row.code}",
            trigger="dispatch",
            **run,
        )
    )
    await db_session.commit()
    return queued


def _ago(minutes: int) -> datetime:
    return utcnow() - timedelta(minutes=minutes)


@pytest.mark.parametrize("minutes", [25, 5])
@pytest.mark.parametrize("record", ["run ended", "turn ended", "turn gone"])
async def test_a_step_whose_turn_is_over_is_marked_as_not_moving(
    db_session, record: str, minutes: int
):
    """那一轮意外结束、没交付：运行记录收了尾，或回合已经结束、清掉了而记录还写着在跑，都算没人在做。"""
    lead, helper, alice, root = await _setup(db_session)
    made = await _tool(db_session, root, lead, "create_task", _subtask(helper, "拉退货明细"))
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    ended = _ago(minutes)
    over = {"status": "failed", "finished_at": ended}
    if record == "run ended":
        run = {"status": "failed", "started_at": _ago(90), "ended_at": ended}
    elif record == "turn ended":
        run = {"status": "running", "started_at": _ago(90)}
    else:
        run = {"status": "running", "started_at": ended}
    turn = await _at_work(db_session, helper, alice, child, run=run, turn=over)
    if record == "turn gone":
        await db_session.delete(turn)
        await db_session.commit()

    (doing,) = (await view.detail(db_session, root, alice))["overview"]["doing"]
    assert (doing["code"], doing["status"], doing["kind"]) == (
        child.code,
        "in_progress",
        "running",
    )
    # 从那一轮结束时算起；刚结束的多半马上接着做，不标。
    assert doing["stalled"] == ({"kind": "idle", "since": ended} if minutes == 25 else None)
    # 打开这一步自己的页面也看得到。
    own = (await view.detail(db_session, child, alice))["overview"]
    assert own["stalled"] == doing["stalled"]


@pytest.mark.parametrize("still", ["restarted", "in background"])
async def test_a_step_that_went_on_after_an_ended_turn_is_not_marked(db_session, still: str):
    """上一轮早就断了、后来又叫起来在做的，和说完话、后台命令还在跑的，都不是没人在做。"""
    lead, helper, alice, root = await _setup(db_session)
    made = await _tool(db_session, root, lead, "create_task", _subtask(helper, "拉退货明细"))
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    ended = {"status": "failed", "finished_at": _ago(60)}
    if still == "restarted":
        over = {"status": "failed", "started_at": _ago(90), "ended_at": _ago(60)}
        await _at_work(db_session, helper, alice, child, run=over, turn=ended)
        turn = {"status": "running", "started_at": _ago(30), "heartbeat_at": utcnow()}
    else:
        turn = {"status": "succeeded", "finished_at": _ago(60)}
    now_on = {"status": "running", "started_at": _ago(90)}
    latest = await _at_work(db_session, helper, alice, child, run=now_on, turn=turn)
    if still == "in background":
        db_session.add(
            BackgroundRun(
                bot_id=helper.id,
                session_key=latest.session_key,
                relay_session_id=uuid.uuid4(),
                origin_task_id=latest.id,
                owner_platform_user_id="ou_alice",
                platform="feishu",
                chat_id="oc_group",
                chat_type="group",
                deadline=utcnow() + timedelta(hours=1),
            )
        )
        await db_session.commit()
    (doing,) = (await view.detail(db_session, root, alice))["overview"]["doing"]
    assert doing["status"] == "in_progress" and doing["stalled"] is None


async def test_the_patrol_wakes_the_lead_when_a_step_has_nobody_on_it(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """巡检看到这个标记就直接叫牵头的，写明这一轮结束却没交付；没标的才由模型决定叫不叫。"""
    lead, _, alice, _, staff, turn, _, row = await _group(db_session, monkeypatch)
    task = {
        "title": "改退货页面",
        "brief": "两步提交",
        "assignee": {"type": "bot", "id": str(staff[0].id)},
    }
    made = await _use(db_session, row, lead, turn, "create_task", task)
    assert (await _use(db_session, row, lead, turn, "wait_for", {}))["ok"]
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    await _finish_runs(db_session, row)
    await _finish_runs(db_session, child)
    last = await _at_work(
        db_session,
        staff[0],
        alice,
        child,
        run={"status": "running", "started_at": _ago(90)},
        turn={"status": "failed", "finished_at": _ago(5)},
    )
    for item in (row, child):
        await _age(db_session, item, 11)

    class NotNow:
        async def should_interject(self, *_: Any, **__: Any) -> Decision:
            return Decision(probability=0.0, model="m-1", latency_ms=1)

    assert await patrol.tick(db_session, utcnow(), NotNow()) == 0
    last.finished_at = _ago(25)
    for item in (row, child):
        await _age(db_session, item, 30)
    assert await patrol.tick(db_session, utcnow(), NotNow()) == 1
    woken = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{row.code}").order_by(Task.id.desc())
    )
    assert woken.status == "queued" and child.code in woken.payload["work_note"]
    assert "⚠ 这一轮已经结束却没交付" in woken.payload["work_note"]


async def test_a_step_still_running_is_not_marked(db_session):
    lead, helper, alice, root = await _setup(db_session)
    made = await _tool(db_session, root, lead, "create_task", _subtask(helper, "拉退货明细"))
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    await _at_work(
        db_session,
        helper,
        alice,
        child,
        run={"status": "running", "started_at": _ago(90)},
        turn={"status": "running", "started_at": _ago(90), "heartbeat_at": utcnow()},
    )
    (doing,) = (await view.detail(db_session, root, alice))["overview"]["doing"]
    assert doing["stalled"] is None


async def test_each_step_says_what_it_waits_for_and_cancelled_ones_do_not_count(db_session):
    lead, helper, alice, root = await _setup(db_session)
    bob = await _person(db_session, "bob")

    async def step(title: str, assignee: dict[str, str], **extra: Any) -> WorkTask:
        task = {"title": title, "brief": "要求写全", "assignee": assignee, **extra}
        made = await _tool(db_session, root, lead, "create_task", task)
        assert "code" in made, made
        return await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))

    by_helper = {"type": "bot", "id": str(helper.id)}
    by_bob = {"type": "human", "id": str(bob.id)}
    by_hand = {"human_only": "要到仓库打包", "human_reason": "offline"}
    done = await step("对齐接口文档", by_helper)
    dropped = await step("写回滚脚本", by_helper)
    review = await step("仓储侧开发", by_helper)
    stuck = await step("查线上日志", by_helper)
    approve = await step("改测试库状态", by_bob, proposal=PLAN | {"bot_id": str(helper.id)})
    offline = await step("寄出样品", by_bob, **by_hand)
    own = await step("拍样品照片", by_bob, **by_hand)
    service.finish(done, "接口文档已合并")
    dropped.status, dropped.closed_at, dropped.waiting_on = "cancelled", utcnow(), None
    # 取消前写过的结果不算数，不当成做完了写在后面。
    dropped.summary = "写到一半"
    await service.ask_own(db_session, own, bob.id)
    review.reviewer_user_id = alice.id
    service.to_review(review, "表结构已建好")
    stuck.status = "waiting"
    stuck.waiting_on = {"kind": "human", "user_id": str(alice.id), "human_text": "卡住了：没权限"}
    await db_session.commit()

    seen = (await view.detail(db_session, root, alice))["overview"]
    # 七步里取消了一步：总数是六，不会永远差一步做不完。
    assert (seen["steps_done"], seen["steps_total"]) == (1, 6)
    assert {d["code"]: d["note"] for d in seen["doing"]} == {
        review.code: "等验收",
        stuck.code: "卡住了：没权限",
        approve.code: "等bob批准",
        offline.code: "等bob做",
        own.code: "bob处理中",
    }
    assert {d["code"]: (d["kind"], d["note"]) for d in seen["done"]} == {
        done.code: ("done", "接口文档已合并"),
        dropped.code: ("cancelled", ""),
    }
