"""调度员替人切换运行时：查现状、出确认卡、点确认排作业、作业结论回写卡片。"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import switch_relay
from coreman.core.bus import tasks
from coreman.core.db.models import (
    AuditLog,
    AutoSwitchEvent,
    Bot,
    InboundEvent,
    InteractionState,
    OutboxItem,
    RelayServer,
    Task,
    User,
    UserIdentity,
)
from coreman.core.relay.models import default_model, load_catalog
from coreman.core.work_tasks import chat_create, runtime_switch, tools
from coreman.runtime.worker import work_task_create_cards
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.evacuate_helpers import crew, events, switch_tasks
from tests.integration.worker_helpers import build_ctx

CHAT = "oc_group_ops"


@pytest.fixture
def prepared(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """不连节点：搬文件、搬记忆另有用例覆盖。返回每次「准备目标目录」收到的参数。"""
    calls: list[dict] = []

    async def not_configured(*_args: object, **kwargs: object) -> tuple[str, bool, set]:
        calls.append(kwargs)
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)
    return calls


async def _person(session: AsyncSession, login: str, role: str = "member") -> User:
    user = User(login_name=login, display_name=login, role=role)
    session.add(user)
    await session.flush()
    session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=f"ou_{login}"))
    await session.commit()
    return user


async def _setup(session: AsyncSession, count: int = 3) -> SimpleNamespace:
    """node-1 / claude 上的 `count` 位员工，node-2 上另有一个 Claude 实例；调度员和平台管理员
    ops 在一个群里，ops 发了一条消息（这一轮）。"""
    bots, relay, node = await crew(session, count)
    target = await other_relay(session, "node-2")
    lead = Bot(
        bot_key="demo_dispatcher",
        platform="feishu",
        name="调度员",
        group_role="dispatcher",
        created_by=bots[0].created_by,
        relay_server_id=relay.id,
        model=bots[0].model,
        working_dir="/data/skills/demo_dispatcher",
        system_prompt="你是调度员",
        merged_system_prompt="你是调度员",
        credentials_enc=bots[0].credentials_enc,
    )
    session.add(lead)
    ops = await _person(session, "ops", "platform_admin")
    message = InboundEvent(
        bot_id=lead.id,
        platform="feishu",
        platform_msg_id="om_ask",
        kind="message",
        chat_type="group",
        chat_id=CHAT,
        sender_platform_user_id="ou_ops",
        payload={},
        reply_context={"chat_id": CHAT, "message_id": "om_ask"},
    )
    session.add(message)
    await session.flush()
    turn = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=lead.id,
            kind="chat",
            user_id=ops.id,
            session_key=CHAT,
            inbound_event_id=message.id,
        ),
    )
    assert turn is not None
    await session.commit()
    return SimpleNamespace(
        bots=bots, relay=relay, node=node, target=target, lead=lead, ops=ops, turn=turn
    )


def _cap(env: SimpleNamespace, user: User, kind: str = "chat") -> tools.Capability:
    return tools.Capability(env.turn.id, env.lead.id, user.id, kind)


async def _click(
    session: AsyncSession,
    env: SimpleNamespace,
    state_id: uuid.UUID,
    *,
    user: str,
    verb: str,
    selected,
) -> str:
    inbound = InboundEvent(
        bot_id=env.lead.id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="group",
        chat_id=CHAT,
        sender_platform_user_id=f"ou_{user}",
        payload={},
        reply_context={"chat_id": CHAT, "message_id": "om_card"},
    )
    session.add(inbound)
    await session.flush()
    action = {
        "task_id": f"personal:{env.turn.id}",
        "event_key": chat_create.CARD_EVENT,
        "level": f"{verb}:{state_id}",
        "selected": selected,
    }
    ctx = SimpleNamespace(
        public_base_url="https://coreman.example.com",
        cipher=None,
        task=SimpleNamespace(kind="card_action", status="running", cancel_requested_at=None),
    )
    result = await work_task_create_cards.handle(session, ctx, env.lead, inbound, action)
    await session.commit()
    return result


async def _cards(session: AsyncSession, kind: str) -> list[dict[str, Any]]:
    rows = await session.scalars(
        select(OutboxItem)
        .where(OutboxItem.kind == kind)
        .order_by(OutboxItem.id)
        .execution_options(populate_existing=True)
    )
    return [r.payload["card"] for r in rows]


def _flat(card: dict[str, Any]) -> str:
    return json.dumps(card, ensure_ascii=False)


async def test_only_a_dispatcher_in_a_chat_turn_gets_the_tools(db_session: AsyncSession) -> None:
    env = await _setup(db_session, 1)
    names = {t["name"] for t in tools.definitions(dispatcher=True, chat=True)}
    assert runtime_switch.NAMES <= names
    assert not runtime_switch.NAMES & {t["name"] for t in tools.definitions(dispatcher=True)}
    assert not runtime_switch.NAMES & {t["name"] for t in tools.definitions(chat=True)}
    assert not runtime_switch.NAMES & {
        t["name"] for t in tools.definitions(dispatcher=True, chat=True, assistant=True)
    }

    args = {"bots": [env.bots[0].bot_key], "target": "node-2 / claude"}
    cron = await tools.invoke(
        db_session, _cap(env, env.ops, "cron"), env.lead, "propose_runtime_switch", args
    )
    assert cron["error"] == "not_chat"
    env.lead.group_role = "member"
    await db_session.commit()
    refused = await tools.invoke(db_session, _cap(env, env.ops), env.lead, "runtime_overview", {})
    assert refused["error"] == "not_dispatcher"


async def test_confirm_queues_the_ticked_employees_and_the_job_updates_the_card(
    db_engine: AsyncEngine, db_session: AsyncSession, prepared: list[dict]
) -> None:
    env = await _setup(db_session, 3)
    # 第三位已经有切换在排队：卡上列为不能切。
    await tasks.enqueue(
        db_session,
        tasks.NewTask(bot_id=env.bots[2].id, kind="relay_switch", payload={"origin": "admin"}),
    )
    await db_session.commit()

    overview = await tools.invoke(db_session, _cap(env, env.ops), env.lead, "runtime_overview", {})
    listed = {e["key"]: e for e in overview["employees"]}
    assert set(listed) >= {b.bot_key for b in env.bots}
    assert listed[env.bots[0].bot_key]["runtime"] == "node-1 / claude"
    target = next(r for r in overview["runtimes"] if r["runtime"] == "node-2 / claude")
    assert target["quota"] == "有余量" and target["used_5h_pct"] == 10.0

    args = {"bots": [b.name for b in env.bots], "target": "node-2 / claude"}
    result = await tools.invoke(
        db_session, _cap(env, env.ops), env.lead, "propose_runtime_switch", args
    )
    assert result["status"] == "pending_confirmation"
    assert [e.get("cannot_switch") for e in result["employees"]] == [
        None,
        None,
        runtime_switch.IN_FLIGHT,
    ]
    # 同一轮同样的提议只出一张卡。
    await tools.invoke(db_session, _cap(env, env.ops), env.lead, "propose_runtime_switch", args)
    await db_session.commit()
    (sent,) = await _cards(db_session, "send")
    flat = _flat(sent)
    assert (
        "确认切换" in flat
        and "node-1 / claude → node-2 / claude" in flat
        and "要搬工作目录" in flat
    )
    state = await db_session.scalar(select(InteractionState))
    assert state is not None and state.state["mode"] == runtime_switch.MODE
    assert [r["status"] for r in state.state["rows"]] == ["proposed", "proposed", "denied"]

    # 只有提出要求的人能点；去掉第二位，夹带卡上没列的不算数。
    await _person(db_session, "bob")
    picked = {"bots": [str(env.bots[0].id), str(env.bots[2].id), str(uuid.uuid4())]}
    assert (
        await _click(db_session, env, state.id, user="bob", verb="confirm", selected=picked)
        == "ignored"
    )
    assert (
        await _click(db_session, env, state.id, user="ops", verb="confirm", selected=picked)
        == "runtime_switch_queued"
    )
    await db_session.refresh(state)
    assert [r["status"] for r in state.state["rows"]] == ["queued", "unselected", "denied"]
    job = next(t for t in await switch_tasks(db_session) if t.bot_id == env.bots[0].id)
    assert job.payload["origin"] == "dispatcher" and job.payload["user_id"] == str(env.ops.id)
    assert job.payload["target_relay_server_id"] == str(env.target.id)
    assert job.payload["auto"]["trigger"] == "dispatcher_request"
    assert job.payload["dispatcher"] == {"state_id": str(state.id), "index": 0}
    assert not any(t.bot_id == env.bots[1].id for t in await switch_tasks(db_session))
    # 再点不会重复排。
    assert (
        await _click(db_session, env, state.id, user="ops", verb="confirm", selected=picked)
        == "expired"
    )

    job.status = "claimed"
    await db_session.commit()
    await RelaySwitchHandler().run(build_ctx(db_engine, job))

    done = await db_session.get(Task, job.id, populate_existing=True)
    assert done is not None and done.status == "succeeded" and done.result["ok"] is True
    await db_session.refresh(env.bots[0])
    assert env.bots[0].relay_server_id == env.target.id
    # 和管理台的后台切换一样：等手上这一轮、原账号还能用时先预同步。
    assert prepared and prepared[0]["drain"] is True and prepared[0]["presync"] is True
    (event,) = await events(db_session)
    assert (event.trigger, event.mode, event.outcome) == ("dispatcher_request", "on", "switched")
    assert event.target_relay_id == env.target.id
    # 审计记在提出要求的人头上；不往聊天里发回执，只更新卡片。
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "bot.switch_relay"))
    assert audit is not None and audit.actor_id == env.ops.id
    assert len(await _cards(db_session, "send")) == 1
    updates = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    last = list(updates)[-1]
    assert last.target == {"chat_id": CHAT, "message_id": "om_card"}
    assert "【已切换】" in _flat(last.payload["card"]) and "已完成 1/1" in _flat(
        last.payload["card"]
    )


async def test_a_member_without_rights_gets_nothing_to_switch(db_session: AsyncSession) -> None:
    env = await _setup(db_session, 1)
    bob = await _person(db_session, "bob")
    cap = _cap(env, bob)
    overview = await tools.invoke(db_session, cap, env.lead, "runtime_overview", {})
    assert overview["employees"] == []
    args = {"bots": [env.bots[0].bot_key], "target": "claude"}
    result = await tools.invoke(db_session, cap, env.lead, "propose_runtime_switch", args)
    assert result["error"] == "nothing_to_switch"
    assert result["employees"][0]["cannot_switch"] == runtime_switch.NO_PERMISSION
    assert await db_session.scalar(select(InteractionState.id)) is None

    unknown = await tools.invoke(
        db_session,
        cap,
        env.lead,
        "propose_runtime_switch",
        {"bots": ["没有这个人"], "target": "claude"},
    )
    assert unknown["error"] == "invalid_arguments" and "没有这个人" in unknown["message"]
    bad = await tools.invoke(
        db_session, cap, env.lead, "propose_runtime_switch", {"bots": ["x"], "target": "gemini-x"}
    )
    assert bad["error"] == "invalid_arguments" and "target" in bad["message"]


async def test_switching_back_restores_the_model_before_the_automatic_switch(
    db_session: AsyncSession,
) -> None:
    env = await _setup(db_session, 1)
    bot = env.bots[0]
    catalog = await load_catalog(db_session)
    claude_model, codex_model = bot.model, default_model("codex", catalog)
    assert codex_model is not None
    codex = RelayServer(runtime_node_id=env.node.id, name="node-1/codex", model_provider="codex")
    db_session.add(codex)
    await db_session.flush()
    # 额度用完时被自动换到了本机的 Codex 上。
    bot.relay_server_id, bot.model = codex.id, codex_model
    db_session.add(
        AutoSwitchEvent(
            bot_id=bot.id,
            trigger="limit_hit",
            mode="on",
            from_relay_id=env.relay.id,
            tier=4,
            kind="relay",
            target_relay_id=codex.id,
            outcome="switched",
            lossy=True,
            detail={"model": [claude_model, codex_model]},
        )
    )
    await db_session.commit()

    overview = await tools.invoke(
        db_session, _cap(env, env.ops), env.lead, "runtime_overview", {"provider": "codex"}
    )
    (listed,) = [e for e in overview["employees"] if e["key"] == bot.bot_key]
    assert listed["last_switch"]["changed_ai_kind"] is True
    assert listed["last_switch"]["model_before"] == claude_model

    args = {"bots": [bot.bot_key], "target": "claude"}
    result = await tools.invoke(
        db_session, _cap(env, env.ops), env.lead, "propose_runtime_switch", args
    )
    assert result["status"] == "pending_confirmation"
    (row,) = (await db_session.scalar(select(InteractionState))).state["rows"]
    assert row["status"] == "proposed" and row["model"] == claude_model
    assert row["model_to"] == claude_model and row["lossy"] is True


async def test_cancel_closes_the_card_without_switching(db_session: AsyncSession) -> None:
    env = await _setup(db_session, 1)
    args = {"bots": [env.bots[0].bot_key], "target": "node-2 / claude"}
    await tools.invoke(db_session, _cap(env, env.ops), env.lead, "propose_runtime_switch", args)
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))
    assert state is not None
    assert (
        await _click(db_session, env, state.id, user="ops", verb="cancel", selected={})
        == "runtime_switch_cancelled"
    )
    assert await switch_tasks(db_session) == []
    (update,) = await _cards(db_session, "card_update")
    assert "已取消，没有切换" in _flat(update)
