"""问人次数不算合并卡与批准发布；排队期间代表人换了，补充的话照样交给执行员工。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from coreman.core.db.models import Task, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import agent_tools, merge_review, service
from tests.integration.test_work_task_delivery import PR, PREVIEW, REVIEW
from tests.integration.test_work_task_execution import _run
from tests.integration.test_work_task_stuck import _fresh, _started
from tests.integration.test_work_task_subtasks import BASE, _setup


async def test_merge_cards_and_release_approvals_do_not_count_toward_the_lead_ask_cap(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, _, _, parent, turn = await _setup(db_session)
    parent.source, parent.dispatcher_bot_id = "dispatch", lead.id
    await db_session.flush()
    monkeypatch.setattr(agent_tools, "MAX_ASKS_PER_LEAD_CHAIN", 2)
    monkeypatch.setattr(agent_tools, "MAX_OPEN_CHILDREN", 50)

    async def opened(url, *, http=None):
        return merge_review.PullRequest(title="t", head="a" * 40, state="open", merged=False)

    monkeypatch.setattr(merge_review, "read", opened)

    async def ask(args):
        return await agent_tools.invoke(
            db_session,
            parent,
            lead,
            "ask_human",
            {"question": "怎么定？", "context": "背景", "must": "only_he", **args},
            chat_task_id=turn.id,
            base_url=BASE,
        )

    merge = {"pr_url": PR, "preview_url": PREVIEW, **REVIEW}
    RELEASE = {"release_repo": "https://github.com/acme/web", "release_env": "prod"}
    assert "code" in await ask(merge)
    assert "code" in await ask(RELEASE)
    assert "code" in await ask({})
    assert "code" in await ask({})
    refused = await ask({})
    assert refused["error"] == "ask_limit_reached" and refused["stop"] is False
    assert "合并、发布、验收、讨论结论和只填 settled 的不算" in refused["message"]
    assert "report_stuck" in refused["message"] and "release_repo" in refused["message"]
    # 用完了也照样能问合并、批准发布。
    assert "code" in await ask(merge)
    assert "code" in await ask(RELEASE)


async def test_asks_are_not_refused_for_how_many_a_person_already_has_pending(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """一个人手上待回答的事再多也照样能问到他：防刷屏靠每条任务链的问人次数。"""
    lead, _, _, parent, turn = await _setup(db_session)
    parent.source, parent.dispatcher_bot_id = "dispatch", lead.id
    await db_session.flush()
    monkeypatch.setattr(agent_tools, "MAX_OPEN_CHILDREN", 50)
    for _ in range(7):
        asked = await agent_tools.invoke(
            db_session,
            parent,
            lead,
            "ask_human",
            {"question": "怎么定？", "context": "背景", "must": "only_he"},
            chat_task_id=turn.id,
            base_url=BASE,
        )
        assert "code" in asked, asked
    pending = (
        await db_session.scalars(select(WorkTask).where(WorkTask.parent_id == parent.id))
    ).all()
    assert len({str((row.ask or {}).get("to_user_id")) for row in pending}) == 1
    assert len(pending) == 7


async def _texts(db_session, row: WorkTask) -> list[str]:
    return [
        e.human_text
        for e in await db_session.scalars(
            select(WorkTaskEvent).where(WorkTaskEvent.work_task_id == row.id)
        )
    ]


async def test_supplement_queued_before_the_principal_changed_still_runs(
    db_engine, db_session, monkeypatch
):
    """alice 叫它的那一轮还在排队，bob 的补充把代表人换成了 bob：alice 的这一轮照样交给它。"""
    bot, row, turn, alice, bob, _ = await _started(db_session)
    service.drive(row, bob.id)
    await db_session.commit()
    done, _ = await _run(db_engine, db_session, monkeypatch, "好的，我接着查")
    assert done.id == turn.id and done.status == "succeeded", (done.error_code, done.error_message)
    row = await _fresh(db_session, row)
    assert "没交出去" not in str((row.waiting_on or {}).get("human_text") or "")
    texts = await _texts(db_session, row)
    assert any("排队期间换了" in t for t in texts), texts


async def test_supplement_from_someone_else_after_the_principal_was_pinned_goes_as_discussion(
    db_engine, db_session, monkeypatch
):
    """排队之后代表人固定成了技术负责人 bob：alice 的话按讨论交给员工，不以谁的身份做事。"""
    bot, row, turn, alice, bob, _ = await _started(db_session)
    row.principal_user_id, row.principal_pinned = bob.id, True
    await db_session.commit()
    done, request = await _run(db_engine, db_session, monkeypatch, "收到，这是背景信息")
    assert done.status == "succeeded", (done.error_code, done.error_message)
    stored = await db_session.get(Task, turn.id, populate_existing=True)
    assert stored.payload["work_mode"] == "discussion"
    assert stored.payload["work_speakers"] == [str(alice.id)]
    row = await _fresh(db_session, row)
    assert row.principal_user_id == bob.id
    assert "没交出去" not in str((row.waiting_on or {}).get("human_text") or "")
    assert "不以任何人的身份做事" in str(request)
    texts = await _texts(db_session, row)
    assert any("按讨论交给" in t for t in texts), texts
