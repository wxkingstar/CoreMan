"""派活时选的模型档位：换算、锁定、1 小时内不换模型、升档、撞单模型限额，和调度员的工具。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from coreman.core.bots import auto_switch_act
from coreman.core.db.models import (
    BackgroundRun,
    Bot,
    ModelCatalog,
    RelayServer,
    RuntimeAccount,
    RuntimeNode,
    Task,
    User,
    UserIdentity,
    UserReached,
    WorkTask,
    WorkTaskRun,
)
from coreman.core.relay import accounts
from coreman.core.work_tasks import agent_tools, execute, service, tier_report, tiers
from coreman.runtime.worker.chat.capacity import CapacityStage
from tests.integration.test_work_task_execution import _run
from tests.integration.test_work_task_progress import BASE, _setup, _subtask
from tests.integration.worker_helpers import build_ctx, seed_bot

HAIKU, SONNET, OPUS = "claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6"
NOW = datetime(2026, 12, 26, 12, tzinfo=UTC)


async def _catalog(session) -> None:
    await session.execute(delete(ModelCatalog))
    for order, (model, tier) in enumerate(((HAIKU, "fast"), (SONNET, "standard"), (OPUS, "deep"))):
        session.add(
            ModelCatalog(
                provider="claude",
                model=model,
                work_tier=tier,
                sort_order=order,
                supports_xhigh=True,
                supports_max=True,
            )
        )
    await session.flush()


async def _ready(session, *, tier: str | None = "standard", model: str = SONNET):
    """一件派给员工、带档位、还没开过轮的任务。"""
    bot, relay, _ = await seed_bot(session)
    await _catalog(session)
    bot.platform, bot.model, bot.effort_level = "feishu", model, None
    alice = User(login_name="alice", display_name="alice", email="alice@example.test")
    session.add(alice)
    await session.flush()
    session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_a"))
    session.add(UserReached(bot_id=bot.id, user_id=alice.id, platform_chat_id="oc_dm"))
    row = await service.create(
        session, alice, title="查退货率", assignee=service.Assignee("bot", bot.id)
    )
    row.tier, row.tier_reason = tier, "口径清楚"
    await session.commit()
    return bot, relay, alice, row


async def _pick(session, bot, relay, row, *, mode="on", now=NOW, turn=10_000):
    return await tiers.choose(
        session, bot=bot, relay=relay, code=row.code, chat_task_id=turn, mode=mode, now=now
    )


async def _ran(session, bot, row, choice, *, turn: int, ended: datetime | None) -> None:
    """按这次的选择跑完了一轮。"""
    tiers.settle(row, choice)
    session.add(
        WorkTaskRun(
            work_task_id=row.id,
            bot_id=bot.id,
            chat_task_id=turn,
            session_key=f"work:{row.code}",
            trigger="dispatch",
            model=choice.model or bot.model,
            tier=choice.tier,
            ended_at=ended,
        )
    )
    await session.flush()


@pytest.mark.parametrize(
    ("tier", "own", "model", "effort"),
    [
        ("fast", "max", HAIKU, "low"),
        ("standard", "max", SONNET, "medium"),
        ("deep", None, OPUS, "high"),
        ("deep", "low", OPUS, "high"),
        ("deep", "xhigh", OPUS, "xhigh"),  # 不会比员工平时想得更浅
    ],
)
async def test_each_tier_becomes_a_model_and_an_effort(db_session, tier, own, model, effort):
    bot, relay, _, row = await _ready(db_session, tier=tier)
    bot.effort_level = own
    choice = await _pick(db_session, bot, relay, row)
    assert (choice.model, choice.effort, choice.note) == (model, effort, None)
    assert choice.lock == tiers.Lock(tier, "claude", model, effort)
    assert (bot.model, bot.effort_level) == (SONNET, own)


async def test_platform_corrections(db_session):
    bot, relay, _, row = await _ready(db_session, tier="fast")
    bot.dev_mode = True
    choice = await _pick(db_session, bot, relay, row)
    assert (choice.model, choice.tier, choice.note) == (SONNET, "standard", tiers.FLOOR)

    bot.dev_mode, bot.model_pinned = False, True
    choice = await _pick(db_session, bot, relay, row)
    assert (choice.model, choice.lock, choice.note) == (None, None, tiers.PINNED)

    # 实例的白名单里没有这一档的模型：模型和思考强度都照员工配置。
    bot.model_pinned, bot.effort_level = False, "high"
    relay.supported_models_mode, relay.supported_models = "restricted", [SONNET]
    choice = await _pick(db_session, bot, relay, row)
    assert (choice.model, choice.effort, choice.note) == (SONNET, "high", tiers.NO_MODEL)

    row.tier = None
    assert await _pick(db_session, bot, relay, row) == tiers.Choice(None, "high")


async def test_a_locked_model_is_kept(db_session):
    bot, relay, _, row = await _ready(db_session, tier="deep")
    first = await _pick(db_session, bot, relay, row)
    await _ran(db_session, bot, row, first, turn=1, ended=NOW - timedelta(days=1))
    # 改目录标记、改员工模型、关掉设置，都不影响做到一半的。
    marked = await db_session.get(ModelCatalog, ("claude", OPUS))
    marked.work_tier, bot.model = None, HAIKU
    await db_session.flush()
    for mode in tiers.MODES:
        choice = await _pick(db_session, bot, relay, row, mode=mode)
        assert (choice.model, choice.effort, choice.note) == (OPUS, "high", tiers.KEPT)


async def test_observe_records_and_turning_it_on_later_leaves_started_tasks_alone(db_session):
    bot, relay, _, row = await _ready(db_session, tier="deep")
    choice = await _pick(db_session, bot, relay, row, mode="observe")
    assert (choice.model, choice.effort, choice.lock) == (None, None, None)
    assert (choice.planned_model, choice.planned_effort) == (OPUS, "high")
    assert choice.note == tiers.OBSERVED
    await _ran(db_session, bot, row, choice, turn=1, ended=NOW - timedelta(days=1))

    later = await _pick(db_session, bot, relay, row, mode="on")
    assert (later.model, later.planned_model) == (None, OPUS)
    off = await _pick(db_session, bot, relay, row, mode="off")
    assert (off.model, off.tier, off.planned_model) == (None, None, None)


async def test_raising_waits_for_the_cache_but_effort_goes_up_at_once(db_session):
    bot, relay, _, row = await _ready(db_session)
    first = await _pick(db_session, bot, relay, row)
    await _ran(db_session, bot, row, first, turn=1, ended=NOW - timedelta(minutes=59))
    assert tiers.raise_to(row, "deep")[0]

    warm = await _pick(db_session, bot, relay, row)
    assert (warm.model, warm.effort, warm.note) == (SONNET, "high", tiers.CACHE_WARM)
    assert warm.lock.tier == "standard" and warm.planned_model == OPUS

    cold = await _pick(db_session, bot, relay, row, now=NOW + timedelta(minutes=2))
    assert (cold.model, cold.effort, cold.note) == (OPUS, "high", None)
    # 有一轮还没有结束时间：说不清，按缓存还在算。
    await _ran(db_session, bot, row, warm, turn=2, ended=None)
    still = await _pick(db_session, bot, relay, row, now=NOW + timedelta(days=1))
    assert still.model == SONNET


async def test_a_live_background_process_keeps_its_model(db_session):
    bot, relay, alice, row = await _ready(db_session)
    first = await _pick(db_session, bot, relay, row)
    await _ran(db_session, bot, row, first, turn=1, ended=NOW - timedelta(hours=3))
    tiers.raise_to(row, "deep")
    db_session.add(
        BackgroundRun(
            bot_id=bot.id,
            session_key=f"work:{row.code}",
            relay_session_id=bot.id,
            origin_task_id=1,
            owner_platform_user_id="ou_a",
            owner_user_id=alice.id,
            platform="feishu",
            chat_id="oc_dm",
            chat_type="single",
            deadline=NOW + timedelta(hours=1),
        )
    )
    await db_session.flush()
    choice = await _pick(db_session, bot, relay, row)
    assert (choice.model, choice.effort, choice.note) == (SONNET, "medium", tiers.CACHE_WARM)


async def test_forced_changes_do_not_wait(db_session):
    bot, relay, _, row = await _ready(db_session, tier="deep")
    first = await _pick(db_session, bot, relay, row)
    await _ran(db_session, bot, row, first, turn=1, ended=NOW)

    opus = await db_session.get(ModelCatalog, ("claude", OPUS))
    opus.retired = True
    await db_session.flush()
    gone = await _pick(db_session, bot, relay, row)
    assert (gone.model, gone.note) == (SONNET, tiers.MODEL_GONE)

    db_session.add(ModelCatalog(provider="codex", model="codex/demo", work_tier="deep"))
    relay.model_provider, bot.model = "codex", "codex/other"
    await db_session.flush()
    moved = await _pick(db_session, bot, relay, row)
    assert (moved.model, moved.note) == ("codex/demo", tiers.BACKEND_CHANGED)
    assert moved.lock.provider == "codex"


async def test_the_previous_employees_lock_does_not_count(db_session):
    bot, relay, _, row = await _ready(db_session, tier="deep")
    await _ran(db_session, bot, row, await _pick(db_session, bot, relay, row), turn=1, ended=NOW)
    other = Bot(
        bot_key="other",
        platform="feishu",
        name="接手的",
        created_by=bot.created_by,
        relay_server_id=relay.id,
        model=HAIKU,
        working_dir="/data/other",
        system_prompt="",
        merged_system_prompt="",
        credentials_enc=bot.credentials_enc,
        env_vars_enc=bot.env_vars_enc,
    )
    db_session.add(other)
    await db_session.flush()
    row.assignee_bot_id = other.id
    seen = await _pick(db_session, other, relay, row, mode="observe")
    assert seen.model is None and seen.lock is None
    await _ran(db_session, other, row, seen, turn=2, ended=NOW)
    assert row.run_model is None
    assert (await _pick(db_session, other, relay, row, mode="observe")).model is None


async def test_the_turn_is_sent_with_the_tier_and_recorded(db_engine, db_session, monkeypatch):
    bot, _, _, row = await _ready(db_session, tier="deep")

    async def on(_store) -> str:
        return "on"

    monkeypatch.setattr(tiers, "mode", on)
    await execute.start(db_session, row, bot=bot, trigger="chat", triggered_by={"name": "alice"})
    await db_session.commit()
    _, request = await _run(db_engine, db_session, monkeypatch, f"{row.code} 完成：4.2%")
    assert (request["model"], request["effort"]) == (OPUS, "high")
    row = await db_session.get(WorkTask, row.id, populate_existing=True)
    assert (row.run_tier, row.run_provider, row.run_model, row.run_effort) == (
        "deep",
        "claude",
        OPUS,
        "high",
    )
    run = await db_session.scalar(select(WorkTaskRun).where(WorkTaskRun.work_task_id == row.id))
    assert (run.model, run.effort, run.tier, run.model_note) == (OPUS, "high", "deep", None)

    found = await tier_report.report(db_session, datetime.now(UTC), 1)
    deep = next(t for t in found["tiers"] if t["tier"] == "deep")
    assert (deep["tasks"], deep["runs"]) == (1, 1)
    assert found["tasks"][0]["models"] == f"{OPUS} high"
    assert found["tasks"][0]["reason"] == "口径清楚"


async def test_observing_changes_nothing_in_the_request(db_engine, db_session, monkeypatch):
    """没改过设置就是只记录。"""
    bot, _, _, row = await _ready(db_session, tier="deep")
    await execute.start(db_session, row, bot=bot, trigger="chat", triggered_by={"name": "alice"})
    await db_session.commit()
    _, request = await _run(db_engine, db_session, monkeypatch, f"{row.code} 完成：4.2%")
    assert request["model"] == SONNET and "effort" not in request
    run = await db_session.scalar(select(WorkTaskRun).where(WorkTaskRun.work_task_id == row.id))
    assert (run.model, run.planned_model, run.model_note) == (SONNET, OPUS, tiers.OBSERVED)


@pytest.mark.parametrize("spent", [False, True])
async def test_a_single_model_limit_does_not_move_the_employee(
    db_engine, db_session, monkeypatch, spent
):
    bot, relay, _, row = await _ready(db_session, tier="deep")
    tiers.settle(row, await _pick(db_session, bot, relay, row))
    turn = Task(bot_id=bot.id, kind="chat", session_key=f"work:{row.code}", payload={})
    db_session.add(turn)
    now = datetime.now(UTC)
    row.status = "waiting"
    row.waiting_on = {
        "kind": "retry",
        "reason": "quota",
        "resume_at": (now + timedelta(hours=5)).isoformat(),
    }
    if spent:
        node = await db_session.get(RuntimeNode, relay.runtime_node_id)
        account = accounts.seat_ref(node, relay.model_provider, None).account
        if account:
            db_session.add(
                RuntimeAccount(
                    provider="claude", account=account, exhausted_until=now + timedelta(hours=5)
                )
            )
        else:

            async def used_up(*_args) -> bool:
                return True

            monkeypatch.setattr(auto_switch_act, "account_spent", used_up)
    await db_session.commit()
    asked: list[str] = []

    async def switch(*_args, **kwargs):
        asked.append(kwargs["trigger"])
        return auto_switch_act.Act("off")

    monkeypatch.setattr(auto_switch_act, "ensure_within", switch)
    pre = SimpleNamespace(
        intake=SimpleNamespace(session_key=f"work:{row.code}", bot=bot),
        request=SimpleNamespace(model=OPUS, sandbox=False),
        relay=relay,
    )
    ctx = build_ctx(db_engine, turn)
    await CapacityStage._work_after_limit(_Stage(), ctx, pre, SimpleNamespace(runtime_seat_id=None))
    row = await db_session.get(WorkTask, row.id, populate_existing=True)
    if spent:
        assert asked == ["limit_hit"] and row.run_model == OPUS
        return
    assert asked == [] and row.run_model == SONNET
    assert datetime.fromisoformat(row.waiting_on["resume_at"]) <= datetime.now(UTC)
    assert SONNET in row.waiting_on["human_text"]
    # 之后不会又换回去。
    db_session.add(
        WorkTaskRun(
            work_task_id=row.id,
            bot_id=bot.id,
            chat_task_id=1,
            session_key="work",
            trigger="dispatch",
            model=OPUS,
            ended_at=NOW - timedelta(days=1),
        )
    )
    await db_session.flush()
    relay = await db_session.get(RelayServer, relay.id)
    assert (await _pick(db_session, bot, relay, row)).model == SONNET


class _Stage(CapacityStage):
    def __init__(self) -> None:
        pass


# ---- 调度员的工具 ----


async def _call(session, root, lead, name, args, *, tiered=True):
    made = await agent_tools.invoke(
        session, root, lead, name, args, chat_task_id=1, base_url=BASE, tiered=tiered
    )
    await session.commit()
    return made


async def test_create_task_takes_a_tier(db_session):
    lead, helper, _, root = await _setup(db_session)
    picked = {**_subtask(helper, "查退货"), "tier": "fast", "tier_reason": "只查数"}
    made = await _call(db_session, root, lead, "create_task", picked)
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert (child.tier, child.tier_reason) == ("fast", "只查数")

    # 没写理由的退回来补；不写档位的照旧派；不该有这个参数的忽略。
    refused = await _call(
        db_session, root, lead, "create_task", {**_subtask(helper, "查库存"), "tier": "deep"}
    )
    assert "code" not in refused
    for args, tiered in ((_subtask(helper, "查订单"), True), ({**picked, "title": "查价"}, False)):
        made = await _call(db_session, root, lead, "create_task", args, tiered=tiered)
        child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
        assert child.tier is None


async def test_restart_task_only_raises(db_session):
    lead, helper, _, root = await _setup(db_session)
    made = await _call(
        db_session,
        root,
        lead,
        "create_task",
        {**_subtask(helper, "改导出"), "tier": "standard", "tier_reason": "边界清楚"},
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    # 正在排的一轮不动，只记下升档。
    raised = await _call(
        db_session, root, lead, "restart_task", {"code": child.code, "tier": "deep"}
    )
    assert raised["ok"] and "深度" in raised["tier"]
    await db_session.refresh(child)
    assert child.tier == "deep"
    lower = await _call(
        db_session,
        root,
        lead,
        "restart_task",
        {"code": child.code, "tier": "fast", "note": "按钮改成蓝色"},
    )
    assert lower["ok"] and "只能往上升" in lower["tier"]
    await db_session.refresh(child)
    assert child.tier == "deep" and "按钮改成蓝色" in child.brief


def test_the_tier_is_listed_only_for_the_lead():
    def fields(name: str, **kwargs) -> set[str]:
        listed = agent_tools.definitions(**kwargs)
        return set(next(t for t in listed if t["name"] == name)["inputSchema"]["properties"])

    assert {"tier", "tier_reason"} <= fields("create_task", tiered=True)
    assert "tier" in fields("restart_task", tiered=True)
    assert not {"tier", "tier_reason"} & fields("create_task")
    assert "tier" not in fields("restart_task")


async def test_external_model_is_not_swapped_for_a_subscription_model(db_session):
    bot, relay, _, row = await _ready(db_session)
    bot.model = "opencode/ext/gw/m1"
    await db_session.commit()
    choice = await _pick(db_session, bot, relay, row)
    assert (choice.model, choice.lock, choice.note) == (None, None, tiers.EXTERNAL)
