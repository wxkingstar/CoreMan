"""调度员替人切换运行时：认员工、说明为什么不能切、点确认那一刻重新核对、没切成时卡上写原因。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.evacuate import REAPED
from coreman.core.bus import tasks
from coreman.core.db.models import (
    AutoSwitchEvent,
    Bot,
    BotMember,
    InteractionState,
    ModelCatalog,
    RelayServer,
    RuntimeNode,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.relay.models import default_model, effective_models, load_catalog
from coreman.core.work_tasks import runtime_switch, tools
from coreman.runtime.scheduler import reaper
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.integration.assistant_helpers import into_assistant
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.evacuate_helpers import switch_tasks
from tests.integration.test_dispatcher_runtime_switch import (  # noqa: F401
    _cap,
    _cards,
    _click,
    _flat,
    _person,
    _setup,
    prepared,
)
from tests.integration.worker_helpers import build_ctx

TARGET = "node-2 / claude"


async def _propose(
    session: AsyncSession, env: SimpleNamespace, bots: list[str], target: str = TARGET
) -> dict[str, Any]:
    result = await tools.invoke(
        session,
        _cap(env, env.ops),
        env.lead,
        "propose_runtime_switch",
        {"bots": bots, "target": target},
    )
    await session.commit()
    return result


async def _card_out(session: AsyncSession, env: SimpleNamespace) -> InteractionState:
    """给这些员工都出了确认卡，还没点。"""
    result = await _propose(session, env, [b.bot_key for b in env.bots])
    assert result.get("status") == "pending_confirmation", result
    state = await session.scalar(select(InteractionState))
    assert state is not None
    return state


async def _confirm(session: AsyncSession, env: SimpleNamespace, state: InteractionState) -> str:
    picked = {"bots": [str(b.id) for b in env.bots]}
    return await _click(session, env, state.id, user="ops", verb="confirm", selected=picked)


async def _rows(session: AsyncSession, state: InteractionState) -> list[dict[str, Any]]:
    await session.refresh(state)
    return state.state["rows"]


# ---- 认员工 ------------------------------------------------------------------------------


async def test_the_overview_can_be_narrowed_by_name_or_key(db_session: AsyncSession) -> None:
    env = await _setup(db_session, 2)

    async def listed(query: str) -> list[str]:
        found = await tools.invoke(
            db_session, _cap(env, env.ops), env.lead, "runtime_overview", {"query": query}
        )
        return [e["key"] for e in found["employees"]]

    first, second = env.bots
    assert await listed("演示00") == [first.bot_key]
    # 标识也认，不分大小写。
    assert await listed("DEMO_BOT_01") == [second.bot_key]
    assert await listed("没有这个人") == []


async def test_a_shared_name_is_not_guessed(db_session: AsyncSession) -> None:
    """两位员工同名：不挑一位来切，让人说清是哪位；用标识说清了就按标识认。"""
    env = await _setup(db_session, 2)
    first, second = env.bots
    second.name = first.name
    await db_session.commit()

    result = await _propose(db_session, env, [first.name])
    assert result.get("error") == "invalid_arguments" and result["stop"] is False
    assert first.name in result["message"] and "标识" in result["message"]
    assert await db_session.scalar(select(InteractionState.id)) is None

    # 同一位说了两遍（大小写不同、用 id），只列一次。
    result = await _propose(
        db_session, env, [second.bot_key, second.bot_key.upper(), str(second.id)]
    )
    assert result.get("status") == "pending_confirmation"
    state = await db_session.scalar(select(InteractionState))
    assert state is not None
    assert [r["bot_id"] for r in state.state["rows"]] == [str(second.id)]


# ---- 不能切的原因 ------------------------------------------------------------------------


async def _codex(session: AsyncSession, env: SimpleNamespace, **values: Any) -> RelayServer:
    """node-1 上的 Codex 实例。"""
    return await other_relay(session, "node-1", "codex", node=env.node, **values)


async def _is_assistant(session: AsyncSession, env: SimpleNamespace) -> str:
    owner = await _person(session, "carol")
    env.bots[0].platform = "feishu"
    await into_assistant(session, env.bots[0], owner)
    return TARGET


async def _already_on_that_ai(session: AsyncSession, env: SimpleNamespace) -> str:
    return "claude"


async def _already_on_that_runtime(session: AsyncSession, env: SimpleNamespace) -> str:
    return str(env.relay.id)


async def _disabled(session: AsyncSession, env: SimpleNamespace) -> str:
    env.bots[0].enabled = False
    return TARGET


async def _pinned(session: AsyncSession, env: SimpleNamespace) -> str:
    await _codex(session, env)
    env.bots[0].model_pinned = True
    return "codex"


async def _used_up(session: AsyncSession, env: SimpleNamespace) -> str:
    # 要的那种 AI 只有一个账号，已经用完；别的 AI 有余量也不能拿来充数。
    await _codex(session, env, used=(100, 20))
    return "codex"


async def _cannot_run_as_before(session: AsyncSession, env: SimpleNamespace) -> str:
    """有得去，但换过去用不了：换前的模型不支持他现在的思考档位。"""
    bot = env.bots[0]
    session.add(ModelCatalog(provider="claude", model="claude-demo-small", supports_xhigh=False))
    codex = await _codex(session, env)
    await _switched_by_platform(session, bot, codex, "claude-demo-small")
    bot.effort_level = "xhigh"
    return "claude"


@pytest.mark.parametrize(
    ("situation", "reason"),
    [
        (_is_assistant, runtime_switch.ASSISTANT),
        (_already_on_that_ai, "已经在 node-1 / claude 上"),
        (_already_on_that_runtime, "已经在 node-1 / claude 上"),
        (_disabled, runtime_switch.NOT_READY),
        (_pinned, runtime_switch.PINNED),
        (_used_up, runtime_switch.NO_TARGET),
        (_cannot_run_as_before, "该模型不支持 xhigh"),
    ],
    ids=["assistant", "same_ai", "same_runtime", "disabled", "pinned", "used_up", "unfit"],
)
async def test_each_reason_an_employee_cannot_switch_is_told(
    db_session: AsyncSession,
    situation: Callable[[AsyncSession, SimpleNamespace], Awaitable[str]],
    reason: str,
) -> None:
    env = await _setup(db_session, 1)
    target = await situation(db_session, env)
    await db_session.commit()
    result = await _propose(db_session, env, [env.bots[0].bot_key], target)
    assert result.get("error") == "nothing_to_switch", result
    assert result["employees"] == [{"name": env.bots[0].name, "cannot_switch": reason}]
    # 一位都切不了：不发一张点了也没用的卡。
    assert await db_session.scalar(select(InteractionState.id)) is None
    assert await _cards(db_session, "send") == []


async def test_the_card_lists_who_cannot_switch_apart(db_session: AsyncSession) -> None:
    env = await _setup(db_session, 2)
    env.bots[1].enabled = False
    await db_session.commit()
    await _card_out(db_session, env)
    (card,) = await _cards(db_session, "send")
    assert f"{env.bots[1].name}：{runtime_switch.NOT_READY}" in _flat(card)
    form = next(e for e in card["body"]["elements"] if e["tag"] == "form")
    options = next(e for e in form["elements"] if e["tag"] == "multi_select_static")["options"]
    assert [o["value"] for o in options] == [str(env.bots[0].id)]


# ---- 换回去用哪个模型 --------------------------------------------------------------------


async def _switched_by_platform(
    session: AsyncSession, bot: Bot, to: RelayServer, before: str, *, lossy: bool = True
) -> None:
    """平台自动把他换到了 `to`，换前用的是 `before`。"""
    after = default_model(to.model_provider, await load_catalog(session))
    assert after is not None
    session.add(
        AutoSwitchEvent(
            bot_id=bot.id,
            trigger="limit_hit",
            mode="on",
            from_relay_id=bot.relay_server_id,
            tier=4 if lossy else 3,
            kind="relay",
            target_relay_id=to.id,
            outcome="switched",
            lossy=lossy,
            detail={"model": [before, after]},
        )
    )
    bot.relay_server_id, bot.model = to.id, after
    await session.flush()


@pytest.mark.parametrize("since", ["untouched", "moved_by_hand", "same_ai", "model_gone"])
async def test_the_old_model_comes_back_only_when_that_switch_still_stands(
    db_session: AsyncSession, since: str
) -> None:
    """只有「平台换了他的 AI 种类、之后没人动过、目标还提供」时才换回原来的模型。"""
    env = await _setup(db_session, 1)
    bot = env.bots[0]
    catalog = await load_catalog(db_session)
    default = default_model("claude", catalog)
    old = next(m for m in effective_models(env.target, catalog) if m != default)
    codex = await _codex(db_session, env)
    if since == "same_ai":
        # 只是换了台机器，没换 AI：现在的模型目标也有，不动它。
        third = await other_relay(db_session, "node-3")
        await _switched_by_platform(db_session, bot, third, old, lossy=False)
    else:
        await _switched_by_platform(db_session, bot, codex, old)
    if since == "moved_by_hand":
        # 管理员之后又把他换到了另一台的 Codex 上：旧记录说的不是现在。
        elsewhere = await other_relay(db_session, "node-3", "codex")
        bot.relay_server_id = elsewhere.id
    if since == "model_gone":
        env.target.supported_models_mode = "restricted"
        env.target.supported_models = [default]
    await db_session.commit()

    result = await _propose(db_session, env, [bot.bot_key])
    assert result.get("status") == "pending_confirmation", result
    (row,) = (await db_session.scalar(select(InteractionState))).state["rows"]
    expected = (old, old) if since == "untouched" else (None, default)
    assert (row["model"], row["model_to"]) == expected


async def test_only_his_latest_successful_move_decides_the_model(db_session: AsyncSession) -> None:
    """更早的切换、之后没换成的、只换了账号的，都不影响换回哪个模型。"""
    env = await _setup(db_session, 1)
    bot = env.bots[0]
    catalog = await load_catalog(db_session)
    older, old = [
        m for m in effective_models(env.target, catalog) if m != default_model("claude", catalog)
    ][:2]
    codex = await _codex(db_session, env)
    now = datetime.now(UTC)

    def moved(hours_ago: int, before: str, **values: Any) -> AutoSwitchEvent:
        fields = {
            "tier": 4,
            "kind": "relay",
            "target_relay_id": codex.id,
            "outcome": "switched",
            "lossy": True,
            **values,
        }
        return AutoSwitchEvent(
            bot_id=bot.id,
            trigger="limit_hit",
            mode="on",
            from_relay_id=env.relay.id,
            detail={"model": [before, "codex-demo"]},
            created_at=now - timedelta(hours=hours_ago),
            **fields,
        )

    db_session.add_all(
        [
            moved(9, older),
            moved(6, old),
            moved(3, older, outcome="failed", target_relay_id=env.target.id),
            moved(1, older, kind="seat", tier=1, lossy=False),
        ]
    )
    bot.relay_server_id, bot.model = codex.id, default_model("codex", catalog)
    await db_session.commit()
    state = await _card_out(db_session, env)
    assert [r["model_to"] for r in state.state["rows"]] == [old]


async def _back_from_codex(
    session: AsyncSession, env: SimpleNamespace
) -> tuple[InteractionState, str]:
    """被平台换到 Codex 上的员工，出了换回来的确认卡；返回卡和他换前的模型。"""
    catalog = await load_catalog(session)
    default = default_model("claude", catalog)
    old = next(m for m in effective_models(env.target, catalog) if m != default)
    await _switched_by_platform(session, env.bots[0], await _codex(session, env), old)
    await session.commit()
    return await _card_out(session, env), old


async def test_the_model_on_the_card_is_the_one_he_ends_up_with(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    prepared: list[dict],  # noqa: F811
) -> None:
    env = await _setup(db_session, 1)
    state, old = await _back_from_codex(db_session, env)
    await _confirm(db_session, env, state)
    (job,) = await switch_tasks(db_session)
    job.status = "claimed"
    await db_session.commit()
    await RelaySwitchHandler().run(build_ctx(db_engine, job))
    await db_session.refresh(env.bots[0])
    assert (env.bots[0].relay_server_id, env.bots[0].model) == (env.target.id, old)


async def test_a_model_withdrawn_before_the_click_is_not_queued(db_session: AsyncSession) -> None:
    """卡上写的模型目标不再提供了：说明原因，不悄悄换成别的模型。"""
    env = await _setup(db_session, 1)
    state, old = await _back_from_codex(db_session, env)
    default = default_model("claude", await load_catalog(db_session))
    env.target.supported_models_mode = "restricted"
    env.target.supported_models = [default]
    await db_session.commit()
    await _confirm(db_session, env, state)
    (row,) = await _rows(db_session, state)
    assert row["status"] == "skipped" and row["reason"]
    assert await switch_tasks(db_session) == []


# ---- 点确认那一刻重新核对 ----------------------------------------------------------------


async def _queued_from_the_console(session: AsyncSession, env: SimpleNamespace) -> None:
    await tasks.enqueue(
        session,
        tasks.NewTask(bot_id=env.bots[0].id, kind="relay_switch", payload={"origin": "admin"}),
    )


async def _target_switched_off(session: AsyncSession, env: SimpleNamespace) -> None:
    await session.execute(
        update(RelayServer).where(RelayServer.id == env.target.id).values(is_active=False)
    )


async def _lost_his_rights(session: AsyncSession, env: SimpleNamespace) -> None:
    await session.execute(update(User).where(User.id == env.ops.id).values(role="member"))


async def _moved_by_hand(session: AsyncSession, env: SimpleNamespace) -> None:
    await session.execute(
        update(Bot).where(Bot.id == env.bots[0].id).values(relay_server_id=env.third.id)
    )


async def _stopped(session: AsyncSession, env: SimpleNamespace) -> None:
    await session.execute(update(Bot).where(Bot.id == env.bots[0].id).values(enabled=False))


@pytest.mark.parametrize(
    ("meanwhile", "reason"),
    [
        (_queued_from_the_console, runtime_switch.IN_FLIGHT),
        (_target_switched_off, "目标运行时未注册或不可用"),
        (_lost_his_rights, "没有权限执行该操作"),
        (_moved_by_hand, runtime_switch.MOVED),
        (_stopped, runtime_switch.MOVED),
    ],
    ids=["queued", "target_off", "no_rights", "moved", "stopped"],
)
async def test_what_changed_before_the_click_is_checked_again(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    meanwhile: Callable[[AsyncSession, SimpleNamespace], Awaitable[None]],
    reason: str,
) -> None:
    """发卡到点确认之间情况变了：不排注定不成的切换，卡上写明原因。"""
    env = await _setup(db_session, 1)
    env.third = await other_relay(db_session, "node-3")
    await db_session.commit()
    state = await _card_out(db_session, env)
    async with make_session_factory(db_engine)() as other:
        await meanwhile(other, env)
        await other.commit()

    # 点卡的是另一个进程：读到的是此刻的人、员工和实例。
    async with make_session_factory(db_engine)() as click:
        assert await _confirm(click, env, state) == "runtime_switch_queued"
    (row,) = await _rows(db_session, state)
    assert (row["status"], row.get("reason")) == ("skipped", reason)
    assert not [t for t in await switch_tasks(db_session) if t.payload["origin"] == "dispatcher"]
    (card,) = await _cards(db_session, "card_update")
    assert "【没有切】" in _flat(card) and f"（{reason}）" in _flat(card)


async def test_one_that_cannot_switch_does_not_hold_up_the_rest(db_session: AsyncSession) -> None:
    env = await _setup(db_session, 2)
    state = await _card_out(db_session, env)
    await _queued_from_the_console(db_session, env)
    await db_session.commit()
    await _confirm(db_session, env, state)
    assert [r["status"] for r in await _rows(db_session, state)] == ["skipped", "queued"]
    queued = [t for t in await switch_tasks(db_session) if t.payload["origin"] == "dispatcher"]
    assert [t.bot_id for t in queued] == [env.bots[1].id]
    (card,) = await _cards(db_session, "card_update")
    assert "已完成 1/2" in _flat(card)


async def test_someone_running_only_these_employees_can_confirm(db_session: AsyncSession) -> None:
    """不是平台管理员、只是这几位员工的管理员：按每位员工各自核对，少了一位的不耽误另一位。"""
    env = await _setup(db_session, 2)
    bob = await _person(db_session, "bob")
    db_session.add_all([BotMember(bot_id=b.id, user_id=bob.id) for b in env.bots])
    await db_session.commit()
    result = await tools.invoke(
        db_session,
        _cap(env, bob),
        env.lead,
        "propose_runtime_switch",
        {"bots": [b.bot_key for b in env.bots], "target": TARGET},
    )
    await db_session.commit()
    assert result.get("status") == "pending_confirmation", result
    state = await db_session.scalar(select(InteractionState))
    assert state is not None
    await db_session.execute(delete(BotMember).where(BotMember.bot_id == env.bots[0].id))
    await db_session.commit()

    picked = {"bots": [str(b.id) for b in env.bots]}
    await _click(db_session, env, state.id, user="bob", verb="confirm", selected=picked)
    first, second = await _rows(db_session, state)
    assert (first["status"], first["reason"]) == ("skipped", "没有权限执行该操作")
    assert second["status"] == "queued"
    assert [t.bot_id for t in await switch_tasks(db_session)] == [env.bots[1].id]


@pytest.mark.parametrize(
    ("meanwhile", "reason"),
    [
        (_queued_from_the_console, runtime_switch.IN_FLIGHT),
        (_moved_by_hand, runtime_switch.MOVED),
    ],
    ids=["queued", "moved"],
)
async def test_the_click_waits_for_a_switch_being_made_elsewhere(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    meanwhile: Callable[[AsyncSession, SimpleNamespace], Awaitable[None]],
    reason: str,
) -> None:
    """管理台正在切同一位员工、还没提交时点了确认：等它做完再看，不会给他排上第二个切换。"""
    env = await _setup(db_session, 1)
    env.third = await other_relay(db_session, "node-3")
    await db_session.commit()
    state = await _card_out(db_session, env)
    factory = make_session_factory(db_engine)
    async with factory() as console, factory() as click, factory() as watch:
        await console.get(Bot, env.bots[0].id, with_for_update=True)
        await meanwhile(console, env)
        pid = await click.scalar(text("SELECT pg_backend_pid()"))
        clicking = asyncio.create_task(_confirm(click, env, state))
        try:
            async with asyncio.timeout(10):
                while not await watch.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": pid}):
                    assert not clicking.done(), "没等管理台那边做完就排上了"
            await console.commit()
            assert await asyncio.wait_for(clicking, 10) == "runtime_switch_queued"
        finally:
            clicking.cancel()
            await asyncio.gather(clicking, return_exceptions=True)
    (row,) = await _rows(db_session, state)
    assert (row["status"], row.get("reason")) == ("skipped", reason)
    assert not [t for t in await switch_tasks(db_session) if t.payload["origin"] == "dispatcher"]


# ---- 作业没切成 --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ending", "label", "reason"),
    [
        ("refused", "失败", "目标运行时未注册或不可用"),
        ("not_needed", "没有切", "员工已不在原来的运行时上"),
        ("target_offline", "没有切", "目标运行时已离线或正在下线"),
        ("lost", "失败", REAPED),
    ],
    ids=["refused", "not_needed", "target_offline", "lost"],
)
async def test_a_job_that_did_not_switch_says_why_on_the_card(
    db_engine: AsyncEngine, db_session: AsyncSession, ending: str, label: str, reason: str
) -> None:
    """排上之后没切成：聊天里没有别的回执，卡上那一行要从「已排队」改成结果和原因。"""
    env = await _setup(db_session, 1)
    third = await other_relay(db_session, "node-3")
    state = await _card_out(db_session, env)
    await _confirm(db_session, env, state)
    (job,) = await switch_tasks(db_session)
    stays = env.relay.id
    job.status = "claimed"
    if ending == "refused":
        env.target.is_active = False
    elif ending == "not_needed":
        env.bots[0].relay_server_id = stays = third.id
    elif ending == "target_offline":
        node = await db_session.get(RuntimeNode, env.target.runtime_node_id)
        assert node is not None
        node.heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
    else:
        job.heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
    await db_session.commit()
    if ending == "lost":
        # 做切换的进程没了：由看护收尾。
        assert await reaper.reap_lost_tasks(db_session, datetime.now(UTC)) == 1
        await db_session.commit()
    else:
        await RelaySwitchHandler().run(build_ctx(db_engine, job))

    (row,) = await _rows(db_session, state)
    assert row.get("reason") == reason
    card = (await _cards(db_session, "card_update"))[-1]
    line = card["body"]["elements"][0]["text"]["content"]
    assert line.startswith(f"【{label}】{env.bots[0].name}：") and line.endswith(f"（{reason}）")
    assert "已完成 1/1" in _flat(card)
    await db_session.refresh(env.bots[0])
    assert env.bots[0].relay_server_id == stays


async def test_every_job_that_ends_updates_the_card(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """两位都没切成、结果相同：各更新一次卡片，最后一张上两位都有结果。"""
    env = await _setup(db_session, 2)
    state = await _card_out(db_session, env)
    await _confirm(db_session, env, state)
    jobs = await switch_tasks(db_session)
    env.target.is_active = False
    for job in jobs:
        job.status = "claimed"
    await db_session.commit()
    done = []
    for job in jobs:
        await RelaySwitchHandler().run(build_ctx(db_engine, job))
        done.append(_flat((await _cards(db_session, "card_update"))[-1]))
    assert "已完成 1/2" in done[0] and "已完成 2/2" in done[1]
    assert all(f"【失败】{b.name}：" in done[1] for b in env.bots)
