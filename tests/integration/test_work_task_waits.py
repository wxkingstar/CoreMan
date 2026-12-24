"""一件事同时在等几样东西：别的事叫起来一轮，不冲掉在等的 CI、约好的时间和人还没答的卡。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.chat import dispatch
from coreman.core.db.models import Bot, RuntimeNode, Task, User, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    agent_tools,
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


@pytest.fixture(autouse=True)
def _webhook_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github_hooks, "enabled", lambda: True)
    monkeypatch.setattr(github_hooks, "config", lambda: CFG)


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


async def _opens(s, turn: Task) -> str:
    """这一轮开始：返回给它的说明。"""
    speaker = SimpleNamespace(user_id=s.row.principal_user_id, display_name="x")
    bot = await s.db.get(Bot, s.row.assignee_bot_id)
    intake = SimpleNamespace(
        session_key=f"work:{s.row.code}", bot=bot, speaker=speaker, chat_type="group"
    )
    ctx = SimpleNamespace(task=turn, public_base_url=BASE, work_board={}, cipher=s.cipher)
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


async def test_an_employee_that_only_answered_goes_on_waiting(db_session, monkeypatch):
    """不是牵头的员工也一样：在等 CI 时回了一句话，不算做完。"""
    s = await _lead(db_session, monkeypatch)
    child = await _child(s)
    await _finish_runs(s.db, child)
    s.row, s.lead = child, s.staff
    child.status, child.waiting_on = "in_progress", None
    await _wait_ci(s)
    child.waiting_on = waits.keep(child, {"kind": "queue"})
    bot_turn = await _latest_turn(s.db, child)
    await _opens(s, bot_turn)
    assert child.status == "in_progress"
    await _ends(s, bot_turn, "在等 CI，跑完就交。")
    assert child.status == "waiting" and child.waiting_on["kind"] == "ci"
    # 说了做完就是做完。
    await _opens(s, bot_turn)
    await _ends(s, bot_turn, f"{child.code} 完成：改好了")
    assert child.status == "done" and child.waiting_on is None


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


async def test_waiting_for_something_else_withdraws_the_card(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _stuck(s)
    await _event(s.db, "pull_request", MERGED)
    await _tick(s)
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    # 只是接着等他：没有别的要等，卡留着。
    assert (await _call(s, "wait_for"))["ok"] and s.row.ask is not None
    await _child(s)
    assert (await _call(s, "wait_for"))["ok"]
    assert s.row.ask is None and s.row.waiting_on["kind"] == "task"


async def test_the_person_asked_speaking_up_counts_as_an_answer(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    await _stuck(s)
    assert await execute.resume(s.db, s.row, s.alice, "我也觉得要快点定")
    assert s.row.ask is not None
    assert await execute.resume(s.db, s.row, s.bob, "用 example.com")
    assert s.row.ask is None


# ---- 依据的消息改过、暂停 ----------------------------------------


@pytest.mark.parametrize("card", [False, True])
async def test_editing_the_request_keeps_the_waits(db_session, monkeypatch, card):
    s = await _lead(db_session, monkeypatch)
    ask_id = await _stuck(s) if card else ""
    if not card:
        await _wait_ci(s)
    event = await _message(s.db, s.row, s.lead, timedelta(minutes=1))
    source = SimpleNamespace(content="导出加一列", event_id=event.id, message_id="om_x")
    await sources.edited(s.db, s.row, source, "导出加两列", BASE)
    await s.db.commit()
    await _runs_a_turn(s, "按两列改。")
    if card:
        assert s.row.ask["id"] == ask_id and s.row.waiting_on["kind"] == "human"
    else:
        await _ci(s)
        assert await _tick(s) == 1


@pytest.mark.parametrize("how", ["card", "words"])
@pytest.mark.parametrize("waiting", ["ci", "card"])
async def test_pausing_keeps_the_waits(db_session, monkeypatch, how, waiting):
    """在群里说「暂停」和在进展卡上点一样：继续之后，在等的 CI、没答的卡都还在。"""
    s = await _lead(db_session, monkeypatch)
    ask_id = await _stuck(s) if waiting == "card" else ""
    if waiting == "ci":
        await _wait_ci(s)
    if how == "card":
        await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause")
    else:
        await dispatch.stop(
            s.db, s.row, requester_id=s.alice.id, mode="pause", reason="先停", base_url=BASE
        )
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
    assert "drop_ci" in tool["inputSchema"]["properties"] and "drop_ci" in tool["description"]
