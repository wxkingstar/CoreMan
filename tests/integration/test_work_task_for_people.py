"""派给人的事：要做什么直接写在卡上，直到他点「已完成」；请他定的事不当任务派。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import OutboxItem, WorkTask
from coreman.core.work_tasks import cards, flow, progress, service
from tests.integration import test_work_task_progress as group
from tests.integration.test_work_task_approval import (
    PLAN,
    _answer,
    _card,
    _child,
    _use,
)
from tests.integration.test_work_task_stuck import _person
from tests.integration.test_work_task_subtasks import BASE, _setup

TODO = "1. 打开 https://example.com/admin 的「社媒账号」\n2. 填好链接后保存，回一句「已填」"
# 卡上不露长地址。
SHOWN = TODO.replace("https://example.com/admin", "[#链接](https://example.com/admin)")


def _task(person: Any, **extra: Any) -> dict[str, Any]:
    return {
        "title": "后台填社媒链接",
        "brief": TODO,
        "assignee": {"type": "human", "id": str(person.id)},
        "human_only": "后台账号只有他有",
        "human_reason": "account",
        **extra,
    }


def _todo(card: Any) -> list[str]:
    """卡上「要你做的」写了什么；没有这一块时是空的。"""
    elements = card if isinstance(card, list) else card["body"]["elements"]
    return [
        panel["elements"][0]["content"]
        for panel in elements
        if panel["tag"] == "collapsible_panel"
        and panel["header"]["title"]["content"].startswith("**要你做的**")
        and panel["expanded"]
    ]


async def _closed(db_session, row: WorkTask, ask_id: str) -> dict[str, Any]:
    item = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-task:{row.id}:ask:{ask_id}:closed")
    )
    return item.payload["card"]


async def test_the_card_says_what_to_do_until_it_is_done(db_session):
    lead, _, alice, parent, turn = await _setup(db_session)
    made = await _use(db_session, parent, lead, turn, "create_task", _task(alice))
    child = await _child(db_session, made)
    ask_id = child.ask["id"]
    sent = await _card(db_session, child, ask_id)
    assert _todo(sent.payload["card"]) == [SHOWN]
    assert "目前只能由你执行：要本人账号或权限：后台账号只有他有" in str(sent.payload["card"])

    await _answer(db_session, child, alice, "accept")
    # 早先的卡上点了「接受」：原来的卡改成结果，换一张带「已完成」的，「要你做的」写在新卡上。
    closed = await _closed(db_session, child, ask_id)
    assert "alice：我自己做" in str(closed) and _todo(closed) == []
    again = await _card(db_session, child, child.ask["id"])
    assert _todo(again.payload["card"]) == [SHOWN] and "已完成" in str(again.payload["card"])


async def test_a_long_one_says_where_the_rest_is(db_session):
    lead, _, alice, parent, turn = await _setup(db_session)
    long = {**_task(alice), "brief": "例" * 3001}
    child = await _child(
        db_session, await _use(db_session, parent, lead, turn, "create_task", long)
    )
    (panel,) = [e for e in cards.ask_elements(child, child.ask) if e["tag"] == "collapsible_panel"]
    assert "全文见任务页" in panel["header"]["title"]["content"]
    assert panel["elements"][0]["content"] == "例" * 3000 + "…"


async def test_turning_it_down_leaves_nothing_to_do(db_session):
    lead, _, alice, parent, turn = await _setup(db_session)
    made = await _use(db_session, parent, lead, turn, "create_task", _task(alice))
    child = await _child(db_session, made)
    ask_id = child.ask["id"]
    await _card(db_session, child, ask_id)
    await _answer(db_session, child, alice, "decline", "没有账号")
    assert _todo(await _closed(db_session, child, ask_id)) == []


async def test_answering_in_his_own_words_moves_it_to_the_new_card(db_session):
    lead, _, alice, parent, turn = await _setup(db_session)
    made = await _use(db_session, parent, lead, turn, "create_task", _task(alice))
    child = await _child(db_session, made)
    ask_id = child.ask["id"]
    await _card(db_session, child, ask_id)
    await _answer(db_session, child, alice, service.OTHER, "明天上午填")
    assert _todo(await _closed(db_session, child, ask_id)) == []
    again = await _card(db_session, child, child.ask["id"])
    assert _todo(again.payload["card"]) == [SHOWN]


@pytest.mark.parametrize("taker", ["alice", "carol"])
async def test_when_someone_else_does_it_his_card_no_longer_says_so(db_session, taker: str):
    """管事的人自己接过去，或改派给了别人：原来那张卡上不再写「要你做的」。"""
    lead, _, alice, parent, turn = await _setup(db_session)
    bob = await _person(db_session, lead, "bob", "ou_b")
    carol = await _person(db_session, lead, "carol", "ou_c")
    made = await _use(db_session, parent, lead, turn, "create_task", _task(bob))
    child = await _child(db_session, made)
    before = child.ask
    await _card(db_session, child, before["id"])
    to = {"alice": alice, "carol": carol}[taker]
    await service.assign(db_session, child, alice, service.Assignee("human", to.id))
    await flow.settle(
        db_session,
        child,
        before_ask=before,
        before_status="todo",
        actor_id=alice.id,
        base_url=BASE,
    )
    assert child.assignee_user_id == to.id
    assert _todo(await _closed(db_session, child, before["id"])) == []


async def test_doing_it_himself_after_it_came_back(db_session):
    """在私聊里请 AI 员工建的事没人接、退回来了：提出人选「我自己做」，卡上写着要做什么。"""
    lead, _, alice, _, _ = await _setup(db_session)
    bob = await _person(db_session, lead, "bob", "ou_b")
    row = await service.create(
        db_session,
        alice,
        title="后台填社媒链接",
        brief=TODO,
        source="chat",
        origin_bot_id=lead.id,
        assignee=service.Assignee("human", bob.id),
    )
    await _answer(db_session, row, bob, "decline", "没有账号")
    ask_id = row.ask["id"]
    await _card(db_session, row, ask_id)
    await _answer(db_session, row, alice, service.SELF)
    assert _todo(await _closed(db_session, row, ask_id)) == []
    again = await _card(db_session, row, row.ask["id"])
    assert _todo(again.payload["card"]) == [SHOWN] and "已完成" in str(again.payload["card"])


async def test_in_a_group_the_step_links_to_what_to_do_when_taken_long_ago(db_session):
    lead, helper, alice, root = await group._setup(db_session)
    made = await group._tool(db_session, root, lead, "create_task", _task(alice))
    child = await _child(db_session, made)
    rendered = await progress.render(db_session, root, BASE)
    assert rendered is not None and _todo(rendered.card) == [SHOWN]
    link = f"[要做什么]({BASE}/work-tasks/{child.code})"
    assert link not in str(rendered.card)

    # 早先接下、没有卡的事。
    child.status, child.ask = "in_progress", None
    await db_session.flush()
    # AI 员工在做的步骤不带这个链接。
    made = await group._tool(
        db_session, root, lead, "create_task", group._subtask(helper, "核对页脚")
    )
    (await _child(db_session, made)).status = "in_progress"
    rendered = await progress.render(db_session, root, BASE)
    assert rendered is not None and _todo(rendered.card) == []
    lines = str(rendered.card).split("\\n")
    assert [("后台填社媒链接" in line) for line in lines if link in line] == [True]
    assert str(rendered.card).count("[要做什么]") == 1


async def test_when_the_card_is_too_big_only_the_longest_one_moves_out(db_session):
    """一张卡上好几件事：放不下时先让最长的去任务页看，别的还写在卡上。"""
    lead, _, alice, root = await group._setup(db_session)
    briefs = ["短" * 1100, "长" * 2900, "中" * 1400, "再" * 1200]
    for n, brief in enumerate(briefs):
        task = _task(alice, title=f"第{n}件", brief=brief)
        assert (await group._tool(db_session, root, lead, "create_task", task)).get("code")
    rendered = await progress.render(db_session, root, BASE)
    assert rendered is not None and _todo(rendered.card) == [briefs[0], *briefs[2:]]
    assert str(rendered.card).count("要你做的全文见任务页") == 1


async def test_a_plan_to_agree_to_shows_the_plan_only(db_session):
    lead, helper, alice, parent, turn = await _setup(db_session)
    task = _task(alice, proposal=PLAN | {"bot_id": str(helper.id)})
    del task["human_only"]
    child = await _child(
        db_session, await _use(db_session, parent, lead, turn, "create_task", task)
    )
    ask_id = child.ask["id"]
    sent = await _card(db_session, child, ask_id)
    assert _todo(sent.payload["card"]) == [] and PLAN["action"] in str(sent.payload["card"])
    # 选了「我自己做」：要照着做的写在卡上。
    await _answer(db_session, child, alice, "accept")
    again = await _card(db_session, child, child.ask["id"])
    assert _todo(again.payload["card"]) == [SHOWN] and PLAN["action"] in str(again.payload["card"])


async def test_agreeing_leaves_the_work_to_the_employee(db_session):
    lead, helper, alice, parent, turn = await _setup(db_session)
    task = _task(alice, proposal=PLAN | {"bot_id": str(helper.id)})
    del task["human_only"]
    child = await _child(
        db_session, await _use(db_session, parent, lead, turn, "create_task", task)
    )
    ask_id = child.ask["id"]
    await _card(db_session, child, ask_id)
    await _answer(db_session, child, alice, service.DELEGATE)
    assert _todo(await _closed(db_session, child, ask_id)) == []


async def test_what_a_colleague_wrote_stays_on_the_task_page(db_session):
    """同事在网页上派的，正文是人写的：分行、标题照样画，标签不当真，@ 不到人。"""
    lead, _, alice, _, _ = await _setup(db_session)
    bob = await _person(db_session, lead, "bob", "ou_b")
    row = await service.create(
        db_session,
        alice,
        title="整理名单",
        brief="## 步骤\n<at id=all></at> 看这里",
        assignee=service.Assignee("human", bob.id),
    )
    assert row.ask["kind"] == "accept"
    assert _todo(cards.ask_elements(row, row.ask)) == ["## 步骤\n‹at id=all›‹/at› 看这里"]
    # 在私聊里请 AI 员工建的，简报是它写的：照样画。
    row.source, row.brief = "chat", TODO
    assert _todo(cards.ask_elements(row, row.ask)) == [SHOWN]
    row.brief = ""
    assert _todo(cards.ask_elements(row, row.ask)) == []


@pytest.mark.parametrize(
    "said",
    [
        "要你定的事：是用 A 还是 B",
        "两个问题请一起定",
        "这 6 处都还没改，请逐处选",
        "请回答 3 点",
        "请你确认两件事",
        "动正式数据要你同意",
        "是否同意现在补发",
    ],
)
async def test_a_decision_is_asked_not_handed_out(db_session, said: str):
    lead, helper, alice, parent, turn = await _setup(db_session)
    task = _task(alice, brief=f"背景写在前面。\n{said}")
    refused = await _use(db_session, parent, lead, turn, "create_task", task)
    assert refused["error"] and "用 ask_human 问" in refused["message"]
    # 他点头就由 AI 员工去做的写了方案，照常派。
    plan = {**task, "human_only": "", "proposal": PLAN | {"bot_id": str(helper.id)}}
    assert (await _use(db_session, parent, lead, turn, "create_task", plan)).get("code")


@pytest.mark.parametrize("where", ["title", "summary", "human_only"])
async def test_it_does_not_matter_where_the_decision_is_written(db_session, where: str):
    lead, _, alice, parent, turn = await _setup(db_session)
    task = _task(alice, **{where: "业务取舍只能由他定"})
    refused = await _use(db_session, parent, lead, turn, "create_task", task)
    assert refused["error"] and "「由他定」是在请他定" in refused["message"]


@pytest.mark.parametrize(
    "said", ["请定期看一眼", "需求方已经同意，照执行单跑", "数字对不上就停下，把输出贴回来"]
)
async def test_work_to_be_done_by_hand_is_still_handed_out(db_session, said: str):
    lead, _, alice, parent, turn = await _setup(db_session)
    task = _task(alice, brief=said)
    assert (await _use(db_session, parent, lead, turn, "create_task", task)).get("code")
