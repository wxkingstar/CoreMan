"""任务的暂停继续卡、建任务卡、解散群卡、等你处理汇总卡：几次点击同时到以先到的为准，同一次点击被
重做不多出一张卡。"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Coroutine
from datetime import timedelta
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import (
    Bot,
    InboundEvent,
    InteractionState,
    OutboxItem,
    Task,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import chat_create, group_manage, progress, sources, waiting_digest
from coreman.runtime.worker import (
    work_task_control_cards,
    work_task_create_cards,
    work_task_group_cards,
    work_task_waiting_cards,
)
from tests.integration import test_work_task_chat_create as chat
from tests.integration import test_work_task_control as control
from tests.integration import test_work_task_sources as recalls
from tests.integration import test_work_task_waiting_digest as digest
from tests.integration.lockstep import at_once
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_group_manage import GROUP, _group, _use

Press = Callable[[InboundEvent, dict[str, Any]], Coroutine[Any, Any, str]]


async def clicked(
    db_session: AsyncSession, bot: Bot, sender: str, chat_id: str, message_id: str = "om_pressed"
) -> InboundEvent:
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="group",
        chat_id=chat_id,
        sender_platform_user_id=sender,
        payload={},
        reply_context={"chat_id": chat_id, "message_id": message_id},
    )
    db_session.add(event)
    await db_session.commit()
    return event


def worker(db_engine: AsyncEngine, cards: ModuleType, bot: Bot, cipher: Any = None) -> Press:
    """一个工作进程处理一次点击，各用各的会话；同一个事件传两次就是这次点击被重做。"""

    async def press(event: InboundEvent, action: dict[str, Any]) -> str:
        async with make_session_factory(db_engine)() as session:
            mine = await session.get(Bot, bot.id)
            inbound = await session.get(InboundEvent, event.id)
            assert mine is not None and inbound is not None
            ctx = SimpleNamespace(
                public_base_url=BASE,
                cipher=cipher,
                task=SimpleNamespace(
                    kind="card_action", status="running", cancel_requested_at=None
                ),
            )
            result = await cards.handle(session, ctx, mine, inbound, action)
            await session.commit()
            return result

    return press


async def updates(db_session: AsyncSession, message_id: str = "om_pressed") -> list[str]:
    """这条卡片消息先后被改成了什么。"""
    items = await db_session.scalars(
        select(OutboxItem)
        .where(
            OutboxItem.kind == "card_update",
            OutboxItem.target["message_id"].astext == message_id,
        )
        .order_by(OutboxItem.id)
    )
    return [str(item.payload["card"]) for item in items]


# ---- 进展卡：暂停、继续 -----------------------------------------------------------------


@pytest.mark.parametrize("verb", ["pause", "resume"])
async def test_a_task_is_paused_or_carried_on_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    """两个人同时点了同一个按钮：只停一次、只开一轮，后到的那次不算。"""
    lead, cipher, _, _, _, _, _, row = await _group(db_session, monkeypatch)
    # 没有在排的回合，两次点击只在任务这一行上相遇。
    for turn in await db_session.scalars(
        select(Task).where(Task.session_key == f"work:{row.code}")
    ):
        turn.status, turn.finished_at = "succeeded", utcnow()
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    if verb == "resume":
        assert await control._click(db_session, lead, cipher, row, "alice", "pause")
    last = await db_session.scalar(
        select(WorkTaskEvent.id).order_by(WorkTaskEvent.id.desc()).limit(1)
    )
    press = worker(db_engine, work_task_control_cards, lead, cipher)
    action = {
        "task_id": f"personal:{row.id}",
        "event_key": progress.CONTROL_EVENT,
        "level": verb,
    }
    events = [await clicked(db_session, lead, who, row.chat_id) for who in ("ou_alice", "ou_bob")]

    results = await at_once(
        db_engine,
        select(WorkTask.id).where(WorkTask.id == row.id),
        *(press(event, action) for event in events),
    )

    assert results == [f"work_task_{verb}d", "expired"]
    await db_session.refresh(row)
    assert progress.is_paused(row) is (verb == "pause")
    said = await db_session.scalars(
        select(WorkTaskEvent).where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.id > last)
    )
    assert [e.agent_detail["paused"] for e in said if "paused" in e.agent_detail] == [
        verb == "pause"
    ]
    queued = await db_session.scalars(
        select(Task.id).where(Task.session_key == f"work:{row.code}", Task.status == "queued")
    )
    assert len(list(queued)) == (verb == "resume")


@pytest.mark.parametrize("second", [sources.CHOICE_KEEP, sources.CHOICE_DROP])
async def test_the_first_choice_after_a_recall_stands(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    """原消息撤回后问还做不做：先点了继续，同时到的那次不会再开一轮，也不会把它取消掉。"""
    now = utcnow()
    row, _, staff = await recalls._setup(db_session, now)
    recalls._probe(monkeypatch, sources.Probe(True, False, ""))
    for later in (0, 6):
        await sources.tick(db_session, now + timedelta(minutes=later), recalls.CIPHER, "")
    await db_session.commit()
    lead = await db_session.get(Bot, row.dispatcher_bot_id)
    assert lead is not None and progress.is_paused(row)
    press = worker(db_engine, work_task_control_cards, lead)
    choices = (sources.CHOICE_KEEP, second)
    events = [await clicked(db_session, lead, "u1", row.chat_id) for _ in choices]

    results = await at_once(
        db_engine,
        select(WorkTask.id).where(WorkTask.id == row.id),
        *(
            press(event, {"task_id": f"personal:{row.id}", "level": choice})
            for event, choice in zip(events, choices, strict=True)
        ),
    )

    assert results == ["work_task_resumed", "expired"]
    await db_session.refresh(row)
    assert row.status != "cancelled" and not progress.is_paused(row)
    assert len(await recalls._queued(db_session, staff)) == 1


# ---- 建任务的确认卡 ---------------------------------------------------------------------


async def offered(db_session: AsyncSession, bot: Bot, turn: Task, alice, bob, title: str) -> Any:
    args = {**chat._args("human", bob.id), "title": title}
    made = await chat_create.propose(db_session, bot=bot, chat_task=turn, user=alice, args=args)
    assert made["status"] == "pending_confirmation"
    await db_session.commit()
    return await db_session.scalar(
        select(InteractionState.id)
        .where(InteractionState.kind == chat_create.KIND)
        .order_by(InteractionState.created_at.desc())
        .limit(1)
    )


def decide(turn: Task, state_id: Any, verb: str) -> dict[str, Any]:
    return {
        "task_id": f"personal:{turn.id}",
        "event_key": chat_create.CARD_EVENT,
        "level": f"{verb}:{state_id}",
    }


@pytest.mark.parametrize(
    ("verbs", "first", "made"),
    [
        (("confirm", "cancel"), "work_task_created", 1),
        (("cancel", "confirm"), "work_task_create_cancelled", 0),
    ],
    ids=["then_cancel", "cancel_first"],
)
async def test_the_first_answer_to_a_create_card_decides(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    verbs: tuple[str, str],
    first: str,
    made: int,
) -> None:
    """确认和取消前后脚到：照先到的办。连点两下见 api/test_confirm_card_double_clicks.py。"""
    bot, alice, bob, turn = await chat._setup(db_session)
    state_id = await offered(db_session, bot, turn, alice, bob, "核对商城促销")
    press = worker(db_engine, work_task_create_cards, bot)
    events = [await clicked(db_session, bot, "ou_alice", chat.CHAT) for _ in verbs]

    results = await at_once(
        db_engine,
        select(InteractionState.id).where(InteractionState.id == state_id),
        *(press(e, decide(turn, state_id, v)) for e, v in zip(events, verbs, strict=True)),
    )

    assert results == [first, "expired"]
    assert len(list(await db_session.scalars(select(WorkTask.id)))) == made
    # 后到的那次不去改卡片，卡上留着先到的结果。
    (shown,) = await updates(db_session)
    assert ("已取消" in shown) is (made == 0)


async def test_each_create_card_shows_its_own_outcome(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """两张卡各点各的，都要改成结果；同一次点击被重做不再改一遍。"""
    bot, alice, bob, turn = await chat._setup(db_session)
    press = worker(db_engine, work_task_create_cards, bot)
    for title in ("核对商城促销", "整理退货名单"):
        state_id = await offered(db_session, bot, turn, alice, bob, title)
        card = f"om_{state_id}"
        event = await clicked(db_session, bot, "ou_alice", chat.CHAT, card)
        for expected in ("work_task_create_cancelled", "expired"):
            assert await press(event, decide(turn, state_id, "cancel")) == expected
            (shown,) = await updates(db_session, card)
            assert "已取消" in shown


# ---- 解散任务群的确认卡 -----------------------------------------------------------------


async def dissolve_card(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Any:
    lead, cipher, _, _, _, turn, fake, row = await _group(db_session, monkeypatch)
    asked = await _use(db_session, row, lead, cipher, turn, "dissolve_group", {"reason": "做完了"})
    assert asked["ok"]
    state_id = await db_session.scalar(
        select(InteractionState.id).where(InteractionState.kind == group_manage.DISSOLVE_KIND)
    )

    def action(verb: str) -> dict[str, Any]:
        return {
            "task_id": f"personal:dissolve:{state_id}",
            "event_key": group_manage.DISSOLVE_EVENT,
            "level": f"{verb}:{state_id}",
        }

    return SimpleNamespace(
        lead=lead, cipher=cipher, fake=fake, row=row, chat=row.chat_id, id=state_id, action=action
    )


@pytest.mark.parametrize(
    ("verbs", "first", "dissolved", "shown"),
    [
        (("confirm", "confirm"), "work_task_group_dissolved", 1, "群已确认解散"),
        (("confirm", "cancel"), "work_task_group_dissolved", 1, "群已确认解散"),
        (("cancel", "confirm"), "work_task_group_dissolve_cancelled", 0, "已选择先不解散"),
    ],
    ids=["twice", "then_cancel", "cancel_first"],
)
async def test_the_first_answer_to_a_dissolve_card_decides(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    verbs: tuple[str, str],
    first: str,
    dissolved: int,
    shown: str,
) -> None:
    """解散不能重来：群最多解散一次，先选了不解散的，后到的确认不算，并告诉他现状。"""
    card = await dissolve_card(db_session, monkeypatch)
    press = worker(db_engine, work_task_group_cards, card.lead, card.cipher)
    events = [await clicked(db_session, card.lead, "ou_alice", card.chat) for _ in verbs]

    results = await at_once(
        db_engine,
        select(InteractionState.id).where(InteractionState.id == card.id),
        *(press(e, card.action(v)) for e, v in zip(events, verbs, strict=True)),
    )

    assert results == [first, "expired"]
    calls = [c for c in card.fake.calls if (c["method"], c["path"]) == ("DELETE", GROUP)]
    assert len(calls) == dissolved
    # 卡上最后停在给后到那位的说明上。
    assert shown in (await updates(db_session))[-1]


async def test_each_press_on_a_dissolve_card_is_answered_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不能确认的人点了：重做只写明一次，他又点一次再写明一次。"""
    card = await dissolve_card(db_session, monkeypatch)
    await chat._person(db_session, "carol")
    press = worker(db_engine, work_task_group_cards, card.lead, card.cipher)
    once, again = [await clicked(db_session, card.lead, "ou_carol", card.chat) for _ in range(2)]
    counts = []
    for event in (once, once, again):
        assert await press(event, card.action("confirm")) == "work_task_group_dissolve_denied"
        counts.append(len(await updates(db_session)))
    assert counts == [1, 1, 2]


# ---- 等你处理汇总卡 ---------------------------------------------------------------------


async def test_each_press_on_the_waiting_card_redraws_it_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """做完一件，卡片重画成剩下的；同一次点击重做不多画，接着点别的、或再点一次同一件照样重画。"""
    lead, _, _, _, _, turn, _, row = await _group(db_session, monkeypatch)
    carol = await chat._person(db_session, "carol")
    todo = [
        await digest._todo(db_session, row, lead, turn, carol, title)
        for title in ("填社媒链接", "开通后台账号")
    ]
    for child in todo:
        await digest._age(db_session, child, 5)
    await db_session.commit()
    press = worker(db_engine, work_task_waiting_cards, lead)
    counts = []
    for child, result in ((todo[0], "answered"), (todo[0], "expired"), (todo[1], "answered")):
        event = await clicked(db_session, lead, "ou_carol", "oc_carol")
        action = {"event_key": waiting_digest.EVENT_KEY, "level": f"done:{child.id}"}
        for expected in (result, "expired"):
            assert await press(event, action) == expected
            counts.append(len(await updates(db_session)))
    assert counts == [1, 1, 2, 2, 3, 3]
    first, again, last = await updates(db_session)
    assert "开通后台账号" in first and "开通后台账号" in again
    assert "现在没有在等你处理的事了" in last
