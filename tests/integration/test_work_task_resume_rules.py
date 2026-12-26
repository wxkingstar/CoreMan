"""停下的任务什么时候、凭什么自动接着做：到点没法开工时转给人，等得有上限，认得出恢复的时间和人。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from coreman.core.bus import tasks
from coreman.core.db.models import RelayServer, Task, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import execute, service, waits, wakeups
from tests.integration.test_work_task_awaits import (
    WAIT_PR,
    WEB_MERGED,
    WEB_PR,
    _connected,
    _wait,
    _waiting,
    _web_pr,
)
from tests.integration.test_work_task_events_and_flow import _handed_back, _settled, _taken_over
from tests.integration.test_work_task_patrol import _use
from tests.integration.test_work_task_recover import (
    HEAD,
    SAID,
    _asked,
    _begin,
    _events,
    _lead_waits,
)
from tests.integration.test_work_task_stuck import _fresh, _queued, _started
from tests.integration.test_work_task_waits import (
    _lead,
    _runs_a_turn,
    _tick,
    _turns,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)
from tests.integration.test_work_task_wakeups import _await_approval, _node, _settle, _turn

NO_TIME = "You've hit your limit"
MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)


# ---- 等审批到点复查 --------------------------------------------------------------------------


@pytest.mark.parametrize("gone", ["employee", "principal"])
async def test_an_approval_nobody_can_recheck_goes_to_a_person(db_session, gone):
    """到点复查时员工停用了、代表人停用了：叫不起来，马上转给人，不停在「等审批」上空等。"""
    bot, row, _, alice, _, _ = await _started(db_session)
    row = await _await_approval(db_session, bot, row)
    due = datetime.fromisoformat(row.waiting_on["approval"]["next_at"]) + MINUTE
    if gone == "employee":
        bot.enabled = False
    else:
        alice.status = "disabled"
    await db_session.commit()

    assert await wakeups.tick(db_session, due) == 0
    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.waiting_on["kind"] == "human"
    assert "停用或开不了工" in row.waiting_on["human_text"]
    # 交到建任务的人手里。
    assert row.ask["to_user_id"] == str(alice.id)
    assert len(await _events(db_session, row, wakeups.GAVE_UP)) == 1

    # 下一轮不再试。
    assert await wakeups.tick(db_session, due + MINUTE) == 0
    assert len(await _events(db_session, row, wakeups.GAVE_UP)) == 1
    assert await _queued(db_session, row) == []


# ---- 插进来的一轮断在连不上的节点上 ----------------------------------------------------------


async def _loses_the_node(db_session, monkeypatch):
    """牵头的在等子任务，bob 补了一句叫起一轮，跑着时节点断了。"""
    lead, _, _, bob, row, _ = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    turn = await _begin(db_session, row, keep=True)
    node = await _node(db_session, lead)
    node.heartbeat_at = utcnow() - 5 * MINUTE
    await db_session.commit()
    return lead, row, turn


async def _breaks(db_session, lead, row: WorkTask, turn: Task) -> None:
    turn.status = "failed"
    await _settle(db_session, row, lead, turn, "", code="run_interrupted")


async def _seen_down(db_session, row: WorkTask, times: int, ago: timedelta) -> None:
    """`ago` 之前已经断过 `times` 次。"""
    for _ in range(times):
        db_session.add(
            WorkTaskEvent(
                work_task_id=row.id,
                kind=wakeups.PARKED,
                actor_type="system",
                agent_detail={"reason": wakeups.OFFLINE},
                created_at=utcnow() - ago,
            )
        )
    await db_session.commit()


async def test_words_lost_on_a_dead_node_come_back_in_ten_minutes(db_session, monkeypatch):
    """任务照旧等子任务，断掉的那句话过十分钟再做一次。昨天断的那些次不算在这回里。"""
    lead, row, turn = await _loses_the_node(db_session, monkeypatch)
    before = dict((await _fresh(db_session, row)).waiting_on)
    await _seen_down(db_session, row, 50, 7 * HOUR)
    now = utcnow()
    await _breaks(db_session, lead, row, turn)
    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.waiting_on == before
    (again,) = await _queued(db_session, row)
    assert 9 * MINUTE < again.run_after - now < 11 * MINUTE
    note = again.payload["work_note"]
    assert note.startswith(HEAD) and SAID in note
    assert again.payload["platform_user_id"] == turn.payload["platform_user_id"]
    # 没到时间之前不挡着后面别的一轮。
    assert tasks.postponed(again)
    assert await _events(db_session, row, wakeups.GAVE_UP) == []


@pytest.mark.parametrize(("times", "again"), [(35, 1), (36, 0)])
async def test_a_node_down_for_six_hours_is_not_waited_for(db_session, monkeypatch, times, again):
    """十分钟一次，断满六小时就不再排，留一笔请他再说一次；任务照旧等子任务。"""
    lead, row, turn = await _loses_the_node(db_session, monkeypatch)
    before = dict((await _fresh(db_session, row)).waiting_on)
    await _seen_down(db_session, row, times, HOUR)
    seen = len(await _events(db_session, row, wakeups.PARKED))
    await _breaks(db_session, lead, row, turn)
    row = await _fresh(db_session, row)
    assert row.waiting_on == before
    assert len(await _queued(db_session, row)) == again
    assert len(await _events(db_session, row, wakeups.GAVE_UP)) == 1 - again
    # 又排了一次的，这一次也算进断过的次数，下回接着数。
    parked = await _events(db_session, row, wakeups.PARKED)
    assert len(parked) == seen + again
    assert {event.agent_detail["reason"] for event in parked} == {wakeups.OFFLINE}


# ---- 额度什么时候恢复 ------------------------------------------------------------------------


def test_midnight_is_not_noon():
    """12:30am 是零点半，12:30pm 是中午。"""
    now = datetime(2026, 12, 4, 6, 0, tzinfo=UTC)  # 12-03 22:00 in Los Angeles
    la = ZoneInfo("America/Los_Angeles")
    assert wakeups.parse_reset("resets 12:30am (America/Los_Angeles)", now) == datetime(
        2026, 12, 4, 0, 30, tzinfo=la
    )
    assert wakeups.parse_reset("resets 12:30pm (America/Los_Angeles)", now) == datetime(
        2026, 12, 4, 12, 30, tzinfo=la
    )


def test_a_date_without_a_year_can_be_next_year():
    now = datetime(2026, 12, 30, 20, 0, tzinfo=UTC)
    la = ZoneInfo("America/Los_Angeles")
    text = "You've hit your weekly limit · resets Jan 2, 9am (America/Los_Angeles)"
    assert wakeups.parse_reset(text, now) == datetime(2027, 1, 2, 9, 0, tzinfo=la)
    # 告示写明了年份、已经过去的：不替它改成明年。
    assert wakeups.parse_reset("try again at Jan 2nd, 2026 9:00 AM.", now) is None


@pytest.mark.parametrize(
    ("used", "wait"),
    [
        # 五小时窗口用满了：等到它重置，多留一分钟。
        ((100, 40), 2 * HOUR + MINUTE),
        # 两个窗口都用满了：等晚的那个。
        ((100, 100), 50 * HOUR + MINUTE),
        # 没有哪个用满、没有额度记录：半小时后再试。
        ((60, 40), 30 * MINUTE),
        (None, 30 * MINUTE),
    ],
)
async def test_a_notice_without_a_time_uses_the_accounts_quota(db_session, used, wait):
    bot, row, _, _, _, _ = await _started(db_session)
    turn = await _turn(db_session, row)
    now = utcnow()
    if used is not None:
        relay = await db_session.get(RelayServer, bot.relay_server_id)
        relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = used
        relay.rate_limit_5h_resets_at = now + 2 * HOUR
        relay.rate_limit_7d_resets_at = now + 50 * HOUR
    await _settle(db_session, row, bot, turn, NO_TIME, code="rate_limited")
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "retry" and row.waiting_on["reason"] == "quota"
    at = datetime.fromisoformat(row.waiting_on["resume_at"])
    assert abs(at - now - wait) < timedelta(seconds=20)
    assert await wakeups.tick(db_session, at - MINUTE) == 0
    assert await wakeups.tick(db_session, at + MINUTE) == 1


# ---- 缺命令等节点升级 ------------------------------------------------------------------------


async def _misses_a_command(db_session):
    """上一轮缺命令停下等人，记下了是哪台节点；节点在这之后升级了。"""
    bot, row, _, alice, _, _ = await _started(db_session)
    turn = await _turn(db_session, row)
    body = f"{row.code} 卡住了：coreman-worktree: command not found"
    await _settle(db_session, row, bot, turn, body, status="success")
    (await _node(db_session, bot)).version = "next"
    await db_session.commit()
    row = await _fresh(db_session, row)
    return row, alice, datetime.fromisoformat(row.waiting_on["auto"]["at"])


async def test_an_upgrade_within_six_hours_resumes_it(db_session):
    row, _, since = await _misses_a_command(db_session)
    assert await wakeups.tick(db_session, since + 5 * HOUR) == 1
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "runtime"
    # 缺的命令有了：请人处理的那张卡不用再点。
    assert (await _fresh(db_session, row)).ask is None


async def test_an_upgrade_the_next_day_does_not_surprise_anyone(db_session):
    """过了六小时人多半已经用别的办法处理了：不再突然自己接着做，照旧等人。"""
    row, alice, since = await _misses_a_command(db_session)
    assert await wakeups.tick(db_session, since + 7 * HOUR) == 0
    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.waiting_on["kind"] == "human"
    assert row.waiting_on["user_id"] == str(alice.id) and "auto" not in row.waiting_on
    assert row.ask["to_user_id"] == str(alice.id)
    assert await _queued(db_session, row) == []


async def test_a_resume_that_did_not_start_is_tried_every_half_minute(db_session):
    """节点升级了、代表人却停用着：叫不起来，隔半分钟再试一次；他恢复了就接着做。"""
    row, alice, since = await _misses_a_command(db_session)
    alice.status = "disabled"
    await db_session.commit()
    first = since + HOUR
    assert await wakeups.tick(db_session, first) == 0
    alice.status = "active"
    await db_session.commit()
    assert await wakeups.tick(db_session, first + timedelta(seconds=20)) == 0
    assert (await _fresh(db_session, row)).waiting_on["kind"] == "human"
    assert await wakeups.tick(db_session, first + timedelta(seconds=40)) == 1


# ---- 等人存凭证 ------------------------------------------------------------------------------


async def test_a_token_named_only_in_words_still_resumes_the_task(db_session):
    """没发表单、只写了「缺 GH_TOKEN」停下等 bob：他存了这一个才叫起来，以他的身份接着做。"""
    bot, row, _, alice, bob, _ = await _started(db_session)
    turn = await _turn(db_session, row)
    stuck = {
        "reason": "缺 GH_TOKEN，拉不了代码",
        "handler_id": str(bob.id),
        "todo": "存一个能读仓库的令牌",
        "where": "「我的凭证」",
        "human_only": "令牌只有他本人有",
        "human_reason": "account",
    }
    assert (await _use(db_session, row, bot, turn, "report_stuck", stuck))["ok"]
    body = f"{row.code} 卡住了：缺 GH_TOKEN，拉不了代码"
    await _settle(db_session, row, bot, turn, body, status="success")
    row = await _fresh(db_session, row)
    assert row.waiting_on["user_id"] == str(bob.id) and "credential" not in row.waiting_on

    # 别人存的、他存的别的：不是在等的那一个。
    assert await wakeups.credential_saved(db_session, alice, [bot.id], ["GH_TOKEN"]) == 0
    assert await wakeups.credential_saved(db_session, bob, [bot.id], ["OTHER_KEY"]) == 0
    # 一次存了几个，里面有在等的那个就算。
    both = ["OTHER_KEY", "GH_TOKEN"]
    assert await wakeups.credential_saved(db_session, bob, [bot.id], both) == 1
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "credential"
    assert queued.payload["platform_user_id"] == "ou_b"
    assert "GH_TOKEN" in queued.payload["work_note"]


# ---- 转给人又交回 AI -------------------------------------------------------------------------


@pytest.mark.parametrize("by", ["his card", "the task page"])
async def test_what_it_waited_for_is_waited_for_again_when_handed_back(db_session, monkeypatch, by):
    """员工在等别的 PR 合并时整件事转给了 bob，后来又交回 AI（他点卡，或在任务页改派回去再叫
    开工）：那个 PR 接着替它等，合并了就叫它。"""
    s = await _lead(db_session, monkeypatch)
    await _connected(s)
    assert (await _wait(s, WAIT_PR))["ok"]
    await _taken_over(s)
    assert s.row.assignee_bot_id is None and _waiting(s) == []

    if by == "his card":
        await _handed_back(s)
    else:
        await service.assign(s.db, s.row, s.alice, service.Assignee("bot", s.lead.id))
        await execute.drive_start(s.db, s.row, s.alice)
        await _settled(s)
    assert _waiting(s) == ["pr:acme/web#12"] and waits.held_events(s.row) == []
    await _runs_a_turn(s, "接着等。")
    assert s.row.status == "waiting" and _waiting(s) == ["pr:acme/web#12"]

    await _web_pr(s, "closed", WEB_MERGED)
    assert await _tick(s) == 1
    (turn,) = await _turns(s.db, s.row)
    assert WEB_PR in turn.payload["work_note"] and "合并了" in turn.payload["work_note"]
    await _runs_a_turn(s)
    assert _waiting(s) == []
