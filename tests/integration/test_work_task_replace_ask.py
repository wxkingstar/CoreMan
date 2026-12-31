"""问人的卡发出去以后内容变了，换一张：旧卡收掉、新卡写明改了什么，刚发的在原来那张上换。"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, update

from coreman.core.db.models import InboundEvent, OutboxItem, Task, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools, cards, view
from coreman.runtime.worker import work_task_cards
from tests.integration.test_work_task_approval import _answer
from tests.integration.test_work_task_github_hooks import NEW_HEAD, _turns
from tests.integration.test_work_task_merge_ready import (  # noqa: F401 用到它的夹具
    HEAD,
    MINUTE,
    _args,
    _call,
    _finish_runs,
    _hub,
    _lead,
    _no_tables,
    _webhook_on,
    check,
    ci,
    maker,
    rests,
    tick,
)
from tests.integration.test_work_task_progress import (
    BASE,
    _mark_sent,
    _progress_items,
    _setup,
    _tool,
)

ASK = {
    "question": "退货口径按哪个？",
    "options": ["甲", "乙"],
    "context": "背景",
    "must": "only_he",
}
NOTE = "多了一个选项"


async def _asked(db, root, lead, **args: Any) -> WorkTask:
    made = await _tool(db, root, lead, "ask_human", {**ASK, **args})
    assert "code" in made, made
    return await _named(db, made["code"])


async def _named(db, code: str) -> WorkTask:
    row = await db.scalar(
        select(WorkTask).where(WorkTask.code == code).execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def _own(db, row: WorkTask) -> list[OutboxItem]:
    """这个问题自己的那几条出站（不含群里的进展卡）。"""
    return list(
        await db.scalars(
            select(OutboxItem)
            .where(OutboxItem.dedupe_key.like(f"work-task:{row.id}:ask:%"))
            .order_by(OutboxItem.id)
        )
    )


def _shown(item: OutboxItem) -> str:
    return json.dumps(item.payload["card"], ensure_ascii=False)


@pytest.fixture
async def private(db_session):
    """不在群里发起的事：问题私聊发给他。"""
    lead, _, alice, root = await _setup(db_session)
    root.chat_id = None
    await db_session.commit()
    return SimpleNamespace(db=db_session, lead=lead, alice=alice, root=root)


async def _sent(s, message_id: str = "om_1", **args: Any) -> WorkTask:
    old = await _asked(s.db, s.root, s.lead, **args)
    (card,) = await _own(s.db, old)
    assert card.target == {"user_id": "ou_alice"}
    await _mark_sent(s.db, card, message_id)
    return old


async def _older(s, row: WorkTask, minutes: int = 11) -> None:
    at = utcnow() - timedelta(minutes=minutes)
    row.ask = {**row.ask, "created_at": at.isoformat()}
    await s.db.commit()


async def test_a_card_just_sent_is_changed_where_it_is(private):
    s = private
    old = await _sent(s)
    held = old.ask["id"]
    new = await _asked(
        s.db, s.root, s.lead, options=["甲", "乙", "丙"], replaces=[old.code], replace_note=NOTE
    )
    (item,) = await _own(s.db, new)
    # 改的是原来那条消息，不另发；旧问题的那张不再另写「已代替」，免得把新的盖掉。
    assert (item.kind, item.target["message_id"]) == ("card_update", "om_1")
    assert f"代替 {old.code}，改了：{NOTE}" in _shown(item) and "丙" in _shown(item)
    old = await _named(s.db, old.code)
    assert [i.kind for i in await _own(s.db, old)] == ["send"]
    assert (old.status, old.ask) == ("cancelled", None)
    event = await s.db.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == old.id, WorkTaskEvent.kind == "cancelled"
        )
    )
    assert event.agent_detail == {"reason": NOTE, "replaced_by": new.code}

    # 平台核对点击时，按收件人和消息编号认得出这张。
    assert item.target["user_id"] == "ou_alice" and item.payload["_feishu_message_id"] == "om_1"

    # 发出去以后，他在这张上点得了新问题；之后收卡改的也是这条消息。
    item.status = "sent"
    await s.db.commit()

    async def click(row: WorkTask, ask_id: str) -> str:
        event = InboundEvent(
            bot_id=s.lead.id,
            platform="feishu",
            platform_msg_id=f"action:{uuid.uuid4()}",
            kind="card_action",
            chat_type="single",
            chat_id="oc_dm",
            sender_platform_user_id="ou_alice",
            payload={},
            reply_context={"chat_id": "oc_dm", "message_id": "om_1"},
        )
        s.db.add(event)
        await s.db.flush()
        action = {
            "task_id": cards.card_task_id(row),
            "event_key": cards.EVENT_KEY,
            "level": f"{ask_id}:o1",
            "selected": {},
        }
        ctx = SimpleNamespace(public_base_url=BASE)
        out = await work_task_cards.handle(s.db, ctx, s.lead, event, action)
        await s.db.commit()
        return out

    # 手慢点到旧按钮：不算数。
    assert await click(old, held) != "answered"
    assert (await _named(s.db, new.code)).status == "todo"
    assert await click(new, new.ask["id"]) == "answered"
    closed = (await _own(s.db, new))[-1]
    assert (closed.kind, closed.target["message_id"]) == ("card_update", "om_1")


async def test_a_card_can_be_changed_again(private):
    s = private
    first = await _sent(s)
    second = await _asked(s.db, s.root, s.lead, replaces=[first.code], replace_note=NOTE)
    (item,) = await _own(s.db, second)
    item.status = "sent"
    await s.db.commit()
    third = await _asked(s.db, s.root, s.lead, replaces=[second.code], replace_note="又改了一处")
    (item,) = await _own(s.db, third)
    assert (item.kind, item.target["message_id"]) == ("card_update", "om_1")
    assert f"代替 {second.code}，改了：又改了一处" in _shown(item)


@pytest.mark.parametrize("why", ["older", "someone_else"])
async def test_otherwise_a_new_card_is_sent_and_the_old_one_points_to_it(private, why):
    s = private
    old = await _sent(s)
    more = {}
    if why == "older":
        await _older(s, old)
    else:
        from tests.integration.test_work_task_progress import _person

        bob = await _person(s.db, "bob")
        await s.db.commit()
        more = {"to_user_id": str(bob.id)}
    new = await _asked(s.db, s.root, s.lead, replaces=[old.code], replace_note=NOTE, **more)
    (item,) = await _own(s.db, new)
    assert item.kind == "send"
    closed = (await _own(s.db, old))[-1]
    assert closed.target["message_id"] == "om_1"
    assert f"已由 {new.code} 代替" in _shown(closed) and f"打开 {new.code}" in _shown(closed)


async def test_several_cards_become_one_and_the_same_entries_are_named(private):
    s = private
    item = {
        "question": "默认排序",
        "options": ["时间", "名称"],
        "recommended": "时间",
        "must": "only_he",
    }
    other = {
        "question": "空状态",
        "options": ["有图", "没图"],
        "recommended": "有图",
        "must": "only_he",
    }
    first = await _sent(s, options=None, must=None, items=[item, other])
    second = await _sent(s, "om_2")
    new = await _asked(
        s.db,
        s.root,
        s.lead,
        options=None,
        must=None,
        items=[item, {**other, "recommended": "没图"}, {**item, "question": "每页几条"}],
        replaces=[first.code, second.code],
        replace_note="两张合成一张",
    )
    assert new.ask["replaces"]["same"] == [1]
    (card,) = await _own(s.db, new)
    assert (card.kind, card.target["message_id"]) == ("card_update", "om_1")
    assert "第 1 条和之前一样" in _shown(card)
    closed = (await _own(s.db, second))[-1]
    assert closed.target["message_id"] == "om_2" and f"已由 {new.code} 代替" in _shown(closed)
    seen = view.ask_out(new, {}, s.alice)["replaces"]
    assert seen == {"codes": [first.code, second.code], "note": "两张合成一张", "same": [1]}


async def test_in_the_group_the_progress_card_is_updated_not_posted_again(db_session):
    lead, _, _, root = await _setup(db_session)
    old = await _asked(db_session, root, lead)
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_card")
    # 平时隔了两分钟再冒出来的问题会另发一张、再 @ 他；换掉的是刚问的那个就不用。
    card.sent_at = utcnow() - timedelta(minutes=5)
    await db_session.commit()
    await _asked(
        db_session, root, lead, options=["甲", "丙"], replaces=[old.code], replace_note=NOTE
    )
    items = await _progress_items(db_session, root)
    assert [i.kind for i in items] == ["send", "card_update"]
    assert f"代替 {old.code}，改了：{NOTE}" in _shown(items[-1])
    # 又问一个新的：照旧另发。
    await _asked(db_session, root, lead, question="还有一件")
    assert [i.kind for i in await _progress_items(db_session, root)][-1] == "send"


async def test_what_cannot_be_replaced_is_refused_and_nothing_changes(private):
    s = private
    old = await _sent(s)

    async def refused(**args: Any) -> str:
        out = await _tool(s.db, s.root, s.lead, "ask_human", {**ASK, **args})
        assert out.get("error") == "invalid_arguments", out
        return out["message"]

    assert "replace_note" in await refused(replaces=[old.code])
    assert "replaces" in await refused(replace_note=NOTE)
    assert "不是你在这件事上问的" in await refused(replaces=["T-9999"], replace_note=NOTE)
    assert "最多 60 字" in await refused(replaces=[old.code], replace_note="长" * 61)
    # 新卡写得不对退回：旧卡原样，还能答。
    assert "选项" in await refused(replaces=[old.code], replace_note=NOTE, options=["长" * 21])
    old = await _named(s.db, old.code)
    assert old.status == "todo" and old.ask
    await _answer(s.db, old, s.alice, "o1")
    assert "已经有结果了" in await refused(replaces=[old.code], replace_note=NOTE)


async def test_the_old_card_no_longer_holds_up_or_wakes_the_task(private):
    s = private
    old = await _sent(s)
    s.root.status = "in_progress"
    s.root.waiting_on = {"kind": "task", "codes": [old.code]}
    await s.db.commit()
    await _asked(s.db, s.root, s.lead, replaces=[old.code], replace_note=NOTE)
    await s.db.refresh(s.root)
    assert old.code not in json.dumps(s.root.waiting_on or {})


def test_the_question_is_locked_before_the_task_above_it():
    assert agent_tools.changes_below("ask_human", {**ASK, "replaces": ["T-1-Q1"]})
    assert not agent_tools.changes_below("ask_human", ASK)


async def _merge_asked(s, **more: Any) -> dict[str, Any]:
    out = await _call(s, "ask_human", **_args(s, **more))
    await s.db.commit()
    await s.db.refresh(s.row)
    return out


@pytest.fixture
async def stale(db_session, monkeypatch):
    """合并卡发出去了，PR 又有新提交、检查没过，要换一张。"""
    s = await _lead(db_session, monkeypatch)
    hub, worker = _hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", "success", 5)]
    old = (await _merge_asked(s))["code"]
    hub.prs[7]["head"] = {"sha": NEW_HEAD}
    hub.checks[NEW_HEAD] = [check("unit", "failure", 8)]
    out = await _merge_asked(
        s, report_commit=NEW_HEAD, replaces=[old], replace_note="修了评审说的问题"
    )
    # 新卡还发不了：旧卡先留着。
    assert out["skipped"] == "checks" and f"{old} 没有换掉" in out["next"], out
    assert (await _named(s.db, old)).status == "todo"
    await _finish_runs(s.db, s.row)
    await s.db.commit()
    await rests(s, worker)
    hub.checks[NEW_HEAD] = [check("unit", "success", 9)]
    return SimpleNamespace(s=s, hub=hub, old=old)


async def test_a_merge_card_waiting_for_checks_replaces_the_old_one_when_it_is_sent(stale):
    s = stale.s
    await ci(s, "success", run=9, head=NEW_HEAD)
    assert await tick(s, stale.hub, 14 * MINUTE) == 1
    new = await s.db.scalar(select(WorkTask).where(WorkTask.ask.has_key("replaces")))
    assert new.ask["replaces"]["codes"] == [stale.old] and new.ask["merge"]
    assert (await _named(s.db, stale.old)).status == "cancelled"
    await s.db.refresh(s.row)
    codes = s.row.waiting_on["codes"]
    assert new.code in codes and stale.old not in codes


async def test_it_is_not_sent_once_the_old_one_was_answered(stale):
    s = stale.s
    waiting = s.row.waiting_on
    old = await _named(s.db, stale.old)
    await _answer(s.db, old, s.bob, "other", "先别合")
    await ci(s, "success", run=9, head=NEW_HEAD)
    # 他的答复先交回牵头的，那一轮结束后登记的那张再发，也发不出去。
    await tick(s, stale.hub, 14 * MINUTE)
    await s.db.execute(
        update(Task).where(Task.session_key == f"work:{s.row.code}").values(status="succeeded")
    )
    await _finish_runs(s.db, s.row)
    s.row.status, s.row.waiting_on = "waiting", waiting
    await s.db.commit()
    await tick(s, stale.hub, 30 * MINUTE)
    assert "pending_cards" not in s.row.delivery
    told = [str(turn.payload) for turn in await _turns(s.db, s.row)]
    assert any(f"{stale.old} 已经有结果了" in one for one in told), told
    assert await s.db.scalar(select(WorkTask).where(WorkTask.ask.has_key("replaces"))) is None
