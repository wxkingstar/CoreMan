"""截止提醒按处境说该怎么办：等他验收、等他批准、等别人、没人接、没开工、他自己在做、
超期了 AI 员工还没做完，各说各的。"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import OutboxItem, Setting
from coreman.core.work_tasks import cards, due, service
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.worker_helpers import seed_bot


def _texts(node: Any) -> list[str]:
    """卡上每个按钮写的字。"""
    if isinstance(node, list):
        return [text for item in node for text in _texts(item)]
    if not isinstance(node, dict):
        return []
    if node.get("tag") == "button":
        return [node["text"]["content"]]
    return [text for item in node.values() for text in _texts(item)]


def _place(row, how: str, bot, alice, bob) -> None:
    """把事情摆成这种处境；拿着这件事的人（收提醒的）一直是 alice。"""
    row.assignee_bot_id, row.status, row.claimed_at = bot.id, "in_progress", datetime.now(UTC)
    human = {"kind": "human", "human_text": "卡住了：要开权限"}
    if how in ("her_review", "his_review"):
        row.status = "review"
        row.reviewer_user_id = alice.id if how == "her_review" else bob.id
    elif how == "her_approval":
        row.assignee_bot_id, row.assignee_user_id, row.status = None, alice.id, "todo"
        plan = {"bot_id": str(bot.id), "bot_name": bot.name, "action": "清掉旧数据"}
        row.ask = service.ask_accept(row, alice.id, bot.name, proposal=plan)
    elif how == "handed_to_her":
        row.assignee_bot_id, row.assignee_user_id, row.status = None, alice.id, "todo"
        row.ask = service.ask_accept(row, alice.id, bot.name)
    elif how == "waits_for_him":
        row.status, row.waiting_on = "waiting", {**human, "user_id": str(bob.id)}
    elif how == "nobody_named":
        row.status, row.waiting_on = "waiting", human
    elif how == "not_started":
        row.status, row.claimed_at, row.start_mode = "todo", None, "manual"
    elif how == "she_does_it":
        row.assignee_bot_id, row.assignee_user_id = None, alice.id


@pytest.mark.parametrize(
    ("how", "advice", "button"),
    [
        ("her_review", "等你验收：去任务页看交付结果，通过或退回", "去处理"),
        ("his_review", "在等bob处理，可以催一下；来不及就延期", "看进展"),
        ("her_approval", "等你批准：在卡片或任务页上选一项", "去处理"),
        ("handed_to_her", "做完在卡片或任务页上点「已完成」；做不完就延期", "去处理"),
        ("waits_for_him", "在等bob处理，可以催一下；来不及就延期", "看进展"),
        ("nobody_named", "卡住了，没指定谁来处理：去任务页看看找谁", "去处理"),
        ("not_started", "销售还没开工：去任务页点「开工」", "去处理"),
        ("she_does_it", "做完在任务页点「已完成」；做不完就延期", "看进展"),
        ("bot_overdue", "销售还没做完：去任务页看看进展；需要更多时间就延期", "看进展"),
    ],
    ids=[
        "her_review",
        "his_review",
        "her_approval",
        "handed_to_her",
        "waits_for_him",
        "nobody_named",
        "not_started",
        "she_does_it",
        "bot_overdue",
    ],
)
async def test_the_reminder_says_what_to_do_in_each_situation(db_session, how, advice, button):
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    alice, bob = await _person(db_session, "alice"), await _person(db_session, "bob")
    db_session.add(Setting(key=cards.NOTIFIER_SETTING, value=str(bot.id)))
    now = datetime.now(UTC)
    row = await service.create(db_session, alice, title="对账", due_at=now + timedelta(hours=30))
    _place(row, how, bot, alice, bob)
    await db_session.commit()

    # AI 员工在做的只在超期后才提醒，其余的快到期就提醒。
    later = timedelta(hours=31 if how == "bot_overdue" else 10)
    assert await due.tick(db_session, now + later, BASE) == 1
    await db_session.commit()
    sent = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert sent.target == {"user_id": "ou_alice"}
    card = sent.payload["card"]
    said = re.search(r"\*\*怎么办\*\*：(.*)", card["body"]["elements"][0]["content"])
    assert said is not None and said[1].startswith(advice), said
    assert _texts(card["body"]) == [button, "延期 1 天", "延期 3 天"]
