"""私聊里建任务：员工提议、发确认卡，私聊里的那个人点确认才建；通知回到原来的私聊。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from coreman.core.bus import tasks
from coreman.core.db.models import (
    Bot,
    InboundEvent,
    InteractionState,
    OutboxItem,
    User,
    UserIdentity,
    WorkTask,
)
from coreman.core.work_tasks import cards, chat_create, service, tools
from coreman.runtime.worker import work_task_create_cards
from tests.integration.approval_helpers import assistant_turn
from tests.integration.worker_helpers import seed_bot

BASE = "https://coreman.example.com"
CHAT = "oc_dm_alice"


async def _person(db_session, name: str) -> User:
    user = User(login_name=name, display_name=name, email=f"{name}@example.test")
    db_session.add(user)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=f"ou_{name}"))
    return user


async def _setup(db_session):
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    alice, bob = await _person(db_session, "alice"), await _person(db_session, "bob")
    message = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id="om_ask",
        kind="message",
        chat_type="single",
        chat_id=CHAT,
        sender_platform_user_id="ou_alice",
        payload={},
        reply_context={"chat_id": CHAT, "message_id": "om_ask"},
    )
    db_session.add(message)
    await db_session.flush()
    turn = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="chat",
            user_id=alice.id,
            session_key=CHAT,
            inbound_event_id=message.id,
        ),
    )
    await db_session.commit()
    return bot, alice, bob, turn


def _args(assignee_type: str, assignee_id) -> dict:
    return {
        "title": "核对商城促销",
        "summary": "列出进行中和即将上线的促销",
        "brief": "核对商城正在进行和即将上线的促销活动，列出优惠内容和起止时间。",
        "assignee": {"type": assignee_type, "id": str(assignee_id)},
    }


async def _click(db_session, bot, turn, state_id, *, user: str, verb: str) -> str:
    inbound = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="single",
        chat_id=CHAT,
        sender_platform_user_id=f"ou_{user}",
        payload={},
        reply_context={"chat_id": CHAT, "message_id": "om_card"},
    )
    db_session.add(inbound)
    await db_session.flush()
    action = {
        "task_id": f"personal:{turn.id}",
        "event_key": chat_create.CARD_EVENT,
        "level": f"{verb}:{state_id}",
    }
    ctx = SimpleNamespace(
        public_base_url=BASE,
        task=SimpleNamespace(kind="card_action", status="running", cancel_requested_at=None),
    )
    result = await work_task_create_cards.handle(db_session, ctx, bot, inbound, action)
    await db_session.commit()
    return result


async def test_a_task_is_created_only_after_the_person_confirms(db_session):
    bot, alice, bob, turn = await _setup(db_session)

    # 没指定接手人：退回让员工改，不发卡。
    no_one = {**_args("human", bob.id), "assignee": None}
    missing = await chat_create.propose(
        db_session, bot=bot, chat_task=turn, user=alice, args=no_one
    )
    assert missing["stop"] is False and "接手人" in missing["message"]

    result = await chat_create.propose(
        db_session, bot=bot, chat_task=turn, user=alice, args=_args("human", bob.id)
    )
    assert result["status"] == "pending_confirmation"
    # 同一轮同样的参数：不再出第二张卡。
    await chat_create.propose(
        db_session, bot=bot, chat_task=turn, user=alice, args=_args("human", bob.id)
    )
    await db_session.commit()
    sent = list(await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send")))
    assert len(sent) == 1 and sent[0].target == {"chat_id": CHAT}
    flat = str(sent[0].payload["card"])
    assert "核对商城促销" in flat and "bob（同事）" in flat and "确认建立" in flat
    assert await db_session.scalar(select(WorkTask.id)) is None
    state = await db_session.scalar(select(InteractionState))

    # 别人点：不算。
    assert await _click(db_session, bot, turn, state.id, user="bob", verb="confirm") == "ignored"
    assert await _click(db_session, bot, turn, state.id, user="alice", verb="confirm") == (
        "work_task_created"
    )
    row = await db_session.scalar(select(WorkTask))
    assert row.source == "chat" and row.origin_bot_id == bot.id
    assert row.requester_user_id == alice.id and row.principal_user_id == alice.id
    assert row.assignee_user_id == bob.id and row.ask["to_user_id"] == str(bob.id)
    # 接受卡发给 bob（由建它的那个私聊的员工发），原卡改成结果。
    ask = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.target["user_id"].astext == "ou_bob")
    )
    assert ask is not None and ask.bot_id == bot.id
    updated = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    assert "卡片已发给bob，他做完点「已完成」" in str(updated.payload["card"])
    # 点过了：再点不会重复建。
    assert await _click(db_session, bot, turn, state.id, user="alice", verb="confirm") == "expired"
    assert len(list(await db_session.scalars(select(WorkTask.id)))) == 1


async def test_cancel_and_ai_assignee_starts_on_confirm(db_session):
    bot, alice, _, turn = await _setup(db_session)
    other = Bot(
        bot_key="ops-bot",
        name="运营",
        platform="feishu",
        relay_server_id=bot.relay_server_id,
        created_by=bot.created_by,
        model=bot.model,
        working_dir="/data/skills/ops-bot",
        system_prompt="你是运营",
        merged_system_prompt="你是运营",
        credentials_enc=bot.credentials_enc,
    )
    db_session.add(other)
    await db_session.commit()

    await chat_create.propose(
        db_session, bot=bot, chat_task=turn, user=alice, args=_args("bot", other.id)
    )
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))
    flat = str((await db_session.scalar(select(OutboxItem))).payload["card"])
    assert "确认并开工" in flat and "马上开工，做完会告诉你" in flat
    # 普通员工的私聊：没有「建群开工」。
    assert "建群开工" not in flat
    assert await _click(db_session, bot, turn, state.id, user="alice", verb="cancel") == (
        "work_task_create_cancelled"
    )
    assert await db_session.scalar(select(WorkTask.id)) is None

    await chat_create.propose(
        db_session, bot=bot, chat_task=turn, user=alice, args=_args("bot", other.id)
    )
    await db_session.commit()
    state = await db_session.scalar(
        select(InteractionState).where(InteractionState.status == "open")
    )
    assert await _click(db_session, bot, turn, state.id, user="alice", verb="confirm") == (
        "work_task_created"
    )
    row = await db_session.scalar(select(WorkTask))
    # 点确认就开工：以点的人为代表人，结果卡说清已开工。
    assert row.assignee_bot_id == other.id and row.claimed_at is not None
    assert row.status == "waiting" and row.waiting_on["kind"] == "queue"
    assert row.principal_user_id == alice.id
    assert row.reviewer_user_id == alice.id
    updated = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id.desc())
    )
    # alice 没私聊过「运营」：过程在任务页看。
    assert "运营已开工。你还没私聊过它" in str(updated.payload["card"])

    # 完成的通知由建它的那个私聊的员工发，而不是做事的员工。
    row.status = "in_progress"
    await db_session.flush()
    service.finish(row, "已核对")
    await cards.sync(
        db_session, row, before_ask=None, before_status="in_progress", actor_id=None, base_url=BASE
    )
    await db_session.commit()
    note = await db_session.scalar(
        select(OutboxItem).where(
            OutboxItem.kind == "send", OutboxItem.target["user_id"].astext == "ou_alice"
        )
    )
    assert note is not None and note.bot_id == bot.id


@pytest.mark.parametrize("role", ["member", "dispatcher"])
async def test_search_finds_a_task_created_in_the_employees_private_chat(db_session, role):
    bot, alice, _, turn = await _setup(db_session)
    bot.group_role = role
    doer, stranger = (
        Bot(
            bot_key=key,
            name=key,
            platform="feishu",
            relay_server_id=bot.relay_server_id,
            created_by=bot.created_by,
            model=bot.model,
            working_dir=f"/data/skills/{key}",
            system_prompt="",
            merged_system_prompt="",
            credentials_enc=bot.credentials_enc,
        )
        for key in ("doer-bot", "stranger-bot")
    )
    db_session.add_all([doer, stranger])
    await db_session.commit()
    await chat_create.propose(
        db_session, bot=bot, chat_task=turn, user=alice, args=_args("bot", doer.id)
    )
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))
    assert await _click(db_session, bot, turn, state.id, user="alice", verb="confirm") == (
        "work_task_created"
    )
    row = await db_session.scalar(select(WorkTask))
    assert row.assignee_bot_id == doer.id and row.requester_bot_id is None

    async def codes(who: Bot, query: str = "商城促销") -> list[str]:
        found = await tools.search_tasks(db_session, who, {"query": query})
        return [t["code"] for t in found["tasks"]]

    # 建它的私聊里的员工、接手的员工都能搜到；无关员工搜不到，关键词不对也搜不到。
    assert await codes(bot) == [row.code]
    assert await codes(doer) == [row.code]
    assert await codes(stranger) == []
    assert await codes(bot, "无关的词") == []


@pytest.mark.usefixtures("assistant_master", "runtime_settings")
async def test_an_assistant_proposes_for_its_owner_only_and_keeps_the_draft_sealed(db_session):
    bot, owner, scope = await assistant_turn(db_session)
    turn = scope.task
    bob = await _person(db_session, "bob")
    await db_session.commit()
    cap = tools.Capability(turn.id, bot.id, owner.id, "chat", private=True)

    # 不接任务：只列、只能调建任务的那两个。
    assert {t["name"] for t in tools.definitions(private=True, assistant=True)} == {
        "find_assignees",
        "create_task",
    }
    refused = await tools.invoke(db_session, cap, bot, "list_my_tasks", {})
    assert refused["error"] == "assistant"
    found = await tools.invoke(db_session, cap, bot, "find_assignees", {"query": "bob"})
    assert found["people"][0]["id"] == str(bob.id) and found["ai_employees"] == []
    # 不是所有者：不能让助理建。
    other = tools.Capability(turn.id, bot.id, bob.id, "chat", private=True)
    assert (await tools.invoke(db_session, other, bot, "create_task", _args("human", bob.id)))[
        "error"
    ] == "not_owner"

    result = await tools.invoke(db_session, cap, bot, "create_task", _args("human", bob.id))
    assert result["status"] == "pending_confirmation"
    await db_session.commit()
    # 暂存的草稿按助理的规则加密存放，只有 user_id 留明文。
    raw = (await db_session.execute(text("SELECT state::text FROM interaction_states"))).scalar()
    assert "核对商城促销" not in raw and str(owner.id) in raw
    state = await db_session.scalar(select(InteractionState))

    inbound = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="single",
        chat_id="oc_assistant",
        sender_platform_user_id="zhangsan",
        payload={},
        reply_context={"chat_id": "oc_assistant", "message_id": "om_card"},
    )
    db_session.add(inbound)
    await db_session.flush()
    ctx = SimpleNamespace(
        public_base_url=BASE,
        task=SimpleNamespace(kind="card_action", status="running", cancel_requested_at=None),
    )
    action = {
        "task_id": f"personal:{turn.id}",
        "event_key": chat_create.CARD_EVENT,
        "level": f"confirm:{state.id}",
    }
    assert await work_task_create_cards.handle(db_session, ctx, bot, inbound, action) == (
        "work_task_created"
    )
    await db_session.commit()
    row = await db_session.scalar(select(WorkTask))
    assert row.title == "核对商城促销" and row.origin_bot_id == bot.id
    assert row.principal_user_id == owner.id and row.assignee_user_id == bob.id
