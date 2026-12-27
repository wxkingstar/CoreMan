"""任务会话每一轮写给员工的说明：同一个人的往事、谁在讨论里说了话、为什么退回、放行人同意过什么、
上一轮还在等什么。"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from coreman.core.bus import instances
from coreman.core.chat import dispatch
from coreman.core.db.models import Task, User, WorkTask
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import execute
from tests.integration.test_group_dispatch import (
    _own_task_group,
    _person,
    _run_work_turn,
    another_bot,
    dispatcher_bot,
)
from tests.integration.test_group_observe import (
    FakeDecider,
    quiet_down,
    run_observe,
    say,
    tasks_of,
)
from tests.integration.test_work_task_direct_ship import _asks
from tests.integration.test_work_task_execution import _run
from tests.integration.test_work_task_patrol import _use
from tests.integration.test_work_task_people import DELIVERED, _employee, _then_a_word, _tool
from tests.integration.test_work_task_ship import PR, _click
from tests.integration.test_work_task_ship_github import Case, _case
from tests.integration.test_work_task_stuck import _fresh, _started
from tests.integration.test_work_task_waits import _ends


def _told(request: dict[str, Any]) -> str:
    """这一轮真正发给模型的内容。"""
    return json.dumps(request["messages"], ensure_ascii=False)


# ---- 往事 ---------------------------------------------------------------------------


async def _finished(db_session, bot, principal: User, digest: str, **fields: Any) -> WorkTask:
    """这位代表人以前交给这位员工、做完了的一件事。"""
    values = {
        "title": "查退货率",
        "status": "done",
        "tracked": True,
        "assignee_bot_id": bot.id,
        "requester_user_id": principal.id,
        "principal_user_id": principal.id,
        "digest": digest,
        "closed_at": utcnow() - timedelta(days=10),
        **fields,
    }
    row = WorkTask(**values)
    db_session.add(row)
    await db_session.flush()
    return row


@pytest.mark.parametrize("related", [False, True])
async def test_a_new_task_carries_what_was_done_for_the_same_person(
    db_engine, db_session, monkeypatch, related
):
    """新任务是新会话：带上它以前为同一位代表人做完的事的记要；别人的、别的员工做的、没做完的、
    太久以前的都不带。调度员已经标了相关任务的，不再另外翻往事。"""
    bot, row, _, alice, bob, _ = await _started(db_session)
    other = await another_bot(db_session, bot, "data_bot", "数据助手")
    mine = await _finished(db_session, bot, alice, "退货率按签收单数算")
    await _finished(db_session, bot, bob, "bob 的事：按发货单数算")
    await _finished(db_session, other, alice, "别的员工记的")
    await _finished(db_session, bot, alice, "还没做完的", status="in_progress")
    await _finished(db_session, bot, alice, "去年的口径", closed_at=utcnow() - timedelta(days=100))
    if related:
        row.related_codes = [mine.code]
    await db_session.commit()
    done, request = await _run(db_engine, db_session, monkeypatch, f"{row.code} 完成：好了")
    assert done.status == "succeeded", (done.error_code, done.error_message)
    told = _told(request)
    if related:
        assert "你为同一位代表人做过的事的记要" not in told
        return
    assert f"{mine.code}（" in told and "退货率按签收单数算" in told
    for text in ("bob 的事", "别的员工记的", "还没做完的", "去年的口径"):
        assert text not in told


async def test_only_the_latest_few_results_are_carried(db_engine, db_session, monkeypatch):
    """做过的事多时只带最近三件，最近的在前；没留下记要的不占位置。"""
    bot, row, _, alice, _, _ = await _started(db_session)
    now = utcnow()
    for days in (30, 10, 40, 20):
        closed = now - timedelta(days=days)
        await _finished(db_session, bot, alice, f"{days} 天前的结论", closed_at=closed)
    blank = await _finished(db_session, bot, alice, "", closed_at=now - timedelta(days=1))
    await db_session.commit()
    _, request = await _run(db_engine, db_session, monkeypatch, f"{row.code} 完成：好了")
    told = _told(request)
    found = [told.find(f"{days} 天前的结论") for days in (10, 20, 30)]
    assert -1 not in found and found == sorted(found)
    assert "40 天前的结论" not in told and f"{blank.code}（" not in told


# ---- 讨论、验收 ------------------------------------------------------------------------


async def test_a_discussion_names_everyone_who_spoke(db_engine, db_session, monkeypatch):
    """任务群里几个人讨论：汇总的那一轮写明这一批是谁说的、各自的编号，调度员才知道问题该问谁。"""

    async def human_count(bot, chat_id, cipher):
        return 5

    monkeypatch.setattr(dispatch, "human_count", human_count)
    bot = await dispatcher_bot(db_session, "on")
    goal = await _own_task_group(db_session, bot)
    goal.principal_pinned = True
    carol = await _person(db_session, "u2", "carol")
    silent = await _person(db_session, "u3", "dave")
    await db_session.commit()
    await say(db_session, bot, "om1", "页面名先定 A", user="u1")
    await say(db_session, bot, "om2", "我觉得叫 B 更好", user="u2")
    observes = await tasks_of(db_session, bot, "group_observe")
    await quiet_down(db_session, bot)
    await run_observe(db_engine, db_session, observes[-1], FakeDecider(0.0))
    await instances.register(
        db_session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    await db_session.commit()
    _, request, _ = await _run_work_turn(db_engine, db_session, monkeypatch, bot.id, "先定 A。")
    told = _told(request)
    assert "这一批群里的讨论" in told and "我觉得叫 B 更好" in told
    line = next(x for x in told.split("\\n") if "这一批说话的人" in x)
    assert f"alice（{goal.principal_user_id}）" in line and f"carol（{carol.id}）" in line
    assert str(silent.id) not in told


@pytest.mark.parametrize(
    ("option", "said", "told"),
    [
        ("reject", "金额口径不对", "这一轮是验收没通过、交回给你重做。退回理由：金额口径不对"),
        (
            "other",
            "再补一张渠道对比",
            "这一轮是验收人看过交付后写的话（没有选通过或退回）：alice：再补一张渠道对比",
        ),
    ],
    ids=["rejected", "a remark"],
)
async def test_what_the_reviewer_answered_is_told_as_such(
    db_engine, db_session, monkeypatch, option, said, told
):
    """验收人退回，或只写了一句话：员工看得出是哪一种，不会当成普通补充、把原样的结果再交一遍。"""
    bot, row, _, alice, _, _ = await _started(db_session)
    await _run(db_engine, db_session, monkeypatch, f"{row.code} 完成：退货率 4.2%")
    row = await _fresh(db_session, row)
    assert row.status == "review"
    await execute.answer(
        db_session,
        row,
        alice,
        ask_id=row.ask["id"],
        option=option,
        text=said,
        channel="web",
    )
    await db_session.commit()
    done, request = await _run(db_engine, db_session, monkeypatch, f"{row.code} 完成：改好了")
    assert done.status == "succeeded", (done.error_code, done.error_message)
    prompt = _told(request)
    assert told in prompt and "这一轮是补充" not in prompt


# ---- 放行人已经同意 --------------------------------------------------------------------


async def _direct_case(db_session, monkeypatch) -> tuple[Case, WorkTask]:
    """普通员工直接接的事，平台自己合并不了 PR。"""
    # 系统负责人放行的内部仓库：没配工具、他也没有令牌，平台合并不了。
    case = await _case(db_session, monkeypatch, [], token=None, kind="internal")
    # 接这件事的是普通员工，不是调度员。
    case.lead.group_role = "member"
    row = case.row
    row.dispatcher_bot_id, row.goal_kind, row.delivery = None, None, None
    row.owners, row.principal_pinned = None, False
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    return case, row


async def _only_its_turn(db_session, row: WorkTask) -> None:
    """只留这件事的那一轮给工作进程认领。"""
    await db_session.execute(
        update(Task).where(Task.session_key != f"work:{row.code}").values(status="succeeded")
    )
    await db_session.commit()


@pytest.mark.parametrize("whose", ["the task itself", "a subtask", "a task since handed over"])
async def test_direct_work_goes_ahead_with_what_the_approver_agreed_to(
    db_engine, db_session, monkeypatch, whose
):
    """没有调度员牵头的事：放行人在合并卡上点过同意、平台自己做不了，下一轮写明由它以他的身份
    直接合并哪个 PR，不再叫它去请人、发卡。"""
    case, row = await _direct_case(db_session, monkeypatch)
    question = await _asks(case)
    await _click(db_session, question, case.bob, "merge_ok")
    if whose == "a task since handed over":
        # 排队期间代表人换成了 alice：这一轮仍以 bob 的身份做，他同意过的照样算数。
        row.principal_user_id = case.alice.id
    if whose == "a subtask":
        # 另派一位员工以 bob 的身份去合并。
        helper = await another_bot(db_session, case.lead, "data_bot", "数据助手")
        made = await _use(
            db_session,
            row,
            case.lead,
            case.turn,
            "create_task",
            {
                "title": "合并 PR",
                "brief": "以 bob 的身份合并",
                "assignee": {"type": "bot", "id": str(helper.id)},
                "on_behalf_of": str(case.bob.id),
            },
        )
        row = await db_session.scalar(select(WorkTask).where(WorkTask.code == made.get("code")))
        assert row is not None, made
    await _only_its_turn(db_session, row)
    done, request = await _run(db_engine, db_session, monkeypatch, "看过了。")
    assert done.session_key == f"work:{row.code}"
    assert done.payload["platform_user_id"] == "ou_bob"
    told = _told(request)
    assert "平台没有替他做，由你以他的身份直接做，不用再请他确认" in told
    assert PR in told[told.index("平台记录：") :]
    assert "不要直接做，也不用你请人批准" not in told and "用 ask_human 发卡" not in told
    assert ("重新发卡问。" in told) is (whose != "a subtask")
    assert ("先交回上级。" in told) is (whose == "a subtask")


async def test_a_discussion_is_not_told_to_merge_what_was_agreed(
    db_engine, db_session, monkeypatch
):
    """排队期间代表人固定成了 alice：bob 的话按讨论交给它，这一轮不以任何人的身份做事，
    他同意过的合并也不叫它现在去做。"""
    case, row = await _direct_case(db_session, monkeypatch)
    question = await _asks(case)
    await _click(db_session, question, case.bob, "merge_ok")
    row.principal_user_id, row.principal_pinned = case.alice.id, True
    await _only_its_turn(db_session, row)
    done, request = await _run(db_engine, db_session, monkeypatch, "看过了。")
    assert done.payload["work_mode"] == dispatch.DISCUSSION
    told = _told(request)
    assert "平台没有替他做" not in told and "用 ask_human 发卡" in told


async def test_direct_work_nobody_agreed_to_still_asks_with_a_card(
    db_engine, db_session, monkeypatch
):
    """没有人点过同意：照旧叫它发合并卡、发布卡，不能自己去合并。"""
    _, row, _, _, _, _ = await _started(db_session)
    _, request = await _run(db_engine, db_session, monkeypatch, f"{row.code} 完成：好了")
    told = _told(request)
    assert "用 ask_human 发卡" in told and "平台没有替他做" not in told


# ---- 上一轮还在等什么 ------------------------------------------------------------------


async def test_what_the_last_turn_lacked_reaches_the_next_one(db_session, monkeypatch):
    """上一轮用交付工具写了还缺什么，后面又排着他说的一句：后一轮看得到在等材料，回句客套话
    也不会把等材料冲掉。"""
    s = await _employee(db_session, monkeypatch)
    await _tool(s, s.turn, "submit_result", {**DELIVERED, "missing": "最新的价目表"})
    turn = await _then_a_word(s, "先给到这里。")
    note = turn.payload["work_note"]
    assert "你上一轮写了还缺：最新的价目表" in note and "刚交付过" not in note
    await _ends(s, turn, "不客气。")
    assert s.row.status == "waiting"
    assert s.row.waiting_on["human_text"] == "等补充：最新的价目表"


@pytest.mark.parametrize("tracked", [True, False])
async def test_what_the_last_turn_asked_to_confirm_reaches_the_next_one(
    db_session, monkeypatch, tracked
):
    """上一轮只在回复里请人确认：后一轮回句客套话，任务仍停在等确认，不算做完。
    不跟进的事答完就是做完了，不从回复里猜。"""
    s = await _employee(db_session, monkeypatch)
    s.row.requester_bot_id = None  # 直接派给它的事：要确认的发卡给人
    s.row.tracked = tracked
    turn = await _then_a_word(s, "旧接口没有人用了。\n请确认：要不要把旧接口一起删掉？")
    note = turn.payload["work_note"]
    if not tracked:
        assert "你上一轮请人确认" not in note
        await _ends(s, turn, "不客气。")
        assert s.row.status == "done" and s.row.ask is None
        return
    assert "你上一轮请人确认：" in note and "要不要把旧接口一起删掉" in note
    await _ends(s, turn, "不客气。")
    assert s.row.status == "waiting" and s.row.closed_at is None
    assert "旧接口" in s.row.ask["question"]
