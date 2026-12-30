"""派给人的事只有一张卡，一直留到他点「已完成」：没有「接受」这一步，也能交给 AI 试试。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import BotAllowedUser, OutboxItem, Setting, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import aftercare, approval, by_hand, cards, flow, service, view
from tests.integration.test_work_task_approval import (
    PLAN,
    _answer,
    _card,
    _child,
    _proposed,
    _queued,
    _use,
)
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_stuck import _person, _started
from tests.integration.test_work_task_subtasks import BASE, _fresh, _setup

DO = {
    "title": "寄出样品",
    "brief": "按清单打包三件样品",
    "human_only": "要到仓库打包",
    "human_reason": "offline",
}


async def _handed(db_session, **extra: Any):
    """上级员工派给 bob 一件只能由人做的事，在等结果。"""
    lead, helper, alice, parent, turn = await _setup(db_session)
    bob = await _person(db_session, lead, "bob", "ou_b")
    task = {**DO, "assignee": {"type": "human", "id": str(bob.id)}, **extra}
    made = await _use(db_session, parent, lead, turn, "create_task", task)
    assert "code" in made, made
    await _use(db_session, parent, lead, turn, "wait_for", {})
    await _finish_runs(db_session, parent)
    return lead, helper, alice, bob, parent, turn, await _child(db_session, made)


def _labels(row: WorkTask) -> list[str]:
    return [o["label"] for o in service.options_of(row, row.ask)]


async def _made_on_the_web(db_session, **extra: Any):
    lead, _, alice, _, _ = await _setup(db_session)
    bob = await _person(db_session, lead, "bob", "ou_b")
    db_session.add(Setting(key=cards.NOTIFIER_SETTING, value=str(lead.id)))
    row = await service.create(
        db_session,
        alice,
        title="整理名单",
        assignee=service.Assignee("human", bob.id),
        **extra,
    )
    await db_session.commit()
    return lead, alice, bob, row


# ---- 卡上写什么、点「已完成」 ------------------------------------------------------------------


async def test_the_card_says_why_a_person_and_what_happens_next(db_session):
    lead, _, _, bob, parent, turn, child = await _handed(db_session)
    assert _labels(child) == ["已完成", "收到", "交给 AI 试试", "不该我做", "不用做"]
    text = str(cards.ask_card(child, child.ask, BASE))
    assert "按清单打包三件样品" in text and "目前只能由你执行：线下动作：要到仓库打包" in text
    assert f"做完点「已完成」，{lead.name}会接着推进「出上周经营周报」" in text
    assert "接受" not in text and "拒绝" not in text


async def test_the_card_names_the_next_step_the_lead_wrote(db_session):
    lead, _, alice, parent, turn = await _setup(db_session)
    await _use(
        db_session, parent, lead, turn, "update_task", {"detail": "先寄样", "plan": ["发上架公告"]}
    )
    task = {**DO, "assignee": {"type": "human", "id": str(alice.id)}}
    child = await _child(
        db_session, await _use(db_session, parent, lead, turn, "create_task", task)
    )
    assert "接着做：发上架公告" in child.ask["why"]


async def test_done_hands_the_result_back_to_the_lead(db_session):
    lead, _, _, bob, parent, _, child = await _handed(db_session)
    before = len(await _queued(db_session, parent))
    await _answer(db_session, child, bob, service.DONE)
    assert child.status == "done" and child.ask is None
    # 没写结果说明：照样算，交回时写明没写，上级自己核对。
    assert "没写结果说明" in child.summary
    turns = await _queued(db_session, parent)
    assert len(turns) == before + 1 and "没写结果说明" in turns[-1].payload["work_note"]


@pytest.mark.parametrize("review", [True, False])
async def test_done_goes_to_review_only_when_it_is_required(db_session, review: bool):
    _, alice, bob, row = await _made_on_the_web(db_session, review_required=review)
    assert ("验收" in row.ask["why"]) is review
    await _answer(db_session, row, bob, service.DONE, "放进共享表了")
    if review:
        assert row.status == "review" and row.ask["to_user_id"] == str(alice.id)
    else:
        assert row.status == "done"
        told = await db_session.scalar(
            select(OutboxItem).where(OutboxItem.target["user_id"].astext == "ou_a")
        )
        assert "已完成：放进共享表了" in str(told.payload["card"])


# ---- 交给 AI 试试 -----------------------------------------------------------------------------


async def test_try_ai_starts_the_employee_as_the_person_who_clicked(db_session):
    lead, _, _, bob, _, _, child = await _handed(db_session)
    await _answer(db_session, child, bob, service.TRY_AI, "地址在清单里")
    child = await _fresh(db_session, child)
    assert child.assignee_bot_id == lead.id and child.assignee_user_id is None
    assert child.principal_user_id == bob.id
    (turn,) = await _queued(db_session, child)
    assert turn.user_id == bob.id
    note = turn.payload["work_note"]
    assert "先核对现状" in note and "背景可能过期" in note and "地址在清单里" in note
    # 合并、发布仍要走各自的卡；当时写的原因也带上。
    assert "合并卡、发布卡" in note and "要到仓库打包" in note


async def test_try_ai_goes_back_to_the_dispatcher_who_split_the_work(db_session):
    """调度员自己不动手：交回它在推的上级任务，由它以点的人的身份派给合适的员工。"""
    lead, helper, alice, parent, turn = await _setup(db_session)
    lead.group_role = "dispatcher"
    bob = await _person(db_session, lead, "bob", "ou_b")
    task = {**DO, "assignee": {"type": "human", "id": str(bob.id)}}
    made = await _use(db_session, parent, lead, turn, "create_task", task)
    child = await _child(db_session, made)
    again = {
        "title": "试着寄样品",
        "brief": "先核对",
        "assignee": {"type": "bot", "id": str(helper.id)},
        "on_behalf_of": str(bob.id),
    }
    refused = await _use(db_session, parent, lead, turn, "create_task", again)
    assert refused["error"]  # 他还没点，不能用他的身份
    await _use(db_session, parent, lead, turn, "wait_for", {})
    await _finish_runs(db_session, parent)
    # 先写过一句话（已经交回过一次），再点也算新的结果。
    await _answer(db_session, child, bob, service.OTHER, "我这周出差")
    parent = await _fresh(db_session, parent)
    parent.status, parent.waiting_on = "waiting", {"kind": "task", "codes": [child.code]}
    await db_session.commit()
    await _answer(db_session, child, bob, service.TRY_AI)
    # 叫醒它的那一轮还没开始：后点的并进去，不另叫一轮。
    (woken,) = await _queued(db_session, parent)
    note = woken.payload["work_note"]
    assert "我这周出差" in note
    assert "交给 AI 试试" in note and str(bob.id) in note and "cancel_task" in note
    assert child.assignee_bot_id is None and child.ask is None
    started = await _child(
        db_session, await _use(db_session, parent, lead, turn, "create_task", again)
    )
    assert started.principal_user_id == bob.id
    # 他自己点的「交给 AI 试试」：不算借他的身份，测试系统照样直接写。
    made_event = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == started.id, WorkTaskEvent.kind == "created"
        )
    )
    assert "lent" not in made_event.agent_detail


async def test_without_an_employee_he_can_use_there_is_no_such_button(db_session):
    lead, alice, bob, row = await _made_on_the_web(db_session)
    assert "交给 AI 试试" not in _labels(row)  # 没有建它的员工，也没有默认调度员
    lead.group_role = "dispatcher"
    await db_session.flush()
    row.ask = await service.hand_card(db_session, row, bob.id, "alice")
    assert _labels(row) == [
        "已完成",
        "收到",
        "交给 AI 试试",
        "转给别人",
        "不该我做",
        "不用做",
    ]
    db_session.add(BotAllowedUser(bot_id=lead.id, user_id=alice.id))
    await db_session.flush()
    row.ask = await service.hand_card(db_session, row, bob.id, "alice")
    assert "交给 AI 试试" not in _labels(row)


async def test_shipping_work_never_offers_try_ai(db_session):
    lead, alice, bob, row = await _made_on_the_web(db_session)
    lead.group_role = "dispatcher"
    await db_session.flush()
    for text in ("合并 PR 并发布到正式环境", "把代码发布到生产"):
        row.title = text
        row.ask = await service.hand_card(db_session, row, bob.id, "alice")
        assert "交给 AI 试试" not in _labels(row), text
        with pytest.raises(service.WorkTaskError, match="没有这个选项"):
            await service.answer(db_session, row, bob, ask_id=row.ask["id"], option=service.TRY_AI)


async def test_try_ai_that_cannot_start_leaves_the_card_with_him(db_session):
    lead, _, _, bob, _, _, child = await _handed(db_session)
    db_session.add(BotAllowedUser(bot_id=lead.id, user_id=child.principal_user_id))
    await db_session.commit()
    await _answer(db_session, child, bob, service.TRY_AI)
    child = await _fresh(db_session, child)
    assert child.assignee_user_id == bob.id and child.assignee_bot_id is None
    assert "没能交给 AI 员工" in child.ask["noted"] and "已完成" in _labels(child)


# ---- 我自己做 -------------------------------------------------------------------------------


async def test_doing_a_planned_one_himself_leaves_a_done_card(db_session):
    lead, _, alice, bob, parent, turn, child = await _proposed(db_session)
    assert _labels(child) == ["同意，交给 AI 做", "我自己做", "不同意"]
    await _answer(db_session, child, bob, service.ACCEPT)
    assert child.status == "in_progress" and child.ask["own"] is True
    assert _labels(child)[0] == "已完成"
    text = str((await _card(db_session, child, child.ask["id"])).payload["card"])
    assert "已完成" in text and PLAN["action"] in text and PLAN["verify"] in text
    await _answer(db_session, child, bob, service.DONE, "改好了")
    assert child.status == "done" and child.summary == "改好了"


async def test_every_other_way_of_doing_it_himself_leaves_one_too(db_session):
    """指派给自己、验收退回、重开：人手上的事都有一张带「已完成」的卡。"""
    lead, alice, bob, row = await _made_on_the_web(db_session, review_required=True)
    own = await service.create(
        db_session, alice, title="自己的事", assignee=service.Assignee("human", alice.id)
    )
    assert own.status == "in_progress" and _labels(own) == ["已完成", "不用做"]

    await _answer(db_session, row, bob, service.DONE, "好了")
    await _answer(db_session, row, alice, "reject", "少了两家")
    assert row.status == "in_progress" and row.ask["to_user_id"] == str(bob.id)
    assert "已完成" in _labels(row) and "少了两家" in row.ask["said"]

    await _answer(db_session, row, bob, service.DONE, "补齐了")
    await _answer(db_session, row, alice, "pass")
    assert row.status == "done"
    await service.reopen(db_session, row, alice, "又多了一家")
    assert row.status == "in_progress" and "已完成" in _labels(row)
    assert "又多了一家" in row.ask["said"]


# ---- 早先的数据 ------------------------------------------------------------------------------


async def test_cards_sent_before_still_work(db_session):
    """线上已经发出去的卡：存的是「接受 / 拒绝」，点接受等于自己做，换成带「已完成」的卡。"""
    lead, alice, bob, row = await _made_on_the_web(db_session)
    asked = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    row.ask = {
        "id": "old",
        "kind": "accept",
        "to_user_id": str(bob.id),
        "question": "alice把「整理名单」交给你，接不接？",
        "options": [{"key": "accept", "label": "接受"}, {"key": "decline", "label": "拒绝"}],
        "other": True,
        "human_only": "账号只有他有",
        "why": "",
        "context": "",
        "created_at": asked,
    }
    await db_session.commit()
    # 网页、重画的卡片按现在的说法显示；早先自由写的原因照样看得到。
    shown = view.ask_out(row, {}, bob)
    assert shown["question"] == "alice把「整理名单」交给你"
    assert [o["label"] for o in shown["options"]] == [
        "已完成",
        "收到",
        "转给别人",
        "不该我做",
        "不用做",
    ]
    text = str(cards.ask_card(row, row.ask, BASE))
    assert "目前只能由你执行：账号只有他有" in text and "接不接" not in text

    await _card_sent(db_session, row)
    await _answer(db_session, row, bob, "accept")
    assert row.status == "in_progress" and _labels(row)[0] == "已完成"
    assert row.ask["since"] == asked  # 停留时间从交到他手上算
    # 同一张新卡上再收到「接受」（例如命令行重放）：不动。
    before = row.ask
    await service.answer(db_session, row, bob, ask_id=row.ask["id"], option="accept")
    assert row.ask == before


async def _card_sent(db_session, row) -> None:
    db_session.add(
        OutboxItem(
            bot_id=row.origin_bot_id or (await db_session.scalar(select(OutboxItem.bot_id))),
            platform="feishu",
            kind="send",
            dedupe_key=f"work-task:{row.id}:ask:{row.ask['id']}",
            target={"user_id": "ou_b"},
            payload={"card": {}, "_feishu_message_id": "om_old"},
            status="sent",
        )
    )
    await db_session.commit()


@pytest.mark.parametrize("label", ["处理好了", "做完了"])
async def test_old_stuck_cards_read_done(db_session, label: str):
    _, row, _, alice, _, _ = await _started(db_session)
    row.status, row.waiting_on = "waiting", {"kind": "human", "user_id": str(alice.id)}
    row.ask = {
        **service.ask_handle(alice.id, "没有写权限"),
        "options": [{"key": "handled", "label": label}],
        "why": f"处理好后点「{label}」，或写一句补充，AI 员工会接着做",
    }
    shown = view.ask_out(row, {}, alice)
    assert [o["label"] for o in shown["options"]] == ["已完成", "不该我做", "不用做"]
    assert label not in shown["why"] and label not in str(cards.ask_card(row, row.ask, BASE))
    await _answer(db_session, row, alice, "handled")
    assert row.ask is None


async def test_work_in_hand_without_a_card_can_be_completed(db_session):
    _, alice, bob, row = await _made_on_the_web(db_session)
    row.status, row.ask = "in_progress", None
    await service.complete(db_session, row, bob, "")
    assert row.status == "done"


# ---- 卡住了 ----------------------------------------------------------------------------------


async def test_a_stuck_card_says_what_to_do_and_where(db_session):
    bot, row, turn, alice, bob, _ = await _started(db_session)
    args = {
        "reason": "没有写权限",
        "handler_id": str(bob.id),
        "human_only": "只有管理员能开",
        "human_reason": "account",
    }
    refused = await _use(db_session, row, bot, turn, "report_stuck", args)
    assert refused["error"] and "todo" in refused["message"]
    where = "权限管理页 https://example.com/admin/perm，搜执行账号"
    ok = await _use(
        db_session,
        row,
        bot,
        turn,
        "report_stuck",
        {**args, "todo": "给执行账号开写权限", "where": where},
    )
    assert ok.get("ok"), ok
    service.stuck(
        row,
        "没有写权限",
        handler=bob,
        candidates=[],
        human_only="要本人账号或权限：只有管理员能开",
        steps={"todo": "给执行账号开写权限", "where": where},
    )
    card = cards.ask_card(row, row.ask, BASE)
    text = str(card)
    assert "要你做：给执行账号开写权限" in text and "去哪做：权限管理页" in text
    assert "https://example.com/admin/perm'" in text  # 有链接的能直接点开
    assert "做完点「已完成」" in text
    assert _labels(row) == ["已完成", "不该我做", "不用做"]


# ---- 合并、发布绕不过去 ------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["title", "brief", "human_only"])
async def test_shipping_is_not_handed_out_as_work(db_session, where: str):
    lead, _, alice, parent, turn = await _setup(db_session)
    task = {**DO, "assignee": {"type": "human", "id": str(alice.id)}, where: "请他合并 PR 并发布"}
    refused = await _use(db_session, parent, lead, turn, "create_task", task)
    assert refused["error"] and "合并或发布代码" in refused["message"]


async def test_a_stuck_card_cannot_ask_him_to_ship(db_session):
    bot, row, turn, alice, bob, _ = await _started(db_session)
    args = {
        "reason": "等着合并",
        "human_only": "要他点",
        "human_reason": "account",
        "todo": "把 PR 合并后发布到正式环境",
        "where": "https://example.com/o/web/pull/1",
    }
    # 没有上级调度员替它去问：让它自己发合并卡、发布卡。
    refused = await _use(db_session, row, bot, turn, "report_stuck", args)
    assert refused["error"] and "ask_human" in refused["message"]
    # 牵头的是调度员、它做的是子任务：交回去问。
    top = await _root_led_by_dispatcher(db_session, bot, alice)
    row.parent_id = row.root_id = top.id
    await db_session.commit()
    refused = await _use(db_session, row, bot, turn, "report_stuck", args)
    assert refused["error"] and "submit_result" in refused["message"]


async def _root_led_by_dispatcher(db_session, bot, person) -> WorkTask:
    row = await service.create(db_session, person, title="上线新页面")
    row.assignee_bot_id = row.dispatcher_bot_id = bot.id
    await db_session.flush()
    return row


async def test_a_todo_after_delivery_cannot_be_shipping(db_session):
    lead, _, alice, parent, turn = await _setup(db_session)
    item = {
        "kind": "todo",
        "to_id": str(alice.id),
        "text": "把 PR 合并后发布到正式环境",
        "human_only": "要他点",
        "human_reason": "account",
    }
    # 正在交付的员工：说「用 submit_result 交回」是让它原地打转。
    with pytest.raises(aftercare.Invalid) as refused:
        await aftercare.parse(db_session, [item], alice.id, lead.id)
    assert "合并或发布代码" in str(refused.value) and "ask_human" in str(refused.value)
    assert "submit_result" not in str(refused.value)
    ok = {**item, "text": "把样品寄出去"}
    (parsed,) = await aftercare.parse(db_session, [ok], alice.id, lead.id)
    assert parsed["human_only"] == "要本人账号或权限：要他点"


@pytest.mark.parametrize(
    "text",
    [
        "代码已经合并到 main，请到后台填链接",
        "功能已经发布到正式环境，请在后台给三件商品换图",
        "PR #12 已合并并发布到正式环境，请核对首页",
        "PR 上周合并了，去仓库打包",
        "活动页昨天上线到正式环境了，请拍三张实物图",
        "来自上一件事的结果：首页已修好并发布到正式环境，PR #3 已合并",
        "不用合并代码，只要在后台点一下开关",
        "新功能的合并请求已经合并到主干，去仓库打包",
    ],
)
async def test_what_already_shipped_is_only_background(db_session, text: str):
    """背景里写「已经合并、已经发布」是常事：不拦，「交给 AI 试试」也照样出。"""
    lead, _, alice, parent, turn = await _setup(db_session)
    by_hand.refuse_shipping([text])
    task = {**DO, "brief": text, "assignee": {"type": "human", "id": str(alice.id)}}
    child = await _child(
        db_session, await _use(db_session, parent, lead, turn, "create_task", task)
    )
    assert "交给 AI 试试" in _labels(child)


@pytest.mark.parametrize(
    "text",
    [
        "请他合并 PR 并发布",
        "合并 PR 并发布到正式环境",
        "测试已经通过，把 PR 合并到 main",
        "预发已发布，请接着发布到正式环境",
        "已合并的 PR 发布到正式环境",
        "PR 已合并，发布到正式环境",
        "已评审的 PR 合并到主干",
        "可以把代码发布到生产了",
        "合并了 PR 再发布到正式环境",
        "该发布到正式环境了",
    ],
)
def test_what_still_has_to_ship_is_refused(text: str):
    with pytest.raises(approval.Invalid, match="合并或发布代码"):
        by_hand.refuse_shipping([text])


@pytest.mark.parametrize(
    "text",
    [
        "在 prod 执行 PR #12 的迁移\n连 prod 库执行 0012.sql；执行好之后平台再发布到 prod",
        "确认 PR #12 发布到 prod 跑完，把线上版本号发回来",
        "先建表，建好才能发布到 prod",
        "PR #12 已合并到 main，发布到 prod 前先执行",
        "合并 PR #12 之前先在 staging 建好表",
        "确认发布跑完、拿到发布记录和线上版本号",
    ],
)
async def test_a_step_before_or_after_shipping_can_be_handed_out(db_session, text: str):
    """平台让先派人执行表结构改动、确认发布跑完：写明先后、请他核对的，不是要他去合并发布。"""
    lead, _, alice, parent, turn = await _setup(db_session)
    task = {**DO, "brief": text, "assignee": {"type": "human", "id": str(alice.id)}}
    child = await _child(
        db_session, await _use(db_session, parent, lead, turn, "create_task", task)
    )
    assert child.assignee_user_id == alice.id


@pytest.mark.parametrize(
    "text",
    [
        "先在 prod 建好表，然后发布到 prod",
        "执行好之后发布到 prod",
        "确认后发布到 prod",
        "确认无误发布到 prod 跑完",
        "确认 PR #12 发布到 prod 完成后合并 PR #13",
        "上线前把 PR #12 合并到 main",
        "合并当前 PR #12 到 main",
        "合并 PR #12 并在上线前检查",
        "请把代码发布到 prod 今天下班前",
        "要你本人登录才能发布到 prod",
        "在运维平台发布到 prod",
        "平台发布到 prod 之后你把 PR #13 合并",
    ],
)
def test_shipping_hidden_behind_an_order_is_still_refused(text: str):
    with pytest.raises(approval.Invalid, match="只写他那一步"):
        by_hand.refuse_shipping([text])


async def test_a_title_cannot_mention_everyone(db_session):
    """上级的标题、计划写进卡上那句说明：里面的标签和记号按原样显示，不当真。"""
    lead, _, alice, parent, turn = await _setup(db_session)
    parent.title = "周报 <at id=all></at> [点我](https://example.com)"
    await db_session.commit()
    task = {**DO, "assignee": {"type": "human", "id": str(alice.id)}}
    child = await _child(
        db_session, await _use(db_session, parent, lead, turn, "create_task", task)
    )
    assert "<at id=all>" not in str(cards.ask_card(child, child.ask, BASE))


async def test_a_question_cannot_be_completed_or_tried(db_session):
    """合并卡、发布卡、提问都是问题：不能点「已完成」收掉，也不能当任务派出去。"""
    lead, _, alice, parent, turn = await _setup(db_session)
    asked = await _use(
        db_session,
        parent,
        lead,
        turn,
        "ask_human",
        {
            "question": "退货口径按哪个？",
            "options": ["A", "B"],
            "context": "c",
            "must": "only_he",
            "to_user_id": str(alice.id),
        },
    )
    question = await _child(db_session, asked)
    question.ask = {**question.ask, "merge": {"pr_url": "https://example.com/o/web/pull/1"}}
    for option in (service.DONE, service.TRY_AI, service.ACCEPT):
        with pytest.raises(service.WorkTaskError, match="没有这个选项"):
            await service.answer(
                db_session, question, alice, ask_id=question.ask["id"], option=option
            )
    with pytest.raises(service.WorkTaskError, match="不能点「已完成」"):
        await service.complete(db_session, question, alice, "合了")
    with pytest.raises(service.WorkTaskError, match="不能当任务派"):
        await service.assign(
            db_session, question, alice, service.Assignee("human", lead.created_by)
        )


# ---- 为什么只能由人做 --------------------------------------------------------------------------


async def test_why_only_a_person_needs_a_kind(db_session):
    lead, helper, alice, parent, turn = await _setup(db_session)
    task = {**DO, "assignee": {"type": "human", "id": str(alice.id)}}
    refused = await _use(
        db_session, parent, lead, turn, "create_task", {**task, "human_reason": ""}
    )
    assert refused["error"] and "线下动作" in refused["message"]
    # 说 AI 试过做不了：写明谁试的、报什么错，没试过的先去试。
    failed = {**task, "human_reason": "ai_failed", "human_only": "接口不让改"}
    refused = await _use(db_session, parent, lead, turn, "create_task", failed)
    assert refused["error"] and "tried_by" in refused["message"]
    failed |= {"tried_by": helper.name, "tried_error": "403 forbidden"}
    child = await _child(
        db_session, await _use(db_session, parent, lead, turn, "create_task", failed)
    )
    assert (
        child.ask["human_only"] == "AI 试过做不了：接口不让改（数据助手试过，报错：403 forbidden）"
    )


async def test_the_answer_is_recorded_as_done_by_him(db_session):
    lead, _, _, bob, _, _, child = await _handed(db_session)
    await _answer(db_session, child, bob, service.DONE, "单号 123")
    event = await db_session.scalar(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == child.id, WorkTaskEvent.kind == "delivered")
        .order_by(WorkTaskEvent.id.desc())
    )
    assert event.human_text == "bob已完成：单号 123" and event.agent_detail["by"] == str(bob.id)
    assert "单号 123" in await flow._child_result(db_session, child)


async def test_everything_he_writes_reaches_the_lead(db_session):
    """卡一直留在他手上，他可能写好几句：每一句都交回上级，不只第一句。"""
    lead, _, _, bob, parent, turn, child = await _handed(db_session)
    parent.dispatcher_bot_id = lead.id
    await db_session.commit()
    await _answer(db_session, child, bob, service.OTHER, "少一件样品")
    parent = await _fresh(db_session, parent)
    parent.status, parent.waiting_on = "waiting", {"kind": "task", "codes": [child.code]}
    await db_session.commit()
    await _answer(db_session, child, bob, service.OTHER, "找到了，明天寄")
    (woken,) = await _queued(db_session, parent)
    assert "少一件样品" in woken.payload["work_note"] and "明天寄" in woken.payload["work_note"]
    assert "已完成" in _labels(child)
