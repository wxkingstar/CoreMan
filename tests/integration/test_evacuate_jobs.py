"""迁出节点排的切换作业：一个一个做，处理器执行前的复查、换完之后的记录与告警。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import evacuate, switch_relay
from coreman.core.bots.auto_switch import Candidate
from coreman.core.chat import sessions
from coreman.core.db.models import AuditLog, ChatSession, OutboxItem, RuntimeNode, Task
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.integration.auto_switch_helpers import (
    account_quota,
    backend,
    other_relay,
    seat,
    set_mode,
)
from tests.integration.evacuate_helpers import crew, events, manager, run, switch_tasks
from tests.integration.worker_helpers import build_ctx


@pytest.fixture
def prepared(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """这里只看作业的复查与记录；搬文件、搬记忆另有用例覆盖，不连节点。返回每次「准备目标目录」
    收到的参数。"""
    calls: list[dict] = []

    async def not_configured(*_args: object, **kwargs: object) -> tuple[str, bool, set]:
        calls.append(kwargs)
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)
    return calls


async def run_job(db_engine: AsyncEngine, session: AsyncSession, task: Task | None = None) -> Task:
    """认领并执行排着的那个切换作业（有好几个时指明哪一个），返回执行后的任务。"""
    if task is None:
        (task,) = await switch_tasks(session)
    task.status = "claimed"
    await session.commit()
    await RelaySwitchHandler().run(build_ctx(db_engine, task))
    done = await session.get(Task, task.id, populate_existing=True)
    assert done is not None
    return done


async def test_job_moves_the_employee_and_records_a_manual_evacuation(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    bots, relay, node = await crew(db_session)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    # 档位关着、员工设成不换、原账号也没用完：都不妨碍迁出。
    bots[0].auto_switch = "off"
    await set_mode(db_session, "off")
    await run(db_engine, node, actor)

    done = await run_job(db_engine, db_session)

    assert done.status == "succeeded" and done.result["ok"] is True
    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == target.id and bots[0].workspace_state == "ready"
    # 和管理台发起的切换一样：等手上这一轮、隔离之前先预同步。
    assert len(prepared) == 1 and prepared[0]["drain"] is True and prepared[0]["presync"] is True
    (event,) = await events(db_session)
    assert (event.trigger, event.mode, event.outcome) == ("manual_evacuate", "on", "switched")
    assert (event.tier, event.kind, event.lossy) == (3, "relay", False)
    assert (event.from_relay_id, event.from_account) == (relay.id, "a@example.com")
    assert event.target_relay_id == target.id and event.error is None
    assert event.duration_ms is not None and event.detail["candidates_at_decision"] == 1
    # 不发聊天回执；审计记在发起迁出的管理员头上。
    assert await db_session.scalar(select(OutboxItem.id).limit(1)) is None
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "bot.switch_relay"))
    assert audit is not None and audit.actor_login == "ops" and audit.actor_id == actor.id
    assert str(audit.ip) == "192.0.2.10"


async def test_employee_whose_account_ran_out_is_fenced_at_once(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    """员工此刻的账号已经用完：本来就干不了活，不先预同步，一开始就隔离（和额度引发的切换一样）。"""
    bots, _, node = await crew(db_session)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    await account_quota(
        db_session,
        "claude",
        "a@example.com",
        exhausted_until=datetime.now(UTC) + timedelta(hours=1),
    )
    await db_session.commit()

    done = await run_job(db_engine, db_session)

    assert done.result["ok"] is True
    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == target.id
    assert len(prepared) == 1 and prepared[0]["drain"] is True
    assert prepared[0]["presync"] is False
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome) == ("manual_evacuate", "switched")


async def test_evacuation_to_another_backend_alerts_but_adds_no_quota_notice(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    from coreman.core.db.models import AlertState
    from coreman.core.observability.alerts import tick

    bots, _, node = await crew(db_session)
    target = await other_relay(db_session, "node-2", "codex")
    actor = await manager(db_session)
    await sessions.get_or_create(
        db_session,
        bot_id=bots[0].id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    await run(db_engine, node, actor, cross_backend=True)

    done = await run_job(db_engine, db_session)

    assert done.result["ok"] is True
    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == target.id and bots[0].model != done.result["old_model"]
    (event,) = await events(db_session)
    assert (event.outcome, event.lossy, event.tier) == ("switched", True, 5)
    # 那句「额度原因，已改用〈模型〉」不是给迁出用的。
    row = await db_session.get(ChatSession, (bots[0].id, "zs"), populate_existing=True)
    assert row is not None and row.backend == "codex" and row.switch_notice is None
    # 换了底座照样告警，和自动切换同一条。
    await tick(db_session, datetime.now(UTC))
    await db_session.commit()
    alert = await db_session.get(AlertState, "auto_switch:cross_backend", populate_existing=True)
    assert alert is not None and alert.firing


@pytest.mark.parametrize(
    "change,reason",
    [
        ("moved", "员工已不在原来的运行时上"),
        ("offline", "目标运行时已离线或正在下线"),
        ("unhealthy", "目标运行时状态异常"),
        ("exhausted", "目标账号的额度已用完"),
        ("disabled", evacuate.MOVED),
    ],
)
async def test_job_stands_down_when_the_employee_moved_or_the_target_became_unusable(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    prepared: list[dict],
    change: str,
    reason: str,
) -> None:
    bots, relay, node = await crew(db_session)
    there = {"claude": backend(seat("default", "b@example.com", active=True))}
    target = await other_relay(db_session, "node-2", capabilities=there)
    elsewhere = await other_relay(db_session, "node-3")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(target.id)
    expected = relay.id
    if change == "moved":
        bots[0].relay_server_id = expected = elsewhere.id
    elif change == "offline":
        target_node = await db_session.get(RuntimeNode, target.runtime_node_id)
        assert target_node is not None
        target_node.heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
    elif change == "unhealthy":
        target.health_status = "auth_fail"
    elif change == "disabled":
        # 排着的这段时间员工被停用了：不搬。
        bots[0].enabled = False
    else:
        await account_quota(
            db_session,
            "claude",
            "b@example.com",
            exhausted_until=datetime.now(UTC) + timedelta(hours=1),
        )
    await db_session.commit()

    done = await run_job(db_engine, db_session)

    assert done.status == "succeeded" and done.result["ok"] is False
    assert done.result["message"] == reason
    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == expected and bots[0].workspace_state == "ready"
    assert prepared == []
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome, event.error) == ("manual_evacuate", "skipped", reason)


async def test_job_that_fails_is_recorded_against_its_target_only(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.db.models import AlertState
    from coreman.core.errors import ApiError
    from coreman.core.observability.alerts import tick

    bots, relay, node = await crew(db_session)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)

    async def refuse(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        raise ApiError(409, 409, "目标目录属于其他员工，不能覆盖，请选择其他目录")

    monkeypatch.setattr(switch_relay, "prepare_switch", refuse)
    await run(db_engine, node, actor)

    done = await run_job(db_engine, db_session)

    assert done.status == "succeeded" and done.result["ok"] is False
    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == relay.id
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome, event.kind) == ("manual_evacuate", "failed", "relay")
    assert event.target_relay_id == target.id and "目标目录属于其他员工" in (event.error or "")
    # 单个目标没换成不算「候选全都没换成」：那条告警只给自动切换的等待用。
    await tick(db_session, datetime.now(UTC))
    await db_session.commit()
    alert = await db_session.get(AlertState, "auto_switch:failed", populate_existing=True)
    assert alert is None or not alert.firing
    # 再迁一次：刚失败过的目标先不选，没有别的可去就如实说没有。
    again = await run(db_engine, node, actor, dry_run=True)
    assert [(i.status, i.reason) for i in again.items] == [("no_candidate", evacuate.NO_CANDIDATE)]


async def test_jobs_of_one_node_run_one_at_a_time(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    bots, relay, node = await crew(db_session, 2)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    first, second = await switch_tasks(db_session)
    before = datetime.now(UTC)

    # 后面的先被认领：前面的还没结束，它放回队列过一会儿再看，什么都没动。
    waiting = await run_job(db_engine, db_session, second)

    assert waiting.status == "queued" and waiting.result is None
    assert waiting.run_after >= before + timedelta(seconds=evacuate.QUEUE_POLL_SECONDS - 5)
    assert prepared == [] and await events(db_session) == []
    for bot in bots:
        await db_session.refresh(bot)
        assert bot.relay_server_id == relay.id and bot.workspace_state == "ready"
    # 前面的做完，轮到它。
    assert (await run_job(db_engine, db_session, first)).result["ok"] is True
    assert (await run_job(db_engine, db_session, second)).result["ok"] is True
    for bot in bots:
        await db_session.refresh(bot)
        assert bot.relay_server_id == target.id
    assert [e.outcome for e in await events(db_session)] == ["switched", "switched"]


async def test_job_asked_to_cancel_while_waiting_its_turn_ends_cancelled(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    from coreman.core.bus import tasks

    bots, relay, node = await crew(db_session, 2)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    _, second = await switch_tasks(db_session)
    second.status = "claimed"
    await db_session.commit()
    assert await tasks.request_cancel(db_session, second.id, "已取消")
    await db_session.commit()

    await RelaySwitchHandler().run(build_ctx(db_engine, second))

    done = await db_session.get(Task, second.id, populate_existing=True)
    assert done is not None and done.status == "cancelled"
    assert prepared == []
    # 没迁也有一条记录：迁出的每个作业都有结论。
    (event,) = await events(db_session)
    assert (event.bot_id, event.trigger, event.outcome, event.error) == (
        bots[1].id,
        "manual_evacuate",
        "skipped",
        evacuate.CANCELLED_WHILE_QUEUED,
    )


@pytest.mark.parametrize("ending", ["failed", "lost"])
async def test_front_job_that_failed_or_was_lost_lets_the_next_one_run(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict], ending: str
) -> None:
    from coreman.core.bus import tasks
    from coreman.core.db.session import make_session_factory
    from coreman.runtime.scheduler import reaper

    bots, _, node = await crew(db_session, 2)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    first, second = await switch_tasks(db_session)
    assert (await run_job(db_engine, db_session, second)).status == "queued"
    # 排在最前面的那个没做完就结束了：失败，或做到一半进程没了被看护收走。
    now = datetime.now(UTC)
    if ending == "failed":
        first.status = "running"
        await db_session.commit()
        await tasks.finish(db_session, first.id, status="failed", error_code="boom")
    else:
        first.status = "running"
        first.heartbeat_at = now - timedelta(seconds=61)
        await db_session.commit()
        assert await reaper.reap_lost_tasks(
            db_session, now, chat_logs_factory=make_session_factory(db_engine)
        )
    await db_session.commit()

    # 下一次看就轮到排在后面的那个。
    second = await db_session.get(Task, second.id, populate_existing=True)
    assert second is not None
    assert (await run_job(db_engine, db_session, second)).result["ok"] is True
    await db_session.refresh(bots[1])
    assert bots[1].relay_server_id == target.id


async def test_duration_of_an_evacuation_record_leaves_out_the_time_in_the_queue(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    bots, _, node = await crew(db_session)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    # 三小时前排上的作业，现在才轮到。
    await run(db_engine, node, actor, now=datetime.now(UTC) - timedelta(hours=3))

    assert (await run_job(db_engine, db_session)).result["ok"] is True

    (event,) = await events(db_session)
    assert event.duration_ms is not None and 0 <= event.duration_ms < 10 * 60 * 1000


async def test_job_that_waited_too_long_for_its_turn_stands_down(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    bots, relay, node = await crew(db_session, 2)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    # 前面的作业七小时前开始做，到现在还没结束。
    long_ago = datetime.now(UTC) - evacuate.QUEUE_MAX - timedelta(hours=1)
    await run(db_engine, node, actor, now=long_ago)
    first, second = await switch_tasks(db_session)
    first.status, first.started_at = "running", long_ago
    await db_session.commit()

    done = await run_job(db_engine, db_session, second)

    assert done.status == "succeeded" and done.result["ok"] is False
    assert done.result["message"] == evacuate.QUEUE_EXPIRED
    assert prepared == []
    await db_session.refresh(bots[1])
    assert bots[1].relay_server_id == relay.id and bots[1].workspace_state == "ready"
    (event,) = await events(db_session)
    assert (event.bot_id, event.outcome, event.error) == (
        bots[1].id,
        "skipped",
        evacuate.QUEUE_EXPIRED,
    )


@pytest.mark.parametrize("origin", ["evacuate", "admin"])
async def test_an_evacuation_never_only_rebinds(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prepared: list[dict],
    origin: str,
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bots, relay, node = await crew(db_session)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    # 两台节点看得到同一份目录、会话状态镜像开着：管理台的切换在这里只改绑定。
    probe = await mirror_ready(db_session, monkeypatch, relay, target)
    await run(db_engine, node, actor)
    (task,) = await switch_tasks(db_session)
    assert Candidate.from_json(task.payload["auto"]["candidate"]).rebind is True
    if origin == "admin":
        task.payload = {**task.payload, "origin": "admin"}

    done = await run_job(db_engine, db_session, task)

    assert done.result["ok"] is True
    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == target.id
    if origin == "admin":
        assert done.result.get("rebind") is True and prepared == []
        return
    # 迁出照原来的流程换（隔离、等手上这一轮、搬会话）：换完原节点上不留这位员工的东西。
    # 也不为只改绑定去探测节点。
    assert "rebind" not in done.result and len(prepared) == 1
    assert probe.calls == []
    (event,) = await events(db_session)
    assert event.outcome == "switched" and "rebind" not in event.detail


async def test_lost_evacuation_job_releases_the_fence_without_telling_anyone(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import workspace_delta
    from coreman.core.bus import instances, tasks
    from coreman.core.db.models import ChatLog
    from coreman.core.db.session import make_session_factory
    from coreman.runtime.scheduler import reaper

    bots, relay, node = await crew(db_session)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    (task,) = await switch_tasks(db_session)
    inst = await instances.register(
        db_session, instance_id="w1", service="worker", version="dev", capacity=1
    )
    assert await tasks.claim(db_session, lane="normal", instance_id=inst.id)
    # 作业做到预同步时进程没了。
    bots[0].workspace_phase = workspace_delta.PRESYNC_PHASE
    bots[0].workspace_deadline = datetime.now(UTC) + timedelta(minutes=20)
    now = datetime.now(UTC)
    task.heartbeat_at = now - timedelta(seconds=61)
    await db_session.commit()

    assert (
        await reaper.reap_lost_tasks(
            db_session, now, chat_logs_factory=make_session_factory(db_engine)
        )
        == 1
    )
    await db_session.commit()

    done = await db_session.get(Task, task.id, populate_existing=True)
    assert done is not None and done.status == "failed" and done.error_code == "worker_lost"
    # 预同步是这个作业做的：换掉那句进度；不补对话记录，也不往任何会话里发「进程没了」。
    await db_session.refresh(bots[0])
    assert bots[0].workspace_phase == "切换中断，原绑定已保留"
    assert bots[0].workspace_deadline is None and bots[0].relay_server_id == relay.id
    assert (await db_session.execute(select(ChatLog))).scalars().all() == []
    assert await db_session.scalar(select(OutboxItem.id).limit(1)) is None
    # 迁出的作业都有结论：被看护收走的记一条失败。
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome, event.error) == (
        "manual_evacuate",
        "failed",
        evacuate.REAPED,
    )


async def test_unexpected_error_in_an_evacuation_job_is_recorded_and_clears_the_presync(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import workspace_delta

    bots, relay, node = await crew(db_session)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)

    async def broken(session, bot, *_args: object, **_kwargs: object):  # type: ignore[no-untyped-def]
        bot.workspace_phase = workspace_delta.PRESYNC_PHASE
        bot.workspace_deadline = datetime.now(UTC) + timedelta(minutes=20)
        await session.commit()
        raise RuntimeError("synthetic")

    monkeypatch.setattr(switch_relay, "prepare_switch", broken)
    await run(db_engine, node, actor)
    (task,) = await switch_tasks(db_session)
    task.status = "claimed"
    await db_session.commit()

    with pytest.raises(RuntimeError):
        await RelaySwitchHandler().run(build_ctx(db_engine, task))

    await db_session.refresh(bots[0])
    assert bots[0].relay_server_id == relay.id
    assert bots[0].workspace_phase == "切换中断，原绑定已保留"
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome) == ("manual_evacuate", "failed")
    assert event.error == "切换中断：RuntimeError"


async def test_messages_parked_for_quota_are_woken_once_the_employee_has_moved(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    from tests.integration.evacuate_helpers import due, parked

    bots, _, node = await crew(db_session)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    waiting = await parked(db_session, bots[0])
    later = await parked(db_session, bots[0], waiting=False)
    await run(db_engine, node, actor)
    # 排作业本身不提前：员工还在原来的账号上。
    assert not await due(db_session, waiting)

    done = await run_job(db_engine, db_session)

    assert done.result["ok"] is True
    assert await due(db_session, waiting)
    assert not await due(db_session, later)


async def _reap(db_engine: AsyncEngine, session: AsyncSession, task_id: int) -> None:
    """这个作业的心跳停了一分钟以上：看护把它收走（记失败）。"""
    from coreman.core.db.session import make_session_factory
    from coreman.runtime.scheduler import reaper

    now = datetime.now(UTC)
    row = await session.get(Task, task_id, populate_existing=True)
    assert row is not None
    row.status, row.heartbeat_at = "running", now - timedelta(seconds=61)
    await session.commit()
    assert await reaper.reap_lost_tasks(
        session, now, chat_logs_factory=make_session_factory(db_engine)
    )
    await session.commit()


@pytest.mark.parametrize("ending", ["switched", "refused", "error"])
async def test_job_reaped_while_its_worker_still_runs_is_recorded_once(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prepared: list[dict],
    ending: str,
) -> None:
    """worker 卡了一阵、被看护当成没了收走，之后它自己又把作业做完（换成了、被规则挡下、出了
    意料之外的错）：一次迁出始终只有一条记录。被挡下、出错的维持「作业中断」；真的换成了的，
    任务与记录都改成换成了（绑定确实换了）。"""
    from coreman.core.bots.switch_relay import SwitchError
    from coreman.runtime.worker import relay_switch

    bots, _, node = await crew(db_session)
    home = bots[0].relay_server_id
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    (task,) = await switch_tasks(db_session)
    task_id = task.id
    real = relay_switch.switch_relay

    async def stalled(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        # 动手之前卡住，看护以为它没了。
        await _reap(db_engine, db_session, task_id)
        if ending == "refused":
            raise SwitchError(409, "目标运行时已下线")
        if ending == "error":
            raise RuntimeError("synthetic")
        return await real(*args, **kwargs)

    monkeypatch.setattr(relay_switch, "switch_relay", stalled)
    task.status = "claimed"
    await db_session.commit()

    if ending == "error":
        with pytest.raises(RuntimeError):
            await RelaySwitchHandler().run(build_ctx(db_engine, task))
    else:
        await RelaySwitchHandler().run(build_ctx(db_engine, task))

    done = await db_session.get(Task, task_id, populate_existing=True)
    assert done is not None
    (event,) = await events(db_session)
    if ending == "switched":
        assert (done.status, done.error_code) == ("succeeded", None)
        assert (event.bot_id, event.outcome, event.error) == (bots[0].id, "switched", None)
        moved = await db_session.get(type(bots[0]), bots[0].id, populate_existing=True)
        assert moved is not None and moved.relay_server_id != home
    else:
        assert (done.status, done.error_code) == ("failed", "worker_lost")
        assert (event.bot_id, event.outcome, event.error) == (bots[0].id, "failed", evacuate.REAPED)
