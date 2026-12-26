"""换运行时途中的小差错不拖累切换本身：算用量出错、一位员工换不走、回写卡片失败；
以及不是额度原因换的，不跟使用者说「额度原因」。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch, auto_switch_act, switch_relay, switch_weight
from coreman.core.bots.auto_switch_act import NOT_MOVED, STAYS, Act
from coreman.core.chat import sessions
from coreman.core.db.models import Bot, ChatSession, InteractionState, Task
from coreman.core.relay import accounts, seat_probe
from coreman.core.relay.agent_client import AgentError
from coreman.core.work_tasks import runtime_switch, tools
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.integration import test_auto_switch_act as exhausted
from tests.integration import test_dispatcher_runtime_switch as dispatching
from tests.integration import test_seat_pause as pausing
from tests.integration.auto_switch_helpers import SeatAgent, account_quota, other_relay, seat
from tests.integration.evacuate_helpers import events, switch_tasks
from tests.integration.worker_helpers import build_ctx

S1 = pausing.S1


@pytest.fixture(autouse=True)
def no_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    """搬文件、搬记忆另有用例覆盖，这里不连节点。"""

    async def not_configured(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)


async def test_switch_goes_ahead_when_the_usage_cannot_be_counted(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await exhausted.scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()

    async def broken(session: AsyncSession, *_args: object) -> float:
        # 统计查询在数据库里报错：同一个事务里后面还要接着排作业。
        await session.execute(text("SELECT 1 / 0"))
        raise AssertionError("不会走到这里")

    monkeypatch.setattr(switch_weight, "weight", broken)

    assert await exhausted.act(db_engine, bot) == Act("relay", started=True)

    (task,) = await switch_tasks(db_session)
    assert task.status == "queued"
    assert task.payload["target_relay_server_id"] == str(spare.id)
    # 不知道用了多少：留空，别的员工挑去处时按默认值预留。
    assert task.payload["auto"]["weight"] is None


# ---- 暂停席位时批量换走 ----


async def second(session: AsyncSession, bot: Bot) -> Bot:
    """同一个实例上按名字排在后面的另一位员工。"""
    other = await exhausted.colleague(session, bot, "demo-bot-2")
    bot.name, other.name = "演示00", "演示01"
    await session.commit()
    return other


class FlakyAgent(SeatAgent):
    """第一次换席位时出一个意料之外的错，之后正常。"""

    broken = True

    async def __call__(self, relay: Any, cipher: object, operation: str, payload: Any = None):  # type: ignore[no-untyped-def]
        if operation == "seat-activate" and self.broken:
            self.broken = False
            raise RuntimeError("boom")
        return await super().__call__(relay, cipher, operation, payload)


async def test_one_employee_that_errors_does_not_stop_the_others(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, node, _ = await pausing.scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com", used=(20, 30))
    other = await second(db_session, bot)
    agent = FlakyAgent([seat("default", "a@example.com", active=True), seat(S1, "b@example.com")])
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    monkeypatch.setattr(seat_probe, "call_agent", agent)

    await pausing.move_off(db_engine, relay)

    # 第一位那次出错没留下记录，轮到第二位时把席位换好了。
    (event,) = await events(db_session)
    assert (event.bot_id, event.trigger, event.outcome) == (other.id, "seat_paused", "switched")
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == S1


async def test_lowering_the_mode_halfway_stops_moving_the_rest(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _, _ = await pausing.scene(db_session, monkeypatch)
    await other_relay(db_session, "node-2")
    await second(db_session, bot)
    factory, store, cipher = pausing.deps(db_engine)
    original = auto_switch_act.ensure_capacity

    async def then_turned_off(*args: Any, **kwargs: Any) -> Act:
        act = await original(*args, **kwargs)
        await store.set("auto_switch_mode", "off")
        return act

    monkeypatch.setattr(auto_switch_act, "ensure_capacity", then_turned_off)

    await auto_switch_act.move_off_paused(factory, store, cipher, relay_id=relay.id)

    # 第一位已经排上；关了之后第二位不再动，也不记成「不能切换」。
    assert [task.bot_id for task in await switch_tasks(db_session)] == [bot.id]
    assert await events(db_session) == []


async def test_a_failed_move_is_recorded_as_failed_not_as_nowhere_to_go(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, relay, _, agent = await pausing.scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com", used=(20, 30))
    await db_session.commit()
    agent.fail = AgentError("席位登录已失效")

    await pausing.move_off(db_engine, relay)

    tried, stays = await events(db_session)
    assert (tried.outcome, tried.target_seat_id) == ("failed", S1)
    assert "席位登录已失效" in (tried.error or "")
    assert (stays.trigger, stays.outcome, stays.kind) == ("seat_paused", "failed", None)
    assert stays.error == NOT_MOVED + STAYS


# ---- 换完之后怎么说 ----


@pytest.mark.parametrize(
    ("trigger", "told"),
    [
        (auto_switch.DISPATCHER_TRIGGER, False),
        (auto_switch.SEAT_PAUSED_TRIGGER, False),
        (auto_switch.NODE_OFFLINE_TRIGGER, False),
        ("limit_hit", True),
    ],
)
async def test_only_quota_switches_tell_people_the_model_changed_for_quota(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    trigger: str,
    told: bool,
) -> None:
    bot, _, _, _ = await exhausted.scene(db_session, monkeypatch)
    await other_relay(db_session, "node-2", "codex")
    await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    await exhausted.act(db_engine, bot, trigger="limit_hit")
    (task,) = await switch_tasks(db_session)
    payload = {**task.payload, "auto": {**task.payload["auto"], "trigger": trigger}}

    await auto_switch_act.relay_done(
        db_session,
        bot,
        payload,
        old_model="demo-model-a",
        new_model="demo-model-b",
        error=None,
        now=datetime.now(UTC),
    )
    await db_session.commit()

    (event,) = await events(db_session)
    assert (event.trigger, event.outcome) == (trigger, "switched")
    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    assert row is not None
    assert row.switch_notice == ("demo-model-b" if told else None)


async def test_a_card_that_cannot_be_updated_does_not_undo_the_switch(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    env = await dispatching._setup(db_session, 1)
    args = {"bots": [env.bots[0].bot_key], "target": "node-2 / claude"}
    cap = dispatching._cap(env, env.ops)
    await tools.invoke(db_session, cap, env.lead, "propose_runtime_switch", args)
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))
    assert state is not None and state.state["mode"] == runtime_switch.MODE
    picked = {"bots": [str(env.bots[0].id)]}
    clicked = await dispatching._click(
        db_session, env, state.id, user="ops", verb="confirm", selected=picked
    )
    assert clicked == "runtime_switch_queued"
    # 卡片状态缺了画卡要用的内容：换完之后回写会出错。
    await db_session.refresh(state)
    state.state = {k: v for k, v in state.state.items() if k != "origin_task_id"}
    (job,) = await switch_tasks(db_session)
    job.status = "claimed"
    await db_session.commit()

    await RelaySwitchHandler().run(build_ctx(db_engine, job))

    done = await db_session.get(Task, job.id, populate_existing=True)
    assert done is not None and done.status == "succeeded" and done.result["ok"] is True
    await db_session.refresh(env.bots[0])
    assert env.bots[0].relay_server_id == env.target.id
    assert env.bots[0].workspace_state == "ready"
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome) == ("dispatcher_request", "switched")
    # 卡片停在「已排队」，没有写成半截。
    await db_session.refresh(state)
    assert [row["status"] for row in state.state["rows"]] == ["queued"]
