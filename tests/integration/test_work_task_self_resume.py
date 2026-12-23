"""停住了自己接上：派给调度员的事由它牵头，没安排下一步马上再叫一轮；提出人说不做了它就能关掉；
员工的运行节点连不上，停在平台自己等，节点恢复或换了节点自动接着做。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from coreman.core.chat.dispatch import is_lead
from coreman.core.db.models import (
    Bot,
    RelayServer,
    RuntimeNode,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools, execute, flow, patrol, service, wakeups
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_group_owners import _discussion
from tests.integration.test_work_task_patrol import _age, _finish_runs
from tests.integration.test_work_task_stuck import _fresh, _queued, _started
from tests.integration.test_work_task_wakeups import _node, _settle, _turn


async def _use(db_session, row, bot, turn, name, args):
    result = await agent_tools.invoke(
        db_session, row, bot, name, args, chat_task_id=turn.id, base_url=BASE
    )
    await db_session.commit()
    return result


# ---- 派给调度员的事由它牵头 ----


async def test_work_given_to_the_dispatcher_is_led_by_it(db_session):
    bot, row, _, alice, _, _ = await _started(db_session)
    assert row.dispatcher_bot_id is None  # 派给普通员工的不登记
    bot.group_role = "dispatcher"
    task = await service.create(
        db_session, alice, title="优化埋点", assignee=service.Assignee("bot", bot.id)
    )
    child = await service.create(
        db_session, alice, title="查一下口径", assignee=service.Assignee("bot", bot.id)
    )
    child.parent_id, child.root_id = row.id, row.id
    await db_session.flush()
    for each in (task, child):
        await execute.start(db_session, each, bot=bot, trigger="web", triggered_by={})
    await db_session.commit()
    assert is_lead(task) and task.platform == "feishu"
    # 这一轮在代表人私聊里回复，私聊不当成任务群记下。
    (queued,) = await _queued(db_session, task)
    assert queued.payload["work_silent"] is False and task.chat_id is None
    assert child.dispatcher_bot_id is None and child.chat_id == "oc_alice"


async def test_an_older_task_is_registered_the_next_time_the_dispatcher_is_called(db_session):
    """早先派给调度员、没登记的（chat_id 存的是代表人的私聊）：再叫它一轮就登记上。"""
    bot, row, _, alice, _, _ = await _started(db_session)
    await _turn(db_session, row)
    bot.group_role = "dispatcher"
    row.status, row.waiting_on = "waiting", {"kind": "human", "human_text": "请验收"}
    assert row.chat_id == "oc_alice" and not is_lead(row)
    await execute.start(db_session, row, bot=bot, trigger="comment", triggered_by={"name": "alice"})
    await db_session.commit()
    assert is_lead(row) and row.chat_id is None


async def test_a_task_led_from_a_group_keeps_its_group(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, _, _, _, _, row, _ = await _quit(db_session, monkeypatch)
    group = row.chat_id
    row.status, row.waiting_on = "waiting", {"kind": "human", "human_text": "请验收"}
    await execute.start(db_session, row, bot=lead, trigger="comment", triggered_by={})
    assert group and row.chat_id == group and row.dispatcher_bot_id == lead.id


# ---- 没安排下一步马上再叫 ----


async def _led(db_session):
    """在私聊里派给调度员的一件事，它的第一轮正在跑。"""
    bot, _, _, alice, _, _ = await _started(db_session)
    bot.group_role = "dispatcher"
    row = await service.create(
        db_session, alice, title="优化埋点", assignee=service.Assignee("bot", bot.id)
    )
    await execute.start(db_session, row, bot=bot, trigger="web", triggered_by={"name": "alice"})
    turn = await _turn(db_session, row)
    await db_session.commit()
    return bot, row, turn, alice


async def test_a_lead_that_arranged_nothing_is_called_again_at_once(db_session):
    bot, row, turn, _ = await _led(db_session)
    await _settle(db_session, row, bot, turn, "我先看看", status="success")
    row = await _fresh(db_session, row)
    (again,) = await _queued(db_session, row)
    assert again.payload["work_trigger"] == patrol.KIND and again.payload["work_silent"] is True
    assert "没有在等任何子任务或人" in again.payload["work_note"]
    assert row.status == "waiting" and row.waiting_on["kind"] == "queue"
    called = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == patrol.KIND
        )
    )
    assert called.agent_detail["woke"] is True

    # 被叫起来的这一轮又没安排：不连着叫，停在进行中，巡检隔一阵再叫。
    turn = await _turn(db_session, row)
    await _settle(db_session, row, bot, turn, "还在看", status="success")
    row = await _fresh(db_session, row)
    assert await _queued(db_session, row) == [] and row.status == "in_progress"
    now = utcnow()
    assert await patrol.judge(db_session, row, now) is None
    await _age(db_session, row, 21)
    verdict = await patrol.judge(db_session, row, now)
    assert verdict is not None and "没有在跑" in verdict.note


async def test_a_lead_with_open_subtasks_is_not_called_again(db_session):
    bot, row, turn, alice = await _led(db_session)
    child = await service.create(
        db_session, alice, title="查一下口径", assignee=service.Assignee("bot", bot.id)
    )
    child.parent_id, child.root_id = row.id, row.id
    await db_session.commit()
    await _settle(db_session, row, bot, turn, "派出去了", status="success")
    row = await _fresh(db_session, row)
    assert await _queued(db_session, row) == []
    assert row.waiting_on == {"kind": "task", "codes": [child.code], "wake_on": "any"}


async def test_a_lead_that_cannot_be_called_stays_in_progress(db_session):
    bot, row, turn, alice = await _led(db_session)
    alice.status = "disabled"
    await db_session.commit()
    await _settle(db_session, row, bot, turn, "我先看看", status="success")
    row = await _fresh(db_session, row)
    assert await _queued(db_session, row) == []
    assert row.status == "in_progress" and row.waiting_on is None
    await _age(db_session, row, 21)
    assert await patrol.tick(db_session, utcnow()) == 0


async def test_a_quiet_turn_without_a_group_says_nobody_reads_the_reply(db_session):
    bot, row, _, alice = await _led(db_session)

    async def note(silent: bool) -> str:
        payload = {"work_task_id": row.id, "work_silent": silent}
        ctx = SimpleNamespace(
            task=SimpleNamespace(id=0, payload=payload), public_base_url=BASE, work_board={}
        )
        intake = SimpleNamespace(
            session_key=f"work:{row.code}",
            chat_type="single",
            bot=bot,
            speaker=SimpleNamespace(user_id=alice.id),
        )
        return await work.note(db_session, ctx, intake)

    quiet, spoken = await note(True), await note(False)
    assert "回复不发给任何人。要人定的事用 ask_human" in quiet
    assert "你和alice的私聊里" in spoken
    # 没有群：不说在群里叫的。
    assert "alice叫你开工，由你牵头" in quiet and "在群里" not in quiet.split("由你牵头")[0]
    # 普通员工不出声的一轮照旧：把结果交回来。
    bot.group_role, row.dispatcher_bot_id = "member", None
    plain = await note(True)
    assert "用 submit_result 交付（result、output、digest）" in plain


# ---- 提出人说不做了，关掉整件事 ----


async def _quit(db_session, monkeypatch):
    """任务群里牵头的一件事，下面有一件员工在做的子任务；平台叫调度员起来的一轮。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {
            "title": "改页面",
            "brief": "两步提交",
            "assignee": {"type": "bot", "id": str(staff[0].id)},
        },
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    mine = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{row.code}").order_by(Task.id.desc())
    )
    mine.status = "running"
    await db_session.commit()
    return lead, alice, bob, turn, mine, row, child


async def _said(db_session, row: WorkTask, lead: Bot, note: str) -> None:
    """任务群里的话由平台转给牵头的调度员：经过里按「名字：内容」记。"""
    db_session.add(
        WorkTaskEvent(
            work_task_id=row.id,
            kind="comment",
            actor_type="bot",
            actor_id=str(lead.id),
            human_text="调度员补充给原执行员工",
            agent_detail={"note": note, "decision_id": 1},
        )
    )
    await db_session.commit()


async def test_the_lead_closes_the_task_when_its_owner_says_so_in_the_group(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, alice, bob, _, mine, row, child = await _quit(db_session, monkeypatch)
    await _said(db_session, row, lead, "bob：我看下\nalice：@调度员  取消这个任务吧\n[图片]")
    closed = await _use(
        db_session,
        row,
        lead,
        mine,
        "close_task",
        {"user_id": str(alice.id), "quote": "取消这个任务吧", "reason": "需求不做了"},
    )
    assert closed.get("ok"), closed
    await db_session.refresh(row)
    await db_session.refresh(child)
    assert row.status == child.status == "cancelled" and row.closed_at is not None
    event = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "cancelled"
        )
    )
    assert event.agent_detail["by"] == str(alice.id)
    assert "alice说「取消这个任务吧」" in event.human_text and "需求不做了" in event.human_text
    # 说这句话的这一轮照常说完，不被自己取消掉。
    await db_session.refresh(mine)
    assert mine.cancel_requested_at is None


async def test_the_lead_cannot_close_a_task_nobody_asked_to_close(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, alice, bob, _, mine, row, child = await _quit(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    await _said(db_session, row, lead, "carol：取消这个任务吧\nalice：先别急")
    service.add_event(
        db_session,
        child,
        kind="answer",
        actor_type="human",
        actor_id=str(bob.id),
        human_text="bob答复了",
        detail={"text": "先停一停", "by": str(bob.id)},
    )
    await db_session.commit()

    async def close(user, quote: str, target=row, bot=lead):
        args = {"user_id": str(user.id), "quote": quote, "reason": "不做了"}
        return await _use(db_session, target, bot, mine, "close_task", args)

    # 别人说的不能记在 alice 名下；说这话的 carol 管不了这件事。
    assert "找不到alice说过" in str(await close(alice, "取消这个任务吧"))
    assert "找不到alice说过" in str(await close(alice, "先停一停"))
    # 平台以代表人的身份叫起来的一轮，不等于他本人正在说话。
    boss = await db_session.get(User, row.principal_user_id)
    assert mine.user_id == boss.id
    assert "说过这句话" in str(await close(boss, "取消这个任务吧"))
    assert "carol说了不算" in str(await close(carol, "取消这个任务吧"))
    assert "quote" in str(await close(alice, "取" * (agent_tools.QUOTE_MAX + 1)))
    # 子任务、不是牵头的员工都关不了。
    worker = await db_session.get(Bot, child.assignee_bot_id)
    assert "只有牵头" in str(await close(alice, "先别急", child, worker))
    alice.status = "disabled"
    await db_session.commit()
    assert "已停用" in str(await close(alice, "先别急"))
    await db_session.refresh(row)
    assert row.status != "cancelled"


async def test_words_written_on_a_card_count_as_said(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, alice, _, _, mine, row, child = await _quit(db_session, monkeypatch)
    service.add_event(
        db_session,
        child,
        kind="answer",
        actor_type="human",
        actor_id=str(alice.id),
        human_text="alice答复了",
        detail={"text": "关闭这个任务，不用再推了", "by": str(alice.id)},
    )
    # 正在合并的那一步被一起停掉：告诉调度员做到哪了。
    child.status = "waiting"
    child.waiting_on = {
        "kind": "ship",
        "prs": [{"url": "https://github.com/o/r/pull/1", "name": "o/r"}],
        "steps": [{"do": "merge", "card": {}, "name": "o/r"}],
        "memo": {},
    }
    await db_session.commit()
    closed = await _use(
        db_session,
        row,
        lead,
        mine,
        "close_task",
        {"user_id": str(alice.id), "quote": "关闭这个任务", "reason": "不推了"},
    )
    assert closed.get("ok"), closed
    assert child.code in closed["platform"] and "没做的不做了" in closed["platform"]


async def test_someone_talking_to_the_lead_needs_no_record(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """他正在私聊里直接和调度员说：这一轮就是他的话，经过里没有另记。"""
    lead, alice, bob, talk, mine, row, _ = await _quit(db_session, monkeypatch)
    assert talk.user_id == alice.id and "work_task_id" not in (talk.payload or {})
    args = {"quote": "这件事不做了", "reason": "不做了"}
    # 是 alice 在说话，不能说成是 bob 说的。
    refused = await _use(
        db_session, row, lead, talk, "close_task", {**args, "user_id": str(bob.id)}
    )
    assert "找不到bob说过" in str(refused)
    closed = await _use(
        db_session, row, lead, talk, "close_task", {**args, "user_id": str(alice.id)}
    )
    assert closed.get("ok"), closed


async def test_a_discussion_turn_cannot_close_the_task(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, alice, bob, _, _, row, _ = await _quit(db_session, monkeypatch)
    turn = await _discussion(db_session, row, alice, [alice])
    refused = await _use(
        db_session,
        row,
        lead,
        turn,
        "close_task",
        {"user_id": str(alice.id), "quote": "改叫 Bank Deposits", "reason": "不做了"},
    )
    assert refused["error"] == "refused" and "讨论汇总" in refused["message"]


# ---- 运行节点连不上 ----


async def _down(db_session, *, code: str = "run_interrupted", minutes: int = 10):
    """节点断了十分钟，员工这一轮失败。"""
    bot, row, _, alice, _, _ = await _started(db_session)
    node = await _node(db_session, bot)
    node.heartbeat_at = utcnow() - timedelta(minutes=minutes)
    turn = await _turn(db_session, row)
    await _settle(db_session, row, bot, turn, "节点断了", code=code)
    return bot, await _fresh(db_session, row), node, alice


@pytest.mark.parametrize("code", ["run_interrupted", "runtime_busy", "RelayError", "hard_ttl"])
async def test_a_node_that_is_down_is_waited_for_and_resumed(db_session, code):
    bot, row, node, _ = await _down(db_session, code=code)
    waiting = row.waiting_on
    assert row.status == "waiting" and wakeups.waiting_node(row)
    assert waiting["node_id"] == str(node.id) and "自动接着做" in waiting["human_text"]
    # 不算有了结果：不叫醒上级，也不找人。
    assert not flow.settled(row)

    now = datetime.now(UTC)
    assert await wakeups.tick(db_session, now) == 0
    # 刚断开前后的那一下心跳不算恢复。
    node.heartbeat_at = datetime.fromisoformat(waiting["at"]) + timedelta(seconds=30)
    assert await wakeups.tick(db_session, now) == 0
    later = now + timedelta(hours=5)
    node.heartbeat_at = later
    assert await wakeups.tick(db_session, later) == 1
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "runtime"
    note = queued.payload["work_note"]
    assert "节点现在恢复了" in note and "git fetch" not in note
    # 等节点不占「一小时自动接着做两次」的次数。
    counted = await wakeups._parked(db_session, row, ("relay", "runtime"), now - timedelta(hours=1))
    assert counted == 0


@pytest.mark.parametrize("change", [{"is_active": False}, {"draining": True}])
async def test_a_node_taken_out_of_service_is_waited_for_too(db_session, change):
    bot, row, _, _, _, _ = await _started(db_session)
    node = await _node(db_session, bot)
    for name, value in change.items():
        setattr(node, name, value)
    turn = await _turn(db_session, row)
    await _settle(db_session, row, bot, turn, "节点断了", code="run_interrupted")
    assert wakeups.waiting_node(await _fresh(db_session, row))
    assert await wakeups.tick(db_session, datetime.now(UTC) + timedelta(hours=1)) == 0


async def test_an_employee_moved_to_another_node_goes_on_there(db_session):
    bot, row, node, _ = await _down(db_session)
    now = datetime.now(UTC)
    other = RuntimeNode(
        capabilities=node.capabilities,
        id=uuid.uuid4(),
        name="node-2",
        token_hash="another-token-hash",
        workspace_root="/data/skills",
        hostname="other.test",
        username="coreman",
        platform="linux",
        architecture="amd64",
        environment="host",
        version="test",
        heartbeat_at=now,
    )
    db_session.add(other)
    await db_session.flush()
    relay = RelayServer(
        runtime_node_id=other.id,
        name="r2",
        host="other.test",
        clawrelay_port=80,
        model_provider="claude",
    )
    db_session.add(relay)
    await db_session.flush()
    bot.relay_server_id = relay.id
    other.heartbeat_at = now - timedelta(minutes=5)
    await db_session.commit()
    # 换到的那台也断着：接着等。
    assert await wakeups.tick(db_session, now) == 0
    other.heartbeat_at = now
    assert await wakeups.tick(db_session, now) == 1
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    note = queued.payload["work_note"]
    # 原来那台上没推送的东西不在这边：说清楚从哪儿接着做。
    assert "已经换到节点 node-2 上" in note and "git fetch" in note


async def test_a_node_down_for_hours_falls_back_to_a_person(db_session):
    bot, row, node, alice = await _down(db_session)
    since = datetime.fromisoformat(row.waiting_on["at"])
    assert await wakeups.tick(db_session, since + wakeups.RUNTIME_WINDOW) == 0
    assert wakeups.waiting_node(await _fresh(db_session, row))
    over = since + wakeups.RUNTIME_WINDOW + timedelta(minutes=1)
    assert await wakeups.tick(db_session, over) == 0
    await db_session.commit()
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "human" and row.waiting_on["user_id"] == str(alice.id)


async def test_an_employee_disabled_meanwhile_falls_back_to_a_person(db_session):
    bot, row, node, alice = await _down(db_session)
    later = datetime.now(UTC) + timedelta(hours=1)
    node.heartbeat_at, bot.enabled = later, False
    await db_session.commit()
    assert await wakeups.tick(db_session, later) == 0
    await db_session.commit()
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "human" and row.waiting_on["user_id"] == str(alice.id)


async def test_a_retry_that_finds_the_node_down_waits_for_the_node(db_session):
    bot, row, _, _, _, _ = await _started(db_session)
    turn = await _turn(db_session, row)
    await _settle(db_session, row, bot, turn, "连接中断了", code="RelayError")
    row = await _fresh(db_session, row)
    assert row.waiting_on["reason"] == "relay"
    node = await _node(db_session, bot)
    now = datetime.now(UTC)
    node.heartbeat_at = now
    await db_session.commit()
    # 到了一分钟、节点却断了：叫起来也是白跑，改成等节点。
    later = now + timedelta(minutes=3)
    assert await wakeups.tick(db_session, later) == 0
    await db_session.commit()
    row = await _fresh(db_session, row)
    assert wakeups.waiting_node(row) and row.waiting_on["error_code"] == "RelayError"
    assert await _queued(db_session, row) == []


@pytest.mark.parametrize(
    ("code", "said"), [("run_interrupted", "连接运行时出错"), ("runtime_busy", "运行节点满载")]
)
async def test_a_turn_dropped_by_a_live_node_is_retried_in_a_minute(db_session, code, said):
    bot, row, _, alice, _, _ = await _started(db_session)
    for _ in range(wakeups.MAX_RETRIES):
        turn = await _turn(db_session, row)
        await _settle(db_session, row, bot, turn, "断了", code=code)
        row = await _fresh(db_session, row)
        assert row.waiting_on["reason"] == "relay" and said in row.waiting_on["human_text"]
        assert await wakeups.tick(db_session, datetime.now(UTC) + timedelta(minutes=2)) == 1
        await db_session.commit()
    turn = await _turn(db_session, row)
    await _settle(db_session, row, bot, turn, "断了", code=code)
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "human" and row.waiting_on["user_id"] == str(alice.id)


async def test_the_lead_is_not_bothered_about_a_node_that_is_down(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, alice, bob, _, mine, row, child = await _quit(db_session, monkeypatch)
    other = await db_session.scalar(
        select(Bot).where(Bot.id.not_in([lead.id, child.assignee_bot_id]))
    )
    made = await _use(
        db_session,
        row,
        lead,
        mine,
        "create_task",
        {"title": "改接口", "brief": "两步提交", "assignee": {"type": "bot", "id": str(other.id)}},
    )
    second = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert (await _use(db_session, row, lead, mine, "wait_for", {}))["ok"]
    node = await _node(db_session, lead)
    for each in (row, child, second):
        await _finish_runs(db_session, each)
    child.status = "in_progress"
    wakeups._wait_node(
        db_session, child, node, failure="断了", error_code="run_interrupted", now=utcnow()
    )
    await db_session.commit()

    refused = await _use(
        db_session, row, lead, mine, "restart_task", {"code": child.code, "note": "接着做"}
    )
    assert "不用重启" in str(refused) and "node-1" in str(refused)
    assert wakeups.waiting_node(await _fresh(db_session, child))

    for each in (row, child, second):
        await _age(db_session, each, 90)
    verdict = await patrol.judge(db_session, row, utcnow())
    # 另一件还在员工手里：照常复盘，等节点的那件不列、只提一句不用管。
    assert verdict is not None and second.code in verdict.note
    assert child.code not in verdict.note and "另有 1 件的运行节点暂时用不了" in verdict.note
    assert "在人手里" not in verdict.note
    second.status = "done"
    await db_session.commit()
    assert await patrol.judge(db_session, row, utcnow()) is None
