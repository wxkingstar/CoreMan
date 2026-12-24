"""人改了要求、传了附件、重开、评论、改派，或该他点的没点：AI 员工当场知道，不等它碰巧再开一轮。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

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
    Task,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.feishu_docs import consent
from coreman.core.personal_credentials import service as credentials
from coreman.core.systems_catalog import confirm
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    execute,
    expiry,
    feishu_access,
    flow,
    github_hooks,
    people,
    service,
    stop,
    waits,
)
from coreman.runtime.worker.chat import work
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
        "since": (utcnow() - people.GATHER_MAX).isoformat(),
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
    """代表人锁定时每个人的都以代表人的身份做：合成一轮看的是谁改的。"""
    s = await _employee(db_session, monkeypatch, running=False)
    s.row.reviewer_user_id, s.row.principal_pinned = s.bob.id, True
    await _edit(s, s.bob, brief=NEW)
    await _edit(s, s.bob, title="改退货页面")
    (turn,) = await _turns(s.db, s.row)
    assert turn.user_id == s.alice.id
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
    await _edit(s, brief=NEW)
    (turn,) = await _turns(s.db, s.row)
    assert NEW in turn.payload["work_note"] and child.code in turn.payload["work_note"]
    assert s.row.waiting_on["codes"] == [child.code]
    await _child_done(s, child)
    assert len(await _turns(s.db, s.row)) == 2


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
    assert row.status == "todo" and row.ask["to_user_id"] == str(s.bob.id)
    assert "少盘了一层" in row.ask["said"]
    card = await s.db.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-task:{row.id}:ask:{row.ask['id']}")
    )
    assert card is not None and card.target["user_id"] == "ou_bob"
    # 他自己重开自己手上的：接着做，不用问他接不接。
    row.status, row.ask = "done", None
    await _reopen(s, s.bob)
    assert row.status == "in_progress" and row.ask is None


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


async def test_reopening_a_question_asks_it_again(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    s.row = await _ask(s, s.bob)
    first = dict(s.row.ask)
    service.finish(s.row, "用蓝色")
    await s.db.commit()
    await _reopen(s, s.bob, reason="设计稿改了")  # 他想改自己答过的
    ask = s.row.ask
    assert s.row.status == "todo" and ask["id"] != first["id"]
    for key in ("question", "options", "why", "context", "to_user_id"):
        assert ask[key] == first[key]
    assert ask.get("deciders") == first.get("deciders")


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


async def test_merging_and_releasing_are_not_cut_short(db_session, monkeypatch):
    s = await _employee(db_session, monkeypatch, running=False)
    s.row.status = "waiting"
    s.row.waiting_on = {"kind": "ship", "steps": [], "memo": {}}
    for change in (
        service.cancel(s.db, s.row, s.alice, "不做了"),
        service.assign(s.db, s.row, s.alice, service.Assignee("human", s.bob.id)),
    ):
        with pytest.raises(service.WorkTaskError, match="正在合并或发布"):
            await change
    assert s.row.status == "waiting" and s.row.waiting_on["kind"] == "ship"
    # 停下来等他本人填令牌的不算在做：他可以不做了。
    s.row.waiting_on = {**s.row.waiting_on, "state": "token"}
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
