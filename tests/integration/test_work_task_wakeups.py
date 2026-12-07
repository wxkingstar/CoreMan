"""外部条件解开时自动接着做：额度恢复、中断后重试、运行节点恢复或升级、人存好了凭证。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, update

from coreman.core.db.models import (
    Bot,
    CredentialRequest,
    RelayServer,
    RuntimeNode,
    Task,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
)
from coreman.core.work_tasks import flow, wakeups
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_execution import _run
from tests.integration.test_work_task_stuck import _fresh, _queued, _started

LIMIT = "You've hit your 5-hour limit · resets 2:30am (America/Los_Angeles)"


def test_parse_reset_reads_claude_and_codex_notices():
    now = datetime(2026, 12, 4, 6, 0, tzinfo=UTC)  # 12-03 22:00 in Los Angeles
    la = ZoneInfo("America/Los_Angeles")
    assert wakeups.parse_reset(LIMIT, now) == datetime(2026, 12, 4, 2, 30, tzinfo=la)
    assert wakeups.parse_reset("resets Dec 6, 9am (America/Los_Angeles)", now) == datetime(
        2026, 12, 6, 9, 0, tzinfo=la
    )
    assert wakeups.parse_reset(
        "[codex error] You’ve hit your usage limit. Try again in 2 hours 13 minutes.", now
    ) == now + timedelta(hours=2, minutes=13)
    assert wakeups.parse_reset("try again at Dec 5th, 2026 3:05 PM.", now) == datetime(
        2026, 12, 5, 15, 5, tzinfo=UTC
    )
    assert wakeups.parse_reset("You've hit your limit", now) is None
    # 认错的时间（超过 8 天）不用。
    assert wakeups.parse_reset("try again in 30 days", now) is None


async def _turn(db_session, row: WorkTask) -> Task:
    """模拟 worker 开轮：任务进行中，排的那一轮已结束（收尾时 settle_turn 定结果）。"""
    turn = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{row.code}").order_by(Task.id.desc())
    )
    turn.status = "succeeded"
    row.status, row.waiting_on = "in_progress", None
    db_session.add(
        WorkTaskRun(
            work_task_id=row.id,
            bot_id=row.assignee_bot_id,
            chat_task_id=turn.id,
            session_key=turn.session_key,
            trigger=str(turn.payload.get("work_trigger") or "chat"),
        )
    )
    await db_session.flush()
    return turn


async def _settle(db_session, row, bot, turn, body, *, status="error", code=None) -> None:
    await work.settle_turn(
        db_session,
        code=row.code,
        bot_id=bot.id,
        chat_task_id=turn.id,
        body=body,
        log_status=status,
        error_message=None,
        base_url="",
        error_code=code,
    )
    await db_session.commit()


async def test_quota_limit_parks_the_task_and_resumes_at_reset_time(
    db_engine, db_session, monkeypatch
):
    bot, row, _, _, _, _ = await _started(db_session)
    done, _ = await _run(db_engine, db_session, monkeypatch, LIMIT)
    assert done.error_code == "rate_limited"

    row = await _fresh(db_session, row)
    waiting = row.waiting_on
    assert row.status == "waiting" and waiting["kind"] == "retry" and waiting["reason"] == "quota"
    at = datetime.fromisoformat(waiting["resume_at"])
    assert at.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%H:%M") == "02:31"
    assert "自动接着做" in waiting["human_text"] and "北京时间" in waiting["human_text"]
    # 不算有了结果：上级不会被叫醒；人照样能先叫它接着做。
    assert not flow.settled(row)
    parked = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "auto_wait"
        )
    )
    assert parked is not None and parked.agent_detail["reason"] == "quota"

    assert await wakeups.tick(db_session, at - timedelta(minutes=1)) == 0
    assert await wakeups.tick(db_session, at + timedelta(seconds=30)) == 1
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "quota"
    assert "额度" in queued.payload["work_note"]
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "queue"


async def test_quota_switch_moves_the_resume_time_earlier(db_session):
    bot, row, turn, _, _, _ = await _started(db_session)
    turn = await _turn(db_session, row)
    await _settle(db_session, row, bot, turn, LIMIT, code="rate_limited")
    now = datetime.now(UTC)
    assert await wakeups.quota_switched(db_session, row.code, "seat", now, now)
    await db_session.commit()
    row = await _fresh(db_session, row)
    assert datetime.fromisoformat(row.waiting_on["resume_at"]) == now
    assert "换了运行时账号" in row.waiting_on["human_text"]
    assert await wakeups.tick(db_session, now + timedelta(seconds=1)) == 1


async def test_relay_error_retries_twice_an_hour_then_waits_for_a_person(db_session):
    bot, row, _, alice, _, _ = await _started(db_session)
    for attempt in range(2):
        turn = await _turn(db_session, row)
        await _settle(db_session, row, bot, turn, "连接中断了", status="timeout", code="hard_ttl")
        row = await _fresh(db_session, row)
        assert row.waiting_on["kind"] == "retry", attempt
        assert "总时限" in row.waiting_on["human_text"]
        later = datetime.now(UTC) + timedelta(minutes=2)
        assert await wakeups.tick(db_session, later) == 1
        await db_session.commit()
        (queued,) = await _queued(db_session, row)
        assert queued.payload["work_trigger"] == "retry"
        queued.status = "succeeded"
    # 一小时内第三次：不再自动接着做，照旧停下等人。
    turn = await _turn(db_session, row)
    await _settle(db_session, row, bot, turn, "连接中断了", code="RelayError")
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "human"
    assert row.waiting_on["user_id"] == str(alice.id)


async def _node(db_session, bot: Bot) -> RuntimeNode:
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    return await db_session.get(RuntimeNode, relay.runtime_node_id)


async def test_node_back_online_resumes_the_task(db_session):
    bot, row, _, _, _, _ = await _started(db_session)
    turn = await _turn(db_session, row)
    await _settle(db_session, row, bot, turn, "节点断了", code="run_interrupted")
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "human" and row.waiting_on["auto"]["cause"] == "offline"

    now = datetime.now(UTC)
    node = await _node(db_session, bot)
    node.heartbeat_at = now - timedelta(minutes=10)
    await db_session.commit()
    assert await wakeups.tick(db_session, now) == 0
    later = now + timedelta(minutes=3)
    await db_session.execute(
        update(RuntimeNode).where(RuntimeNode.id == node.id).values(heartbeat_at=later)
    )
    assert await wakeups.tick(db_session, later) == 1
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "runtime"


async def test_node_upgrade_resumes_a_task_stuck_on_a_missing_command(db_session):
    bot, row, _, _, _, _ = await _started(db_session)
    turn = await _turn(db_session, row)
    body = f"{row.code} 卡住了：coreman-worktree: command not found"
    await _settle(db_session, row, bot, turn, body, status="success")
    row = await _fresh(db_session, row)
    assert row.waiting_on["auto"]["cause"] == "command"

    now = datetime.now(UTC)
    node = await _node(db_session, bot)
    node.heartbeat_at = now
    await db_session.commit()
    assert await wakeups.tick(db_session, now) == 0  # 版本没变
    node.version = "next"
    await db_session.commit()
    assert await wakeups.tick(db_session, now) == 1
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "runtime"


async def test_credential_saved_resumes_the_task_as_that_person(db_session):
    bot, row, _, alice, bob, _ = await _started(db_session)
    turn = await _turn(db_session, row)
    db_session.add(
        CredentialRequest(
            bot_id=bot.id,
            user_id=bob.id,
            origin_kind="chat",
            origin_task_id=turn.id,
            origin_chat_id=f"work:{row.code}",
            origin_chat_type="single",
            fields=[{"key": "GH_TOKEN", "label": "GitHub 令牌", "secret": True}],
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    await db_session.flush()
    await _settle(db_session, row, bot, turn, "已经给 bob 发了表单", status="success")
    row = await _fresh(db_session, row)
    assert row.waiting_on["user_id"] == str(bob.id)
    assert row.waiting_on["credential"]["keys"] == ["GH_TOKEN"]
    assert "GH_TOKEN" in row.waiting_on["human_text"]

    # 别人的、别的键：不叫醒。
    assert await wakeups.credential_saved(db_session, alice, [bot.id], ["GH_TOKEN"]) == 0
    assert await wakeups.credential_saved(db_session, bob, [bot.id], ["OTHER"]) == 0
    assert await wakeups.credential_saved(db_session, bob, [bot.id], ["GH_TOKEN"]) == 1
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "credential"
    assert queued.payload["platform_user_id"] == "ou_b"
    row = await _fresh(db_session, row)
    assert row.principal_user_id == bob.id


async def test_resume_that_cannot_start_falls_back_to_waiting_for_a_person(db_session):
    bot, row, _, alice, _, _ = await _started(db_session)
    turn = await _turn(db_session, row)
    await _settle(db_session, row, bot, turn, "连接中断了", code="RelayError")
    alice.status = "disabled"
    await db_session.commit()
    assert await wakeups.tick(db_session, datetime.now(UTC) + timedelta(minutes=2)) == 0
    await db_session.commit()
    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.waiting_on["kind"] == "human"
    failed = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "auto_resume_failed"
        )
    )
    assert failed is not None


async def _await_approval(db_session, bot, row, what="等张三在审批系统批发布权限申请", ref=""):
    """员工这一轮用 wait_for_approval 登记后结束。"""
    from coreman.core.work_tasks import agent_tools

    turn = await _turn(db_session, row)
    args = {"what": what, **({"ref": ref} if ref else {})}
    result = await agent_tools.wait_for_approval(db_session, row, bot, args)
    assert result["ok"]
    await _settle(db_session, row, bot, turn, "在等张三审批", status="success")
    return await _fresh(db_session, row)


async def test_waiting_for_approval_is_rechecked_on_a_schedule(db_session):
    bot, row, _, _, _, _ = await _started(db_session)
    row = await _await_approval(db_session, bot, row, ref="#321")
    approval = row.waiting_on["approval"]
    assert row.status == "waiting" and row.waiting_on["kind"] == "approval"
    assert "张三" in row.waiting_on["human_text"]
    # 不算有了结果：上级不会被叫醒；人补了话照样能叫它。
    assert not flow.settled(row)
    since = datetime.fromisoformat(approval["since"])
    at = datetime.fromisoformat(approval["next_at"])
    assert at - since == wakeups.APPROVAL_EVERY

    assert await wakeups.tick(db_session, at - timedelta(seconds=30)) == 0
    assert await wakeups.tick(db_session, at + timedelta(seconds=30)) == 1
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "approval"
    assert "实时查" in queued.payload["work_note"]

    # 复查那一轮还没批、接着等：等了多久接着上一次算，没再给编号的沿用上一次的。
    row = await _await_approval(db_session, bot, await _fresh(db_session, row))
    assert datetime.fromisoformat(row.waiting_on["approval"]["since"]) == since
    assert row.waiting_on["approval"]["ref"] == "#321"


async def test_asking_about_progress_rechecks_the_approval_right_away(db_session):
    bot, row, _, _, _, _ = await _started(db_session)
    row = await _await_approval(db_session, bot, row)
    checked = datetime.fromisoformat(row.waiting_on["approval"]["checked_at"])
    # 刚查过：连着问不会连着叫。
    soon = checked + timedelta(minutes=1)
    assert await wakeups.asked_note(db_session, row.id, soon)
    assert await wakeups.tick(db_session, soon) == 0
    later = checked + timedelta(minutes=3)
    note = await wakeups.asked_note(db_session, row.id, later)
    assert row.code in note and "上次查看" in note and "不要把它说成现状" in note
    assert await wakeups.tick(db_session, later) == 1


async def test_approval_wait_stops_for_a_person_after_a_day(db_session):
    bot, row, _, _, _, _ = await _started(db_session)
    row = await _await_approval(db_session, bot, row)
    now = datetime.now(UTC)
    approval = {
        **row.waiting_on["approval"],
        "since": (now - timedelta(hours=25)).isoformat(),
        "next_at": now.isoformat(),
    }
    row.waiting_on = {**row.waiting_on, "approval": approval}
    await db_session.commit()
    assert await wakeups.tick(db_session, now + timedelta(seconds=1)) == 0
    await db_session.commit()
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "human" and "满一天" in row.waiting_on["human_text"]


async def test_result_handed_to_the_lead_carries_the_latest_turn(db_session):
    bot, row, _, _, _, _ = await _started(db_session)
    for kind, reply in (("failed", "还在等审批"), ("need_confirm", "发布成功")):
        db_session.add(
            WorkTaskEvent(
                work_task_id=row.id,
                kind=kind,
                actor_type="bot",
                actor_id=str(bot.id),
                human_text=reply,
                agent_detail={"status": "success", "reply": reply},
            )
        )
        await db_session.flush()
    text = await flow._child_result(db_session, row)
    assert "发布成功" in text and "还在等审批" not in text
