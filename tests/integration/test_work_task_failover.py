"""节点断了换一台接着做：断开满十分钟，有任务在等它的员工换到有他现成工作目录的节点上。"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch_act, stale_copies, switch_relay, workspace_restore
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AuditLog,
    AutoSwitchEvent,
    Bot,
    Memory,
    RelayServer,
    RuntimeNode,
    Task,
    User,
    WorkspaceCopy,
    WorkTask,
)
from coreman.core.db.session import make_session_factory
from coreman.core.relay import node_links
from coreman.core.settings_store import SettingsStore
from coreman.core.work_tasks import failover, service, wakeups
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.integration.auto_switch_helpers import (
    account_quota,
    backend,
    other_relay,
    seat,
    set_mode,
)
from tests.integration.evacuate_helpers import crew, events, switch_tasks
from tests.integration.worker_helpers import MASTER, build_ctx


def _node(heartbeat_at: datetime | None) -> RuntimeNode:
    return RuntimeNode(id=uuid.uuid4(), name="node", heartbeat_at=heartbeat_at)


def _minutes(count: float) -> timedelta:
    return timedelta(minutes=count)


# ---- 断了多久 ----


def test_a_node_counts_as_gone_after_ten_minutes_without_contact() -> None:
    now = datetime.now(UTC)
    down, up = _node(now - _minutes(2)), _node(now + _minutes(60))
    watch = failover.Watch()
    # 从平台看到它断着起算，不从最后一次心跳起算。
    seen = [watch.gone([down, up], now + _minutes(m)) for m in (0, 4, 8, 9.9, 10)]
    assert seen == [set(), set(), set(), set(), {down.id}]


def test_a_node_that_came_back_in_between_starts_over() -> None:
    now = datetime.now(UTC)
    down, up = _node(now - _minutes(2)), _node(now + _minutes(60))
    watch = failover.Watch()
    for minute in (0, 4, 8):
        assert watch.gone([down, up], now + _minutes(minute)) == set()
    # 两次看之间连上过又断了：心跳变了，从头数。
    down.heartbeat_at = now - _minutes(1)
    assert watch.gone([down, up], now + _minutes(11)) == set()
    assert watch.gone([down, up], now + _minutes(15)) == set()
    assert watch.gone([down, up], now + _minutes(20)) == set()
    assert watch.gone([down, up], now + _minutes(21)) == {down.id}


def test_a_gap_in_watching_starts_over() -> None:
    now = datetime.now(UTC)
    down, up = _node(now - _minutes(2)), _node(now + _minutes(60))
    watch = failover.Watch()
    assert watch.gone([down, up], now) == set()
    # 隔了二十分钟没看过：中间它在不在说不清。
    assert watch.gone([down, up], now + _minutes(20)) == set()
    assert watch.gone([down, up], now + _minutes(24)) == set()
    assert watch.gone([down, up], now + _minutes(29)) == set()
    assert watch.gone([down, up], now + _minutes(34)) == {down.id}


def test_every_node_being_away_is_not_a_node_going_down() -> None:
    now = datetime.now(UTC)
    one, two = _node(now - _minutes(2)), _node(None)
    watch = failover.Watch()
    for minute in (0, 4, 8, 12):
        assert watch.gone([one, two], now + _minutes(minute)) == set()
    # 有一台回来了才开始数剩下的。
    two.heartbeat_at = now + _minutes(60)
    assert watch.gone([one, two], now + _minutes(16)) == set()
    assert watch.gone([one, two], now + _minutes(21)) == set()
    assert watch.gone([one, two], now + _minutes(26)) == {one.id}


# ---- 谁换、换去哪 ----


@dataclass
class Scene:
    bot: Bot
    row: WorkTask
    # 断了的 node-1 上的实例；node-2 上有他旧目录的那个。
    relay: RelayServer
    node: RuntimeNode
    spare: RelayServer
    # 同在 node-1 上、手上没有事在等的同事。
    mates: list[Bot]


async def _waits(session: AsyncSession, bot: Bot, node: RuntimeNode) -> WorkTask:
    """这位员工手上的一件事停在等节点。"""
    creator = await session.get(User, bot.created_by)
    assert creator is not None
    row = await service.create(
        session, creator, title="改接口", assignee=service.Assignee("bot", bot.id)
    )
    wakeups._wait_node(
        session, row, node, failure="断了", error_code="run_interrupted", now=datetime.now(UTC)
    )
    return row


async def _left(
    session: AsyncSession, bot: Bot, relay: RelayServer, *, days: float = 2, **values: Any
) -> WorkspaceCopy:
    """员工几天前离开这个实例时留下的旧目录。"""
    left_at = datetime.now(UTC) - timedelta(days=days)
    await stale_copies.register(
        session, bot_id=bot.id, relay=relay, working_dir=bot.working_dir, now=left_at
    )
    row = await session.scalar(
        select(WorkspaceCopy).where(
            WorkspaceCopy.relay_server_id == relay.id, WorkspaceCopy.bot_id == bot.id
        )
    )
    assert row is not None
    for name, value in values.items():
        setattr(row, name, value)
    await session.flush()
    return row


async def _scene(
    session: AsyncSession, *, copy: bool = True, mode: str = "on", mates: int = 0
) -> Scene:
    (bot, *others), relay, node = await crew(session, 1 + mates)
    bot.platform = "feishu"
    spare = await other_relay(session, "node-2")
    if copy:
        await _left(session, bot, spare)
    row = await _waits(session, bot, node)
    node.heartbeat_at = datetime.now(UTC) - _minutes(2)
    bot.memory_snapshot_at = node.heartbeat_at - _minutes(30)
    await set_mode(session, mode)
    return Scene(bot, row, relay, node, spare, others)


async def _look(engine: AsyncEngine, watch: failover.Watch, *marks: float) -> list[int]:
    """在这几分钟各看一遍，返回每次给几位员工排了切换作业。"""
    factory = make_session_factory(engine)
    store, start = SettingsStore(factory), datetime.now(UTC)
    return [
        await failover.tick(factory, store, Cipher(MASTER), watch, start + _minutes(mark))
        for mark in marks
    ]


async def _gone(engine: AsyncEngine) -> int:
    """节点断开满十分钟的那一次看了之后，一共给几位员工排了切换作业。"""
    return sum(await _look(engine, failover.Watch(), 0, 4, 8, 11))


async def test_the_employee_moves_to_the_node_that_still_has_the_workspace(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    s = await _scene(db_session)
    # 没有他旧目录的那台更空也不去。
    await other_relay(db_session, "node-3", used=(0, 0))
    await db_session.commit()
    watch = failover.Watch()
    assert await _look(db_engine, watch, 0, 4, 8) == [0, 0, 0]
    assert await switch_tasks(db_session) == []
    assert await _look(db_engine, watch, 11) == [1]
    (task,) = await switch_tasks(db_session)
    payload = task.payload
    assert (payload["origin"], payload["workspace_mode"]) == ("auto", "existing")
    assert payload["target_relay_server_id"] == str(s.spare.id)
    assert payload["auto"]["trigger"] == "node_offline" and payload["auto"]["hit"] is False
    assert payload["auto"]["origin"]["relay_id"] == str(s.relay.id)
    assert await events(db_session) == []
    # 作业还没做：不排第二个。
    assert await _look(db_engine, watch, 14, 18) == [0, 0]
    assert len(await switch_tasks(db_session)) == 1


@pytest.mark.parametrize(
    "why",
    [
        "observe",
        "off",
        "employee_off",
        "employee_seat_only",
        "private",
        "never_remembered",
        "no_old_copy",
        "stale_memory",
        "waits_for_quota",
        "already_moving",
        "retired_node",
        "draining_node",
        "disabled",
        "other_model",
        "target_down",
    ],
)
async def test_employees_that_stay_and_wait_for_the_node(
    db_engine: AsyncEngine, db_session: AsyncSession, why: str
) -> None:
    mode = why if why in ("observe", "off") else "on"
    s = await _scene(db_session, copy=why != "no_old_copy", mode=mode)
    if why == "employee_off":
        s.bot.auto_switch = "off"
    elif why == "employee_seat_only":
        s.bot.auto_switch = "seat_only"
    elif why == "private":
        # 成员自己电脑上的：合上盖子是常事。
        s.relay.visibility, s.relay.owner_id = "private", s.bot.created_by
    elif why == "never_remembered":
        s.bot.memory_snapshot_at = None
    elif why == "stale_memory":
        await _remember(db_session, s, days=3)
    elif why == "waits_for_quota":
        s.row.waiting_on = {**s.row.waiting_on, "reason": "quota"}
    elif why == "already_moving":
        s.bot.workspace_state = "migrating"
        s.bot.workspace_deadline = datetime.now(UTC) + timedelta(hours=1)
    elif why == "retired_node":
        s.node.is_active = False
    elif why == "draining_node":
        s.node.draining = True
    elif why == "disabled":
        s.bot.enabled = False
    elif why == "other_model":
        target = await db_session.get(RuntimeNode, s.spare.runtime_node_id)
        assert target is not None
        target.capabilities = {"codex": backend()}
        s.spare.model_provider, s.spare.name = "codex", "node-2/codex"
    elif why == "target_down":
        # 有旧目录的那台也断了；另有一台在线的，没有他的目录。
        await other_relay(db_session, "node-3")
        target = await db_session.get(RuntimeNode, s.spare.runtime_node_id)
        assert target is not None
        target.heartbeat_at = s.node.heartbeat_at
    await db_session.commit()
    assert await _gone(db_engine) == 0
    assert await switch_tasks(db_session) == [] and await events(db_session) == []


def _memory(bot: Bot, **values: Any) -> Memory:
    digest = hashlib.sha256("记住".encode()).hexdigest()
    return Memory(
        bot_id=bot.id, file_name="MEMORY.md", content="记住", content_hash=digest, **values
    )


async def _remember(session: AsyncSession, s: Scene, *, days: float) -> None:
    """这位员工有记忆，平台最近一次收上来是节点断开前这么多天。"""
    assert s.node.heartbeat_at is not None
    s.bot.memory_snapshot_at = s.node.heartbeat_at - timedelta(days=days)
    session.add(_memory(s.bot, file_mtime=s.bot.memory_snapshot_at))
    await session.flush()


async def test_recently_stored_memory_is_good_enough_to_move(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    s = await _scene(db_session)
    await _remember(db_session, s, days=0.9)
    await db_session.commit()
    assert await _gone(db_engine) == 1


async def test_an_employee_without_memory_moves_however_old_the_last_look_is(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    s = await _scene(db_session, mates=1)
    # 没有记忆文件的员工，平台那边的回收时间不会往前走；删掉的、同事的都不算他有。
    s.bot.memory_snapshot_at = datetime.now(UTC) - timedelta(days=40)
    db_session.add_all([_memory(s.bot, deleted_at=datetime.now(UTC)), _memory(s.mates[0])])
    await db_session.commit()
    assert await _gone(db_engine) == 1


async def test_the_same_account_on_another_node_will_do_and_nobody_asks_for_its_quota(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    s = await _scene(db_session)
    target = await db_session.get(RuntimeNode, s.spare.runtime_node_id)
    assert target is not None
    # 换的原因不是额度：登录着同一个账号的照样能用；余量不知道的也不先去读一次。
    target.capabilities = {"claude": backend(seat("default", "a@example.com", active=True))}
    s.spare.rate_limit_5h_used_pct = s.spare.rate_limit_7d_used_pct = None
    await db_session.commit()
    (candidate,) = await failover._plan(db_session, s.bot, s.node, datetime.now(UTC))
    assert candidate.needs_probe
    assert await _gone(db_engine) == 1


async def test_only_those_with_something_waiting_move_and_they_spread_out(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    s = await _scene(db_session, mates=2)
    third = await other_relay(db_session, "node-3")
    waiting, idle = s.mates
    for bot in (s.bot, waiting, idle):
        bot.platform, bot.memory_snapshot_at = "feishu", s.node.heartbeat_at
        await _left(db_session, bot, third)
        if bot is not s.bot:
            await _left(db_session, bot, s.spare)
    await _waits(db_session, waiting, s.node)
    await db_session.commit()
    assert await _gone(db_engine) == 2
    moving = await switch_tasks(db_session)
    assert {task.bot_id for task in moving} == {s.bot.id, waiting.id}
    # 一起换走的不都挤到同一台上。
    targets = {task.payload["target_relay_server_id"] for task in moving}
    assert targets == {str(s.spare.id), str(third.id)}


async def test_an_employee_someone_already_moved_stays_there(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    s = await _scene(db_session)
    third = await other_relay(db_session, "node-3")
    # 那件事还没来得及叫起来，仍写着在等原来那台。
    s.bot.relay_server_id = third.id
    await db_session.commit()
    assert await _gone(db_engine) == 0 and await switch_tasks(db_session) == []


async def test_the_directory_in_use_beats_a_full_copy_and_a_full_copy_beats_a_slim_one(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    s = await _scene(db_session)
    now = datetime.now(UTC)
    slim = await db_session.scalar(select(WorkspaceCopy))
    assert slim is not None
    slim.stage = "slim"
    # 额度最空的是只剩仓库的那台，其次是整份的旧目录，共享盘上的同一份用得最多。
    full = await other_relay(db_session, "node-3", used=(40, 40))
    await _left(db_session, s.bot, full)
    shared = await other_relay(db_session, "node-4", used=(60, 60))
    seen = {"source": "node", "stage": "found", "error_code": stale_copies.SHARED}
    await _left(db_session, s.bot, shared, **seen)
    # 平台存的记忆太旧：只有共享盘上的那一份能换，那里的记忆是最新的。
    await _remember(db_session, s, days=3)
    await db_session.commit()
    bot = await db_session.get(Bot, s.bot.id)
    assert bot is not None

    async def order() -> list[uuid.UUID]:
        plan = await failover._plan(db_session, bot, s.node, now)
        return [c.relay_id for c in plan if c.relay_id is not None]

    assert await order() == [shared.id]
    s.bot.memory_snapshot_at = s.node.heartbeat_at
    await db_session.commit()
    assert await order() == [shared.id, full.id, s.spare.id]
    assert await _gone(db_engine) == 1
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(shared.id)


async def test_a_target_that_cannot_be_used_is_skipped_for_the_next_one(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = await _scene(db_session)
    second = await other_relay(db_session, "node-3", used=(50, 50))
    await _left(db_session, s.bot, second)
    await db_session.commit()
    real, refused = auto_switch_act.validate_switch, []

    async def validate(session: AsyncSession, **kw: Any) -> str:
        if kw["target"].id == s.spare.id:
            refused.append(kw["target"].id)
            raise auto_switch_act.SwitchError(422, "目标运行时未注册或不可用")
        return await real(session, **kw)

    monkeypatch.setattr(auto_switch_act, "validate_switch", validate)
    assert await _gone(db_engine) == 1
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(second.id)
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome) == ("node_offline", "failed")
    assert event.target_relay_id == s.spare.id and event.error == "目标运行时未注册或不可用"
    # 半小时内不再试它：第二个也失败了就先等着。
    task.status = "failed"
    db_session.add(
        AutoSwitchEvent(
            bot_id=s.bot.id,
            trigger="node_offline",
            mode="on",
            outcome="skipped",
            kind="relay",
            target_relay_id=second.id,
        )
    )
    await db_session.commit()
    assert await _gone(db_engine) == 0 and len(refused) == 1


async def test_one_employee_failing_does_not_hold_up_the_others(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    (first, second), _, node = await crew(db_session, 2)
    spare = await other_relay(db_session, "node-2")
    for bot in (first, second):
        bot.platform = "feishu"
        await _left(db_session, bot, spare)
        await _waits(db_session, bot, node)
        bot.memory_snapshot_at = datetime.now(UTC)
    node.heartbeat_at = datetime.now(UTC) - _minutes(2)
    await set_mode(db_session, "on")
    real, broken = failover._plan, first.id

    async def plan(session: AsyncSession, bot: Bot, *args: Any) -> list[Any]:
        if bot.id == broken:
            raise RuntimeError("bug")
        return await real(session, bot, *args)

    monkeypatch.setattr(failover, "_plan", plan)
    assert await _gone(db_engine) == 1
    (task,) = await switch_tasks(db_session)
    assert task.bot_id == second.id


# ---- 作业开始执行时 ----


@pytest.fixture
def prepared(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """这里只看作业的复查与记录；搬目录另有用例覆盖，不连节点。返回每次「准备目标目录」收到的
    参数。"""
    calls: list[dict[str, Any]] = []

    async def prepare(*_args: object, **kwargs: Any) -> tuple[str, bool, set[uuid.UUID]]:
        calls.append(kwargs)
        return "deployed_stored", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", prepare)
    return calls


async def _run_job(engine: AsyncEngine, session: AsyncSession) -> Task:
    (task,) = await switch_tasks(session)
    task.status = "claimed"
    await session.commit()
    await RelaySwitchHandler().run(build_ctx(engine, task))
    done = await session.get(Task, task.id, populate_existing=True)
    assert done is not None
    return done


async def test_the_job_uses_the_old_copy_and_what_the_platform_remembers(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict[str, Any]]
) -> None:
    s = await _scene(db_session)
    # 账号还有余量：换的原因是节点断了，不看它。
    await account_quota(db_session, "claude", "a@example.com", used=(1, 1))
    await db_session.commit()
    assert await _gone(db_engine) == 1
    done = await _run_job(db_engine, db_session)
    assert done.status == "succeeded" and done.result["ok"] is True, done.result
    (asked,) = prepared
    assert asked["mode"] == "existing" and asked["allow_stored_memory"] is True
    assert asked["restore"] is not None and asked["presync"] is False
    await db_session.refresh(s.bot)
    assert s.bot.relay_server_id == s.spare.id
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome, event.error) == ("node_offline", "switched", None)
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "bot.switch_relay"))
    assert audit is not None and audit.actor_login == "auto-switch"
    # 换走的那台上没有登记旧目录：那里可能有没推送的改动，不到期清理。
    copies = (await db_session.scalars(select(WorkspaceCopy))).all()
    assert [c.relay_server_id for c in copies if c.relay_server_id == s.relay.id] == []


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ("back", "运行节点恢复了，不用换了"),
        ("copy_gone", "目标上已经没有他的工作目录了"),
        ("target_down", "目标运行时已离线或正在下线"),
        ("mode", "自动换运行时已关闭"),
    ],
)
async def test_the_job_is_dropped_when_things_changed(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    prepared: list[dict[str, Any]],
    change: str,
    said: str,
) -> None:
    from coreman.core.db.models import Setting

    s = await _scene(db_session)
    assert await _gone(db_engine) == 1
    if change == "back":
        s.node.heartbeat_at = datetime.now(UTC)
    elif change == "copy_gone":
        await db_session.delete(await db_session.scalar(select(WorkspaceCopy)))
    elif change == "target_down":
        target = await db_session.get(RuntimeNode, s.spare.runtime_node_id)
        assert target is not None
        target.heartbeat_at = s.node.heartbeat_at
    else:
        setting = await db_session.get(Setting, "auto_switch_mode")
        assert setting is not None
        setting.value = "observe"
    await db_session.commit()
    done = await _run_job(db_engine, db_session)
    assert done.status == "succeeded" and done.result["ok"] is False
    assert done.result["message"] == said and prepared == []
    await db_session.refresh(s.bot)
    assert s.bot.relay_server_id == s.relay.id and s.bot.workspace_state == "ready"
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome, event.error) == ("node_offline", "skipped", said)


# ---- 目标上那份目录是什么样 ----


async def test_what_kind_of_workspace_the_target_has(db_session: AsyncSession) -> None:
    s = await _scene(db_session, copy=False)

    async def find() -> workspace_restore.Place | None:
        return await workspace_restore.find(db_session, s.bot, s.spare)

    assert await find() is None
    copy = await _left(db_session, s.bot, s.spare)
    assert await find() == workspace_restore.Place(live=False, left_at=copy.left_at, full=True)
    # 平台登记的，到期清理没做成不影响。
    copy.stage, copy.attempts, copy.error_code = "slim", 2, "git_unreadable"
    assert await find() == workspace_restore.Place(live=False, left_at=copy.left_at, full=False)
    copy.attempts, copy.error_code = 0, None
    # 管理员确认的、节点自己报上来的：离开的时间说不准。
    copy.source = "manual"
    assert await find() == workspace_restore.Place(live=False, left_at=None, full=False)
    copy.source, copy.stage, copy.left_at = "node", "found", None
    assert await find() == workspace_restore.Place(live=False, left_at=None, full=False)
    # 节点报上来、探测过就是他正在用的那一份；原节点断了之后再探会失败，仍认上一次的。
    copy.error_code, copy.attempts = stale_copies.SHARED, 1
    found = await find()
    assert found is not None and found.live
    # 还没探明是不是同一份的：没探过，或这一次没探成。
    copy.error_code = None
    assert await find() is None
    copy.attempts, copy.next_attempt_at = 0, None
    assert await find() is None
    await db_session.delete(copy)
    await db_session.flush()
    assert await find() is None
    # 两台节点挂着同一块盘。
    await node_links.record(db_session, s.node.id, s.spare.runtime_node_id, True, datetime.now(UTC))
    assert await find() == workspace_restore.Place(live=True)


async def test_an_old_copy_elsewhere_or_of_someone_else_does_not_count(
    db_session: AsyncSession,
) -> None:
    (bot, mate), _, _ = await crew(db_session, 2)
    spare = await other_relay(db_session, "node-2")
    theirs = await _left(db_session, mate, spare, working_dir=bot.working_dir)
    assert await workspace_restore.find(db_session, bot, spare) is None
    await db_session.delete(theirs)
    await db_session.flush()
    moved = await _left(db_session, bot, spare)
    # 他的旧目录不在换过去会用的那个位置。
    moved.working_dir = "/data/skills/elsewhere"
    await db_session.flush()
    assert await workspace_restore.find(db_session, bot, spare) is None
    moved.working_dir = bot.working_dir
    await db_session.flush()
    assert await workspace_restore.find(db_session, bot, spare) is not None
    # 没绑在任何实例上的员工没有「正在用的目录」可比。
    bot.relay_server_id = None
    assert await workspace_restore.find(db_session, bot, spare) is None
