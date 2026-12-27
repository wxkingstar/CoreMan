"""同一件事上两处同时动手：都由下往上锁任务，先到的算数，后到的看到结果，不会互相等死。"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, text

from coreman.core.db.models import Bot, InboundEvent, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    agent_tools,
    cards,
    github_hooks,
    handover,
    retest,
    service,
    tools,
    wakeups,
)
from coreman.runtime.worker import work_task_cards
from tests.api.conftest import login_existing
from tests.integration import test_work_task_retest as retests
from tests.integration.lockstep import at_once
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_group_manage import _group, _use
from tests.integration.test_work_task_group_owners import _discussion
from tests.integration.test_work_task_progress import GROUP, _setup, _tool


def _row(row_id: int) -> Any:
    return select(WorkTask.id).where(WorkTask.id == row_id)


async def _click(db_session, bot, user: str, chat: str, action: dict[str, Any]) -> InboundEvent:
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="group",
        chat_id=chat,
        sender_platform_user_id=f"ou_{user}",
        payload={"card_action": action},
        reply_context={"chat_id": chat, "message_id": "om_card"},
    )
    db_session.add(event)
    await db_session.commit()
    return event


async def _handled(db_engine, bot_id: uuid.UUID, event_id: int) -> str:
    """一个工作进程处理这次点击。"""
    async with make_session_factory(db_engine)() as session:
        bot, event = await session.get(Bot, bot_id), await session.get(InboundEvent, event_id)
        ctx: Any = SimpleNamespace(public_base_url=BASE)
        action = event.payload["card_action"]
        result = await work_task_cards.handle(session, ctx, bot, event, action)
        await session.commit()
        return result


@pytest.mark.parametrize("web_first", [True, False])
async def test_web_answer_and_group_click_on_the_same_question(
    client, app, db_engine, db_session, web_first
):
    """网页上答、群里进展卡上点同一个问题：先到的生效，后到的看到已经答过了。"""
    lead, _, alice, root = await _setup(db_session)
    ask = {"question": "作废还是放宽？", "options": ["作废", "放宽"], "context": "背景"}
    asked = await _tool(db_session, root, lead, "ask_human", {**ask, "must": "only_he"})
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    keep, change = (o["key"] for o in child.ask["options"][:2])
    ask_id, code = child.ask["id"], child.code
    action = {
        "task_id": cards.card_task_id(root),
        "event_key": cards.PROGRESS_EVENT,
        "level": f"{ask_id}:{change}",
        "selected": {},
    }
    event = await _click(db_session, lead, "alice", GROUP, action)
    await login_existing(client, db_session, alice)

    async def web() -> int:
        body = {"ask_id": ask_id, "option": keep, "text": ""}
        return (await client.post(f"/api/admin/work-tasks/{code}/answer", json=body)).status_code

    calls = [web(), _handled(db_engine, lead.id, event.id)]
    if not web_first:
        calls.reverse()
    results = await at_once(db_engine, _row(child.id), *calls)
    assert results == ([200, "stale"] if web_first else ["answered", 409])


@pytest.mark.parametrize("name", ["propose_plan", "cancel_task"])
async def test_agreeing_while_the_lead_changes_the_same_card(
    client, app, db_engine, db_session, monkeypatch: pytest.MonkeyPatch, name: str
):
    """他正点着同意，牵头的调度员又汇总出新结论、或要取消这张卡：点过的照记，新结论另发一张。"""
    lead, cipher, alice, _, _, _, _, row = await _group(db_session, monkeypatch)
    talk = await _discussion(db_session, row, alice, [alice])
    plan = {"summary": "页面改名", "plan": "派开发员工改", "reporter": str(alice.id)}
    first = await _use(db_session, row, lead, cipher, talk, "propose_plan", plan)
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == first["code"]))
    if name == "cancel_task":
        talk.payload = {k: v for k, v in talk.payload.items() if k != "work_mode"}
    talk.status = "running"
    action = {
        "task_id": cards.card_task_id(question),
        "event_key": cards.EVENT_KEY,
        "level": f"{question.ask['id']}:o1",
        "selected": {},
    }
    event = await _click(db_session, lead, "alice", row.chat_id, action)
    token = tools.issue_capability(
        app.state.cipher, task_id=talk.id, bot_id=lead.id, actor_id=alice.id, kind="chat"
    )
    args = (
        {**plan, "summary": "图标也换掉"}
        if name == "propose_plan"
        else {"code": first["code"], "reason": "不用问了"}
    )
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}

    async def tool() -> dict[str, Any]:
        reply = await client.post(
            tools.API_PATH,
            json={**call, "params": {"name": name, "arguments": args}},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert reply.status_code == 200, reply.text
        return reply.json()["result"]

    clicked, made = await at_once(
        db_engine, _row(question.id), _handled(db_engine, lead.id, event.id), tool()
    )

    assert clicked == "answered"
    await db_session.refresh(question)
    assert (question.status, question.ask) == ("done", None)
    said = made["content"][0]["text"]
    if name == "cancel_task":
        assert made["isError"] and "已经结束了" in said
        return
    assert not made["isError"] and first["code"] not in said, said
    cards_open = await db_session.scalars(
        select(WorkTask).where(WorkTask.parent_id == row.id, WorkTask.status == "todo")
    )
    (new,) = [c for c in cards_open if (c.ask or {}).get("plan")]
    assert "图标也换掉" in new.ask["context"]


async def _approvals_decided(session) -> int:
    return await wakeups.decided(session, ref="A-1", requester="", status="approved", now=utcnow())


async def _progress_asked(session) -> int:
    root_id = await session.scalar(select(WorkTask.id).where(WorkTask.parent_id.is_(None)))
    return len(await wakeups.check_now(session, root_id, utcnow()))


async def _merge_cards(session) -> int:
    return len(await github_hooks._merge_questions(session, "o/r", 7, lock=True))


@pytest.mark.parametrize("many", [_approvals_decided, _progress_asked, _merge_cards])
async def test_changing_several_subtasks_while_the_whole_is_stopped(db_engine, db_session, many):
    """一次要改好几件子任务的（审批有了结果、GitHub 上批准），碰上整件事正被停掉：都做得完。"""
    _, _, _, root = await _setup(db_session)
    rows = [
        WorkTask(
            title=f"第 {n} 件",
            status="waiting",
            waiting_on={"kind": service.APPROVAL, "human_text": "等审批", "approval": {}},
            ask={"id": f"a{n}", "merge": {"pr_url": "https://github.com/o/r/pull/7"}},
            parent_id=root.id,
            root_id=root.id,
            depth=1,
        )
        for n in (1, 2)
    ]
    db_session.add_all(rows)
    await db_session.commit()
    code, lowest = root.code, min(r.id for r in rows)

    async def several() -> int:
        async with make_session_factory(db_engine)() as session:
            count = await many(session)
            await session.commit()
            return count

    async def stops() -> str:
        async with make_session_factory(db_engine)() as session:
            await handover.lock_below(session, code)
            await session.commit()
            return "stopped"

    assert await at_once(db_engine, _row(lowest), several(), stops()) == [2, "stopped"]


def test_delivering_locks_the_subtasks_first() -> None:
    """交付会收掉没人答的清理问题：先锁自己再锁它，会和正在答它的人互相等死。"""
    assert agent_tools.changes_below("submit_result", {"result": "做完了"})
    assert not agent_tools.changes_below("report_stuck", {})


async def test_sending_a_retest_while_someone_clicks_on_that_card(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """平台正要派人复测，有人同时在动那张卡、接着要锁整件事：复测照样派出去。"""
    latest, others = retest._latest, []

    async def clicking(question_id: int, holding: asyncio.Event) -> None:
        async with make_session_factory(db_engine)() as session, asyncio.timeout(15):
            row = await session.get(WorkTask, question_id, with_for_update=True)
            holding.set()
            async with make_session_factory(db_engine)() as probe:
                while not await probe.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity"
                        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                    )
                ):
                    await probe.rollback()
                    await asyncio.sleep(0.01)
            await session.get(WorkTask, row.parent_id, with_for_update=True)
            await session.commit()

    async def meanwhile(session, question_id, commits):
        found = await latest(session, question_id, commits)
        if not others:
            holding = asyncio.Event()
            others.append(asyncio.create_task(clicking(question_id, holding)))
            await holding.wait()
        return found

    monkeypatch.setattr(retest, "_latest", meanwhile)
    case, question = await retests._shipping(db_session, monkeypatch)
    await asyncio.gather(*others)
    assert len(await retests._retests(case, question)) == 1
