"""调度员能先定的先做、发给他看（ask_human 只填 settled）：不等他答，他改了平台交回照着改。
停下来等人答的要写明为什么非他定不可（must）；等人的和 AI 员工在做的分开数，互不占名额。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import InboundEvent, OutboxItem, Task, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools, cards, delivery, service, view, waiting_digest
from coreman.runtime.worker import work_task_cards
from tests.integration.test_work_task_progress import (
    BASE,
    GROUP,
    _blocks,
    _person,
    _progress_items,
    _setup,
    _subtask,
    _subtitle,
    _tool,
)
from tests.integration.whose_helpers import needs

NOTICE: dict[str, Any] = {
    "question": "列表页的两处细节",
    "context": "需求里没写这两处，不影响接口",
    "settled": [
        {
            "question": "默认排序",
            "decision": "按更新时间倒序",
            "basis": "现有列表都这样排",
            "others": ["按创建时间倒序"],
        },
        {"question": "空状态文案", "decision": "暂无数据", "basis": "沿用现有文案"},
    ],
}
QUESTION = {"question": "退货口径按哪个？", "options": ["A", "B"], "context": "背景"}


def _deep(node: Any) -> Iterator[dict[str, Any]]:
    """卡上所有的元素，表单和折叠面板里的也算。"""
    if isinstance(node, dict):
        if node.get("tag"):
            yield node
        for value in node.values():
            yield from _deep(value)
    elif isinstance(node, list):
        for value in node:
            yield from _deep(value)


def _nodes(item: OutboxItem, tag: str) -> list[dict[str, Any]]:
    return [n for n in _deep(item.payload["card"]["body"]["elements"]) if n["tag"] == tag]


async def _child(db_session, made: dict[str, Any]) -> WorkTask:
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert child is not None
    return child


async def _own_card(db_session, child: WorkTask) -> OutboxItem:
    """单独发的那张卡。"""
    item = await db_session.scalar(
        select(OutboxItem).where(
            OutboxItem.dedupe_key.like(f"work-task:{child.id}:ask:%"), OutboxItem.kind == "send"
        )
    )
    assert item is not None
    return item


async def _notice(db_session, root, lead, **extra: Any) -> tuple[WorkTask, OutboxItem]:
    made = await _tool(db_session, root, lead, "ask_human", {**NOTICE, **extra})
    assert "不用等他" in made.get("next", ""), made
    child = await _child(db_session, made)
    return child, await _own_card(db_session, child)


async def _submit(
    db_session,
    lead,
    item: OutboxItem,
    user: str = "alice",
    *,
    picks: dict[str, str] | None = None,
    notes: dict[str, str] | None = None,
    text: str = "",
) -> str:
    """点「提交修改」：没动过的下拉带着默认值、输入框是空的，和飞书回传的表单一样。"""
    (button,) = _nodes(item, "button")
    selected: dict[str, list[str]] = {}
    for field in _nodes(item, "select_static"):
        key = field["name"].rsplit("_", 1)[1]
        selected[field["name"]] = [(picks or {}).get(key, field["initial_option"])]
    for field in _nodes(item, "input"):
        key = field["name"].rsplit("_", 1)[1]
        typed = (notes or {}).get(key, "") if field["name"].startswith("note_") else text
        selected[field["name"]] = [typed]
    clicked = InboundEvent(
        bot_id=lead.id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="group",
        chat_id=GROUP,
        sender_platform_user_id=f"ou_{user}",
        payload={},
        reply_context={"chat_id": GROUP, "message_id": "om_notice"},
    )
    db_session.add(clicked)
    await db_session.flush()
    out = await work_task_cards.handle(
        db_session,
        SimpleNamespace(public_base_url=BASE),
        lead,
        clicked,
        {**button["behaviors"][0]["value"], "selected": selected},
    )
    await db_session.commit()
    return out


async def _resumed(db_session, root) -> list[Task]:
    return list(
        await db_session.scalars(
            select(Task).where(
                Task.session_key == f"work:{root.code}",
                Task.payload["work_trigger"].astext == "resume",
            )
        )
    )


async def _said(db_session, root) -> list[WorkTaskEvent]:
    """记在整件事「经过」里的答复。"""
    return list(
        await db_session.scalars(
            select(WorkTaskEvent).where(
                WorkTaskEvent.work_task_id == root.id, WorkTaskEvent.kind == "answer"
            )
        )
    )


async def test_what_the_lead_settles_goes_out_and_nobody_waits(db_session):
    lead, helper, _, root = await _setup(db_session)
    made = await _tool(db_session, root, lead, "create_task", _subtask(helper, "改列表页"))
    child, item = await _notice(db_session, root, lead)

    # 一建好就是完成：不用他答，编号和别的问题一样挂在这件事下面。
    assert (child.status, child.summary) == ("done", "先定了 2 条，可以改")
    assert child.code == f"{root.code}-Q1" and child.closed_at is not None
    # 发在群里、点他的名；写明定了什么、依据什么，不用回复。
    card = item.payload["card"]
    assert (item.bot_id, item.target) == (lead.id, {"chat_id": GROUP})
    assert card["header"]["title"]["content"] == "先这样定了，不用回复：列表页的两处细节"
    assert card["header"]["subtitle"]["content"] == f"{root.code} {root.title}"
    mention, decided, background, form, tail = card["body"]["elements"]
    assert mention["content"] == "<at id=ou_open_alice></at> 先按推荐定了，正接着往下做："
    assert decided["content"] == (
        "1. 默认排序 → **按更新时间倒序**，依据：现有列表都这样排\n"
        "2. 空状态文案 → **暂无数据**，依据：沿用现有文案"
    )
    assert "需求里没写这两处" in background["content"]
    assert "不用回复" in tail["content"] and f"/work-tasks/{child.code}" in tail["content"]
    # 要改的收在「改一下」里：每条可以改选别的做法、写备注。
    (panel,) = form["elements"]
    assert (form["tag"], panel["tag"], panel["expanded"]) == ("form", "collapsible_panel", False)
    assert [n["text"]["content"] for n in _nodes(item, "div")] == ["1. 默认排序", "2. 空状态文案"]
    first, second = _nodes(item, "select_static")
    assert [o["text"]["content"] for o in first["options"]] == [
        "同意这样定（推荐）",
        "改成「按创建时间倒序」",
        "不同意，备注里写怎么定",
    ]
    assert len(second["options"]) == 2 and first["initial_option"] == "a"
    (button,) = _nodes(item, "button")
    assert button["text"]["content"] == "提交修改"
    value = button["behaviors"][0]["value"]
    assert (value["task_id"], value["event_key"]) == (cards.card_task_id(child), cards.EVENT_KEY)
    assert value["allowed"] == ["ou_alice"]

    # 群里的进展卡：不进「现在要你定」，也不写成在等人；别的卡都没有多发。
    latest = (await _progress_items(db_session, root))[-1]
    assert "**现在要你定**" not in str(latest.payload["card"])
    assert "📌 先定了：列表页的两处细节（alice可以改）" in "\n".join(_blocks(latest))
    assert _subtitle(latest).startswith("进行中")
    keys = set(await db_session.scalars(select(OutboxItem.dedupe_key)))
    assert {k for k in keys if ":progress" not in k} == {item.dedupe_key}

    # 等的只有那件子任务。
    await _tool(db_session, root, lead, "wait_for", {})
    assert root.waiting_on["codes"] == [made["code"]]


async def test_a_long_background_is_folded(db_session):
    """不用他回复的卡：背景长了收起，先看到定了什么。"""
    lead, _, _, root = await _setup(db_session)
    _, item = await _notice(db_session, root, lead, context="这两处需求里没写。" * 50)
    folded = [p for p in _nodes(item, "collapsible_panel") if "**背景**" in str(p["header"])]
    assert [p["expanded"] for p in folded] == [False]


async def test_nothing_left_to_wait_for_when_only_a_notice_is_out(db_session):
    lead, _, _, root = await _setup(db_session)
    await _notice(db_session, root, lead)
    waited = await _tool(db_session, root, lead, "wait_for", {})
    assert waited["error"] == "nothing_to_wait"
    done = await _tool(
        db_session,
        root,
        lead,
        "submit_result",
        {"result": "做完了", "output": "全部内容", "digest": "记要", "report": "汇报"},
    )
    assert done.get("ok"), done


async def test_what_he_changes_goes_back_to_the_lead(db_session):
    lead, _, _, root = await _setup(db_session)
    child, item = await _notice(db_session, root, lead)
    item.status, item.payload = "sent", {**item.payload, "_feishu_message_id": "om_notice"}
    await db_session.commit()

    out = await _submit(
        db_session, lead, item, picks={"q1": "b"}, notes={"q2": "改成「还没有订单」"}, text="尽快"
    )
    assert out == "answered"
    assert (child.status, child.ask, child.summary) == ("done", None, "改了 2 条，有补充：尽快")
    # 单独排一轮交给它：写明是他改的、改成什么、接着怎么办。
    (resumed,) = await _resumed(db_session, root)
    note = resumed.payload["work_note"]
    assert "你先定下、发给他看的事，他改了" in note and "照他改的做" in note
    assert "改成「按创建时间倒序」" in note and "改成「还没有订单」" in note and "尽快" in note
    assert resumed.payload["work_triggered_by"]["children"] == [child.code]
    # 整件事的「经过」里也有，之后几轮看得到。
    (said,) = await _said(db_session, root)
    assert said.human_text == f"alice改了先定下的事（{child.code}）：列表页的两处细节"
    assert "改成「按创建时间倒序」" in said.agent_detail["text"]
    assert "补充：尽快" in said.agent_detail["text"]
    # 原来那张卡改成结果；不能再改第二遍。
    closed = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"{item.dedupe_key}:closed")
    )
    assert closed.target["message_id"] == "om_notice"
    assert "改了 2 条" in str(closed.payload["card"])
    assert await _submit(db_session, lead, item, picks={"q1": "c"}) == "stale"
    assert len(await _resumed(db_session, root)) == 1


async def test_submitting_without_changes_wakes_nobody(db_session):
    lead, _, _, root = await _setup(db_session)
    child, item = await _notice(db_session, root, lead)
    assert await _submit(db_session, lead, item) == "answered"
    assert child.summary == "看过了，没有要改的"
    assert await _resumed(db_session, root) == [] and await _said(db_session, root) == []


async def test_a_single_item_reads_as_one_sentence(db_session):
    lead, _, _, root = await _setup(db_session)
    child, item = await _notice(
        db_session, root, lead, question="默认排序", settled=NOTICE["settled"][:1]
    )
    assert child.summary == "先按「按更新时间倒序」定了，可以改"
    decided = item.payload["card"]["body"]["elements"][1]["content"]
    assert decided.startswith("默认排序 → **按更新时间倒序**")
    # 只写了补充的话也交回去。
    await _submit(db_session, lead, item, text="手机上也要一样")
    assert child.summary == "有补充：手机上也要一样"
    (resumed,) = await _resumed(db_session, root)
    assert "手机上也要一样" in resumed.payload["work_note"]


@pytest.mark.parametrize(
    ("status", "said"),
    [("done", "已经结束"), ("cancelled", "已经结束"), ("review", "在等验收")],
)
async def test_too_late_once_the_whole_thing_is_handed_over(db_session, status: str, said: str):
    lead, _, alice, root = await _setup(db_session)
    child, item = await _notice(db_session, root, lead)
    root.status = status
    await db_session.commit()
    assert await _submit(db_session, lead, item, picks={"q1": "b"}) == "stale"
    assert child.ask is not None and await _resumed(db_session, root) == []
    # 他点的那张卡改成原因，不会以为改成了。
    shown = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("%:card_update"))
    )
    assert said in str(shown.payload["card"])
    # 任务页上也不再给他改。
    assert (await view.detail(db_session, child, alice))["overview"]["asks"] == []


async def test_a_change_during_a_pause_waits_for_the_next_round(db_session):
    lead, _, _, root = await _setup(db_session)
    _, item = await _notice(db_session, root, lead)
    root.status, root.waiting_on = "waiting", {"kind": "paused"}
    await db_session.commit()
    assert await _submit(db_session, lead, item, picks={"q1": "b"}) == "answered"
    # 不替人恢复，只记在经过里。
    assert await _resumed(db_session, root) == [] and root.waiting_on == {"kind": "paused"}
    assert len(await _said(db_session, root)) == 1


async def test_a_change_does_not_skip_what_the_task_itself_is_asking(db_session):
    """整件事自己停在等人批准：先不叫醒它，批准之后那一轮从经过里看得到。"""
    lead, _, alice, root = await _setup(db_session)
    _, item = await _notice(db_session, root, lead)
    root.status, root.waiting_on = "waiting", {"kind": "human", "human_text": "等批准"}
    root.ask = {
        "id": "a1",
        "kind": "approve",
        "options": [],
        "question": "可以清理测试数据吗？",
        "holds": True,
        "to_user_id": str(alice.id),
    }
    await db_session.commit()
    assert await _submit(db_session, lead, item, picks={"q1": "b"}) == "answered"
    assert await _resumed(db_session, root) == [] and root.ask["id"] == "a1"
    assert len(await _said(db_session, root)) == 1


async def test_a_change_leaves_other_waiting_as_it_was(db_session):
    """它停着等别的子任务时他改了：叫它照着改，原来等的那件照旧等。"""
    lead, helper, _, root = await _setup(db_session)
    _, item = await _notice(db_session, root, lead)
    made = await _tool(db_session, root, lead, "create_task", _subtask(helper, "改列表页"))
    assert (await _tool(db_session, root, lead, "wait_for", {}))["ok"]
    assert await _submit(db_session, lead, item, picks={"q1": "b"}) == "answered"
    assert len(await _resumed(db_session, root)) == 1
    assert root.waiting_on["codes"] == [made["code"]]


async def test_either_owner_can_change_it(db_session):
    """开发类合并之前需求负责人、技术负责人谁拍板都算：先定下的也一样，两位都点得动。"""
    lead, _, alice, root = await _setup(db_session)
    bob, carol = await _person(db_session, "bob"), await _person(db_session, "carol")
    root.goal_kind = "development"
    root.owners = {
        "requirement": {"id": str(alice.id), "name": "alice"},
        "tech": {"id": str(bob.id), "name": "bob"},
    }
    await db_session.commit()
    child, item = await _notice(db_session, root, lead)
    (button,) = _nodes(item, "button")
    assert set(button["behaviors"][0]["value"]["allowed"]) == {"ou_alice", "ou_bob"}
    assert not service.can_answer(child, carol)
    assert await _submit(db_session, lead, item, "bob", picks={"q1": "b"}) == "answered"
    (said,) = await _said(db_session, root)
    assert said.human_text.startswith("bob改了先定下的事")


async def test_the_principal_can_change_it_for_him(db_session):
    """问的是群里另一个人：代表人也能代他改，群里的卡点得动。"""
    lead, _, alice, root = await _setup(db_session)
    bob = await _person(db_session, "bob")
    db_session.add(
        InboundEvent(
            bot_id=lead.id,
            platform="feishu",
            platform_msg_id="om_bob",
            kind="message",
            chat_type="group",
            chat_id=GROUP,
            sender_platform_user_id="ou_bob",
            sender_open_id="ou_open_bob",
            payload={},
            reply_context={},
        )
    )
    await db_session.commit()
    child, item = await _notice(db_session, root, lead, to_user_id=str(bob.id))
    (button,) = _nodes(item, "button")
    assert button["behaviors"][0]["value"]["allowed"] == ["ou_bob", "ou_alice"]
    assert service.can_answer(child, alice)


async def test_someone_outside_the_group_gets_it_privately(db_session):
    lead, _, _, root = await _setup(db_session)
    carol = await _person(db_session, "carol")
    _, item = await _notice(db_session, root, lead, to_user_id=str(carol.id))
    assert item.target == {"user_id": "ou_carol"}
    assert item.payload["card"]["body"]["elements"][0]["content"].startswith("先按推荐定了")
    (button,) = _nodes(item, "button")
    assert "allowed" not in button["behaviors"][0]["value"]
    assert await _submit(db_session, lead, item, "carol", picks={"q1": "b"}) == "answered"
    assert len(await _resumed(db_session, root)) == 1


async def test_a_card_that_does_not_fit_still_names_him(db_session):
    lead, _, _, root = await _setup(db_session)
    child, _ = await _notice(db_session, root, lead)
    ask = {**child.ask, "items": child.ask["items"] * 20}
    card = cards.notice_card(child, ask, BASE, root=root, by="调度员", mention="@alice")
    shown = str(card)
    assert "@alice 先按推荐定了，不用回复" in shown and "（共 40 项）" in shown
    assert "请打开任务页查看" in shown and "作答" not in shown and "请你来定" not in shown


async def test_only_the_lead_can_settle_first(db_session):
    """接子任务的员工只填 settled，照旧等他答：它的事由牵头的调度员安排。"""
    lead, helper, _, root = await _setup(db_session)
    made = await _tool(db_session, root, lead, "create_task", _subtask(helper, "改列表页"))
    task = await _child(db_session, made)
    asked = await _tool(db_session, task, helper, "ask_human", NOTICE)
    question = await _child(db_session, asked)
    assert question.status == "todo" and "notice" not in question.ask
    assert "wait_for" in asked["next"]
    latest = (await _progress_items(db_session, root))[-1]
    assert "**现在要你定**" in str(latest.payload["card"])


@pytest.mark.parametrize(
    ("others", "said"),
    [
        (["一", "二", "三"], "最多 2 个"),
        (["长" * 41], "1～40 字"),
        ([" "], "1～40 字"),
        (["一", "一"], "有重复"),
        ("一", "最多 2 个"),
    ],
)
async def test_other_choices_are_checked(db_session, others: Any, said: str):
    lead, _, _, root = await _setup(db_session)
    settled = [{**NOTICE["settled"][1], "others": others}]
    made = await _tool(db_session, root, lead, "ask_human", {**NOTICE, "settled": settled})
    assert made.get("error") and said in made["message"], made


async def test_what_he_never_answered_is_not_his_word(db_session):
    """先定下的他没回过话：不能拿去当他批准过，也不算在等他处理的事。"""
    lead, _, alice, root = await _setup(db_session)
    child, item = await _notice(db_session, root, lead)
    assert await delivery.approver(db_session, root, str(alice.id)) is None
    child.ask = {**child.ask, "created_at": (utcnow() - timedelta(days=2)).isoformat()}
    await db_session.commit()
    mine = {t.code for t in await needs(db_session, alice)}
    assert child.code not in mine
    assert await waiting_digest.collect(db_session, utcnow()) == {}
    # 他改过就是答过。
    await _submit(db_session, lead, item, picks={"q1": "b"})
    who = await delivery.approver(db_session, root, str(alice.id))
    assert who is not None and who.id == alice.id


async def test_the_task_page_lists_it_and_lets_him_change_it(db_session):
    lead, _, alice, root = await _setup(db_session)
    bob = await _person(db_session, "bob")
    child, item = await _notice(db_session, root, lead)
    top = await view.detail(db_session, root, alice)
    # 整件事的页上：列在定过的事里，写明谁定的、定成什么；不算在等人。
    (settled,) = top["overview"]["decisions"]
    assert (settled["notice"], settled["by"]) == (True, "调度员")
    assert settled["answer"] == "默认排序：按更新时间倒序；空状态文案：暂无数据"
    assert top["overview"]["asks"] == [] and top["overview"]["state"] == "running"
    # 它自己那一页：他能改，别人只能看。
    mine = await view.detail(db_session, child, alice)
    (ask,) = mine["overview"]["asks"]
    assert ask["notice"] and ask["can_answer"] and [i["key"] for i in ask["items"]] == ["q1", "q2"]
    # 只能逐条改：没有「其他」，也没有「该问别人」。
    assert [o["key"] for o in ask["options"]] == ["items"] and not ask["other"]
    assert mine["ask"] is None
    assert (await view.detail(db_session, child, bob))["overview"]["asks"] == []

    await _submit(db_session, lead, item, picks={"q1": "b"})
    top = await view.detail(db_session, root, alice)
    (settled,) = top["overview"]["decisions"]
    assert (settled["notice"], settled["by"], settled["answer"]) == (False, "alice", "改了 1 条")


async def test_notices_are_neither_counted_nor_kept_waiting(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """问人的次数用完、等人的名额满了，先定下的照样发得出去。"""
    lead, _, _, root = await _setup(db_session)
    monkeypatch.setattr(agent_tools, "MAX_ASKS_PER_LEAD_CHAIN", 1)
    monkeypatch.setattr(agent_tools, "MAX_OPEN_CHILDREN", 1)
    await _notice(db_session, root, lead)
    asked = await _tool(db_session, root, lead, "ask_human", {**QUESTION, "must": "only_he"})
    assert asked.get("code"), asked  # 上一张不占次数、不占名额
    refused = await _tool(db_session, root, lead, "ask_human", {**QUESTION, "must": "only_he"})
    assert refused["error"] and "只填 settled 发给他看" in refused["message"]
    await _notice(db_session, root, lead)


async def test_what_is_settled_on_the_same_card_is_not_waited_for(db_session):
    """一张卡上又有要问的、又有先定下的：先定下的几条不用等他。"""
    lead, _, _, root = await _setup(db_session)
    item = {"question": "退货口径按哪个？", "options": ["A", "B"], "must": "only_he"}
    both = {**NOTICE, "items": [item]}
    made = await _tool(db_session, root, lead, "ask_human", both)
    assert "settled 的几条不用等，先按你定的做" in made["next"]
    only = {**both, "settled": None, "items": [item, {**item, "question": "退款呢？"}]}
    made = await _tool(db_session, root, lead, "ask_human", only)
    assert "settled" not in made["next"]


async def test_stopping_to_ask_needs_a_reason(db_session):
    lead, helper, _, root = await _setup(db_session)
    items = [
        {"question": "一", "options": ["是", "否"], "must": "risky"},
        {"question": "二", "options": ["是", "否"]},
    ]
    bad: list[tuple[dict[str, Any], str]] = [
        (QUESTION, "要写 must"),
        ({**QUESTION, "must": "我觉得该问"}, "要写 must"),
        # 有推荐就不算判断不出。
        ({**QUESTION, "options": ["A（推荐）", "B"], "must": "unsure"}, "已经写了推荐的"),
        ({"question": "定", "context": "背景", "items": items}, "items 第 2 条要写 must"),
        (
            {
                "question": "定",
                "context": "背景",
                "items": [{**items[0], "recommended": "是", "must": "unsure"}, items[0]],
            },
            "已经写了推荐的",
        ),
    ]
    for args, said in bad:
        made = await _tool(db_session, root, lead, "ask_human", args)
        assert made.get("error") and said in made["message"], made
        assert "放进 settled 发给他看" in made["message"]
    made = await _tool(db_session, root, lead, "ask_human", {**QUESTION, "must": "unsure"})
    asked = await db_session.scalar(
        select(WorkTaskEvent.agent_detail).where(
            WorkTaskEvent.work_task_id == (await _child(db_session, made)).id,
            WorkTaskEvent.kind == "asked",
        )
    )
    assert asked["must"] == "unsure"
    # 接子任务的员工不用写。
    task = await _child(
        db_session,
        await _tool(db_session, root, lead, "create_task", _subtask(helper, "改列表页")),
    )
    assert (await _tool(db_session, task, helper, "ask_human", QUESTION)).get("code")


async def test_waiting_people_do_not_hold_up_the_agents(db_session):
    """等人的问题和 AI 员工在做的分开数，各最多 5 个：问题一直没人答，别的步骤照样派得出去。"""
    lead, helper, _, root = await _setup(db_session)

    async def ask() -> dict[str, Any]:
        return await _tool(db_session, root, lead, "ask_human", {**QUESTION, "must": "only_he"})

    async def hand_out(n: int) -> dict[str, Any]:
        return await _tool(db_session, root, lead, "create_task", _subtask(helper, f"第{n}步"))

    for _ in range(5):
        assert (await ask()).get("code")
    refused = await ask()
    assert refused["error"] and "同时在等人的问题和任务最多 5 个" in refused["message"]
    made = [await hand_out(n) for n in range(5)]
    assert all(m.get("code") for m in made), made
    refused = await hand_out(6)
    assert refused["error"] and "同时在做的子任务最多 5 个" in refused["message"]
    # 派给人的算在等人的名额里：不占 AI 员工的，满了也一样拦。
    person = {
        "title": "开测试账号",
        "brief": "开好写进结果",
        "assignee": {"type": "human", "id": str(root.principal_user_id)},
        "human_only": "账号只有他开得了",
        "human_reason": "account",
    }
    refused = await _tool(db_session, root, lead, "create_task", person)
    assert refused["error"] and "同时在等人的问题和任务最多 5 个" in refused["message"]
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == f"{root.code}-Q1"))
    question.status, question.ask = "done", None
    await db_session.commit()
    assert (await _tool(db_session, root, lead, "create_task", person)).get("code")
    # 停在等人批准的员工没在干活：让出一个名额。
    task = await _child(db_session, made[0])
    task.status, task.waiting_on = "waiting", {"kind": "human", "human_text": "等批准"}
    await db_session.commit()
    assert (await hand_out(7)).get("code")


async def test_everyone_whose_click_counts_can_click_in_the_group(db_session):
    """群里的卡：网关按名单当场拦人，放行名单里的人、合并前能拍板的负责人都要在上面。"""
    lead, _, _, root = await _setup(db_session)
    people = {name: await _person(db_session, name) for name in ("bob", "carol", "dave")}
    people = {f"ou_{name}": person for name, person in people.items()}
    made = await _tool(db_session, root, lead, "ask_human", {**QUESTION, "must": "only_he"})
    question = await _child(db_session, made)
    question.ask = {
        **question.ask,
        "gate": {"repo": "o/r", "approvers": [str(people["ou_bob"].id)]},
        "deciders": [str(people["ou_carol"].id)],
    }
    await db_session.commit()
    await _tool(db_session, root, lead, "update_task", {"detail": "进展", "human_text": "接着做"})
    latest = (await _progress_items(db_session, root))[-1]
    (allowed,) = {
        tuple(value["allowed"])
        for button in _nodes(latest, "button")
        if (value := button["behaviors"][0].get("value") or {})
        .get("level", "")
        .startswith(question.ask["id"])
    }
    # 和「能不能答」一致：不在名单上的点了也不算。
    can = {pid for pid, person in people.items() if service.can_answer(question, person)}
    assert can == {"ou_bob", "ou_carol"} and set(allowed) == {"ou_alice", *can}
