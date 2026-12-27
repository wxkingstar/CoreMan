"""调度员替人切换运行时：同一句话同时来两遍只出一张卡；几位员工的切换同时有结果，卡上都写上。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import Bot, InteractionState, OutboxItem
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import chat_create, runtime_switch, tools
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.evacuate_helpers import switch_tasks
from tests.integration.test_dispatcher_runtime_switch import _cap, _cards, _flat, _setup
from tests.integration.test_dispatcher_runtime_switch_checks import (
    TARGET,
    _card_out,
    _confirm,
    _propose,
    _rows,
)
from tests.integration.test_work_task_checks_meet_clicks import Step, beside


async def _states(session: AsyncSession) -> int:
    return len(list(await session.scalars(select(InteractionState.id))))


async def test_the_same_request_twice_at_once_makes_one_card(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    env = await _setup(db_session, 2)
    cap, lead_id = _cap(env, env.ops), env.lead.id
    args = {"bots": [b.bot_key for b in env.bots], "target": TARGET}

    async def ask(session: AsyncSession) -> Any:
        lead = await session.get(Bot, lead_id)
        assert lead is not None
        made = await tools.invoke(session, cap, lead, "propose_runtime_switch", args)
        assert isinstance(made, dict) and made["status"] == "pending_confirmation", made
        return made

    second, _ = await beside(db_engine, ask, ask)
    assert [e["name"] for e in second["employees"]] == [b.name for b in env.bots]
    assert len(await _cards(db_session, "send")) == 1 and await _states(db_session) == 1


async def test_two_requests_at_once_do_not_exceed_his_open_cards(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """他只剩一张确认卡的名额，这一轮同时提了两件不同的（各去各的运行时）：只出一张，另一件说明原因。"""
    env = await _setup(db_session, 2)
    await other_relay(db_session, "node-3")
    for number in range(chat_create.MAX_OPEN_PER_USER - 1):
        db_session.add(
            InteractionState(
                bot_id=env.lead.id,
                kind=chat_create.KIND,
                scope_key=f"earlier:{number}",
                state={"user_id": str(env.ops.id)},
                status="open",
                expires_at=utcnow() + timedelta(minutes=20),
            )
        )
    await db_session.commit()
    cap, lead_id = _cap(env, env.ops), env.lead.id

    def asking(key: str, target: str) -> Step:
        async def ask(session: AsyncSession) -> Any:
            lead = await session.get(Bot, lead_id)
            assert lead is not None
            args = {"bots": [key], "target": target}
            return await tools.invoke(session, cap, lead, "propose_runtime_switch", args)

        return ask

    first, second = (b.bot_key for b in env.bots)
    refused, _ = await beside(db_engine, asking(first, TARGET), asking(second, "node-3 / claude"))
    assert refused.get("error") == "too_many_pending"
    assert len(await _cards(db_session, "send")) == 1
    assert await _states(db_session) == chat_create.MAX_OPEN_PER_USER


async def test_another_request_in_the_same_turn_has_its_own_card(db_session: AsyncSession) -> None:
    env = await _setup(db_session, 2)
    for bot in env.bots:
        await _propose(db_session, env, [bot.bot_key])
    first, second = await _cards(db_session, "send")
    assert env.bots[0].name in _flat(first) and env.bots[1].name not in _flat(first)
    assert env.bots[1].name in _flat(second) and await _states(db_session) == 2


async def _queued(session: AsyncSession) -> tuple[SimpleNamespace, InteractionState, list[Step]]:
    """两位员工都点了确认、排上了；返回他们各自「切好了」这一步。"""
    env = await _setup(session, 2)
    state = await _card_out(session, env)
    await _confirm(session, env, state)
    payloads = {t.bot_id: t.payload for t in await switch_tasks(session)}
    return env, state, [_ended(b.id, payloads[b.id], "switched") for b in env.bots]


def _ended(bot_id: Any, payload: dict[str, Any], outcome: str, error: str | None = None) -> Step:
    async def done(session: AsyncSession) -> None:
        bot = await session.get(Bot, bot_id)
        assert bot is not None
        await runtime_switch.job_done(
            session, bot, payload, outcome=outcome, error=error, new_model=None
        )

    return done


async def _results(session: AsyncSession) -> list[str]:
    """作业有结论后更新的那几张卡（点确认时更新的不算）。"""
    found = await session.scalars(
        select(OutboxItem)
        .where(
            OutboxItem.kind == "card_update",
            OutboxItem.dedupe_key.startswith(runtime_switch.CARD_KEY),
        )
        .order_by(OutboxItem.id)
    )
    return [_flat(item.payload["card"]) for item in found]


async def test_two_switches_ending_together_are_both_on_the_card(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    env, state, (first, second) = await _queued(db_session)
    await beside(db_engine, first, second)
    assert [r["status"] for r in await _rows(db_session, state)] == ["switched", "switched"]
    before, after = await _results(db_session)
    assert "已完成 1/2" in before and "已完成 2/2" in after
    assert all(f"【已切换】{b.name}：" in after for b in env.bots)


async def test_the_card_is_updated_once_for_each_result(db_session: AsyncSession) -> None:
    """同一位同样的结论报两遍只更新一次；先当成断了、其实切好了，改成后来的结论。"""
    env, _, (first, second) = await _queued(db_session)
    job = next(t for t in await switch_tasks(db_session) if t.bot_id == env.bots[0].id)
    lost = _ended(env.bots[0].id, job.payload, "failed", "执行切换的进程中断")
    for step in (lost, lost, first, first, second, second):
        await step(db_session)
        await db_session.commit()
    shown = await _results(db_session)
    name = env.bots[0].name
    assert len(shown) == 3
    assert f"【失败】{name}：" in shown[0] and "执行切换的进程中断" in shown[0]
    assert f"【已切换】{name}：" in shown[1] and "已完成 1/2" in shown[1]
    assert "已完成 2/2" in shown[2]


async def test_results_on_two_cards_each_update_their_own(db_session: AsyncSession) -> None:
    """两张卡上排第一的员工都切好了：各改各的卡，不因为位置、结论一样只改一张。"""
    env = await _setup(db_session, 2)
    for bot in env.bots:
        await _propose(db_session, env, [bot.bot_key])
    states = list(await db_session.scalars(select(InteractionState)))
    for number, state in enumerate(states):
        # 点的是哪张卡，结果就改哪张。
        await _confirm(db_session, env, state)
        await db_session.refresh(state)
        state.state = {**state.state, "message_id": f"om_card_{number}"}
    await db_session.commit()
    for job in await switch_tasks(db_session):
        await _ended(job.bot_id, job.payload, "switched")(db_session)
    await db_session.commit()
    shown = await _results(db_session)
    assert len(shown) == 2
    assert all(any(f"【已切换】{b.name}：" in card for card in shown) for b in env.bots)
