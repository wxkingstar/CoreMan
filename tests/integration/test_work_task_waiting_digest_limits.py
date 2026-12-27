"""每日「等你处理」汇总卡：没有卡、只写着等他的事也列；件数、方案、停用的人、发送时段各有分寸。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from coreman.core.db.models import User, WorkTask
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import service, waiting_digest
from tests.integration.test_work_task_approval import PLAN
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _use
from tests.integration.test_work_task_waiting_digest import TEN, _age, _cards, _text, _todo
from tests.integration.test_work_task_waits import _ends, _lead

HOUR = timedelta(hours=1)


async def _handed(db_session, giver: User, person: User, title: str, hours: int = 3) -> WorkTask:
    """派给他、已经等了一阵的一件事。"""
    row = await service.create(
        db_session, giver, title=title, assignee=service.Assignee("human", person.id)
    )
    await _age(db_session, row, hours)
    return row


# ---- 停下来等他补充、没有卡 ---------------------


@pytest.mark.parametrize("named", [True, False])
async def test_a_task_waiting_for_material_without_a_card_is_listed(
    db_session, monkeypatch, named: bool
):
    """牵头的员工写了「还缺」就停下：没有可点的卡，之后只有每天的汇总还会提醒他。"""
    s = await _lead(db_session, monkeypatch)
    await _ends(s, s.turn, "还缺：最新的价目表")
    assert (s.row.status, s.row.waiting_on["kind"], s.row.ask) == ("waiting", "human", None)
    who = s.row.principal_user_id
    if named:
        who = s.alice.id  # 写明在等谁的，发给他，不发给代表人
        s.row.waiting_on = {**s.row.waiting_on, "user_id": str(who)}
    else:
        s.row.waiting_on = {k: v for k, v in s.row.waiting_on.items() if k != "user_id"}
    # 早就建了、刚刚才停下：从停下时算起。
    s.row.created_at = utcnow() - timedelta(days=2)
    await db_session.commit()
    now = utcnow()
    assert await waiting_digest.collect(db_session, now + HOUR) == {}  # 刚停下有即时提醒
    ((to, (item,)),) = (await waiting_digest.collect(db_session, now + 3 * HOUR)).items()
    assert to == (s.lead.id, who)
    assert (item.verb, item.row.id) == ("等你处理", s.row.id)
    text = _text([item], await db_session.get(User, who))
    assert "等补充：最新的价目表" in text and f"/work-tasks/{s.row.code}" in text
    # 只能去看了再说：没有「已完成」可点。
    assert f"done:{s.row.id}" not in text


async def test_only_followed_tasks_that_stopped_as_a_whole_are_listed(db_session, monkeypatch):
    """不跟进的闲聊里问了一句、子任务卡住交回了牵头的：都不算停在他手上。"""
    lead, _, alice, _, staff, turn, _, row = await _group(db_session, monkeypatch)
    chat = await service.create(
        db_session, alice, title="问一句", assignee=service.Assignee("bot", staff[0].id)
    )
    waiting = {"kind": "human", "human_text": "等补充：哪个月的", "user_id": str(alice.id)}
    chat.status, chat.waiting_on, chat.tracked = "waiting", waiting, False
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {"title": "改页面", "brief": "b", "assignee": {"type": "bot", "id": str(staff[0].id)}},
    )
    step = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    step.status, step.waiting_on = "waiting", waiting
    await db_session.commit()
    later = utcnow() + 3 * HOUR
    assert await waiting_digest.collect(db_session, later) == {}
    # 跟进的事没有调度员牵头也列。
    chat.tracked = True
    await db_session.commit()
    ((to, (item,)),) = (await waiting_digest.collect(db_session, later)).items()
    assert to == (lead.id, alice.id) and item.row.id == chat.id
    # 已经又做起来了：不再算停在他手上。
    chat.status = "in_progress"
    await db_session.commit()
    assert await waiting_digest.collect(db_session, later) == {}


# ---- 卡上写什么 ---------------------


async def test_ten_items_are_shown_and_the_rest_are_counted(db_session, monkeypatch):
    _, _, alice, _, _, _, _, _ = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    for n in range(12):
        await _handed(db_session, alice, carol, f"第{n:02d}件", hours=30 - n)
    await db_session.commit()
    assert await waiting_digest.tick(db_session, TEN, BASE) == 1
    (item,) = await _cards(db_session)
    text = json.dumps(item.payload["card"], ensure_ascii=False)
    # 总数写全，列等得最久的 10 件，其余给个去处。
    assert "有 12 件事在等你处理" in text
    assert [f"第{n:02d}件" in text for n in range(12)] == [True] * 10 + [False] * 2
    assert f"还有 2 件，[在任务页查看全部]({BASE}/work-tasks)" in text


async def test_exactly_ten_items_leave_nothing_out(db_session, monkeypatch):
    _, _, alice, _, _, _, _, _ = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    rows = [await _handed(db_session, alice, carol, f"第{n:02d}件") for n in range(10)]
    ((_, items),) = (await waiting_digest.collect(db_session, utcnow())).items()
    text = _text(items, carol)
    assert all(row.title in text for row in rows) and "还有" not in text


async def test_a_plan_waits_for_his_approval_not_for_his_work(db_session, monkeypatch):
    lead, _, _, _, staff, turn, _, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {
            "title": "改测试库状态",
            "brief": "编号见附件",
            "assignee": {"type": "human", "id": str(carol.id)},
            "proposal": {**PLAN, "bot_id": str(staff[0].id)},
        },
    )
    assert made.get("code"), made
    plan = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    await _age(db_session, plan, 3)
    todo = await _todo(db_session, row, lead, turn, carol)
    await _age(db_session, todo, 5)
    ((_, items),) = (await waiting_digest.collect(db_session, utcnow())).items()
    assert [(i.row.id, i.verb) for i in items] == [(todo.id, "等你做完"), (plan.id, "等你批准")]
    text = _text(items, carol)
    # 批准只认那张方案卡：汇总上不能直接点完成。
    assert f"done:{plan.id}" not in text and f"done:{todo.id}" in text


# ---- 发给谁、什么时候发 ---------------------


async def test_people_who_left_or_have_no_feishu_get_no_card(db_session, monkeypatch):
    _, _, alice, _, _, _, _, _ = await _group(db_session, monkeypatch)
    gone = await _person(db_session, "gone")
    carol = await _person(db_session, "carol")
    web_only = User(login_name="dave", display_name="dave", email="dave@example.test")
    db_session.add(web_only)
    await db_session.flush()
    for person in (gone, web_only, carol):
        await _handed(db_session, alice, person, f"给{person.login_name}的")
    gone.status = "disabled"
    await db_session.commit()
    # 另外两位跳过，不耽误发给她。
    assert await waiting_digest.tick(db_session, TEN, BASE) == 1
    assert [item.target for item in await _cards(db_session)] == [{"user_id": "ou_carol"}]


@pytest.mark.parametrize(
    ("at", "sent"),
    [
        (datetime(2099, 12, 3, 1, 59, 59, tzinfo=UTC), 0),
        (datetime(2099, 12, 3, 2, 0, tzinfo=UTC), 1),
        (datetime(2099, 12, 3, 2, 29, 59, tzinfo=UTC), 1),
        (datetime(2099, 12, 3, 2, 30, tzinfo=UTC), 0),
        (datetime(2099, 12, 3, 7, 0, tzinfo=UTC), 0),
    ],
    ids=["9:59", "10:00", "10:29", "10:30", "15:00"],
)
async def test_a_missed_morning_is_not_made_up_for_later(db_session, monkeypatch, at, sent):
    """10 点起半小时内没发成（例如正在发布）就等第二天，不在下午补一张。"""
    _, _, alice, bob, _, _, _, _ = await _group(db_session, monkeypatch)
    await _handed(db_session, alice, bob, "开通权限")
    await db_session.commit()
    assert await waiting_digest.tick(db_session, at, BASE) == sent
    assert len(await _cards(db_session)) == sent
