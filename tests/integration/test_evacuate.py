"""迁出节点：给节点上每位员工挑一个别的节点上的实例并排切换作业。"""

from __future__ import annotations

import asyncio
import sys
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch, auto_switch_act
from coreman.core.bots.auto_switch import Candidate, Origin
from coreman.core.bots.switch_relay import SwitchError
from coreman.core.bus import tasks
from coreman.core.db.models import AuditLog, Bot, RuntimeNode, Task, User
from coreman.core.relay import seat_probe
from tests.integration.auto_switch_helpers import (
    account_quota,
    backend,
    other_relay,
    seat,
    set_mode,
)
from tests.integration.evacuate_helpers import crew, events, manager, run, switch_tasks


def brief(report: Any) -> list[tuple[str, str, str | None]]:
    return [(i.bot_name, i.status, i.target_runtime) for i in report.items]


async def test_dry_run_plans_every_employee_and_writes_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bots, relay, node = await crew(db_session, 3)
    await other_relay(db_session, "node-2")
    await other_relay(db_session, "node-3")
    # 本机的另一种 AI 不算迁出：不会被选。
    await other_relay(db_session, "node-1", "codex", node=node)
    actor = await manager(db_session)

    report = await run(db_engine, node, actor, dry_run=True)

    # 同一批里前面的员工选过的实例往后排：三位员工分到两台上。
    assert brief(report) == [
        ("演示00", "planned", "node-2 / claude"),
        ("演示01", "planned", "node-3 / claude"),
        ("演示02", "planned", "node-2 / claude"),
    ]
    first = report.items[0].as_json()
    assert first["from_runtime"] == "node-1 / claude" and first["task_id"] is None
    assert first["target"]["tier"] == 3 and first["target"]["lossy"] is False
    # 迁出从不只改绑定：返回里不带那个提示。
    assert first["target"]["capacity"] == "ok" and "rebind" not in first["target"]
    assert report.counts() == {"planned": 3} and report.assistants == 0
    # 预览什么都不写。
    assert await switch_tasks(db_session) == [] and await events(db_session) == []
    for bot in bots:
        await db_session.refresh(bot)
        assert bot.relay_server_id == relay.id and bot.workspace_state == "ready"


async def test_thirty_employees_are_spread_over_two_targets(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    bots, relay, node = await crew(db_session, 30)
    one = await other_relay(db_session, "node-2")
    two = await other_relay(db_session, "node-3", used=(60, 40))
    actor = await manager(db_session)

    report = await run(db_engine, node, actor)

    assert report.counts() == {"queued": 30}
    queued = await switch_tasks(db_session)
    assert len(queued) == 30 and {t.bot_id for t in queued} == {b.id for b in bots}
    targets = Counter(t.payload["target_relay_server_id"] for t in queued)
    assert targets == {str(one.id): 15, str(two.id): 15}
    task = queued[0]
    assert task.status == "queued" and task.lane == "normal"
    # 执行人只记在载荷里（原因见 evacuate._attempt）。
    assert task.user_id is None
    payload = task.payload
    assert payload["origin"] == "evacuate" and payload["user_id"] == str(actor.id)
    assert payload["workspace_mode"] == "copy" and payload["ip"] == "192.0.2.10"
    info = payload["auto"]
    assert info["trigger"] == "manual_evacuate" and info["hit"] is False
    assert info["origin"] == {
        "relay_id": str(relay.id),
        "seat_id": "default",
        "account": "a@example.com",
    }
    assert info["candidates"] == 2
    assert Candidate.from_json(info["candidate"]).relay_id in {one.id, two.id}
    # 排作业不动绑定，也还没有结论可记。
    assert await events(db_session) == []
    assert all(i.task_id is not None for i in report.items)
    # 都记着是从哪台节点迁出的：处理器据此一个一个做。
    assert {t.payload[evacuate.NODE_KEY] for t in queued} == {str(node.id)}


async def test_mode_and_the_employees_own_setting_do_not_stop_an_evacuation(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bots, _, node = await crew(db_session, 3)
    bots[0].auto_switch, bots[1].auto_switch = "off", "seat_only"
    await set_mode(db_session, "off")
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)

    report = await run(db_engine, node, actor)

    assert report.counts() == {"queued": 3}


async def test_same_account_on_another_node_is_a_fine_target_but_an_exhausted_one_is_not(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    _, _, node = await crew(db_session)
    same = {"claude": backend(seat("default", "a@example.com", active=True))}
    await other_relay(db_session, "node-2", capabilities=same)
    row = await account_quota(db_session, "claude", "a@example.com", used=(30, 30))
    await db_session.commit()
    actor = await manager(db_session)

    report = await run(db_engine, node, actor, dry_run=True)
    assert brief(report) == [("演示00", "planned", "node-2 / claude")]
    # 自动切换不会换回同一个账号：这是迁出才有的。
    bot = await db_session.get(Bot, report.items[0].bot_id)
    assert bot is not None
    assert await auto_switch.plan_switch(db_session, bot, datetime.now(UTC)) == []

    row.exhausted_until = datetime.now(UTC) + timedelta(hours=2)
    await db_session.commit()
    report = await run(db_engine, node, actor, dry_run=True)
    assert [(i.status, i.reason) for i in report.items] == [("no_candidate", evacuate.NO_CANDIDATE)]


async def test_only_another_backend_left_is_used_and_marked_lossy(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    _, _, node = await crew(db_session)
    await other_relay(db_session, "node-2", "codex")
    actor = await manager(db_session)

    # 换过去模型会变：默认不去，如实说只有另一种 AI 可去。
    report = await run(db_engine, node, actor)
    assert [(i.status, i.reason) for i in report.items] == [("no_candidate", evacuate.CROSS_ONLY)]
    assert report.cross_only() == 1
    assert await switch_tasks(db_session) == []

    report = await run(db_engine, node, actor, dry_run=True, cross_backend=True)

    (item,) = report.items
    assert report.cross_only() == 0
    assert (item.status, item.target_runtime) == ("planned", "node-2 / codex")
    assert item.candidate is not None and item.candidate.lossy and item.candidate.tier == 5


async def test_unknown_quota_is_not_probed_and_recent_failures_are_avoided(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bots, relay, node = await crew(db_session)
    blank = await other_relay(db_session, "node-2", used=None)
    await other_relay(db_session, "node-3", used=None)
    actor = await manager(db_session)

    async def no_calls(*_args: object, **_kwargs: object) -> dict:
        raise AssertionError("迁出不该连节点")

    monkeypatch.setattr(seat_probe, "call_agent", no_calls)
    monkeypatch.setattr(auto_switch_act, "call_agent", no_calls)

    report = await run(db_engine, node, actor, dry_run=True)
    (item,) = report.items
    assert item.target_runtime == "node-2 / claude"
    assert item.candidate is not None and item.candidate.capacity == "unknown"

    # 这位员工刚在 node-2 上失败过：这次先不选它。
    failed = Candidate(
        tier=3,
        kind="relay",
        node_id=blank.runtime_node_id,
        node_name="node-2",
        provider="claude",
        relay_id=blank.id,
        seat_id=None,
        account="",
        capacity="unknown",
        used=None,
        lossy=False,
        needs_probe=True,
    )
    await auto_switch.record(
        db_session,
        bot_id=bots[0].id,
        trigger="manual_evacuate",
        mode="on",
        origin=Origin(relay.id, "default", "a@example.com"),
        outcome="failed",
        now=datetime.now(UTC),
        chosen=failed,
        error="目标目录属于其他员工，不能覆盖，请选择其他目录",
    )
    await db_session.commit()
    report = await run(db_engine, node, actor, dry_run=True)
    assert brief(report) == [("演示00", "planned", "node-3 / claude")]


async def test_employees_that_cannot_move_are_reported_with_the_reason(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import evacuate

    bots, relay, node = await crew(db_session, 5)
    disabled, migrating, queued, refused, fine = bots
    disabled.enabled = False
    migrating.workspace_state = "migrating"
    migrating.workspace_deadline = datetime.now(UTC) + timedelta(minutes=30)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    # 已经有一个切换作业排着（还没开始，工作目录状态还是 ready）。
    await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=queued.id,
            kind="relay_switch",
            lane="normal",
            payload={"origin": "admin", "target_relay_server_id": str(target.id)},
        ),
    )
    await db_session.commit()
    real = evacuate.validate_switch

    async def validate(session, *, bot, **kw):  # type: ignore[no-untyped-def]
        if bot.id == refused.id:
            raise SwitchError(422, "目标运行时不属于本团队或公共池")
        return await real(session, bot=bot, **kw)

    monkeypatch.setattr(evacuate, "validate_switch", validate)

    report = await run(db_engine, node, actor)

    assert [(i.bot_name, i.status, i.reason) for i in report.items] == [
        ("演示00", "skipped", "员工已停用，要迁请手动切换"),
        ("演示01", "skipped", evacuate.IN_FLIGHT),
        ("演示02", "skipped", evacuate.IN_FLIGHT),
        ("演示03", "denied", "目标运行时不属于本团队或公共池"),
        ("演示04", "queued", None),
    ]
    # 只给能迁的那一位排了作业（另一条是本来就排着的）。
    assert [(t.bot_id, t.payload["origin"]) for t in await switch_tasks(db_session)] == [
        (queued.id, "admin"),
        (fine.id, "evacuate"),
    ]


async def test_private_runtimes_of_others_and_other_backends_on_this_node_are_not_targets(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    bots, _, node = await crew(db_session)
    owner = User(login_name="amy", display_name="Amy")
    db_session.add(owner)
    await db_session.flush()
    await other_relay(db_session, "node-2", visibility="private", owner_id=owner.id)
    await other_relay(db_session, "node-1", "codex", node=node)
    actor = await manager(db_session)

    report = await run(db_engine, node, actor)

    assert [(i.status, i.reason) for i in report.items] == [("no_candidate", evacuate.NO_CANDIDATE)]
    assert await switch_tasks(db_session) == []


async def test_only_one_backend_can_be_evacuated_and_assistants_are_only_counted(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from tests.integration.assistant_helpers import into_assistant

    bots, relay, node = await crew(db_session, 3)
    codex = await other_relay(db_session, "node-1", "codex", node=node)
    bots[0].relay_server_id = codex.id
    owner = await db_session.get(User, bots[1].created_by)
    assert owner is not None
    bots[1].platform = "feishu"
    await into_assistant(db_session, bots[1], owner)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)

    report = await run(db_engine, node, actor, dry_run=True, provider="claude")
    # 个人助理不迁、不列名字，只报个数；Codex 上的那位不在这次的范围里。
    assert brief(report) == [("演示02", "planned", "node-2 / claude")]
    assert report.assistants == 1

    report = await run(db_engine, node, actor, dry_run=True, provider="codex")
    assert [i.bot_name for i in report.items] == ["演示00"] and report.assistants == 0


async def test_an_employee_in_the_middle_of_a_turn_still_gets_a_job(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bots, _, node = await crew(db_session)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    turn = await tasks.enqueue(
        db_session, tasks.NewTask(bot_id=bots[0].id, kind="cron", payload={})
    )
    assert turn is not None
    turn.status = "running"
    await db_session.commit()

    report = await run(db_engine, node, actor)

    # 手上有一轮在跑不妨碍排作业：作业开始后先隔离、等这一轮结束再搬。
    assert report.counts() == {"queued": 1}
    (job,) = await switch_tasks(db_session)
    assert job.status == "queued"


async def test_second_evacuation_of_the_same_node_adds_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    bots, _, node = await crew(db_session, 4)
    await other_relay(db_session, "node-2")
    await other_relay(db_session, "node-3")
    actor = await manager(db_session)

    first = await run(db_engine, node, actor)
    second = await run(db_engine, node, actor)

    assert first.counts() == {"queued": 4}
    assert [(i.status, i.reason) for i in second.items] == [("skipped", evacuate.IN_FLIGHT)] * 4
    assert len(await switch_tasks(db_session)) == 4


async def test_two_admins_evacuating_at_once_queue_one_job_per_employee(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bots, _, node = await crew(db_session, 6)
    await other_relay(db_session, "node-2")
    await other_relay(db_session, "node-3")
    actor = await manager(db_session)

    one, two = await asyncio.gather(run(db_engine, node, actor), run(db_engine, node, actor))

    queued = await switch_tasks(db_session)
    assert sorted(t.bot_id for t in queued) == sorted(b.id for b in bots)
    for left, right in zip(one.items, two.items, strict=True):
        assert left.bot_id == right.bot_id
        # 每位员工只有一边排上了，另一边看到的是「已有切换在进行」。
        assert sorted([left.status, right.status]) == ["queued", "skipped"]


async def test_jobs_waiting_from_an_evacuation_count_as_incoming_for_everyone(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    _, _, node = await crew(db_session, 2)
    one = await other_relay(db_session, "node-2")
    actor = await manager(db_session)

    await run(db_engine, node, actor)

    # 自动切换给别的员工挑目标时，也把迁出排着的这两个算作「正要换去」。
    counts = await auto_switch_act._incoming(db_session, datetime.now(UTC))
    assert counts == {one.id: 2}


async def test_missing_node_or_empty_node_is_an_empty_report(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    _, _, node = await crew(db_session)
    actor = await manager(db_session)
    empty = await other_relay(db_session, "node-2")
    spare = await db_session.get(RuntimeNode, empty.runtime_node_id)
    assert spare is not None
    await db_session.commit()

    report = await run(db_engine, spare, actor)
    assert report.items == [] and report.assistants == 0 and report.counts() == {}
    ghost = RuntimeNode(id=uuid.uuid4(), name="ghost")
    report = await run(db_engine, ghost, actor)
    assert report.items == []
    assert (await db_session.scalar(select(AuditLog.id).limit(1))) is None
    assert (await db_session.scalar(select(Task.id).limit(1))) is None


async def test_jobs_of_one_node_go_one_at_a_time(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    _, _, node = await crew(db_session, 3)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    first, second, third = await switch_tasks(db_session)

    async def waits(task: Task) -> bool:
        return await evacuate.ahead(db_session, task.id, task.payload)

    # 号最小的不等；后面的等前面的。
    assert [await waits(t) for t in (first, second, third)] == [False, True, True]
    # 前面的在跑时照样等；结束了（不论结论）就轮到下一个。
    first.status = "running"
    await db_session.commit()
    assert await waits(second)
    first.status = "failed"
    await db_session.commit()
    assert [await waits(t) for t in (second, third)] == [False, True]
    # 别的节点迁出的作业、别的来源的切换作业不挡它；载荷里没记节点的不等。
    other = dict(third.payload, **{evacuate.NODE_KEY: str(uuid.uuid4())})
    assert not await evacuate.ahead(db_session, third.id, other)
    assert not await evacuate.ahead(db_session, third.id, {"origin": "evacuate"})

    # 等待有上限：排在最前面的那个开始做了超过 QUEUE_MAX 还没结束，后面的算过期；最前面的还没
    # 开始做时不算。
    async def stale(task: Task, now: datetime, **kw: Any) -> bool:
        return await evacuate.expired(db_session, task.id, task.payload, now, **kw)

    now = datetime.now(UTC)
    assert not await stale(third, now + evacuate.QUEUE_MAX + timedelta(hours=1))
    second.status, second.started_at = "running", now
    await db_session.commit()
    assert not await stale(third, now + evacuate.QUEUE_MAX - timedelta(minutes=1))
    assert await stale(third, now + evacuate.QUEUE_MAX + timedelta(minutes=1))
    # 载荷里没记节点的不算；看过太多次的一律算（认领次数是 16 位整数）。
    assert not await evacuate.expired(db_session, third.id, {}, now + timedelta(days=30))
    assert await stale(third, now, attempts=evacuate.POLL_MAX)


async def test_report_counts_what_employees_that_already_left_still_keep_on_the_node(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.chat import sessions
    from coreman.core.db.models import BackgroundRun

    bots, relay, node = await crew(db_session, 2)
    elsewhere = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    gone, staying = bots
    # 一位员工已经只改绑定换到了 node-2：它的一个会话的原生记录还在这台节点上，一段后台任务
    # 也还在这台节点上跑。
    gone.relay_server_id = elsewhere.id
    info = await sessions.get_or_create(
        db_session,
        bot_id=gone.id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await sessions.mark_rebound(
        db_session,
        gone.id,
        relay_sessions={info.relay_session_id},
        relay_id=relay.id,
        directory=gone.working_dir,
    )
    for bot in (gone, staying):
        db_session.add(
            BackgroundRun(
                bot_id=bot.id,
                session_key="zs",
                relay_session_id=uuid.uuid4(),
                relay_server_id=relay.id,
                origin_task_id=1,
                owner_platform_user_id="zhangsan",
                platform="wecom",
                chat_id="zs",
                chat_type="single",
                state="running",
                deadline=datetime.now(UTC) + timedelta(hours=1),
            )
        )
    await db_session.commit()

    report = await run(db_engine, node, actor, dry_run=True)

    # 还在这台节点上的那位由它自己的作业收拾，不数。
    assert [i.bot_name for i in report.items] == [staying.name]
    assert (report.sessions_left, report.background_left) == (1, 1)
    spare = await db_session.get(RuntimeNode, elsewhere.runtime_node_id)
    assert spare is not None
    other = await run(db_engine, spare, actor, dry_run=True)
    assert (other.sessions_left, other.background_left) == (0, 0)


async def test_nothing_on_this_node_is_a_target_even_with_another_backend_allowed(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    bots, _, node = await crew(db_session)
    # 本机的另一种 AI，和本机同一种 AI 的另一个实例（同一个账号）：都不算迁出。
    await other_relay(db_session, "node-1", "codex", node=node)
    await other_relay(db_session, "node-1-spare", node=node)
    actor = await manager(db_session)
    plan = await auto_switch.plan_switch(
        db_session, bots[0], datetime.now(UTC), setting="on", actor=actor, same_account=True
    )
    assert {c.node_id for c in plan if c.kind == "relay"} == {node.id}

    report = await run(db_engine, node, actor, dry_run=True, cross_backend=True)

    assert [(i.status, i.reason) for i in report.items] == [("no_candidate", evacuate.NO_CANDIDATE)]


async def test_another_seat_on_this_node_is_never_the_target(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from tests.integration.auto_switch_helpers import bring_online

    bots, _, node = await crew(db_session)
    seats = backend(seat("default", "a@example.com", active=True), seat("spare", "b@example.com"))
    await bring_online(db_session, node, {"claude": seats, "codex": backend()})
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await db_session.commit()
    # 自动切换会先换席位：迁出不换。
    plan = await auto_switch.plan_switch(db_session, bots[0], datetime.now(UTC), setting="on")
    assert plan[0].kind == "seat"

    report = await run(db_engine, node, actor, dry_run=True)

    (item,) = report.items
    assert item.candidate is not None
    assert (item.candidate.kind, item.candidate.relay_id) == ("relay", target.id)


async def test_the_check_under_the_lock_keeps_one_job_per_employee(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import evacuate

    bots, _, node = await crew(db_session, 3)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    real = auto_switch_act._switch_in_flight

    async def late(session: AsyncSession, bot: Bot) -> bool:
        # 锁外排候选时（`_one`）的那次一律看不到别的作业，好像另一位管理员的作业正好在排候选与
        # 锁员工之间排上；锁下的那次照实看。
        if sys._getframe(1).f_code.co_name == "_one":
            return False
        return await real(session, bot)

    monkeypatch.setattr(auto_switch_act, "_switch_in_flight", late)

    first = await run(db_engine, node, actor)
    second = await run(db_engine, node, actor)

    assert first.counts() == {"queued": 3}
    assert [(i.status, i.reason) for i in second.items] == [("skipped", evacuate.IN_FLIGHT)] * 3
    assert sorted(t.bot_id for t in await switch_tasks(db_session)) == sorted(b.id for b in bots)


async def test_a_long_moving_queue_never_expires_but_a_stuck_one_does(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.bots import evacuate

    _, _, node = await crew(db_session, 40)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    await run(db_engine, node, actor)
    jobs = await switch_tasks(db_session)
    assert len(jobs) == 40
    start = clock = datetime.now(UTC)

    async def stale(task: Task) -> bool:
        return await evacuate.expired(db_session, task.id, task.payload, clock)

    # 前 38 个作业各做了五个小时：排在最后的等了 190 个小时，队伍一直在动，谁都不过期。
    for front, behind in zip(jobs[:-2], jobs[1:-1], strict=True):
        front.status, front.started_at = "running", clock
        await db_session.commit()
        clock += timedelta(hours=5)
        assert not await stale(behind) and not await stale(jobs[-1])
        front.status = "succeeded"
        await db_session.commit()
    assert clock - start == timedelta(hours=190)
    # 最前面的卡住了：做了超过 QUEUE_MAX 还没结束，后面的不再等。
    jobs[-2].status, jobs[-2].started_at = "running", clock
    await db_session.commit()
    clock += evacuate.QUEUE_MAX - timedelta(minutes=1)
    assert not await stale(jobs[-1])
    clock += timedelta(minutes=2)
    assert await stale(jobs[-1])


async def test_a_database_error_for_one_employee_does_not_stop_the_batch(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import DBAPIError

    bots, _, node = await crew(db_session, 3)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    real = auto_switch_act.tried_targets

    async def busy(session: AsyncSession, bot_id: uuid.UUID, now: datetime) -> set:
        if bot_id == bots[1].id:
            raise DBAPIError("SELECT 1", {}, Exception("lock timeout"))
        return await real(session, bot_id, now)

    monkeypatch.setattr(auto_switch_act, "tried_targets", busy)

    report = await run(db_engine, node, actor)

    assert [(i.bot_name, i.status) for i in report.items] == [
        ("演示00", "queued"),
        ("演示01", "failed"),
        ("演示02", "queued"),
    ]
    assert report.items[1].reason == "数据库繁忙，稍后再试"
    assert len(await switch_tasks(db_session)) == 2
