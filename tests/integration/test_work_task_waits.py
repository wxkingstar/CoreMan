"""一件事同时在等几样东西：别的事叫起来一轮，不冲掉在等的 CI、约好的时间和人还没答的卡。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.chat import dispatch
from coreman.core.db.models import (
    Bot,
    CredentialRequest,
    RuntimeNode,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    agent_tools,
    control,
    execute,
    flow,
    github_hooks,
    patrol,
    service,
    sources,
    waits,
    wakeups,
)
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_github_hooks import (
    HEAD,
    MERGE_SHA,
    NEW_HEAD,
    PR,
    REPO,
    _event,
    _latest_turn,
    _message,
    _pr_open,
    _run,
    _turns,
)
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _finish_runs, _use

PR8 = f"https://github.com/{REPO}/pull/8"
CFG = github_hooks.Config()
MERGED = {
    "action": "closed",
    "pull_request": {
        "number": 7,
        "merged": True,
        "state": "closed",
        "html_url": PR,
        "merge_commit_sha": MERGE_SHA,
        "head": {"sha": HEAD},
    },
}


def _webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github_hooks, "enabled", lambda: True)
    monkeypatch.setattr(github_hooks, "config", lambda: CFG)


@pytest.fixture(autouse=True)
def _webhook_on(monkeypatch: pytest.MonkeyPatch) -> None:
    _webhook(monkeypatch)


async def _lead(db_session, monkeypatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    return SimpleNamespace(
        db=db_session,
        lead=lead,
        cipher=cipher,
        alice=alice,
        bob=bob,
        staff=staff[0],
        turn=turn,
        row=row,
    )


async def _call(s, name: str, **args: Any) -> dict[str, Any]:
    return await _use(s.db, s.row, s.lead, s.turn, name, args)


async def _child(s, title: str = "改页面") -> WorkTask:
    made = await _call(
        s,
        "create_task",
        title=title,
        brief="两步提交",
        assignee={"type": "bot", "id": str(s.staff.id)},
    )
    return await s.db.scalar(select(WorkTask).where(WorkTask.code == made["code"]))


async def _child_done(s, child: WorkTask) -> None:
    child.status, child.waiting_on, child.summary = "done", None, "改好了"
    await flow.settle(
        s.db, child, before_ask=None, before_status="in_progress", actor_id=None, base_url=BASE
    )
    await s.db.commit()


async def _opens(s, turn: Task, speaker: User | None = None) -> str:
    """这一轮开始：返回给它的说明。"""
    speaker_id = speaker.id if speaker is not None else s.row.principal_user_id
    speaker = SimpleNamespace(user_id=speaker_id, display_name="x")
    bot = await s.db.get(Bot, s.row.assignee_bot_id)
    intake = SimpleNamespace(
        model=None, session_key=f"work:{s.row.code}", bot=bot, speaker=speaker, chat_type="group"
    )
    ctx = SimpleNamespace(
        work_choice=None, task=turn, public_base_url=BASE, work_board={}, cipher=s.cipher
    )
    told = await work.note(s.db, ctx, intake)
    await work.mark_started(s.db, ctx, intake)
    turn.status = "running"
    await s.db.commit()
    return told or ""


async def _ends(s, turn: Task, body: str = "看过了。", log_status: str = "success", **more) -> None:
    await work.settle_turn(
        s.db,
        code=s.row.code,
        bot_id=s.row.assignee_bot_id,
        chat_task_id=turn.id,
        body=body,
        log_status=log_status,
        error_message=None,
        base_url=BASE,
        **more,
    )
    turn.status, turn.finished_at = "succeeded", utcnow()
    await s.db.commit()
    await s.db.refresh(s.row)


async def _runs_a_turn(s, body: str = "看过了。", **more) -> str:
    (turn,) = await _turns(s.db, s.row)
    told = await _opens(s, turn)
    await _ends(s, turn, body, **more)
    return told


async def _wait_ci(s, *urls: str) -> None:
    for url in urls or (PR,):
        assert (await _call(s, "wait_for_ci", pr_url=url))["ok"]
    await s.db.commit()


async def _ci(s, run_id: int = 1, conclusion: str = "success", number: int = 7) -> None:
    run = _run(run_id, "tests", "completed", conclusion, HEAD if number == 7 else NEW_HEAD)
    run["workflow_run"]["pull_requests"] = [{"number": number}]
    await _event(s.db, "workflow_run", run)


async def _tick(s, after: timedelta = timedelta(minutes=2), cfg=CFG, http=None) -> int:
    count = await github_hooks.tick(s.db, utcnow() + after, cfg, http)
    await s.db.commit()
    await s.db.refresh(s.row)
    return count


async def _speaks(s, text: str) -> None:
    """有人在群里补了一句，交给牵头的员工。"""
    event = await _message(s.db, s.row, s.lead, timedelta())
    await dispatch.hand_off(s.db, s.row, event_id=event.id, requester_pid="ou_alice", note=text)
    await s.db.commit()


# ---- 在等 CI、约好了时间 ----------------------------------------


async def test_ci_still_wakes_the_lead_after_someone_speaks(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    await _speaks(s, "按钮改成蓝色")
    # 那一轮排着、跑着时 CI 跑完：不打断，也不丢。
    await _ci(s)
    assert await _tick(s) == 0
    told = await _runs_a_turn(s, "好的，已经记下。")
    assert "PR #7 的 CI" in told
    assert s.row.status == "waiting" and s.row.waiting_on["kind"] == "ci"
    assert await _turns(s.db, s.row) == []  # 有在等的，不当成没安排下一步

    assert await _tick(s) == 1
    (woke,) = await _turns(s.db, s.row)
    assert woke.payload["work_trigger"] == "ci" and "全部通过" in woke.payload["work_note"]
    # 交回之后不再等它：这一轮什么都没安排，照旧当场催一次。
    await _runs_a_turn(s)
    (nudged,) = await _turns(s.db, s.row)
    assert nudged.payload["work_trigger"] == "patrol"
    assert "没有在等任何子任务或人" in nudged.payload["work_note"]
    await _runs_a_turn(s)
    assert (s.row.status, s.row.waiting_on) == ("in_progress", None)


async def test_a_comment_while_waiting_for_ci_is_handed_over(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    assert await execute.resume(s.db, s.row, s.bob, "顺便改个标题")
    await _runs_a_turn(s, "改好了标题。")
    await _ci(s)
    assert await _tick(s) == 1


async def test_ci_wait_made_while_another_turn_is_queued_survives_it(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    assert await execute.resume(s.db, s.row, s.bob, "顺便改个标题")
    await _wait_ci(s)  # 前一轮还在跑，这时才说要等 CI
    await _runs_a_turn(s, "改好了标题。")
    await _ci(s)
    assert await _tick(s) == 1


async def test_several_prs_are_handed_back_one_by_one(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    old = dict(s.row.waiting_on)
    assert set(old) == {"kind", "human_text", "ci"}  # 一个 PR 时写法不变，旧进程照样认得
    await _wait_ci(s, PR8)
    assert s.row.waiting_on["ci"]["pr_url"] == PR  # 旧进程只读这一个，要还是一个对象
    assert s.row.waiting_on["human_text"] == "等 PR #7、#8 的 CI 结果"

    await _ci(s, number=7)
    assert await _tick(s) == 1
    (first,) = await _turns(s.db, s.row)
    assert PR in first.payload["work_note"] and PR8 not in first.payload["work_note"]
    await _runs_a_turn(s)
    assert [ci["pr_url"] for ci in waits.cis(s.row.waiting_on)] == [PR8]

    await _ci(s, run_id=2, conclusion="failure", number=8)
    assert await _tick(s) == 1
    (second,) = await _turns(s.db, s.row)
    assert PR8 in second.payload["work_note"] and "没通过" in second.payload["work_note"]
    assert "kept" not in s.row.waiting_on


async def test_waiting_for_the_same_pr_again_replaces_the_old_wait(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s, PR, PR8, PR)
    assert sorted(ci["number"] for ci in waits.cis(s.row.waiting_on)) == [7, 8]


async def test_a_ci_result_that_cannot_be_handed_back_is_written_down_once(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s, PR, PR8)
    s.lead.enabled = False
    await _ci(s)
    assert await _tick(s) == 0 and await _tick(s) == 0
    assert [ci["number"] for ci in waits.cis(s.row.waiting_on)] == [8]
    said = select(WorkTaskEvent.human_text).where(
        WorkTaskEvent.work_task_id == s.row.id, WorkTaskEvent.human_text.like("%没能交回%")
    )
    assert len(list(await s.db.scalars(said))) == 1


async def test_wait_for_keeps_the_ci_until_it_is_dropped(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    # 没有子任务也没写时间：还有 CI 在等，照旧等它。
    assert (await _call(s, "wait_for"))["ok"]
    assert s.row.waiting_on["kind"] == "ci"
    child = await _child(s)
    assert (await _call(s, "wait_for", wake_on="any"))["ok"]
    assert s.row.waiting_on["codes"] == [child.code]
    assert s.row.waiting_on["ci"]["pr_url"] == PR
    assert s.row.waiting_on["human_text"] == f"等 {child.code} 的结果和 CI"
    assert (await _call(s, "wait_for", drop_ci=True))["ok"]
    assert "ci" not in s.row.waiting_on and s.row.waiting_on["codes"] == [child.code]


async def test_dropping_the_only_wait_leaves_nothing_to_wait_for(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    await _call(s, "wait_for", drop_ci=True)
    assert not waits.current(s.row)


async def test_each_thing_waited_for_is_ticked_off_on_its_own(db_session, monkeypatch):
    """子任务、CI、约好的时间一起等：等到一样只去掉一样。"""
    s = await _lead(db_session, monkeypatch)
    first, second = await _child(s, "A"), await _child(s, "B")
    at = utcnow() + timedelta(hours=2)
    await _call(s, "wait_for", wake_on="any", wake_at=at.isoformat())
    await _wait_ci(s)
    await _finish_runs(s.db, s.row)
    assert s.row.waiting_on["wake_at"] == at.isoformat()
    assert set(s.row.waiting_on["codes"]) == {first.code, second.code}

    await _child_done(s, first)
    await _runs_a_turn(s)
    waiting = s.row.waiting_on
    assert (waiting["kind"], waiting["codes"]) == ("task", [second.code])
    assert waiting["ci"]["pr_url"] == PR and waiting["wake_at"] == at.isoformat()

    await _ci(s)
    assert await _tick(s) == 1
    await _runs_a_turn(s)
    assert "ci" not in s.row.waiting_on and s.row.waiting_on["codes"] == [second.code]
    assert s.row.waiting_on["wake_at"] == at.isoformat()

    assert await patrol.tick(s.db, at + timedelta(minutes=1)) == 1
    await s.db.commit()
    (woke,) = await _turns(s.db, s.row)
    assert patrol.WAKE_HEAD in woke.payload["work_note"]
    await _runs_a_turn(s)
    assert "wake_at" not in s.row.waiting_on and s.row.waiting_on["codes"] == [second.code]
    assert s.row.waiting_on["wake_on"] == "any"


async def test_the_agreed_time_survives_other_turns(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    at = utcnow() + timedelta(hours=1)
    await _call(s, "wait_for", wake_at=at.isoformat())
    await _event(s.db, "pull_request", MERGED)
    assert await _tick(s) == 1
    await _runs_a_turn(s)
    assert await patrol.tick(s.db, at - timedelta(minutes=1)) == 0
    assert await patrol.tick(s.db, at + timedelta(minutes=1)) == 1


async def _employee_in_a_turn(s) -> Task:
    """换成一件派给普通员工的事：它在等 PR #7 的 CI，又被别的事叫起来一轮。"""
    child = await _child(s)
    await _finish_runs(s.db, child)
    s.row, s.lead = child, s.staff
    child.status, child.waiting_on = "in_progress", None
    await _wait_ci(s)
    child.waiting_on = waits.keep(child, {"kind": "queue"})
    turn = await _latest_turn(s.db, child)
    await _opens(s, turn)
    return turn


async def test_an_employee_that_only_answered_goes_on_waiting(db_session, monkeypatch):
    """不是牵头的员工也一样：在等 CI 时回了一句话，不算做完。"""
    s = await _lead(db_session, monkeypatch)
    bot_turn = await _employee_in_a_turn(s)
    child = s.row
    assert child.status == "in_progress"
    await _ends(s, bot_turn, "在等 CI，跑完就交。")
    assert child.status == "waiting" and child.waiting_on["kind"] == "ci"
    # 说了做完就是做完。
    await _opens(s, bot_turn)
    await _ends(s, bot_turn, f"{child.code} 完成：改好了")
    assert child.status == "done" and child.waiting_on is None


@pytest.mark.parametrize("how", ["form", "write_card"])
async def test_ci_waits_until_the_person_is_done(db_session, monkeypatch, how):
    """停下等人填凭证、点写操作的确认卡：CI 先跑完不来打断，免得那一轮之后没人记得还在等他。"""
    s = await _lead(db_session, monkeypatch)
    turn = await _employee_in_a_turn(s)
    if how == "form":
        s.db.add(
            CredentialRequest(
                origin_task_id=turn.id,
                user_id=s.alice.id,
                bot_id=s.staff.id,
                origin_kind="chat",
                origin_chat_id=f"work:{s.row.code}",
                origin_chat_type="single",
                fields=[{"key": "API_KEY", "label": "k", "secret": True}],
                expires_at=utcnow() + timedelta(days=1),
            )
        )
        await s.db.flush()
    else:

        async def awaiting(_session, _task_id):
            return s.alice.id

        monkeypatch.setattr(work.systems_confirm, "awaiting", awaiting)
    await _ends(s, turn, "等她处理。")
    monkeypatch.undo()
    _webhook(monkeypatch)
    key = "credential" if how == "form" else "write_card"
    assert s.row.waiting_on["kind"] == "human" and s.row.waiting_on[key]
    await _ci(s)
    assert await _tick(s) == 0
    assert s.row.waiting_on["kind"] == "human" and s.row.waiting_on[key]

    if how == "form":
        assert await wakeups.credential_saved(s.db, s.alice, [s.staff.id], ["API_KEY"]) == 1
        await s.db.commit()
    else:
        assert await execute.resume(s.db, s.row, s.alice, "点过了")
    # 他办完了：在等的 CI 还在，这时才交回。
    await _runs_a_turn(s, "接上了。")
    assert s.row.waiting_on["kind"] == "ci"
    assert await _tick(s) == 1


@pytest.mark.parametrize("paused", [False, True])
async def test_a_question_asked_while_waiting_reaches_the_person(db_session, monkeypatch, paused):
    """在等 CI 的一轮里问了「请确认」：照样发批准卡，CI 等他答复之后再交回。"""
    s = await _lead(db_session, monkeypatch)
    turn = await _employee_in_a_turn(s)
    row = s.row
    await _ends(s, turn, "请确认：要不要把旧接口也一起删掉？")
    assert row.ask["kind"] == "approve" and "旧接口" in row.ask["question"]
    assert row.waiting_on["kind"] == "human"
    await _ci(s)
    assert await _tick(s) == 0
    if paused:
        row.waiting_on = waits.keep(row, {"kind": "paused", "human_text": "暂停了"})
        assert await _tick(s) == 0 and dispatch.is_paused(row)
        # 继续推进：那张批准卡还有效，接着等他答，不另排一轮。
        await control.resume(s.db, row, s.alice, s.staff, where="进展卡")
        await s.db.commit()
        assert await _turns(s.db, row) == []
        assert row.ask["kind"] == "approve" and row.waiting_on["kind"] == "human"
        assert await _tick(s) == 0
    approver = await s.db.get(User, uuid.UUID(row.ask["to_user_id"]))
    await execute.answer(
        s.db,
        row,
        approver,
        ask_id=row.ask["id"],
        option=service.APPROVE,
        text="",
        channel="feishu",
    )
    await s.db.commit()
    await _runs_a_turn(s, "旧接口删了。")
    assert row.waiting_on["kind"] == "ci"
    assert await _tick(s) == 1


async def test_only_mentioning_a_confirmation_is_not_a_question(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    turn = await _employee_in_a_turn(s)
    s.row.tracked = True
    await _ends(s, turn, "已经确认，CI 还在跑。")
    assert s.row.ask is None and s.row.waiting_on["kind"] == "ci"


async def test_getting_stuck_does_not_lose_the_ci(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    turn = await _employee_in_a_turn(s)
    s.row.requester_bot_id, s.row.requester_user_id = None, s.alice.id
    await _ends(s, turn, f"{s.row.code} 卡住了：要人定用哪个域名")
    ask_id = s.row.ask["id"]
    await _ci(s)
    assert await _tick(s) == 1
    assert "PR #7" not in (s.row.waiting_on["human_text"]) and s.row.ask["id"] == ask_id


@pytest.mark.parametrize("tool", ["wait_for_ci", "wait_for", "wait_for_last", None])
async def test_a_child_result_during_the_turn_is_handed_back(db_session, monkeypatch, tool):
    """它这一轮跑着时子任务有了结果，它又说接着等：那个结果这一轮结束就交回，不能丢。"""
    s = await _lead(db_session, monkeypatch)
    root, boss = s.row, s.lead
    turn = await _employee_in_a_turn(s)
    sub = WorkTask(
        code="T-9901",
        title="子任务",
        status="in_progress",
        source="agent",
        parent_id=s.row.id,
        root_id=root.id,
        assignee_bot_id=boss.id,
        requester_bot_id=s.staff.id,
        principal_user_id=s.row.principal_user_id,
    )
    s.db.add(sub)
    await s.db.commit()
    s.row.status = "waiting"
    last = tool == "wait_for_last"
    assert (await _call(s, "wait_for", wake_on="any", drop_ci=last))["ok"]
    s.row.waiting_on = waits.keep(s.row, {"kind": "queue"})
    await _opens(s, turn)
    await _child_done(s, sub)
    if tool == "wait_for_ci":
        assert (await _call(s, "wait_for_ci", pr_url=PR))["ok"]
    elif tool:
        assert (await _call(s, "wait_for"))["ok"]
    await _ends(s, turn, "改好推上去了。")
    (woke,) = [t for t in await _turns(s.db, s.row) if t.id != turn.id]
    assert sub.code in woke.payload["work_note"]
    await _opens(s, woke)
    assert "codes" not in waits.current(s.row)


async def test_a_broken_turn_keeps_what_was_waited_for(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    for node in await s.db.scalars(select(RuntimeNode)):
        node.heartbeat_at = utcnow()
    await _speaks(s, "按钮改成蓝色")
    await _runs_a_turn(s, "断了", log_status="error", error_code="run_interrupted")
    assert s.row.waiting_on["kind"] == "retry"
    # 停着等平台自动接着做：CI 不在这时叫它。
    await _ci(s)
    assert await _tick(s) == 0
    assert await wakeups.tick(s.db, utcnow() + timedelta(seconds=70)) == 1
    await s.db.commit()
    await _runs_a_turn(s, "接着做完了那句。")
    assert s.row.waiting_on["kind"] == "ci"
    assert await _tick(s) == 1


# ---- 手里有没答的卡 ----------------------------------------


async def _stuck(s, handler: User | None = None) -> str:
    service.stuck(s.row, "要人定用哪个域名", handler=handler or s.bob, candidates=[])
    await s.db.commit()
    return str(s.row.ask["id"])


async def _answers(s, user: User, ask_id: str) -> None:
    await execute.answer(
        s.db,
        s.row,
        user,
        ask_id=ask_id,
        option=service.HANDLED,
        text="用 example.com",
        channel="feishu",
    )
    await s.db.commit()
    await s.db.refresh(s.row)


async def test_github_news_leaves_the_card_to_be_clicked(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    ask_id = await _stuck(s)
    before = dict(s.row.waiting_on)
    await _event(s.db, "pull_request", MERGED)
    assert await _tick(s) == 1
    assert s.row.ask["id"] == ask_id
    told = await _runs_a_turn(s, "已经合并，等域名定下来。")
    assert "bob" in told and "要人定用哪个域名" in told and "卡还有效" in told
    assert (s.row.status, s.row.waiting_on) == ("waiting", before)
    assert s.row.ask["id"] == ask_id and await _turns(s.db, s.row) == []

    await _answers(s, s.bob, ask_id)
    (woke,) = await _turns(s.db, s.row)
    assert s.row.ask is None and "用 example.com" in woke.payload["work_note"]
    await _runs_a_turn(s)
    assert s.row.waiting_on.get("kind") != "human"


@pytest.mark.parametrize("running", [False, True])
async def test_the_card_can_be_clicked_while_another_turn_is_on(db_session, monkeypatch, running):
    s = await _lead(db_session, monkeypatch)
    carol = await _person(s.db, "carol")  # 只是被问到，管不了这件事
    assert not service.can_manage(s.row, carol)
    ask_id = await _stuck(s, carol)
    await _event(s.db, "pull_request", MERGED)
    await _tick(s)
    (turn,) = await _turns(s.db, s.row)
    if running:
        await _opens(s, turn)
        assert s.row.status == "in_progress" and s.row.ask["id"] == ask_id
    await _answers(s, carol, ask_id)
    assert s.row.ask is None
    woke = (await _turns(s.db, s.row))[-1]
    assert woke.id != turn.id and "用 example.com" in woke.payload["work_note"]


async def test_patrol_leaves_the_card_alone(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    ask_id = await _stuck(s)
    s.row.due_at = utcnow() - timedelta(minutes=1)
    await s.db.commit()
    assert await patrol.tick(s.db, utcnow()) == 1
    await s.db.commit()
    assert "卡还有效" in await _runs_a_turn(s, "还差域名。")
    assert s.row.ask["id"] == ask_id and s.row.waiting_on["kind"] == "human"


async def test_a_child_result_reaches_a_lead_that_also_has_a_card_out(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    ask_id = await _stuck(s)
    await _event(s.db, "pull_request", MERGED)
    await _tick(s)
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    child = await _child(s)
    await _ends(s, turn, "先派了一件。")
    assert s.row.waiting_on["kind"] == "human" and s.row.waiting_on["codes"] == [child.code]
    await _child_done(s, child)
    await s.db.refresh(s.row)
    (woke,) = await _turns(s.db, s.row)
    assert child.code in woke.payload["work_note"] and s.row.ask["id"] == ask_id


@pytest.mark.parametrize("tool", ["wait_for", "wait_for_ci"])
async def test_waiting_for_something_else_leaves_the_card(db_session, monkeypatch, tool):
    """巡检、派活的提示都叫它以 wait_for 收尾：照做不能把别人手里的卡收回。"""
    s = await _lead(db_session, monkeypatch)
    child = await _child(s)
    ask_id = await _stuck(s)
    await _event(s.db, "pull_request", MERGED)
    await _tick(s)
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    args = {"wake_on": "any"} if tool == "wait_for" else {"pr_url": PR8}
    assert (await _call(s, tool, **args))["ok"]
    await _ends(s, turn, "子任务还在做，接着等。")
    assert s.row.ask["id"] == ask_id
    assert (s.row.waiting_on["kind"], s.row.waiting_on["codes"]) == ("human", [child.code])
    # 子任务的结果照样交回，卡照样能点。
    await _child_done(s, child)
    assert child.code in await _runs_a_turn(s)
    assert s.row.ask["id"] == ask_id
    await _answers(s, s.bob, ask_id)
    assert s.row.ask is None and "用 example.com" in await _runs_a_turn(s)


async def test_a_lead_with_a_card_out_is_still_reviewed(db_session, monkeypatch):
    """手里有卡没人答，同时在等子任务：子任务停住了，照旧隔一阵叫它复盘。"""
    s = await _lead(db_session, monkeypatch)
    child = await _child(s)
    await _stuck(s)
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    assert await patrol.tick(s.db, utcnow() + timedelta(minutes=12)) == 1
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    assert child.code in turn.payload["work_note"] and s.row.ask is not None


async def test_the_card_is_withdrawn_when_asked_to(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _stuck(s)
    child = await _child(s)
    assert (await _call(s, "wait_for", drop_card=True))["ok"]
    assert s.row.ask is None
    assert (s.row.waiting_on["kind"], s.row.waiting_on["codes"]) == ("task", [child.code])


async def test_the_person_asked_speaking_up_counts_as_an_answer(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _stuck(s)
    assert await execute.resume(s.db, s.row, s.alice, "我也觉得要快点定")
    assert s.row.ask is not None
    assert await execute.resume(s.db, s.row, s.bob, "用 example.com")
    assert s.row.ask is None


async def test_the_person_asked_comes_to_talk_to_the_employee(db_session, monkeypatch):
    """他带编号直接找员工说话，卡这就收回：说明里不能再说卡还有效、直接结束就行。"""
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    row = s.row
    left = waits.current(row)
    service.stuck(row, "要人定用哪个域名", handler=s.bob, candidates=[])
    row.waiting_on = waits.beside(left, row.waiting_on)
    await _event(s.db, "pull_request", MERGED)
    await _tick(s)
    (turn,) = await _turns(s.db, row)
    turn.payload = {k: v for k, v in turn.payload.items() if not k.startswith("work_")}
    told = await _opens(s, turn, speaker=s.bob)
    assert row.ask is None
    assert "卡还有效" not in told and "bob" in told and "要人定用哪个域名" in told
    assert "PR #7 的 CI" in told
    await _ends(s, turn, "好的。")
    assert row.waiting_on["kind"] == "ci"


# ---- 依据的消息改过、暂停 ----------------------------------------


@pytest.mark.parametrize("card", [False, True])
async def test_editing_the_request_keeps_the_waits(db_session, monkeypatch, card):
    s = await _lead(db_session, monkeypatch)
    ask_id = await _stuck(s) if card else ""
    if not card:
        await _wait_ci(s)
    event = await _message(s.db, s.row, s.lead, timedelta(minutes=1))
    source = SimpleNamespace(
        content="导出加一列", event_id=event.id, message_id="om_x", sender_pid="ou_bob"
    )
    await sources.edited(s.db, s.row, source, "导出加两列", BASE)
    await s.db.commit()
    await _runs_a_turn(s, "按两列改。")
    if card:
        assert s.row.ask["id"] == ask_id and s.row.waiting_on["kind"] == "human"
    else:
        await _ci(s)
        assert await _tick(s) == 1


@pytest.mark.parametrize("waiting", ["ci", "card"])
async def test_pausing_keeps_the_waits(db_session, monkeypatch, waiting):
    """在进展卡上点了暂停：继续之后，在等的 CI、没答的卡都还在。"""
    s = await _lead(db_session, monkeypatch)
    ask_id = await _stuck(s) if waiting == "card" else ""
    if waiting == "ci":
        await _wait_ci(s)
    await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause")
    await s.db.commit()
    assert dispatch.is_paused(s.row)
    await _ci(s)
    assert await _tick(s) == 0  # 暂停着：CI 跑完也不叫

    assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume") == "work_task_resumed"
    await s.db.commit()
    await _runs_a_turn(s, "接着推。")
    if waiting == "card":
        assert s.row.ask["id"] == ask_id
        await _answers(s, s.bob, ask_id)
        assert s.row.ask is None
    else:
        assert await _tick(s) == 1


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("wait_for", {}),
        ("wait_for_ci", {"pr_url": PR8}),
        ("wait_for_approval", {"what": "权限申请"}),
    ],
)
async def test_a_tool_call_does_not_end_the_pause(db_session, monkeypatch, tool, args):
    """点了暂停，正在收尾的那一轮还能调工具：不能因此解除暂停、又被 CI 叫起来。"""
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    await _speaks(s, "按钮改成蓝色")
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause")
    before = dict(s.row.waiting_on)
    assert "暂停" in (await _call(s, tool, **args))["message"]
    assert s.row.waiting_on == before and dispatch.is_paused(s.row)
    await _finish_runs(s.db, s.row)
    await _ci(s)
    assert await _tick(s) == 0 and dispatch.is_paused(s.row)


async def test_nothing_automatic_ends_the_pause(db_session, monkeypatch):
    """暂停期间：断掉的那一轮不自动重来，约好的时间到了、CI 跑完了都不叫，在等的一样不少。"""
    s = await _lead(db_session, monkeypatch)
    at = utcnow() + timedelta(hours=1)
    await _call(s, "wait_for", wake_at=at.isoformat())
    await _wait_ci(s)
    await _speaks(s, "按钮改成蓝色")
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause")
    before = dict(s.row.waiting_on)
    assert before["kept"]["ci"] and before["kept"]["wake_at"] == at.isoformat()
    await _ends(s, turn, "断了", log_status="error", error_code="run_interrupted")
    await _ci(s)
    later = at + timedelta(minutes=1)
    assert await _tick(s) == 0
    assert await wakeups.tick(s.db, later) == 0 and await patrol.tick(s.db, later) == 0
    assert s.row.waiting_on == before and await _turns(s.db, s.row) == []


async def test_a_resume_that_fails_is_still_waiting(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause")
    principal = await s.db.get(User, s.row.principal_user_id)
    principal.status = "disabled"
    failed = await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume")
    assert failed == "work_task_resume_failed"
    principal.status = "active"
    assert dispatch.is_paused(s.row)
    await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume")
    await _runs_a_turn(s)
    assert s.row.waiting_on["kind"] == "ci"


# ---- 等 CI：换提交、接口慢、没触发 ----------------------------------------


class Github:
    """假的 GitHub：PR 的当前提交、能不能合并、各提交上的检查。"""

    def __init__(self) -> None:
        self.head, self.state, self.mergeable = HEAD, "clean", True
        self.checks: dict[str, list[dict[str, Any]]] = {}
        self.cfg = github_hooks.Config(token="t0ken")
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self._reply))
        self.asked, self.denied = 0, False

    def _reply(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/actions/runs"):
            return httpx.Response(403, json={"message": "denied"})
        if path.endswith("/check-runs"):
            self.asked += 1
            if self.denied:
                return httpx.Response(403, json={"message": "denied"})
            return httpx.Response(
                200, json={"check_runs": self.checks.get(path.split("/")[-2], [])}
            )
        assert path.endswith("/pulls/7")
        pr = {"head": {"sha": self.head}, "state": "open"}
        return httpx.Response(
            200, json={**pr, "mergeable": self.mergeable, "mergeable_state": self.state}
        )


def _check(status: str = "completed", conclusion: str | None = "success") -> dict[str, Any]:
    return {"name": "unit", "status": status, "conclusion": conclusion}


async def _waits_on(s, github: Github, monkeypatch) -> None:
    monkeypatch.setattr(github_hooks, "config", lambda: github.cfg)
    left = await github_hooks.wait_ci(s.db, s.row, s.lead.id, PR, [], utcnow(), github.http)
    assert left["ok"] and not left.get("done")
    await s.db.commit()


async def _push(s, github: Github) -> None:
    github.head = NEW_HEAD
    pr = {"number": 7, "head": {"sha": NEW_HEAD}, "state": "open", "html_url": PR}
    await _event(s.db, "pull_request", {"action": "synchronize", "pull_request": pr})


@pytest.mark.parametrize("event_first", [True, False])
async def test_a_new_push_moves_the_wait_to_the_new_commit(db_session, monkeypatch, event_first):
    s = await _lead(db_session, monkeypatch)
    github = Github()
    github.checks[HEAD] = [_check("in_progress", None)]
    await _waits_on(s, github, monkeypatch)
    # 又推了一次：旧提交的运行被取消，这不是结论。
    github.checks = {HEAD: [_check(conclusion="cancelled")], NEW_HEAD: [_check("queued", None)]}
    if event_first:
        await _push(s, github)
    else:
        github.head = NEW_HEAD
    await _event(s.db, "workflow_run", _run(1, "tests", "completed", "cancelled"))
    assert await _tick(s, cfg=github.cfg, http=github.http) == 0
    assert s.row.waiting_on["ci"]["head_sha"] == NEW_HEAD

    github.checks[NEW_HEAD] = [_check()]
    await _event(s.db, "workflow_run", _run(2, "tests", "completed", "success", NEW_HEAD))
    assert await _tick(s, cfg=github.cfg, http=github.http) == 1
    note = (await _latest_turn(s.db, s.row)).payload["work_note"]
    assert NEW_HEAD[:7] in note and "全部通过" in note


async def test_an_api_that_lags_behind_is_asked_again_soon(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    github = Github()
    github.checks[HEAD] = [_check("in_progress", None)]
    await _waits_on(s, github, monkeypatch)
    await _event(s.db, "workflow_run", _run(1, "tests", "completed", "success"))
    tick = {"cfg": github.cfg, "http": github.http}
    assert await _tick(s, timedelta(), **tick) == 0
    asked = github.asked
    # 不用每一轮都问，也不用等下一条事件。
    assert await _tick(s, timedelta(seconds=30), **tick) == 0 and github.asked == asked
    github.checks[HEAD] = [_check()]
    assert await _tick(s, timedelta(minutes=2), **tick) == 1


@pytest.mark.parametrize(
    ("state", "mergeable", "told"),
    [("dirty", False, "冲突"), ("clean", True, "没有触发检查")],
)
async def test_a_commit_without_any_check_is_told(
    db_session, monkeypatch, state: str, mergeable: bool, told: str
):
    s = await _lead(db_session, monkeypatch)
    github = Github()
    github.state, github.mergeable = state, mergeable
    await _waits_on(s, github, monkeypatch)
    tick = {"cfg": github.cfg, "http": github.http}
    assert await _tick(s, timedelta(minutes=2), **tick) == 0
    assert await _tick(s, timedelta(minutes=4), **tick) == 1
    note = (await _latest_turn(s.db, s.row)).payload["work_note"]
    assert told in note and PR in note
    # 有的仓库用提交状态报 CI，平台看不到：不冲突时让它自己看一次，不下定论。
    assert ("gh pr checks" in note) == (state == "clean")


async def test_an_unknown_merge_state_is_checked_again(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    github = Github()
    github.state, github.mergeable = "unknown", None
    await _waits_on(s, github, monkeypatch)
    tick = {"cfg": github.cfg, "http": github.http}
    assert await _tick(s, timedelta(minutes=4), **tick) == 0
    github.state, github.mergeable = "dirty", False
    assert await _tick(s, timedelta(minutes=6), **tick) == 1
    assert "冲突" in (await _latest_turn(s.db, s.row)).payload["work_note"]


async def test_checks_that_cannot_be_read_are_not_called_missing(db_session, monkeypatch):
    """接口被拒、查不到检查：不能说成没触发，接着等。"""
    s = await _lead(db_session, monkeypatch)
    github = Github()
    github.denied = True
    await _waits_on(s, github, monkeypatch)
    assert await _tick(s, timedelta(minutes=4), cfg=github.cfg, http=github.http) == 0
    assert s.row.waiting_on["ci"]["pr_url"] == PR


async def test_a_push_whose_event_never_arrived_is_followed(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    github = Github()
    await _waits_on(s, github, monkeypatch)
    github.head = NEW_HEAD
    assert await _tick(s, timedelta(minutes=4), cfg=github.cfg, http=github.http) == 0
    assert s.row.waiting_on["ci"]["head_sha"] == NEW_HEAD


async def test_an_old_commit_is_not_taken_for_a_new_push(db_session, monkeypatch):
    """接口读不到 PR 时，登记之前收到的旧提交的事件不算又推了新提交。"""
    s = await _lead(db_session, monkeypatch)
    github = Github()
    pr = {"number": 7, "head": {"sha": HEAD}, "state": "open", "html_url": PR}
    await _event(s.db, "pull_request", {"action": "opened", "pull_request": pr})
    await _event(s.db, "workflow_run", _run(1, "tests", "completed", "failure"))
    github.head = NEW_HEAD  # 又推了一次，事件没送到
    github.checks[NEW_HEAD] = [_check("in_progress", None)]
    await _waits_on(s, github, monkeypatch)
    down = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(502)))
    for minutes in (4, 6):
        assert await _tick(s, timedelta(minutes=minutes), cfg=github.cfg, http=down) == 0
        assert s.row.waiting_on["ci"]["head_sha"] == NEW_HEAD


async def test_github_is_asked_without_locking_the_task(db_session, db_engine, monkeypatch):
    """接口慢的时候，别人照样能点卡、评论：请求期间不锁任务行。"""
    s = await _lead(db_session, monkeypatch)
    github = Github()
    await _waits_on(s, github, monkeypatch)
    asked = 0

    async def reply(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += 1
        async with make_session_factory(db_engine)() as other:
            await other.execute(
                select(WorkTask.id).where(WorkTask.id == s.row.id).with_for_update(nowait=True)
            )
        return github._reply(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    assert await _tick(s, timedelta(minutes=4), cfg=github.cfg, http=http) == 1
    assert asked


async def test_github_is_not_asked_while_a_turn_is_on(db_session, monkeypatch):
    """有一轮在跑：有结论也交不回去，等它结束再问，不反复请求。"""
    s = await _lead(db_session, monkeypatch)
    github = Github()
    await _child(s)
    await _waits_on(s, github, monkeypatch)
    await _call(s, "wait_for", wake_on="any")
    await _speaks(s, "按钮改成蓝色")
    assert s.row.waiting_on["kind"] == "task" and s.row.waiting_on["ci"]
    github.checks[HEAD] = [_check()]
    await _event(s.db, "workflow_run", _run(1, "tests", "completed", "success"))
    asked, tick = github.asked, {"cfg": github.cfg, "http": github.http}
    assert await _tick(s, **tick) == 0 and github.asked == asked
    await _runs_a_turn(s)
    assert await _tick(s, **tick) == 1


async def test_a_wait_added_meanwhile_is_not_overwritten(db_session, db_engine, monkeypatch):
    """同一个会话里先前读过这件事，之后员工又登记了一个 PR：按最新的写回。"""
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    await _finish_runs(s.db, s.row)
    await _ci(s)
    await s.db.commit()
    factory = make_session_factory(db_engine)
    async with factory() as one, factory() as two:
        held = await one.get(WorkTask, s.row.id)
        await _use(
            two,
            await two.get(WorkTask, s.row.id),
            await two.get(Bot, s.lead.id),
            s.turn,
            "wait_for_ci",
            {"pr_url": PR8},
        )
        await two.commit()
        assert await github_hooks._ci_waits(one, utcnow() + timedelta(minutes=2), CFG, None) == 1
        assert [ci["number"] for ci in waits.cis(waits.current(held))] == [8]


async def test_checks_whose_events_never_arrived_are_found(db_session, monkeypatch):
    """事件没送到、检查其实在跑：不说没触发，跑完了照样交回。"""
    s = await _lead(db_session, monkeypatch)
    github = Github()
    github.checks[HEAD] = [_check("in_progress", None)]
    await _waits_on(s, github, monkeypatch)
    tick = {"cfg": github.cfg, "http": github.http}
    assert await _tick(s, timedelta(minutes=4), **tick) == 0
    github.checks[HEAD] = [_check()]
    assert await _tick(s, timedelta(minutes=6), **tick) == 1
    assert "全部通过" in (await _latest_turn(s.db, s.row)).payload["work_note"]


def test_the_tool_says_how_to_stop_waiting_for_ci():
    (tool,) = [t for t in agent_tools.definitions(ci=True) if t["name"] == "wait_for"]
    for key in ("drop_ci", "drop_card"):
        assert key in tool["inputSchema"]["properties"] and key in tool["description"]
