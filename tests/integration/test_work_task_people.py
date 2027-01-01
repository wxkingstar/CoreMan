"""人改了要求、传了附件、重开、评论、改派，或该他点的没点：AI 员工当场知道，不等它碰巧再开一轮。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.chat import interactions
from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    CredentialRequest,
    FeishuDocConsent,
    InteractionState,
    OutboxItem,
    RuntimeNode,
    Task,
    UserReached,
    WorkTask,
    WorkTaskEvent,
    WorkTaskSignal,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_docs import consent
from coreman.core.personal_credentials import service as credentials
from coreman.core.systems_catalog import confirm, work_writes
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    approval,
    execute,
    expiry,
    feishu_access,
    flow,
    folding,
    github_hooks,
    people,
    service,
    stop,
    turns,
    unsettled,
    waits,
    wakeups,
)
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_approval import PLAN
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_github_hooks import _latest_turn, _turns
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_waits import (
    _answers,
    _call,
    _child,
    _child_done,
    _ends,
    _lead,
    _opens,
    _stuck,
    _tick,
    _wait_ci,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)
from tests.integration.worker_helpers import waits_for_lock

NEW = "三步提交，提交前要核对金额"


async def _employee(db_session, monkeypatch, *, running: bool = True):
    """牵头的员工派出去的一件事，执行员工已经开工（`running`）或停在进行中、没有在跑的一轮。"""
    s = await _lead(db_session, monkeypatch)
    s.root, s.head = s.row, s.lead
    child = await _child(s)
    s.row, s.lead = child, s.staff
    # 不是开发类的事：代表人跟着叫它的人走（牵头那件是锁定的）。
    child.principal_user_id, child.principal_pinned = s.alice.id, False
    turn = await _latest_turn(s.db, child)
    if running:
        await _opens(s, turn)
        s.turn = turn
    else:
        await _finish_runs(s.db, child)
        child.status, child.waiting_on = "in_progress", None
        child.claimed_at = utcnow()
        await s.db.commit()
    return s


async def _edit(s, user=None, **fields) -> None:
    """任务页上改了几处。"""
    user = user or s.alice
    was = people.stated(s.row)
    await service.update(s.db, s.row, user, fields=fields)
    await people.edited(s.db, s.row, user, was)
    await s.db.commit()


async def _attach(s, user=None, name: str = "价目表.xlsx", code: str = "") -> None:
    root_id = s.row.root_id or s.row.id
    await s.db.commit()
    await people.attached(s.db, root_id, code or s.row.code, user or s.alice, name, base_url=BASE)
    await s.db.refresh(s.row)


async def _events(s, kind: str, row: WorkTask | None = None) -> list[WorkTaskEvent]:
    return list(
        await s.db.scalars(
            select(WorkTaskEvent)
            .where(WorkTaskEvent.work_task_id == (row or s.row).id, WorkTaskEvent.kind == kind)
            .order_by(WorkTaskEvent.id)
        )
    )


def _soon(turn: Task) -> float:
    return (turn.run_after - utcnow()).total_seconds()


def _staged(s, turn: Task, kind: str = confirm.KIND, **fields) -> InteractionState:
    """这一轮暂存了一笔写操作，确认卡还没点。"""
    state = InteractionState(
        bot_id=s.lead.id,
        kind=kind,
        scope_key=str(turn.id),
        status="open",
        state={
            "user_id": str(s.alice.id),
            "count": 1,
            "chat_type": "single",
            "chat_id": "oc_alice",
        },
        **fields,
    )
    s.db.add(state)
    return state


# ---- 改要求、说明、截止时间 ----------------------------------------


async def test_a_changed_brief_reaches_the_employee_at_work(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    await _edit(s, brief=NEW)
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    assert turn.payload["work_trigger"] == "edited"
    assert "alice" in note and "两步提交" in note and NEW in note
    assert 20 < _soon(turn) <= 30  # 等一会儿，看他还改不改
    # 在跑的那一轮照样做完、交付，之后接着按新的做。
    await _ends(s, s.turn, f"{s.row.code} 完成：改好了")
    assert s.row.status != "done"
    told = await _opens(s, turn)
    assert NEW in told


async def test_edits_in_a_row_make_one_turn(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    await _edit(s, brief=NEW)
    (turn,) = await _turns(s.db, s.row)
    turn.run_after = utcnow() + timedelta(seconds=5)
    await s.db.commit()
    due = datetime(2026, 12, 30, 10, tzinfo=UTC)
    await _edit(s, title="改退货页面", due_at=due)
    await _attach(s)
    (same,) = await _turns(s.db, s.row)
    note = same.payload["work_note"]
    assert same.id == turn.id and _soon(same) > 20
    assert NEW in note and "改退货页面" in note and "价目表.xlsx" in note
    assert "没有截止时间 → 2026-12-30 18:00（北京时间）" in note
    # 一直改也不能一直拖着不做。
    payload = dict(same.payload)
    payload["work_triggered_by"] = {
        **payload["work_triggered_by"],
        "since": (utcnow() - folding.GATHER_MAX).isoformat(),
    }
    same.payload = payload
    await s.db.commit()
    await _edit(s, summary="退货页面改成三步")
    (same,) = await _turns(s.db, s.row)
    assert _soon(same) <= 0 and "退货页面改成三步" in same.payload["work_note"]


async def test_someone_elses_edit_is_a_turn_of_its_own(db_session, monkeypatch):
    """谁改的按谁的身份做，不能并进别人那一轮。"""
    s = await _employee(db_session, monkeypatch, running=False)
    s.row.reviewer_user_id = s.bob.id
    await _edit(s, brief=NEW)
    await _edit(s, s.bob, brief="还是两步")
    first, second = await _turns(s.db, s.row)
    assert (first.user_id, second.user_id) == (s.alice.id, s.bob.id)
    assert s.row.principal_user_id == s.bob.id


async def test_edits_are_told_apart_by_who_made_them_when_the_principal_is_fixed(
    db_session, monkeypatch
):
    """代表人锁定时，别人改的以他自己的身份做，代表人不换；合成一轮看的是谁改的。"""
    s = await _employee(db_session, monkeypatch, running=False)
    s.row.reviewer_user_id, s.row.principal_pinned = s.bob.id, True
    await _edit(s, s.bob, brief=NEW)
    await _edit(s, s.bob, title="改退货页面")
    (turn,) = await _turns(s.db, s.row)
    assert turn.user_id == s.bob.id and s.row.principal_user_id == s.alice.id
    assert NEW in turn.payload["work_note"] and "改退货页面" in turn.payload["work_note"]
    await _edit(s, brief="还是两步")
    assert len(await _turns(s.db, s.row)) == 2


async def test_edits_the_employee_has_nothing_to_do_with_do_not_wake_it(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    await _edit(s, priority="high", reviewer_user_id=s.bob.id)
    await _edit(s, title=s.row.title, brief=s.row.brief)  # 原样存了一遍
    assert await _turns(s.db, s.row) == []


async def test_long_text_is_cut_in_the_note(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    await _edit(s, brief="长" * 5000)
    (turn,) = await _turns(s.db, s.row)
    assert len(turn.payload["work_note"]) < 1500 and "共 5000 字" in turn.payload["work_note"]


async def test_edits_before_it_starts_or_after_it_ends_do_not_wake_it(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    s.row.status, s.row.claimed_at = "todo", None
    await _edit(s, brief=NEW)
    assert await _turns(s.db, s.row) == []
    s.row.status, s.row.claimed_at = "review", utcnow()
    s.row.ask = service.ask_review(s.row, s.alice.id, "改好了")
    await _edit(s, due_at=utcnow() + timedelta(days=1))
    assert await _turns(s.db, s.row) == []  # 已经交付，只改了截止时间
    await _edit(s, brief="再加一步确认")
    (turn,) = await _turns(s.db, s.row)
    assert "再加一步确认" in turn.payload["work_note"] and s.row.status == "waiting"


async def test_an_edit_leaves_the_ci_and_the_card_alone(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    left = waits.current(s.row)
    ask_id = await _stuck(s)
    s.row.waiting_on = waits.beside(left, s.row.waiting_on)
    await s.db.commit()
    await _edit(s, brief=NEW)
    assert s.row.ask["id"] == ask_id
    (turn,) = await _turns(s.db, s.row)
    assert NEW in await _opens(s, turn)
    await _ends(s, turn, "按新的记下了。")
    assert s.row.ask["id"] == ask_id and s.row.waiting_on["kind"] == "human"
    assert waits.cis(waits.current(s.row))[0]["number"] == 7


async def test_edits_while_children_are_running_keep_the_wait(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    child = await _child(s)
    assert (await _call(s, "wait_for"))["ok"]
    await _finish_runs(s.db, s.row)
    await _edit(s, s.bob, brief=NEW)
    (turn,) = await _turns(s.db, s.row)
    assert NEW in turn.payload["work_note"] and child.code in turn.payload["work_note"]
    assert s.row.waiting_on["codes"] == [child.code]
    await _child_done(s, child)
    # 子任务的结果并进这一轮，也不再等他接着改。
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    assert NEW in note and f"### {child.code}" in note and _soon(turn) <= 0


async def test_edits_while_paused_are_only_kept_for_later(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause") == "work_task_paused"
    await s.db.refresh(s.row)
    before = dict(s.row.waiting_on)
    await _edit(s, brief=NEW)
    await _attach(s)
    assert await _turns(s.db, s.row) == [] and s.row.waiting_on == before
    assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume") == "work_task_resumed"
    (turn,) = await _turns(s.db, s.row)
    assert NEW in turn.payload["work_note"] and "价目表.xlsx" in turn.payload["work_note"]


async def test_an_edit_while_waiting_for_quota_goes_with_the_next_turn(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    s.row.status = "waiting"
    s.row.waiting_on = {"kind": "retry", "reason": "quota", "human_text": "等额度恢复"}
    await _edit(s, brief=NEW)
    assert await _turns(s.db, s.row) == [] and s.row.waiting_on["kind"] == "retry"
    assert await _tick(s) == 0  # 不为它单独叫一轮
    await execute.start(s.db, s.row, bot=s.lead, trigger="quota", triggered_by={}, silent=True)
    (turn,) = await _turns(s.db, s.row)
    assert NEW in turn.payload["work_note"]


async def test_an_edit_that_cannot_be_handed_over_is_not_lost(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    s.lead.enabled = False
    before = s.row.principal_user_id
    s.row.reviewer_user_id = s.bob.id
    await _edit(s, s.bob, brief=NEW)
    assert await _turns(s.db, s.row) == [] and s.row.principal_user_id == before
    assert s.row.status == "in_progress"
    assert "没能告诉" in (await _events(s, "resume_failed"))[-1].human_text
    s.lead.enabled = True
    await execute.start(s.db, s.row, bot=s.lead, trigger="retry", triggered_by={}, silent=True)
    (turn,) = await _turns(s.db, s.row)
    assert NEW in turn.payload["work_note"]


# ---- 附件 ----------------------------------------


async def test_an_attachment_goes_to_whoever_asked_for_material(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    s.row.status = "waiting"
    s.row.waiting_on = {
        "kind": "human",
        "user_id": str(s.alice.id),
        "human_text": "等补充：最新的价目表",
    }
    await _attach(s, code=s.root.code)  # 在顶层的页面上传的
    (turn,) = await _turns(s.db, s.row)
    assert (
        "价目表.xlsx" in turn.payload["work_note"]
        and "read_attachment" in turn.payload["work_note"]
    )
    assert await _turns(s.db, s.root) == []
    await _attach(s, name="规格.pdf", code=s.root.code)
    (same,) = await _turns(s.db, s.row)
    assert same.id == turn.id and "规格.pdf" in same.payload["work_note"]


async def test_a_bystanders_attachment_lends_him_no_rights(db_session, monkeypatch):
    """代表人没锁定：他传了要的附件就以他的身份接着做，但记着他原本推进不了这件事。"""
    s = await _employee(db_session, monkeypatch, running=False)
    s.row.status = "waiting"
    s.row.waiting_on = {"kind": "human", "human_text": "等补充：最新的价目表"}
    carol = await _person(s.db, "carol")
    await _attach(s, carol)
    (turn,) = await _turns(s.db, s.row)
    assert turn.user_id == carol.id
    assert await work_writes.refused(s.db, s.row, carol.id, turn.payload)


async def test_an_attachment_nobody_asked_for_goes_to_the_lead(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    await _attach(s)
    (turn,) = await _turns(s.db, s.row)
    assert "价目表.xlsx" in turn.payload["work_note"]
    assert waits.cis(waits.current(s.row))


async def test_an_attachment_from_a_bystander_wakes_nobody(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    carol = await _person(s.db, "carol")
    await _attach(s, carol)
    assert await _turns(s.db, s.row) == []


# ---- 重开 ----------------------------------------


async def _reopen(s, user=None, reason: str = "金额算错了") -> str:
    user = user or s.alice
    before_ask, before_status = s.row.ask, s.row.status
    await service.reopen(s.db, s.row, user, reason)
    why = await people.reopened(s.db, s.row, user, reason)
    await flow.settle(
        s.db,
        s.row,
        before_ask=before_ask,
        before_status=before_status,
        actor_id=user.id,
        base_url=BASE,
    )
    await s.db.commit()
    return why


async def test_a_reopened_task_starts_at_once(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    await _ends(s, s.turn, f"{s.row.code} 完成：改好了")
    assert s.row.status == "done"
    s.row.due_reminded_at = s.row.overdue_notified_at = utcnow()
    assert await _reopen(s) == ""
    (turn,) = await _turns(s.db, s.row)
    assert "金额算错了" in turn.payload["work_note"] and turn.payload["work_trigger"] == "web"
    assert (s.row.due_reminded_at, s.row.overdue_notified_at) == (None, None)
    assert s.row.principal_user_id == s.alice.id and s.row.status == "waiting"


async def test_reopening_under_a_finished_parent_does_not_start(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    await _ends(s, s.turn, f"{s.row.code} 完成：改好了")
    s.root.status = "done"
    assert s.root.code in await _reopen(s)
    assert await _turns(s.db, s.row) == []
    assert (s.row.status, s.row.start_mode) == ("todo", "manual")


async def test_a_reopen_that_cannot_start_says_why(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    await _ends(s, s.turn, f"{s.row.code} 完成：改好了")
    s.lead.enabled = False
    assert "停用" in await _reopen(s)
    assert (await _events(s, "start_failed"))[-1].human_text.startswith("重开后没有自动开工")
    assert s.row.status == "todo" and s.row.start_mode == "manual"


async def test_reopening_a_persons_task_asks_him_again(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    row = await service.create(
        s.db, s.alice, title="去仓库盘点", assignee=service.Assignee("human", s.bob.id)
    )
    row.origin_bot_id = s.lead.id
    row.status, row.ask, row.closed_at = "done", None, utcnow()
    s.row = row
    await s.db.commit()
    assert await _reopen(s, reason="少盘了一层") == ""
    assert row.status == "in_progress" and row.ask["to_user_id"] == str(s.bob.id)
    assert "少盘了一层" in row.ask["said"] and service.rings(row.ask)
    card = await s.db.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-task:{row.id}:ask:{row.ask['id']}")
    )
    assert card is not None and card.target["user_id"] == "ou_bob"
    # 他自己重开自己手上的：接着做，留一张带「已完成」的卡，不用提醒他。
    row.status, row.ask = "done", None
    await _reopen(s, s.bob)
    assert row.status == "in_progress" and not service.rings(row.ask)


async def _ask(s, user) -> WorkTask:
    made = await _call(
        s,
        "ask_human",
        user_id=str(user.id),
        question="按钮用什么颜色？",
        options=["蓝色", "绿色"],
        why="影响页面",
        context="设计稿没写",
        must="unsure",
    )
    assert made.get("code"), made
    return await s.db.scalar(select(WorkTask).where(WorkTask.code == made["code"]))


async def test_a_question_is_not_reopened(db_session, monkeypatch):
    """问人的问题答完了要由员工再问一次：重开不会留下一件没有卡、点不掉的事。"""
    s = await _lead(db_session, monkeypatch)
    s.row = await _ask(s, s.bob)
    service.finish(s.row, "用蓝色")
    await s.db.commit()
    with pytest.raises(service.WorkTaskError, match="再问一次"):
        await _reopen(s, s.bob, reason="设计稿改了")
    assert s.row.status == "done"


# ---- 评论 ----------------------------------------


async def _comment(s, text: str, user=None) -> bool:
    user = user or s.alice
    await service.comment(s.db, s.row, user, text)
    told = await execute.resume(s.db, s.row, user, text)
    await s.db.commit()
    return told


async def test_a_comment_while_it_is_working_gets_a_turn_right_after(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    assert await _comment(s, "按钮改成蓝色")
    assert await _comment(s, "字号也大一点")
    (turn,) = await _turns(s.db, s.row)
    assert _soon(turn) <= 0
    await _ends(s, s.turn, "页面改到一半。")
    assert s.row.status == "waiting" and s.row.waiting_on["kind"] == "queue"
    told = await _opens(s, turn)
    assert "按钮改成蓝色" in told and "字号也大一点" in told


@pytest.mark.parametrize("how", ["submit", "say"])
async def test_what_it_delivered_meanwhile_is_not_lost(db_session, monkeypatch, how):
    s = await _employee(db_session, monkeypatch)
    assert await _comment(s, "按钮改成蓝色")
    body = f"{s.row.code} 完成：页面改成两步了"
    if how == "submit":
        done = await _use(
            s.db,
            s.row,
            s.lead,
            s.turn,
            "submit_result",
            {
                "result": "页面改成两步了",
                "output": "https://example.com/page",
                "report": "# 汇报",
                "digest": "两步提交",
            },
        )
        assert done.get("ok"), done
        body = "交了。"
    await _ends(s, s.turn, body)
    assert s.row.status == "waiting" and s.row.summary == "页面改成两步了"
    said = [e.human_text for e in await _events(s, "comment")]
    assert any("交付过：页面改成两步了" in text for text in said)
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    assert note.index("页面改成两步了") < note.index("按钮改成蓝色")
    if how == "submit":
        assert s.row.report == "# 汇报"
    await _opens(s, turn)
    await _ends(s, turn, f"{s.row.code} 完成：两步，按钮是蓝色")
    assert s.row.status == "done" and s.row.summary == "两步，按钮是蓝色"


async def test_a_comment_does_not_wait_for_the_gathering_edit(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    await _edit(s, brief=NEW)
    assert await _comment(s, "现在就改")
    turns_ = await _turns(s.db, s.row)
    assert all(_soon(turn) <= 0 for turn in turns_)
    assert "现在就改" in "".join(turn.payload["work_note"] for turn in turns_)


async def test_a_bystanders_comment_while_it_is_working_is_only_recorded(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    carol = await _person(s.db, "carol")
    assert not await _comment(s, "我也想看看", carol)
    assert await _turns(s.db, s.row) == []


async def test_a_card_sent_by_the_turn_is_not_forgotten(db_session, monkeypatch):
    """这一轮发了写操作确认卡，人又补了话：后面那一轮知道卡还没人点，不当成做完了。"""
    s = await _employee(db_session, monkeypatch)
    _staged(s, s.turn)
    assert await _comment(s, "按钮改成蓝色")
    await _ends(s, s.turn, "提交了，等你确认。")
    (turn,) = await _turns(s.db, s.row)
    assert "写操作确认卡还没人处理" in turn.payload["work_note"]
    assert "交付过" not in turn.payload["work_note"]


# ---- 改派、取消 ----------------------------------------


async def _open_turns(s) -> list[Task]:
    return list(
        await s.db.scalars(
            select(Task)
            .where(Task.session_key == f"work:{s.row.code}", Task.status.in_(tasks.OPEN))
            .order_by(Task.id)
            .execution_options(populate_existing=True)
        )
    )


async def _other_employee(s) -> Bot:
    base = await s.db.get(Bot, s.staff.id)
    other = Bot(
        bot_key="other",
        name="员工other",
        platform="feishu",
        relay_server_id=base.relay_server_id,
        created_by=base.created_by,
        model=base.model,
        working_dir="/data/skills/other",
        system_prompt="你是员工",
        merged_system_prompt="你是员工",
        credentials_enc=base.credentials_enc,
    )
    s.db.add(other)
    await s.db.flush()
    return other


async def test_a_new_employee_waits_for_the_old_one_to_stop(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    assert await _comment(s, "按钮改成蓝色")
    old = s.lead
    other = await _other_employee(s)
    await service.assign(s.db, s.row, s.alice, service.Assignee("bot", other.id))
    assert await execute.start_now(s.db, s.row, s.alice) == ""
    await s.db.commit()
    *before, new = await _open_turns(s)
    assert len(before) == 2 and all(t.bot_id == old.id and t.cancel_requested_at for t in before)
    assert new.bot_id == other.id and new.cancel_requested_at is None

    # 新的先被认领：旧的还没停下，放回队列。
    new.status, new.attempts = "running", 1
    await s.db.commit()
    ctx = SimpleNamespace(task=new, public_base_url=BASE, log=None)
    assert await work.resolve(s.db, ctx) is None
    await s.db.commit()
    await s.db.refresh(new)
    assert new.status == "queued" and 0 < _soon(new) <= 5
    for turn in before:
        turn.status = "cancelled"
    new.status, new.attempts = "running", 2
    await s.db.commit()
    assert await work.resolve(s.db, ctx) is not None

    # 旧员工那一轮收尾：不动已经换了人的任务。
    status = s.row.status
    s.lead = old
    await work.settle_turn(
        s.db,
        code=s.row.code,
        bot_id=old.id,
        chat_task_id=s.turn.id,
        body="停了",
        log_status="cancelled",
        error_message=None,
        base_url=BASE,
    )
    assert s.row.status == status and s.row.assignee_bot_id == other.id


async def test_a_node_that_never_answers_does_not_hold_the_new_one_forever(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    other = await _other_employee(s)
    await service.assign(s.db, s.row, s.alice, service.Assignee("bot", other.id))
    assert await execute.start_now(s.db, s.row, s.alice) == ""
    new = (await _open_turns(s))[-1]
    assert await stop.still_stopping(s.db, new)
    new.attempts = stop.WAIT_ATTEMPTS
    assert not await stop.still_stopping(s.db, new)


@pytest.mark.parametrize("how", ["person", "cancel"])
async def test_a_task_taken_away_stops_the_turn(db_session, monkeypatch, how):
    s = await _employee(db_session, monkeypatch)
    if how == "person":
        await service.assign(s.db, s.row, s.alice, service.Assignee("human", s.bob.id))
    else:
        await service.cancel(s.db, s.row, s.alice, "不做了")
    (turn,) = await _open_turns(s)
    first = turn.cancel_requested_at
    assert first is not None
    # 停过的再停一次没有副作用。
    s.row.assignee_user_id, s.row.assignee_bot_id = None, s.lead.id
    assert not await stop.stop_turns(s.db, s.row, "再停一次")
    (turn,) = await _open_turns(s)
    assert turn.cancel_requested_at == first


MERGING = {"kind": "ship", "steps": [{"do": "merge", "card": {}}], "memo": {}}


async def test_merging_and_releasing_are_not_cut_short(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    s.row.status = "waiting"
    s.row.waiting_on = {**MERGING, "claimed_at": utcnow().isoformat()}
    for change in (
        service.cancel(s.db, s.row, s.alice, "不做了"),
        service.assign(s.db, s.row, s.alice, service.Assignee("human", s.bob.id)),
    ):
        with pytest.raises(service.WorkTaskError, match="正在合并或发布"):
            await change
    assert s.row.status == "waiting" and s.row.waiting_on["kind"] == "ship"
    # 停下来等他本人填令牌的不算在做：他可以不做了。
    s.row.waiting_on = {**MERGING, "state": "token"}
    await service.cancel(s.db, s.row, s.alice, "不做了")
    assert s.row.status == "cancelled"


def _step(do: str, **memo: Any) -> dict[str, Any]:
    card = {"env": "sand"} if do == "release" else {}
    return {"kind": "ship", "steps": [{"do": do, "card": card}], "memo": memo}


@pytest.mark.parametrize("claimed", [False, True])
@pytest.mark.parametrize(
    ("waiting", "stops"),
    [
        (_step("build"), False),
        (_step("verify"), False),
        (_step("merge"), None),
        (_step("merge", submitted="2026-01-01T00:00:00+00:00"), True),
        (_step("release"), None),
        (_step("release", run="42"), True),
    ],
    ids=["build", "retest", "merge", "queued to merge", "release", "releasing"],
)
async def test_only_the_step_already_sent_out_cannot_be_dropped(
    db_session, monkeypatch, waiting, stops, claimed
):
    """点过同意、平台还在等构建、复测的，随时可以不做了；已经交给 GitHub 的那一步不行，不然做成了
    也没人知道。只有合并、发布这两步，平台正动着手（`claimed`）时才算。"""
    s = await _employee(db_session, monkeypatch, running=False)
    s.row.status, s.row.waiting_on = "waiting", dict(waiting)
    if claimed:
        s.row.waiting_on = {**waiting, "claimed_at": utcnow().isoformat()}
    if claimed if stops is None else stops:
        with pytest.raises(service.WorkTaskError, match="正在合并或发布"):
            await service.cancel(s.db, s.row, s.alice, "不做了")
    else:
        await service.cancel(s.db, s.row, s.alice, "不做了")
        assert s.row.status == "cancelled"


# ---- 答复的人起不来这一轮 ----------------------------------------


async def _only(s, bot: Bot, user) -> None:
    """这位员工只给他一个人用。"""
    s.db.add(BotAllowedUser(bot_id=bot.id, user_id=user.id))
    await s.db.commit()


async def test_an_answer_is_handed_back_as_the_principal(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    await _only(s, s.lead, s.alice)
    s.row.requester_bot_id = None  # 直接派给它的事：卡住了卡发给人，不交回上级
    ask_id = await _stuck(s)
    await _answers(s, s.bob, ask_id)
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    assert "用 example.com" in note and "bob答的" in note and "不是代表人说的" in note
    assert turn.user_id == s.alice.id and s.row.principal_user_id == s.alice.id
    assert s.row.ask is None


async def test_a_childs_answer_reaches_the_lead_as_the_principal(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    assert s.row.principal_pinned and s.row.principal_user_id == s.bob.id
    asked = await _ask(s, s.alice)
    assert (await _call(s, "wait_for"))["ok"]
    await _finish_runs(s.db, s.row)
    await _only(s, s.lead, s.bob)
    before = asked.ask
    await execute.answer(
        s.db, asked, s.alice, ask_id=before["id"], option="o1", text="", channel="web"
    )
    await flow.settle(
        s.db,
        asked,
        before_ask=before,
        before_status="todo",
        actor_id=s.alice.id,
        base_url=BASE,
    )
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    assert turn.user_id == s.bob.id and "act_as" not in turn.payload["work_triggered_by"]
    assert "蓝色" in turn.payload["work_note"] and "alice答的" in turn.payload["work_note"]


async def test_an_approval_never_runs_as_someone_else(db_session, monkeypatch):
    """「同意，交给 AI 做」只能以他本人的身份做：起不来就把卡放回去，不改用代表人。"""
    s = await _employee(db_session, monkeypatch, running=False)
    await _only(s, s.lead, s.alice)
    service.ask_approve(s.row, s.bob.id, "删掉旧数据")
    s.row.waiting_on = {"kind": "human", "user_id": str(s.bob.id), "human_text": "等批准"}
    s.row.status = "waiting"
    await s.db.commit()
    await execute.answer(
        s.db, s.row, s.bob, ask_id=s.row.ask["id"], option="approve", text="", channel="web"
    )
    assert await _turns(s.db, s.row) == []
    assert s.row.ask is not None and "没能交给" in s.row.ask["noted"]


# ---- 过期没人处理 ----------------------------------------


HOUR = timedelta(hours=1)


async def _parked(s, how: str):
    """这一轮发了一张有时限的卡就结束了，停下等 alice；返回卡和「到期」要跑的扫描。"""
    turn = s.turn
    if how == "form":
        form = CredentialRequest(
            origin_task_id=turn.id,
            user_id=s.alice.id,
            bot_id=s.lead.id,
            origin_kind="chat",
            origin_chat_id=f"work:{s.row.code}",
            origin_chat_type="single",
            fields=[{"key": "API_KEY", "label": "k", "secret": True}],
            expires_at=utcnow() + HOUR,
        )
        s.db.add(form)
        await s.db.flush()
        await _ends(s, turn, "等她填。")
        assert s.row.waiting_on["credential"]
        return form
    state = _staged(s, turn)
    await s.db.flush()
    await _ends(s, turn, "提交了，等她确认。")
    assert s.row.waiting_on["write_card"]
    await confirm.send_card(s.db, state, {"card": 1}, now=utcnow())
    await _delivered(s, state.state["card_key"])
    return state


async def _delivered(s, key: str) -> None:
    sent = await s.db.scalar(select(OutboxItem).where(OutboxItem.dedupe_key == key))
    sent.status, sent.payload = "sent", {**sent.payload, "_feishu_message_id": f"om_{key[-6:]}"}
    await s.db.commit()


async def _lapses(s, card) -> int:
    """到期：先由各自的扫描标成过期，再交回任务。返回叫醒了几件。"""
    card.expires_at = utcnow() - timedelta(seconds=1)
    await s.db.commit()
    await confirm.sweep(s.db, utcnow())
    await credentials.expire_due(s.db, utcnow())
    await interactions.expire_due(s.db, utcnow())
    await consent.expire_due(s.db, utcnow())
    await s.db.commit()
    return await _expiry(s)


async def _expiry(s) -> int:
    woke = await expiry.tick(s.db, utcnow(), BASE)
    await s.db.refresh(s.row)
    return woke


@pytest.mark.parametrize("how", ["form", "write_card"])
async def test_a_card_nobody_touched_goes_back_to_the_employee(db_session, monkeypatch, how):
    s = await _employee(db_session, monkeypatch)
    card = await _parked(s, how)
    assert await _expiry(s) == 0  # 还没到期
    assert await _lapses(s, card) == 1
    (turn,) = await _turns(s.db, s.row)
    note, what = turn.payload["work_note"], "凭证表单" if how == "form" else "写操作确认卡"
    assert turn.payload["work_trigger"] == "expired"
    assert f"alice没有在时限内处理{what}" in note and "换别的办法" in note
    if how == "form":
        # 账上记的是过期的那一刻。
        woke = await s.db.scalar(select(WorkTaskSignal).where(WorkTaskSignal.note == "expired"))
        assert (woke.source, woke.occurred_at) == ("deadline", card.expires_at)
    assert await _expiry(s) == 0 and len(await _turns(s.db, s.row)) == 1
    if how == "write_card":
        await s.db.refresh(card)
        assert not confirm.resendable(card, utcnow())  # 交回员工安排了，不再给「重新发起」
        texts = await s.db.scalars(
            select(OutboxItem.payload["card"].astext)
            .where(OutboxItem.kind == "card_update")
            .order_by(OutboxItem.id)
        )
        last = list(texts)[-1]
        assert "已告诉 AI 员工" in last and "重新发起" not in last
        # 清理任务之后不把它改回来。
        await confirm.sweep(s.db, utcnow() + timedelta(minutes=5))
        assert card.status == "expired" and await s.db.get(InteractionState, card.id)


@pytest.mark.parametrize("how", ["group_write", "doc"])
async def test_other_cards_that_run_out_are_covered_too(db_session, monkeypatch, how):
    s = await _employee(db_session, monkeypatch)
    if how == "group_write":
        card = _staged(s, s.turn, "feishu_group_write", expires_at=utcnow() + HOUR)
        card.scope_key = f"{s.turn.id}:digest:{uuid.uuid4()}"
    else:
        card = FeishuDocConsent(
            bot_id=s.lead.id,
            user_id=s.alice.id,
            chat_id="oc_team",
            tokens=["t"],
            urls=["https://example.com/doc"],
            origin_task_id=s.turn.id,
            expires_at=utcnow() + HOUR,
        )
        s.db.add(card)
    await s.db.flush()
    prefix = "feishu-group-write:{}" if how == "group_write" else "feishu-docs:{}:card"
    key = prefix.format(card.id)
    s.db.add(
        OutboxItem(
            bot_id=s.lead.id,
            platform="feishu",
            kind="send",
            dedupe_key=key,
            target={"chat_id": "oc_team"},
            payload={"card": {}},
        )
    )
    await s.db.flush()
    await _delivered(s, key)
    await _ends(s, s.turn, "还缺：alice 在群里点一下卡片")
    assert await _lapses(s, card) == 1
    grey = await s.db.scalar(
        select(OutboxItem).where(
            OutboxItem.kind == "card_update", OutboxItem.dedupe_key == f"{key}:expired"
        )
    )
    assert grey is not None and "已过期" in str(grey.payload)
    (turn,) = await _turns(s.db, s.row)
    assert "alice没有在时限内处理" in turn.payload["work_note"]


async def test_an_approved_document_running_out_is_not_a_missed_card(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    card = FeishuDocConsent(
        bot_id=s.lead.id,
        user_id=s.alice.id,
        chat_id="oc_team",
        tokens=["t"],
        urls=["https://example.com/doc"],
        origin_task_id=s.turn.id,
        status="approved",
        decided_at=utcnow(),
        expires_at=utcnow() + HOUR,
    )
    s.db.add(card)
    await _ends(s, s.turn, "还缺：最新的价目表")
    assert await _lapses(s, card) == 0 and await _turns(s.db, s.row) == []


async def test_a_card_that_ran_out_while_paused_waits_for_the_person(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    card = await _parked(s, "write_card")
    s.row.waiting_on = waits.keep(s.row, {"kind": "paused", "human_text": "暂停了"})
    paused = dict(s.row.waiting_on)
    assert await _lapses(s, card) == 0
    assert await _turns(s.db, s.row) == [] and s.row.waiting_on == paused
    note = github_hooks.take_wakes(s.row)
    assert "alice没有在时限内处理写操作确认卡" in note


async def test_a_card_that_ran_out_does_not_break_other_waits(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    card = await _parked(s, "write_card")
    at = (utcnow() + 5 * HOUR).isoformat()
    s.row.waiting_on = {"kind": "task", "codes": [], "wake_at": at, "human_text": "到点再看"}
    assert await _lapses(s, card) == 0
    assert await _turns(s.db, s.row) == [] and s.row.waiting_on["wake_at"] == at
    await execute.start(s.db, s.row, bot=s.lead, trigger="patrol", triggered_by={}, silent=True)
    (turn,) = await _turns(s.db, s.row)
    assert "没有在时限内处理写操作确认卡" in turn.payload["work_note"]


async def test_a_finished_task_is_left_alone(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    card = await _parked(s, "form")
    service.finish(s.row, "不用填了，换了办法")
    assert await _lapses(s, card) == 0
    assert s.row.status == "done" and await _turns(s.db, s.row) == []


async def test_after_three_misses_a_person_is_asked_instead(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    s.row.requester_bot_id = None  # 直接派给它的事：停下时卡发给人
    for n in range(1, 4):
        card = await _parked(s, "write_card")
        assert await _lapses(s, card) == (1 if n < 3 else 0)
        if n < 3:
            (s.turn,) = await _turns(s.db, s.row)
            assert ("别再原样重发" in s.turn.payload["work_note"]) == (n > 1)
            await _opens(s, s.turn)
    assert await _turns(s.db, s.row) == []
    assert s.row.status == "waiting" and s.row.ask["kind"] == "handle"
    # 他处理了，之前没交出去的说明一起带上。
    await _answers(s, s.alice, s.row.ask["id"])
    (turn,) = await _turns(s.db, s.row)
    assert "没有在时限内处理写操作确认卡" in turn.payload["work_note"]


async def test_an_employee_that_cannot_be_woken_stops_at_a_person(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    s.row.requester_bot_id = None
    card = await _parked(s, "form")
    s.lead.enabled = False
    assert await _lapses(s, card) == 0
    assert s.row.waiting_on["kind"] == "human" and s.row.ask["kind"] == "handle"
    assert "没有在时限内处理凭证表单" in s.row.ask["reason"]


async def test_the_feishu_answer_given_while_paused_is_kept(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    grant = SimpleNamespace(id=uuid.uuid4(), work_task_id=s.row.id)
    s.row.status = "waiting"
    s.row.waiting_on = {"kind": "paused", "human_text": "已暂停"}
    assert not await feishu_access.wake(s.db, grant, "alice已同意", s.alice)
    assert s.row.waiting_on["kind"] == "paused" and await _turns(s.db, s.row) == []
    assert "alice已同意" in github_hooks.take_wakes(s.row)


# ---- 后面还排着一轮时，这一轮定下来的先留着 ----------------------------------------


DELIVERED = {
    "result": "对账差 3 单，明细在表里",
    "output": "https://example.com/sheet",
    "report": "# 汇报",
    "digest": "差 3 单",
}
STUCK = {"reason": "没有导出权限，要管理员开通", "human_only": "只有管理员有权限"}
STUCK["human_reason"] = "account"
STUCK["todo"] = "开通导出权限"
STUCK["where"] = "权限管理页"


async def _then_a_word(s, body: str, said: str = "辛苦了，今天能弄完吗") -> Task:
    """这一轮正在跑时他说了一句，这一轮以 `body` 收尾；返回后面那一轮，已经开始。"""
    assert await _comment(s, said)
    await _ends(s, s.turn, body)
    assert s.row.status == "waiting" and s.row.waiting_on["kind"] == "queue"
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    return turn


async def _tool(s, turn: Task, name: str, args: dict) -> None:
    done = await _use(s.db, s.row, s.lead, turn, name, args)
    assert done.get("ok"), done


@pytest.mark.parametrize("how", ["submit", "say"])
async def test_a_chatty_answer_does_not_replace_the_delivery(db_session, monkeypatch, how):
    s = await _employee(db_session, monkeypatch)
    body = f"{s.row.code} 完成：{DELIVERED['result']}"
    if how == "submit":
        await _tool(s, s.turn, "submit_result", DELIVERED)
        body = "交了。"
    turn = await _then_a_word(s, body)
    assert "不用再写一遍" in turn.payload["work_note"]
    await _ends(s, turn, "不客气，有问题再叫我。")
    assert (s.row.status, s.row.summary) == ("done", DELIVERED["result"])
    assert DELIVERED["result"] in await flow._child_result(s.db, s.row)
    # 它答的那句留在经过里。
    assert any("不客气" in e.human_text for e in await _events(s, "comment"))


async def test_a_delivery_to_be_reviewed_goes_to_the_reviewer(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    s.row.review_required, s.row.reviewer_user_id = True, s.bob.id
    await _tool(s, s.turn, "submit_result", DELIVERED)
    turn = await _then_a_word(s, "交了。")
    await _ends(s, turn, "不客气。")
    assert s.row.status == "review" and s.row.ask["to_user_id"] == str(s.bob.id)
    assert s.row.summary == DELIVERED["result"]


async def test_a_new_delivery_replaces_the_one_kept(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    await _tool(s, s.turn, "submit_result", DELIVERED)
    turn = await _then_a_word(s, "交了。", "再查一遍上周的")
    await _tool(s, turn, "submit_result", {**DELIVERED, "result": "差 4 单"})
    await _ends(s, turn, "重新交了。")
    assert (s.row.status, s.row.summary) == ("done", "差 4 单")
    # 重开后那一轮只答了一句：不会翻出以前留着的。
    await _reopen(s)
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await _ends(s, turn, "重新核对过，没有差。")
    assert s.row.summary == "重新核对过，没有差。"


async def test_a_word_that_could_not_be_handled_leaves_the_delivery(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    s.db.add(UserReached(bot_id=s.lead.id, user_id=s.alice.id, platform_chat_id="oc_dm"))
    await _tool(s, s.turn, "submit_result", DELIVERED)
    turn = await _then_a_word(s, "交了。")
    await _ends(s, turn, "模型报错", log_status="error", error_code="bad")
    assert (s.row.status, s.row.summary) == ("done", DELIVERED["result"])
    # 说的话没处理成：写在经过里，也告诉说话的人。
    assert "没做成" in (await _events(s, "failed"))[-1].human_text
    told = await s.db.scalars(select(OutboxItem.payload["markdown"].astext))
    assert any("请再说一次" in (text or "") for text in told)


async def test_a_word_cut_short_is_done_again_before_the_delivery_counts(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    await _tool(s, s.turn, "submit_result", DELIVERED)
    turn = await _then_a_word(s, "交了。")
    await _ends(s, turn, "", log_status="error", error_code="RelayError")
    assert s.row.status == "waiting" and s.row.waiting_on["kind"] == "retry"
    for node in await s.db.scalars(select(RuntimeNode)):
        node.heartbeat_at = utcnow() + timedelta(days=30)
    await s.db.commit()
    assert await wakeups.tick(s.db, utcnow() + timedelta(minutes=5), BASE) == 1
    await s.db.refresh(s.row)
    (again,) = await _turns(s.db, s.row)
    assert "辛苦了" in again.payload["work_note"]
    await _opens(s, again)
    await _ends(s, again, "不客气。")
    assert (s.row.status, s.row.summary) == ("done", DELIVERED["result"])


async def test_an_approval_asked_for_meanwhile_is_still_asked(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    await _tool(s, s.turn, "request_approval", PLAN)
    turn = await _then_a_word(s, "等你批准。")
    assert "请人批准" in turn.payload["work_note"] and PLAN["action"] in turn.payload["work_note"]
    assert await _events(s, approval.UNSENT) == []
    await _ends(s, turn, "今天可以弄完。")
    assert s.row.status == "waiting" and s.row.ask["kind"] == "approve"
    assert s.row.ask["action"] == PLAN["action"]


async def test_an_approval_given_up_is_written_down(db_session, monkeypatch):
    """后面那一轮换了做法、直接交付：之前请的批准没发出，记一笔，下一轮不会以为批过。"""
    s = await _employee(db_session, monkeypatch)
    await _tool(s, s.turn, "request_approval", PLAN)
    turn = await _then_a_word(s, "等你批准。", "不用改状态了")
    await _ends(s, turn, f"{s.row.code} 完成：没有改状态")
    assert s.row.status == "done" and len(await _events(s, approval.UNSENT)) == 1


async def test_being_stuck_is_not_talked_away(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    s.row.requester_bot_id = None  # 直接派给它的事：卡住了发卡给人
    await _tool(s, s.turn, "report_stuck", {**STUCK, "handler_id": str(s.bob.id)})
    turn = await _then_a_word(s, f"{s.row.code} 卡住了：没有导出权限")
    await _ends(s, turn, "不客气。")
    assert s.row.status == "waiting" and s.row.ask["to_user_id"] == str(s.bob.id)
    assert STUCK["reason"] in s.row.ask["reason"]


async def test_what_is_missing_is_not_talked_away(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    turn = await _then_a_word(s, "还缺：最新价目表，请 alice 发")
    await _ends(s, turn, "不客气。")
    assert s.row.status == "waiting"
    assert s.row.waiting_on["human_text"] == "等补充：最新价目表，请 alice 发"


@pytest.mark.parametrize("how", ["write_card", "form"])
async def test_a_card_still_out_is_waited_for_after_the_word(db_session, monkeypatch, how):
    s = await _employee(db_session, monkeypatch)
    if how == "write_card":
        state = _staged(s, s.turn)
    else:
        s.db.add(
            CredentialRequest(
                origin_task_id=s.turn.id,
                user_id=s.alice.id,
                bot_id=s.lead.id,
                origin_kind="chat",
                origin_chat_id=f"work:{s.row.code}",
                origin_chat_type="single",
                fields=[{"key": "API_KEY", "label": "k", "secret": True}],
                expires_at=utcnow() + HOUR,
            )
        )
    await s.db.flush()
    assert await _comment(s, "辛苦了")
    await _ends(s, s.turn, "提交了，等你处理。")
    if how == "write_card":
        await confirm.send_card(s.db, state, {"card": 1}, now=utcnow())  # 一轮结束时发出
        await _delivered(s, state.state["card_key"])
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await _ends(s, turn, "不客气。")
    assert s.row.status == "waiting" and s.row.waiting_on["user_id"] == str(s.alice.id)
    assert s.row.waiting_on.get("write_card" if how == "write_card" else "credential")
    if how == "write_card":
        # 他点了：续接的那一轮说了算。
        await confirm.resume(s.db, s.turn, state, "第 1 项成功")
        await s.db.commit()
        (turn,) = await _turns(s.db, s.row)
        await _opens(s, turn)
        await _ends(s, turn, "改好了，核对过。")
        assert (s.row.status, s.row.summary) == ("done", "改好了，核对过。")


async def test_a_card_clicked_during_the_word_is_followed_through(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    state = _staged(s, s.turn)
    turn = await _then_a_word(s, "提交了，等你确认。")
    await confirm.resume(s.db, s.turn, state, "第 1 项成功")
    await s.db.commit()
    await _ends(s, turn, "不客气。")
    assert s.row.status == "waiting"  # 续接的那一轮还没做，不算做完
    (last,) = await _turns(s.db, s.row)
    await _opens(s, last)
    await _ends(s, last, "改好了，核对过。")
    assert (s.row.status, s.row.summary) == ("done", "改好了，核对过。")


async def test_what_is_kept_survives_a_pause(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    await _tool(s, s.turn, "submit_result", DELIVERED)
    turn = await _then_a_word(s, "交了。")
    s.row.waiting_on = waits.keep(s.row, {"kind": "paused", "human_text": "暂停了"})
    s.row.status = "waiting"
    paused = dict(s.row.waiting_on)
    await _ends(s, turn, "停了", log_status="cancelled")
    assert s.row.waiting_on == paused
    s.row.status, s.row.waiting_on = "in_progress", None
    await execute.start(s.db, s.row, bot=s.lead, trigger="retry", triggered_by={}, silent=True)
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await _ends(s, turn, "没有别的了。")
    assert (s.row.status, s.row.summary) == ("done", DELIVERED["result"])


async def test_what_is_kept_does_not_follow_the_task_to_someone_else(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    await _tool(s, s.turn, "submit_result", DELIVERED)
    await _then_a_word(s, "交了。")
    other = await _other_employee(s)
    await service.assign(s.db, s.row, s.alice, service.Assignee("bot", other.id))
    assert unsettled.held(s.row) is None


# ---- 他办完之后续接的那一轮 ----------------------------------------


async def test_the_turn_after_the_click_hears_what_changed(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    state = await _parked(s, "write_card")
    await _edit(s, brief=NEW)
    assert await _turns(s.db, s.row) == []
    await confirm.resume(s.db, s.turn, state, "第 1 项成功")
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    assert NEW in await _opens(s, turn)
    assert "github_wake" not in (s.row.delivery or {})
    # 这一轮又断了：改的内容跟着重来的那一轮。
    await s.db.refresh(turn)
    assert NEW in await turns.original_note(s.db, turn)


async def test_the_turn_after_the_form_hears_what_changed(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    form = await _parked(s, "form")
    await _edit(s, brief=NEW)
    form.status = "submitted"
    turn = Task(
        bot_id=s.lead.id,
        kind=credentials.RESUME_KIND,
        user_id=s.alice.id,
        inbound_event_id=s.turn.inbound_event_id,
        session_key=s.turn.session_key,
        payload={"credential_request_id": str(form.id)},
    )
    s.db.add(turn)
    await s.db.commit()
    assert NEW in await _opens(s, turn)
    await s.db.refresh(turn)
    note = await turns.original_note(s.db, turn)
    assert NEW in note and "API_KEY" in note


async def test_a_paused_task_keeps_what_changed_for_the_resume(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    state = await _parked(s, "write_card")
    await _edit(s, brief=NEW)
    s.row.waiting_on = waits.keep(s.row, {"kind": "paused", "human_text": "暂停了"})
    await confirm.resume(s.db, s.turn, state, "第 1 项成功")
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    ctx = SimpleNamespace(task=turn, public_base_url=BASE, work_board={}, cipher=s.cipher)
    speaker = SimpleNamespace(user_id=s.alice.id, display_name="alice")
    intake = SimpleNamespace(
        session_key=f"work:{s.row.code}", bot=s.lead, speaker=speaker, chat_type="single"
    )
    await work.note(s.db, ctx, intake)
    assert NEW in github_hooks.take_wakes(s.row)


# ---- 附件交给谁 ----------------------------------------


def _wants(row: WorkTask, user, what: str) -> None:
    row.status, row.claimed_at = "waiting", utcnow()
    row.waiting_on = {"kind": "human", "user_id": str(user.id), "human_text": f"等补充：{what}"}


async def test_material_goes_to_the_task_that_wants_it_not_the_one_just_edited(
    db_session, monkeypatch
):
    s = await _employee(db_session, monkeypatch, running=False)
    child = s.row
    _wants(child, s.alice, "价目表")
    s.row = s.root
    s.row.status, s.row.waiting_on = "in_progress", None
    await _edit(s, due_at=utcnow() + timedelta(days=3))
    s.row = child
    await _attach(s, code=s.root.code)
    (turn,) = await _turns(s.db, child)
    assert "价目表.xlsx" in turn.payload["work_note"]
    (edited,) = await _turns(s.db, s.root)
    assert "价目表.xlsx" not in edited.payload["work_note"]


async def test_two_tasks_wanting_material_each_get_their_own(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    first = s.row
    s.row, s.lead = s.root, s.head
    second = await _child(s, "写文案")
    await _finish_runs(s.db, second)
    _wants(first, s.alice, "价目表")
    _wants(second, s.alice, "文案稿")
    await s.db.commit()
    s.row = first
    await _attach(s, name="价目表.xlsx")
    await _attach(s, name="价目表续.xlsx")  # 接着在同一页传的也归它
    s.row = second
    await _attach(s, name="文案稿.docx")
    (a,), (b,) = await _turns(s.db, first), await _turns(s.db, second)
    assert "价目表续.xlsx" in a.payload["work_note"] and "文案稿" not in a.payload["work_note"]
    assert "文案稿.docx" in b.payload["work_note"] and "价目表" not in b.payload["work_note"]


async def test_editing_then_uploading_on_the_same_page_is_one_turn(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    _wants(s.row, s.alice, "价目表")
    await _edit(s, brief=NEW)  # 改完它就排上了，不再算「等补充」
    await _attach(s)
    (turn,) = await _turns(s.db, s.row)
    assert NEW in turn.payload["work_note"] and "价目表.xlsx" in turn.payload["work_note"]


# ---- 上级、下级 ----------------------------------------


async def test_cancelling_the_whole_thing_waits_for_the_merge(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    child = await _ask(s, s.bob)
    child.status, child.ask = "waiting", None
    child.waiting_on = {**MERGING, "claimed_at": utcnow().isoformat()}
    await s.db.commit()
    with pytest.raises(service.WorkTaskError, match=f"{child.code} 平台正在合并或发布"):
        await service.cancel(s.db, s.row, s.alice, "不做了")
    assert s.row.status != "cancelled" and child.waiting_on["kind"] == "ship"
    child.waiting_on = {**MERGING, "state": "token"}  # 停下来等他本人的可以
    await service.cancel(s.db, s.row, s.alice, "不做了")
    assert s.row.status == "cancelled"


async def test_an_old_card_running_out_does_not_end_the_wait_for_material(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch)
    card = await _parked(s, "write_card")
    assert await _comment(s, "先别点，价格要改，我回头发新的价目表")
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await _ends(s, turn, "还缺：新的价目表，请 alice 发")
    before = dict(s.row.waiting_on)
    assert await _lapses(s, card) == 0
    assert s.row.waiting_on == before and await _turns(s.db, s.row) == []
    # 只记下，他发来价目表那一轮一起交。
    assert await _comment(s, "价目表在 https://example.com/price")
    (turn,) = await _turns(s.db, s.row)
    assert "没有在时限内处理写操作确认卡" in turn.payload["work_note"]


@pytest.mark.parametrize("tool", ["close_task", "cancel_task"])
async def test_a_merge_finished_meanwhile_is_not_reported_as_dropped(
    db_session, db_engine, monkeypatch, tool: str
):
    """关掉的同时平台刚好合并完：按最新的说，做完的那件也不改成取消。"""
    s = await _lead(db_session, monkeypatch)
    question = await _ask(s, s.bob)
    question.status, question.ask = "waiting", None
    question.waiting_on = {**MERGING, "state": "queued"}
    s.turn.payload = {k: v for k, v in s.turn.payload.items() if k != "work_task_id"}
    s.turn.user_id = s.alice.id
    await s.db.commit()
    args = {
        "close_task": {"user_id": str(s.alice.id), "quote": "不做了", "reason": "需求撤了"},
        "cancel_task": {"code": question.code, "reason": "需求撤了"},
    }[tool]
    async with make_session_factory(db_engine)() as platform:
        done = await platform.get(WorkTask, question.id, with_for_update=True)
        done.status, done.waiting_on, done.summary = "done", None, "同意；PR 已合并"
        await platform.flush()
        async with waits_for_lock(platform, _call(s, tool, **args)) as closing:
            await platform.commit()
    out = closing.result()
    if tool == "close_task":
        assert out["ok"] and "platform" not in out
    else:
        assert "已经结束了" in out["message"]
    await s.db.refresh(question)
    assert question.status == "done" and question.summary == "同意；PR 已合并"
