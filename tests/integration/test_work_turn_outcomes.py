"""任务会话的一轮：开轮前核对员工、代表人和运行时，收尾时把交付后的安排、确认卡写到任务上。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from coreman.core.chat import dispatch
from coreman.core.db.models import (
    BotAllowedUser,
    OutboxItem,
    RelayServer,
    Task,
    WorkTask,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import aftercare, agent_tools, execute, results, service
from coreman.runtime.worker.chat.handler import ChatTaskHandler
from tests.fakes import fake_relay
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_choice_submit import _run as _submit
from tests.integration.test_choice_submit import _submit_task, _submitted_state
from tests.integration.test_group_dispatch import another_bot
from tests.integration.test_work_task_execution import _run
from tests.integration.test_work_task_github_hooks import _turns
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_lead_backstops import _staff_task
from tests.integration.test_work_task_no_gaps import _direct, _lost
from tests.integration.test_work_task_people import DELIVERED, _employee, _then_a_word, _tool
from tests.integration.test_work_task_recover import (
    _asked,
    _claimed,
    _events,
    _lead_waits,
    _run_of,
)
from tests.integration.test_work_task_stuck import _fresh, _queued, _started
from tests.integration.test_work_task_waits import (
    _child_done,
    _ends,
    _opens,
)
from tests.integration.worker_helpers import build_ctx


async def _handled(db_engine, db_session, turn: Task) -> FakeRelay:
    """工作进程处理认领到的这一轮；返回假运行时，看有没有真的去请求模型。"""
    relay = FakeRelay("normal")
    ctx = build_ctx(db_engine, turn, relay_client_factory=lambda _r: relay.client())
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    await db_session.refresh(turn)
    return relay


# ---- 开轮前核对 ---------------------------------------------------------------------


REFUSED = {
    "employee disabled": "执行员工已停用",
    "principal left": "认不出说话的人，没有交给执行员工",
    "principal removed": "代表人不在执行员工的可用名单里",
    "relay off": "执行员工的运行时不可用",
    "relay gone": "执行员工的运行时不可用",
}


@pytest.mark.parametrize("change", list(REFUSED))
async def test_a_queued_turn_is_refused_once_it_may_no_longer_run(db_engine, db_session, change):
    """任务排队期间员工停用、名单收紧、运行时没了：不请求模型，停下找负责的人并写明原因。"""
    reason = REFUSED[change]
    bot, row, _, alice, bob, _ = await _started(db_session)
    if change == "employee disabled":
        bot.enabled = False
    elif change == "principal left":
        alice.status = "disabled"
    elif change == "principal removed":
        db_session.add(BotAllowedUser(bot_id=bot.id, user_id=bob.id))
        # 别的员工的名单里有她，不算数。
        other = await another_bot(db_session, bot, "data_bot", "数据助手")
        db_session.add(BotAllowedUser(bot_id=other.id, user_id=alice.id))
    elif change == "relay off":
        (await db_session.get(RelayServer, bot.relay_server_id)).is_active = False
    else:
        bot.relay_server_id = None
    await db_session.commit()
    turn = await _claimed(db_session)
    relay = await _handled(db_engine, db_session, turn)

    assert relay.requests == []
    assert (turn.status, turn.error_code) == ("failed", "work_unavailable")
    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.waiting_on["kind"] == "human"
    assert reason in row.waiting_on["human_text"] and reason in row.ask["reason"]
    assert [e.human_text for e in await _events(db_session, row, "failed")] == [reason]


async def test_people_on_the_allowed_list_still_get_their_turn(db_engine, db_session):
    bot, row, _, alice, _, _ = await _started(db_session)
    db_session.add(BotAllowedUser(bot_id=bot.id, user_id=alice.id))
    await db_session.commit()
    turn = await _claimed(db_session)
    relay = await _handled(db_engine, db_session, turn)
    assert len(relay.requests) == 1 and turn.status == "succeeded"


@pytest.mark.parametrize("allowed", [True, False])
async def test_a_former_principal_needs_to_be_allowed_too(db_engine, db_session, allowed):
    """alice 那一轮排着时代表人换成了 bob：仍以 alice 的身份做，但她得在可用名单里。"""
    bot, row, first, alice, bob, _ = await _started(db_session)
    row.principal_user_id = bob.id
    for user in (alice, bob) if allowed else (bob,):
        db_session.add(BotAllowedUser(bot_id=bot.id, user_id=user.id))
    await db_session.commit()
    turn = await _claimed(db_session)
    assert turn.id == first.id
    relay = await _handled(db_engine, db_session, turn)
    row = await _fresh(db_session, row)
    if allowed:
        assert len(relay.requests) == 1 and turn.status == "succeeded"
        return
    assert relay.requests == [] and turn.error_code == "work_unavailable"
    assert "说话的人不在执行员工的可用名单里" in row.waiting_on["human_text"]


@pytest.mark.parametrize("who", ["a former principal", "someone unregistered"])
async def test_a_discussion_is_told_whoever_spoke(db_engine, db_session, who):
    """讨论不以任何人的身份做事：说话的人不在可用名单里、认不出是谁，都照样交给员工。"""
    bot, row, turn, _, bob, _ = await _started(db_session)
    row.principal_user_id, row.principal_pinned = bob.id, True
    db_session.add(BotAllowedUser(bot_id=bot.id, user_id=bob.id))
    if who == "someone unregistered":
        turn.payload = {
            **turn.payload,
            "platform_user_id": "ou_stranger",
            "work_mode": dispatch.DISCUSSION,
        }
    await db_session.commit()
    turn = await _claimed(db_session)
    relay = await _handled(db_engine, db_session, turn)
    assert len(relay.requests) == 1 and turn.status == "succeeded"
    assert turn.payload["work_mode"] == dispatch.DISCUSSION


@pytest.mark.parametrize(
    ("said_on", "child_done", "handed"),
    [("task", True, True), ("subtask", False, False), ("subtask", True, True)],
)
async def test_a_refused_turn_leaves_the_childs_news_for_the_next_one(
    db_engine, db_session, monkeypatch, said_on, child_done, handed
):
    """牵头的调度员在等子任务时排的一轮没能开：子任务刚有的结果照样另排一轮交给它；别人在子任务上
    说的话放回任务上，子任务还没完就等它有了结果一起交，不当场再叫（原因还在，叫了又断）。"""
    lead, _, _, bob, row, child = await _lead_waits(db_session, monkeypatch)
    words = "按钮改成蓝色"
    if said_on == "task":
        await _asked(db_session, row, bob, words)
    else:
        assert await execute.tell_parent(db_session, child, bob, words)
    # 只留这一轮给工作进程认领。
    await db_session.execute(
        update(Task).where(Task.session_key != f"work:{row.code}").values(status="succeeded")
    )
    await db_session.commit()
    turn = await _claimed(db_session)
    assert turn.session_key == f"work:{row.code}"
    if child_done:
        await _child_done(SimpleNamespace(db=db_session), child)
    (await db_session.get(RelayServer, lead.relay_server_id)).is_active = False
    await db_session.commit()
    relay = await _handled(db_engine, db_session, turn)

    assert relay.requests == [] and turn.error_code == "work_unavailable"
    notes = [t.payload["work_note"] for t in await _queued(db_session, row)]
    row = await _fresh(db_session, row)
    if not handed:
        assert notes == [] and row.waiting_on["codes"] == [child.code]
        assert words in results.words(row, bob.id)
        return
    assert any(f"### {child.code}" in note and "改好了" in note for note in notes)
    assert any(words in note for note in notes) is (said_on == "subtask")


# ---- 任务已经转给别人 ------------------------------------------------------------------


async def test_the_former_employee_answering_leaves_the_task_alone(
    db_engine, db_session, monkeypatch
):
    """任务转给了别的员工、正等 alice 答卡，这时她点了旧员工留下的选择卡：旧员工照常回答，
    即使写了「完成」，任务的状态、负责人、在等谁都不变。"""
    old, row, first, alice, _, _ = await _started(db_session)
    first.status = "succeeded"
    relay = await db_session.get(RelayServer, old.relay_server_id)
    state, _ = await _submitted_state(db_session, old, relay, user="ou_a")
    state.state = {
        **state.state,
        "context": {**state.state["context"], "session_key": f"work:{row.code}"},
    }
    new = await another_bot(db_session, old, "data_bot", "数据助手")
    row.assignee_bot_id = new.id
    service.stuck(row, "要确认统计口径", handler=None, candidates=[])
    await db_session.commit()
    before = (row.status, row.assignee_bot_id, dict(row.waiting_on), dict(row.ask))

    turn = await _submit_task(db_session, old, state, user="ou_a")
    answer = [fake_relay._text(f"{row.code} 完成：按新口径"), fake_relay.FINISH, fake_relay.DONE]
    monkeypatch.setitem(fake_relay.SCENARIOS, "work_answer", lambda: answer)
    fake = FakeRelay("work_answer")
    await _submit(db_engine, turn, fake)
    await db_session.refresh(turn)
    assert turn.status == "succeeded" and len(fake.requests) == 1
    row = await _fresh(db_session, row)
    assert (row.status, row.assignee_bot_id, row.waiting_on, row.ask) == before


# ---- 交付后的安排 ---------------------------------------------------------------------


async def _delivers(db_session, row, bot, turn: Task, items: list[dict], base_url: str) -> None:
    """它在这一轮里用交付工具交了结果，带上之后的安排。"""
    args = {"result": "价格页已改好", "output": "全文", "digest": "记要", "report": "汇报"}
    done = await agent_tools.invoke(
        db_session,
        row,
        bot,
        "submit_result",
        {**args, "aftercare": items},
        chat_task_id=turn.id,
        base_url=base_url,
    )
    assert done.get("ok"), done
    await db_session.commit()


@pytest.mark.parametrize("checked", [False, True])
async def test_what_comes_after_a_delivery_is_arranged_when_the_turn_ends(
    db_engine, db_session, monkeypatch, checked
):
    """员工交付时写了之后谁做什么：这一轮结束时建成各自的任务；写明请 carol 验收的停下等她，
    不直接算完成。"""
    bot, row, turn, alice, bob, carol = await _started(db_session)
    helper = await another_bot(db_session, bot, "data_bot", "数据助手")
    row.review_required = False
    items = [
        {
            "kind": "todo",
            "to_id": str(bob.id),
            "text": "给正式库开读取授权",
            "human_only": "要管理员授权",
            "human_reason": "account",
        },
        {"kind": "ai", "to_id": str(helper.id), "text": "补一个重试上限的测试"},
    ]
    if checked:
        items.append({"kind": "check", "to_id": str(carol.id), "text": "打开价格页看配色"})
    await _delivers(db_session, row, bot, turn, items, "http://localhost")
    done, _ = await _run(db_engine, db_session, monkeypatch, "交了。")
    assert done.status == "succeeded", (done.error_code, done.error_message)

    row = await _fresh(db_session, row)
    made = {
        task.title: task
        for task in await db_session.scalars(
            select(WorkTask).where(WorkTask.related_codes.any(row.code))
        )
    }
    (todo,) = made.values()
    assert todo.title == "给正式库开读取授权" and todo.assignee_user_id == bob.id
    (follow,) = await aftercare.unstarted(db_session, row)
    assert follow.item["to_id"] == str(helper.id) and follow.item["result"] == "价格页已改好"
    asked = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{todo.id}:ask:%"))
    )
    assert asked.target["user_id"] == "ou_b"
    if not checked:
        assert (row.status, row.summary) == ("done", "价格页已改好")
        return
    assert row.status == "review" and row.closed_at is None
    assert row.reviewer_user_id == carol.id and row.ask["to_user_id"] == str(carol.id)
    assert row.ask["question"] == "请验收：打开价格页看配色"
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-task:{row.id}:ask:{row.ask['id']}")
    )
    assert card.target["user_id"] == "ou_c"


async def test_plans_after_a_delivered_pr_are_left_to_the_dispatcher(
    db_engine, db_session, monkeypatch
):
    """调度员派出去的事交回了 PR：转给调度员推到上线。员工写的后续安排平台不执行，原样告诉调度员；
    员工那一轮的运行记录结束，任务页不再显示他还在做。"""
    lead, _, alice, bob, (staff, *_), _, _, goal = await _group(db_session, monkeypatch)
    task = await _staff_task(db_session, goal, lead, staff, alice)
    task.status, task.claimed_at = "todo", None
    await execute.start(
        db_session, task, bot=staff, trigger="chat", triggered_by={"name": "alice"}, silent=True
    )
    (turn,) = await _queued(db_session, task)
    # 只留这一轮给工作进程认领。
    await db_session.execute(update(Task).where(Task.id != turn.id).values(status="succeeded"))
    pr = "https://github.com/acme/web/pull/720"
    items = [
        {
            "kind": "todo",
            "to_id": str(bob.id),
            "text": "上线后看一眼退款金额",
            "human_only": "要他本人登录后台看",
            "human_reason": "account",
        }
    ]
    await _delivers(db_session, task, staff, turn, items, "http://localhost")
    done, _ = await _run(db_engine, db_session, monkeypatch, f"交了，PR 在 {pr}")
    assert done.id == turn.id and done.status == "succeeded", (done.error_code, done.error_message)

    task = await _fresh(db_session, task)
    assert task.assignee_bot_id == lead.id and task.status == "waiting"
    (handed,) = await _queued(db_session, task)
    note = handed.payload["work_note"]
    assert pr in note and "平台没有执行，由你决定怎么安排" in note
    assert "待办：bob 上线后看一眼退款金额" in note
    assert not await db_session.scalar(
        select(WorkTask.id).where(WorkTask.title == "上线后看一眼退款金额")
    )
    run = await _run_of(db_session, turn)
    assert (run.bot_id, run.status) == (staff.id, "done") and run.ended_at is not None
    assert "价格页已改好" in run.outcome


async def test_a_kept_delivery_waits_for_the_broken_turn_to_be_redone(db_session, monkeypatch):
    """交付之后 alice 补了要求，那一轮断了、等着重来；这时先答了她一句闲聊：任务不按之前的交付
    算完成，补的要求做完再定。"""
    s = await _employee(db_session, monkeypatch)
    await _tool(s, s.turn, "submit_result", DELIVERED)
    added = await _then_a_word(s, "交了。", "再查一遍上周的")
    direct = _direct(s, added)
    s.db.add(direct)
    await s.db.commit()
    await _lost(s, added)
    await _opens(s, direct, speaker=s.alice)
    await _ends(s, direct, "还在查，大概半小时。")
    assert (s.row.status, s.row.waiting_on["kind"]) == ("waiting", "queue")
    (again,) = await _turns(s.db, s.row)
    assert "再查一遍上周的" in again.payload["work_note"] and again.run_after <= utcnow()
    run = await _run_of(s.db, direct)
    assert run.status == "waiting" and run.ended_at is not None

    # 重来的那一轮看过、没有要改的：这才按之前的交付算完成。
    await _opens(s, again)
    await _ends(s, again, "上周的也对得上。")
    assert (s.row.status, s.row.summary) == ("done", DELIVERED["result"])
