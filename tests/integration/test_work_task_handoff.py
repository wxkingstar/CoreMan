"""把事情交给别的 AI 员工：整件转交后对方带着交接内容接着做；派活时写的截止时间存得下来。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    Task,
    TaskStream,
    User,
    UserReached,
    WorkTask,
    WorkTaskEvent,
)
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_approval import (
    _card,
    _child,
    _ends,
    _queued,
    _updates,
    _use,
)
from tests.integration.test_work_task_execution import _run
from tests.integration.test_work_task_subtasks import BASE, _fresh, _setup

HANDOFF = "退货单共 120 张，已经去掉测试单；还差按渠道拆开"


def _give(bot: Bot) -> dict[str, str]:
    return {"to_bot_id": str(bot.id), "reason": "退货数据归他管", "handoff": HANDOFF}


async def _working(db_session):
    """alice 交给 lead 的一件事，他的这一轮正在跑。"""
    lead, helper, alice, parent, turn = await _setup(db_session)
    parent.status, parent.waiting_on, parent.claimed_at = "in_progress", None, datetime.now(UTC)
    turn.status = "running"
    await db_session.commit()
    return lead, helper, alice, parent, turn


async def _colleague(db_session, like: Bot) -> Bot:
    bot = Bot(
        bot_key="returns_bot",
        platform="feishu",
        name="退货助手",
        created_by=like.created_by,
        relay_server_id=like.relay_server_id,
        model=like.model,
        working_dir="/data/skills/returns_bot",
        system_prompt="你是退货助手",
        merged_system_prompt="你是退货助手",
        credentials_enc=like.credentials_enc,
        env_vars_enc=like.env_vars_enc,
    )
    db_session.add(bot)
    await db_session.flush()
    return bot


async def _woken(db_session, row: WorkTask, bot: Bot) -> Task:
    """平台因为别的事叫他起来一轮，这一轮开始了。"""
    payload = {"work_task_id": row.id, "work_trigger": "github"}
    turn = Task(
        bot_id=bot.id,
        kind="chat",
        session_key=f"work:{row.code}",
        status="running",
        payload=payload,
    )
    db_session.add(turn)
    await db_session.flush()
    ctx = SimpleNamespace(
        task=SimpleNamespace(id=turn.id, payload=payload), public_base_url=BASE, work_choice=None
    )
    await work.mark_started(
        db_session, ctx, SimpleNamespace(session_key=turn.session_key, bot=bot, model="demo")
    )
    await db_session.commit()
    return turn


async def test_the_other_employee_takes_over_with_what_was_handed_on(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, helper, alice, row, turn = await _working(db_session)
    db_session.add(UserReached(bot_id=helper.id, user_id=alice.id, platform_chat_id="oc_dm_data"))
    given = await _use(db_session, row, lead, turn, "handoff_task", _give(helper))
    assert given["ok"] is True and "数据助手" in given["next"], given

    row = await _fresh(db_session, row)
    assert row.assignee_bot_id == helper.id and row.principal_user_id == alice.id
    (queued,) = await _queued(db_session, row)
    assert queued.bot_id == helper.id and queued.user_id == alice.id
    assert HANDOFF in queued.payload["work_note"]
    # 经过里写明谁转给谁、为什么，交接内容点开看得到。
    said = await db_session.scalar(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "handoff")
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    assert said.human_text == f"{lead.name} → 数据助手：退货数据归他管"
    assert said.agent_detail["note"] == HANDOFF

    # 转出去的那位这一轮收尾：事情已经不在他手里，他的回复不改任务。
    await _ends(db_session, row, lead, turn, f"{row.code} 完成：已经转交")
    assert row.assignee_bot_id == helper.id and row.status != "done" and row.summary != "已经转交"
    turn.status = "succeeded"
    await db_session.commit()

    done, request = await _run(
        db_engine, db_session, monkeypatch, f"{row.code} 完成：线上渠道退货率 4.2%"
    )
    assert done.bot_id == helper.id and HANDOFF in str(request)
    # 顶层的事有人在等：回复发到代表人和接手员工的私聊里。
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == done.id))
    assert stream.reply_context["chat_id"] == "oc_dm_data"
    assert not stream.reply_context.get("_silent")
    row = await _fresh(db_session, row)
    assert row.status == "review" and row.summary == "线上渠道退货率 4.2%"


async def test_a_subtask_passed_on_still_reports_to_the_one_who_split_it(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, helper, alice, parent, turn = await _working(db_session)
    other = await _colleague(db_session, helper)
    db_session.add(UserReached(bot_id=other.id, user_id=alice.id, platform_chat_id="oc_dm_other"))
    made = await _use(
        db_session,
        parent,
        lead,
        turn,
        "create_task",
        {"title": "查退货率", "brief": "b", "assignee": {"type": "bot", "id": str(helper.id)}},
    )
    await _use(db_session, parent, lead, turn, "wait_for", {})
    turn.status = "succeeded"
    child = await _child(db_session, made)
    doing = await db_session.scalar(select(Task).where(Task.session_key == f"work:{child.code}"))
    child.status, child.waiting_on, doing.status = "in_progress", None, "running"
    await db_session.commit()
    assert (await _use(db_session, child, helper, doing, "handoff_task", _give(other)))["ok"]
    doing.status = "succeeded"
    await db_session.commit()

    done, _ = await _run(db_engine, db_session, monkeypatch, f"{child.code} 完成：退货率 4.2%")
    assert done.bot_id == other.id
    # 子任务没人在看：换了人做也不往 alice 的私聊里发。
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == done.id))
    assert stream.reply_context.get("_silent") is True
    assert (await _fresh(db_session, child)).status == "done"
    (resumed,) = await _queued(db_session, parent)
    assert resumed.bot_id == lead.id and "退货率 4.2%" in resumed.payload["work_note"]


async def test_a_card_nobody_answered_is_taken_back_when_the_task_is_passed_on(db_session):
    lead, helper, alice, row, turn = await _working(db_session)
    stuck = {
        "reason": "没有订单库的读权限",
        "todo": "给执行账号开读权限",
        "where": "数据库管理台",
        "human_only": "只有管理员能开",
        "human_reason": "account",
    }
    assert (await _use(db_session, row, lead, turn, "report_stuck", stuck))["ok"]
    await _ends(db_session, row, lead, turn, f"{row.code} 卡住了：没有订单库的读权限")
    assert row.ask["kind"] == "handle"
    await _card(db_session, row, row.ask["id"])
    # alice 没点卡片；别的事把他叫起来一轮，他改成转给有权限的同事。
    again = await _woken(db_session, row, lead)
    assert row.ask is not None
    # 他自己还登记着在等一个 PR 的检查；这件事当初是人派、等人叫开工的。
    ci = {"pr_url": "https://github.com/acme/shop/pull/7", "number": 7}
    kept = {**(row.waiting_on["kept"]), "ci": ci}
    row.waiting_on, row.start_mode = {**row.waiting_on, "kept": kept}, "manual"
    await db_session.commit()
    assert (await _use(db_session, row, lead, again, "handoff_task", _give(helper)))["ok"]
    row = await _fresh(db_session, row)
    assert row.ask is None and (row.waiting_on or {}).get("kind") != "human"
    # 接手的人马上开工，不接着替前一位等。
    assert "pull/7" not in str(row.waiting_on) and row.start_mode == "auto"
    assert [t.bot_id for t in await _queued(db_session, row)] == [helper.id]
    (closed,) = await _updates(db_session, row)
    assert "转交给数据助手" in closed and "给执行账号开读权限" not in closed


async def test_a_task_with_open_subtasks_cannot_be_passed_on(db_session):
    lead, helper, alice, row, turn = await _working(db_session)
    other = await _colleague(db_session, helper)
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {"title": "查退货率", "brief": "b", "assignee": {"type": "bot", "id": str(helper.id)}},
    )
    refused = await _use(db_session, row, lead, turn, "handoff_task", _give(other))
    assert refused["error"] == "refused" and "等它们有结果" in refused["message"]
    row = await _fresh(db_session, row)
    assert row.assignee_bot_id == lead.id and row.status == "in_progress"
    # 子任务做完了就能转。
    child = await _child(db_session, made)
    child.status, child.waiting_on, child.summary = "done", None, "退货率 4.2%"
    await db_session.commit()
    assert (await _use(db_session, row, lead, turn, "handoff_task", _give(other)))["ok"]
    assert (await _fresh(db_session, row)).assignee_bot_id == other.id


@pytest.mark.parametrize(
    ("why", "says"),
    [
        ("switched_off", "不存在、已停用或不能接任务"),
        ("takes_no_help", "没有开启接受其他 AI 员工的协作"),
        ("not_for_him", "代表人不在「退货助手」的可用名单里"),
        ("itself", "已经在这条任务链上"),
    ],
    ids=["switched_off", "takes_no_help", "not_for_him", "itself"],
)
async def test_a_task_is_not_passed_to_someone_who_cannot_start_it(db_session, why, says):
    """转过去开不了工的：当场退回，事情还在原来那位手里，不会没人做。"""
    lead, helper, alice, row, turn = await _working(db_session)
    other = await _colleague(db_session, helper)
    if why == "switched_off":
        other.enabled = False
    elif why == "takes_no_help":
        other.accept_bot_help = False
    elif why == "not_for_him":
        bob = User(login_name="bob", display_name="bob", email="bob@example.test")
        db_session.add(bob)
        await db_session.flush()
        db_session.add(BotAllowedUser(bot_id=other.id, user_id=bob.id))
    await db_session.commit()
    to = lead if why == "itself" else other
    refused = await _use(db_session, row, lead, turn, "handoff_task", _give(to))
    assert refused["error"] == "invalid_arguments" and refused["stop"] is False
    assert says in refused["message"]
    row = await _fresh(db_session, row)
    assert row.assignee_bot_id == lead.id and row.status == "in_progress"
    assert await _queued(db_session, row) == []


@pytest.mark.parametrize("kind", ["bot", "human"])
async def test_the_deadline_written_when_giving_out_work_is_kept(db_session, kind):
    lead, helper, alice, row, turn = await _working(db_session)
    row.due_at = datetime(2026, 12, 9, 10, tzinfo=UTC)
    await db_session.commit()
    work = {
        "title": "核对退货单",
        "brief": "周五下班前要",
        "assignee": {"type": kind, "id": str(helper.id if kind == "bot" else alice.id)},
        "human_only": "要到仓库现场",
        "human_reason": "offline",
    }
    bad = await _use(db_session, row, lead, turn, "create_task", {**work, "due_at": "这周五下班前"})
    assert bad["error"] == "invalid_arguments" and "due_at" in bad["message"]
    count = select(func.count()).select_from(WorkTask).where(WorkTask.parent_id == row.id)
    assert await db_session.scalar(count) == 0

    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {**work, "due_at": "2026-12-05T18:00:00+08:00"},
    )
    child = await _child(db_session, made)
    assert child.due_at == datetime(2026, 12, 5, 10, tzinfo=UTC)
    # 没写的就是没有截止，不拿上级那件的来补。
    made = await _use(db_session, row, lead, turn, "create_task", {**work, "title": "整理退货照片"})
    child = await _child(db_session, made)
    assert child.due_at is None
