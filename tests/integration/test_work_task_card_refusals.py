"""任务平台几种卡片点了不算的情形：没资格、已结束、已过期、点过了、没做成，都要写明而且不动现状。"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select

from coreman.core.db.models import (
    InboundEvent,
    InteractionState,
    OutboxItem,
    Task,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.platforms.feishu import FeishuError
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import cards, chat_create, due, group_create, group_manage, service
from coreman.core.work_tasks import tools as work_tools
from coreman.runtime.worker import work_task_cards, work_task_group_cards
from tests.integration import test_dispatcher_runtime_switch as runtime_switch
from tests.integration import test_work_task_chat_create as chat_card
from tests.integration import test_work_task_control as control_card
from tests.integration import test_work_task_group_create as group_card
from tests.integration.evacuate_helpers import switch_tasks
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import GROUP, _group, _use
from tests.integration.worker_helpers import seed_bot


async def _shown(db_session: Any) -> list[str]:
    """卡片被改成了什么，按先后。"""
    items = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    return [json.dumps(i.payload["card"], ensure_ascii=False) for i in items]


# ---- 截止提醒卡：延期 ----------------------------------------------------------------------


async def _postpone(db_session: Any, bot: Any, row: WorkTask, who: str) -> str:
    chat_id = f"oc_dm_{who}"
    inbound = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="single",
        chat_id=chat_id,
        sender_platform_user_id=f"ou_{who}",
        payload={},
        reply_context={"chat_id": chat_id, "message_id": "om_due"},
    )
    db_session.add(inbound)
    await db_session.flush()
    action = {"task_id": cards.card_task_id(row), "event_key": due.EVENT_KEY, "level": "postpone:3"}
    ctx = SimpleNamespace(public_base_url=BASE)
    result = await work_task_cards.handle(db_session, ctx, bot, inbound, action)
    await db_session.commit()
    return result


@pytest.mark.parametrize(
    ("who", "status", "now"),
    [
        # bob 收到提醒时还管这件事，后来换成了别人。
        pytest.param("bob", "in_progress", "处理中", id="handed_over"),
        pytest.param("alice", "done", "已完成", id="done"),
        pytest.param("alice", "cancelled", "已取消", id="cancelled"),
        pytest.param("alice", "shadow", "没有真的交出去", id="shadow"),
    ],
)
async def test_an_old_due_card_cannot_move_the_deadline(db_session, who, status, now) -> None:
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    alice, bob = await _person(db_session, "alice"), await _person(db_session, "bob")
    carol = await _person(db_session, "carol")
    deadline = datetime.now(UTC) + timedelta(hours=3)
    row = await service.create(
        db_session,
        alice,
        title="交季度预算",
        due_at=deadline,
        assignee=service.Assignee("human", bob.id),
    )
    row.status, row.ask, row.waiting_on = status, None, None
    row.assignee_user_id = carol.id
    await db_session.commit()
    before = await db_session.scalar(select(func.count(WorkTaskEvent.id)))

    assert await _postpone(db_session, bot, row, who) == "refused"
    await db_session.refresh(row)
    assert row.due_at == deadline
    assert await db_session.scalar(select(func.count(WorkTaskEvent.id))) == before
    (shown,) = await _shown(db_session)
    assert "没有延期：" in shown and now in shown


# ---- 进展卡：暂停、继续 --------------------------------------------------------------------


async def _turns(db_session: Any, row: WorkTask) -> int:
    return int(
        await db_session.scalar(
            select(func.count(Task.id)).where(Task.session_key == f"work:{row.code}")
        )
    )


@pytest.mark.parametrize(
    "case", ["resume_running", "pause_twice", "pause_done", "resume_done", "pause_cancelled"]
)
async def test_an_old_progress_card_button_changes_nothing(
    db_session, monkeypatch: pytest.MonkeyPatch, case
) -> None:
    lead, cipher, _, _, _, _, _, row = await _group(db_session, monkeypatch)
    verb, _, when = case.partition("_")
    if case == "pause_twice":
        assert (
            await control_card._click(db_session, lead, cipher, row, "alice", "pause")
            == "work_task_paused"
        )
    elif when in ("done", "cancelled"):
        row.status, row.waiting_on = when, None
        await db_session.commit()
    await db_session.refresh(row)
    status, waiting, turns = row.status, row.waiting_on, await _turns(db_session, row)
    events = await db_session.scalar(select(func.count(WorkTaskEvent.id)))

    assert await control_card._click(db_session, lead, cipher, row, "alice", verb) == "expired"
    await db_session.refresh(row)
    assert (row.status, row.waiting_on) == (status, waiting)
    # 没有多排一轮，经过里也不多一笔。
    assert await _turns(db_session, row) == turns
    assert await db_session.scalar(select(func.count(WorkTaskEvent.id))) == events


# ---- 私聊里的确认卡：建任务、切换运行时 ----------------------------------------------------


async def _lapse(db_session: Any) -> InteractionState:
    state = await db_session.scalar(select(InteractionState))
    state.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    return state


async def test_a_lapsed_create_card_creates_nothing(db_session) -> None:
    bot, alice, bob, turn = await chat_card._setup(db_session)
    await chat_create.propose(
        db_session,
        bot=bot,
        chat_task=turn,
        user=alice,
        args=chat_card._args("human", bob.id),
    )
    state = await _lapse(db_session)
    result = await chat_card._click(db_session, bot, turn, state.id, user="alice", verb="confirm")
    assert result == "expired"
    assert await db_session.scalar(select(WorkTask.id)) is None
    (shown,) = await _shown(db_session)
    assert "这张确认卡已过期，没有建任务" in shown
    await db_session.refresh(state)
    assert state.status == "expired"


async def test_a_lapsed_group_card_creates_neither_group_nor_task(
    db_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead, cipher, alice, bob, staff, turn = await group_card._setup(db_session)
    fake = group_card.FakeFeishu()
    monkeypatch.setattr(group_create, "make_client", fake)
    cap = work_tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    made = await work_tools.invoke(
        db_session, cap, lead, "create_task_group", group_card._args(staff, [bob])
    )
    assert made["status"] == "pending_confirmation"
    fake.calls.clear()
    state = await _lapse(db_session)
    result = await group_card._click(
        db_session,
        lead,
        cipher,
        turn,
        state.id,
        user="alice",
        verb="confirm",
        selected={"bots": [str(b.id) for b in staff], "people": []},
    )
    assert result == "expired" and fake.calls == []
    assert await db_session.scalar(select(WorkTask.id)) is None
    (shown,) = await _shown(db_session)
    assert "这张确认卡已过期，没有建任务" in shown


async def test_a_lapsed_runtime_switch_card_queues_nothing(db_session) -> None:
    env = await runtime_switch._setup(db_session, 2)
    args = {"bots": [b.bot_key for b in env.bots], "target": "node-2 / claude"}
    made = await work_tools.invoke(
        db_session, runtime_switch._cap(env, env.ops), env.lead, "propose_runtime_switch", args
    )
    assert made["status"] == "pending_confirmation"
    state = await _lapse(db_session)
    result = await runtime_switch._click(
        db_session,
        env,
        state.id,
        user="ops",
        verb="confirm",
        selected={"bots": [str(b.id) for b in env.bots]},
    )
    assert result == "expired"
    assert await switch_tasks(db_session) == []
    (shown,) = await _shown(db_session)
    assert "这张确认卡已过期，没有切换" in shown
    await db_session.refresh(state)
    assert state.status == "expired"


async def test_a_task_that_can_no_longer_be_created_says_why_and_voids_the_card(
    db_session,
) -> None:
    """出卡之后接手人离开了：说清楚没建成，不能让点的人以为已经交出去。"""
    bot, alice, bob, turn = await chat_card._setup(db_session)
    await chat_create.propose(
        db_session,
        bot=bot,
        chat_task=turn,
        user=alice,
        args=chat_card._args("human", bob.id),
    )
    bob.status = "disabled"
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))

    async def confirm() -> str:
        return await chat_card._click(db_session, bot, turn, state.id, user="alice", verb="confirm")

    assert await confirm() == "work_task_create_failed"
    (shown,) = await _shown(db_session)
    assert "没有建成：这位成员不存在或未启用" in shown
    # 卡作废：他之后恢复了，再点旧卡也不会突然建出来。
    bob.status = "active"
    await db_session.commit()
    assert await confirm() == "expired"
    assert await db_session.scalar(select(WorkTask.id)) is None


# ---- 任务群里的解散确认卡 ------------------------------------------------------------------


async def _dissolve_card(db_session: Any, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """调度员在自己建的任务群里请人确认解散；`click` 是点这张卡，默认由提出人 alice 点。"""
    lead, cipher, _, _, _, turn, fake, row = await _group(db_session, monkeypatch)
    asked = await _use(db_session, row, lead, cipher, turn, "dissolve_group", {"reason": "做完了"})
    assert asked["ok"]
    state = await db_session.scalar(
        select(InteractionState).where(InteractionState.kind == group_manage.DISSOLVE_KIND)
    )

    async def click(verb: str, user: str = "alice") -> str:
        inbound = InboundEvent(
            bot_id=lead.id,
            platform="feishu",
            platform_msg_id=f"action:{uuid.uuid4()}",
            kind="card_action",
            chat_type="group",
            chat_id="oc_task_group",
            sender_platform_user_id=f"ou_{user}",
            payload={},
            reply_context={"chat_id": "oc_task_group", "message_id": "om_dissolve"},
        )
        db_session.add(inbound)
        await db_session.flush()
        ctx = SimpleNamespace(
            public_base_url=BASE,
            cipher=cipher,
            task=SimpleNamespace(kind="card_action", status="running", cancel_requested_at=None),
        )
        action = {
            "task_id": f"personal:dissolve:{state.id}",
            "event_key": group_manage.DISSOLVE_EVENT,
            "level": f"{verb}:{state.id}",
        }
        out = await work_task_group_cards.handle(db_session, ctx, lead, inbound, action)
        await db_session.commit()
        await db_session.refresh(row)
        return out

    def deletes() -> list[str]:
        return [c["path"] for c in fake.calls if c["method"] == "DELETE"]

    return SimpleNamespace(row=row, state=state, click=click, deletes=deletes, fake=fake)


async def test_choosing_not_to_dissolve_keeps_the_group_for_good(
    db_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = await _dissolve_card(db_session, monkeypatch)
    assert await card.click("cancel") == "work_task_group_dissolve_cancelled"
    assert card.deletes() == [] and card.row.chat_id == "oc_task_group"
    assert "先不解散，群保留" in (await _shown(db_session))[-1]
    # 旧卡上再点「确认解散」也不算，要重新请人确认。
    assert await card.click("confirm") == "expired"
    assert card.deletes() == [] and card.row.chat_id == "oc_task_group"
    assert "已选择先不解散，这张卡不用再点了" in (await _shown(db_session))[-1]


async def test_someone_else_cannot_turn_the_dissolve_down_for_the_owner(
    db_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = await _dissolve_card(db_session, monkeypatch)
    await _person(db_session, "carol")
    assert await card.click("cancel", "carol") == "work_task_group_dissolve_denied"
    assert "没有生效" in (await _shown(db_session))[-1]
    # 卡还等着能定的人，他照样能确认。
    assert await card.click("confirm") == "work_task_group_dissolved"


async def test_a_lapsed_dissolve_card_keeps_the_group(
    db_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = await _dissolve_card(db_session, monkeypatch)
    card.state.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    assert await card.click("confirm") == "expired"
    assert card.deletes() == [] and card.row.chat_id == "oc_task_group"
    assert "这张确认卡已过期，群没有解散" in (await _shown(db_session))[-1]
    assert await card.click("confirm") == "expired"
    assert "这张确认卡已失效" in (await _shown(db_session))[-1]


async def test_a_dissolved_group_is_not_dissolved_twice(
    db_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = await _dissolve_card(db_session, monkeypatch)
    assert await card.click("confirm") == "work_task_group_dissolved"
    assert await card.click("confirm") == "expired"
    assert card.deletes() == [GROUP]
    assert "群已确认解散，这张卡不用再点了" in (await _shown(db_session))[-1]


async def test_a_card_from_an_earlier_group_does_not_dissolve_the_current_one(
    db_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """这件事后来换了群：旧群里那张卡点了，不能把现在这个群解散掉。"""
    card = await _dissolve_card(db_session, monkeypatch)
    card.row.chat_id = "oc_new_group"
    await db_session.commit()
    assert await card.click("confirm") == "work_task_group_dissolve_cancelled"
    assert card.deletes() == [] and card.row.chat_id == "oc_new_group"


@pytest.mark.parametrize(
    ("code", "said"),
    [
        pytest.param(
            group_create.NO_SCOPE,
            "解散群没成：我的飞书应用缺少这项应用身份权限",
            id="no_scope",
        ),
        pytest.param(232017, "解散群没成：飞书返回错误 232017", id="other_error"),
    ],
)
async def test_a_dissolve_feishu_refuses_keeps_the_group_and_says_why(
    db_session, monkeypatch: pytest.MonkeyPatch, code, said
) -> None:
    card = await _dissolve_card(db_session, monkeypatch)
    answer = card.fake.call

    async def refuse(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if (method, path) == ("DELETE", GROUP):
            raise FeishuError(code, "refused")
        return await answer(method, path, **kwargs)

    monkeypatch.setattr(card.fake, "call", refuse)
    assert await card.click("confirm") == "work_task_group_dissolve_failed"
    # 任务还连着这个群，进展照发。
    assert card.row.chat_id == "oc_task_group"
    assert said in (await _shown(db_session))[-1]
    assert not await db_session.scalar(
        select(WorkTaskEvent.id).where(WorkTaskEvent.human_text.like("%确认解散了这件事的群%"))
    )
    # 这张卡作废：飞书那边之后补好了，旧卡上再点也不会突然把群解散。
    monkeypatch.setattr(card.fake, "call", answer)
    assert await card.click("confirm") == "expired"
    assert card.deletes() == [] and card.row.chat_id == "oc_task_group"
