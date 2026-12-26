"""平台合并、发布的同时，别处也在改同一件事（GitHub 通知、取消、另一个调度进程）：两边的改动都在，
同一张卡只由一个进程做。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.db.models import OutboxItem, User, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import mcp_client
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import ship
from coreman.core.work_tasks.service import WorkTaskError
from tests.integration.lockstep import at_once
from tests.integration.test_work_task_carry import SAND_CARD, _again
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_people_cards import _below, _made_on_the_web, _ship
from tests.integration.test_work_task_ship import (
    ISSUANCE,
    MERGE_CARD,
    RELEASE_CARD,
    _ask,
    _click,
    _resumed,
    _setup,
)
from tests.integration.test_work_task_ship_github import ISSUANCE as GITHUB_ISSUANCE
from tests.integration.test_work_task_ship_github import PROD, SAND, Case, _case, _push
from tests.integration.test_work_task_ship_scope import MIGRATE, SCHEMA, _on_main, _shipping

BLOCKED = text(
    "SELECT count(*) FROM pg_stat_activity"
    " WHERE datname = current_database() AND :pid = ANY(pg_blocking_pids(pid))"
)
# GitHub 通知刚记下的：另一个仓库发布好了。
NEWS = {"env": "sand", "conclusion": "success", "repo": "o/other", "url": "", "run_id": 900}


@dataclass
class Beside:
    waited: bool = False


@asynccontextmanager
async def being_changed(
    engine: AsyncEngine, model: Any, row_id: Any, **values: Any
) -> AsyncIterator[Beside]:
    """别的事务改了这一行、还没提交：里面的操作停在它的锁上（或做完了）才提交。"""
    factory, over, seen = make_session_factory(engine), asyncio.Event(), Beside()

    async def commit_once_awaited(pid: int) -> None:
        async with factory() as probe:
            for _ in range(1000):
                if over.is_set():
                    break
                if await probe.scalar(BLOCKED, {"pid": pid}):
                    seen.waited = True
                    break
                await probe.rollback()
                await asyncio.sleep(0.01)
        await other.commit()

    async with factory() as other:
        pid = await other.scalar(text("SELECT pg_backend_pid()"))
        row = await other.get(model, row_id)
        for name, value in values.items():
            setattr(row, name, value)
        await other.flush()
        committing = asyncio.create_task(commit_once_awaited(pid))
        try:
            yield seen
        finally:
            over.set()
            await committing


def _told(row: WorkTask) -> dict[str, Any]:
    """GitHub 通知往整件事上记了一条。"""
    data = row.delivery or {}
    return {"delivery": {**data, "deployments": [*(data.get("deployments") or []), NEWS]}}


async def _tick(engine: AsyncEngine) -> int:
    return await ship.tick(make_session_factory(engine), utcnow(), ISSUANCE, base_url=BASE)


async def _approved(db_session, monkeypatch: pytest.MonkeyPatch):
    """bob 在合并卡上点了同意，平台还没开始做。"""
    lead, bob, _, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    question = await _ask(db_session, row, lead, turn, bob, MERGE_CARD)
    await _click(db_session, question, bob, "merge_ok")
    return row, question, gateway


async def _again_later(case: Case, engine: AsyncEngine) -> None:
    """过 10 秒平台再看一轮，用它自己的数据库会话。"""
    case.at += timedelta(seconds=10)
    async with case.github.client as http:
        assert await ship.tick(
            make_session_factory(engine), case.at, GITHUB_ISSUANCE, base_url=BASE, http=http
        )
    await case.db.refresh(case.row)


# ---- 点同意 ----


async def test_github_news_arriving_with_the_click_is_kept(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, _, turn, row, _ = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    question = await _ask(db_session, row, lead, turn, bob, MERGE_CARD)
    async with (
        make_session_factory(db_engine)() as clicking,
        being_changed(db_engine, WorkTask, row.id, **_told(row)),
    ):
        card = await clicking.get(WorkTask, question.id)
        await _click(clicking, card, await clicking.get(User, bob.id), "merge_ok")
    await db_session.refresh(row)
    assert row.delivery["deployments"] == [NEWS]
    assert row.delivery["stage"] == "merge_approved"


async def test_two_cards_for_one_release_agreed_together_release_once(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """同一次发布有两张卡，两边同时点同意：后一张告诉他平台正在做，不发两遍。"""
    lead, bob, _, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "deployed")
    )
    first = await _ask(db_session, row, lead, turn, bob, RELEASE_CARD)
    second = WorkTask(
        title=first.title,
        code=f"{first.code}B",
        root_id=row.id,
        parent_id=row.id,
        status=first.status,
        assignee_user_id=first.assignee_user_id,
        requester_bot_id=first.requester_bot_id,
        principal_user_id=first.principal_user_id,
        ask={**first.ask, "id": "second"},
        waiting_on=first.waiting_on,
    )
    db_session.add(second)
    await db_session.commit()

    async def click(question_id: int) -> str:
        async with make_session_factory(db_engine)() as session:
            card = await session.get(WorkTask, question_id)
            try:
                await _click(session, card, await session.get(User, bob.id), "release_ok")
            except WorkTaskError as refused:
                return refused.message
        return "ok"

    said = await at_once(
        db_engine, select(WorkTask).where(WorkTask.id == row.id), click(first.id), click(second.id)
    )
    assert said[0] == "ok" and "平台正在做，不用再点" in said[1]
    while await _tick(db_engine):
        pass
    assert len(gateway.calls) == 1


# ---- 领一张来做 ----


async def test_a_card_another_process_is_taking_is_left_to_it(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """另一个调度进程刚认领、还没提交：不等它，也不跟着再合并一遍。"""
    _, question, gateway = await _approved(db_session, monkeypatch)
    taken = {**question.waiting_on, "claimed_at": utcnow().isoformat()}
    async with being_changed(db_engine, WorkTask, question.id, waiting_on=taken) as other:
        assert await _tick(db_engine) == 0
    assert not other.waited and gateway.calls == []
    await db_session.refresh(question)
    assert (question.status, question.waiting_on) == ("waiting", taken)


async def test_a_card_taken_during_the_one_before_is_left_alone(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """这一轮看到两张到点的：做前一张时，后一张被另一个进程认领了，不再做它。"""
    _, first, gateway = await _approved(db_session, monkeypatch)
    second = WorkTask(
        title=first.title,
        code=f"{first.code}B",
        root_id=first.root_id,
        parent_id=first.parent_id,
        status=first.status,
        assignee_user_id=first.assignee_user_id,
        requester_bot_id=first.requester_bot_id,
        principal_user_id=first.principal_user_id,
        waiting_on=first.waiting_on,
    )
    db_session.add(second)
    await db_session.commit()
    taken = {**second.waiting_on, "claimed_at": utcnow().isoformat()}
    call = mcp_client.call_tool

    async def taking(*args: Any, **kwargs: Any) -> Any:
        async with make_session_factory(db_engine)() as other:
            (await other.get(WorkTask, second.id)).waiting_on = taken
            await other.commit()
        return await call(*args, **kwargs)

    monkeypatch.setattr(mcp_client, "call_tool", taking)
    assert await _tick(db_engine) == 1
    assert len(gateway.calls) == 1
    await db_session.refresh(second)
    assert (second.status, second.waiting_on) == ("waiting", taken)


async def test_a_card_cancelled_while_the_platform_works_stays_cancelled(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    row, question, _ = await _approved(db_session, monkeypatch)
    call = mcp_client.call_tool
    async with AsyncExitStack() as others:

        async def cancelling(*args: Any, **kwargs: Any) -> Any:
            out = await call(*args, **kwargs)
            gone = {"status": "cancelled", "waiting_on": None, "summary": "不做了"}
            await others.enter_async_context(
                being_changed(db_engine, WorkTask, question.id, **gone)
            )
            return out

        monkeypatch.setattr(mcp_client, "call_tool", cancelling)
        assert await _tick(db_engine) == 1
    await db_session.refresh(question)
    assert (question.status, question.summary) == ("cancelled", "不做了")
    assert await _resumed(db_session, row) is None


# ---- 记结果 ----


async def test_github_news_arriving_with_the_merge_is_kept(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    row, question, _ = await _approved(db_session, monkeypatch)
    async with being_changed(db_engine, WorkTask, row.id, **_told(row)):
        assert await _tick(db_engine) == 1
    await db_session.refresh(row)
    await db_session.refresh(question)
    assert question.status == "done" and row.delivery["stage"] == "merged"
    assert row.delivery["deployments"] == [NEWS]


async def test_github_news_arriving_with_a_failed_release_is_kept(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push()]
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(42, "Wait for rollout", "health check failed")
    async with being_changed(db_engine, WorkTask, case.row.id, **_told(case.row)):
        await _again_later(case, db_engine)
    news, failed = case.row.delivery["deployments"]
    assert news == NEWS
    assert (failed["run_id"], failed["conclusion"]) == (42, "failure")


async def test_github_news_arriving_as_a_release_is_called_off_is_kept(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """又多了他没看过的表结构改动、停下来要重新问：停下的原因和刚到的通知都留着。"""
    case = await _shipping(db_session, monkeypatch, [MIGRATE, PROD])
    case.github.files[7] = case.github.files[5] = [SCHEMA]
    await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    _on_main(case, 7)
    _, question = await _again(case, SAND_CARD)
    assert question is not None
    await _click(db_session, question, case.bob, "release_ok")
    _on_main(case, 5, 7)
    async with being_changed(db_engine, WorkTask, case.row.id, **_told(case.row)):
        await _again_later(case, db_engine)
    assert case.github.sent("/dispatches") == []
    assert case.row.delivery["deployments"] == [NEWS]
    assert 5 in [pr["number"] for pr in case.row.delivery["stopped"]["o/r"]["prs"]]


# ---- 做到一半取消了 ----


async def test_he_is_told_once_per_card_that_it_was_called_off(db_session):
    """他点过同意的那张卡随整件事取消：重复处理只告诉他一次；另一张卡取消了照样告诉。"""
    lead, alice, bob, top = await _made_on_the_web(db_session)
    row = await _below(db_session, top, lead, requester_bot_id=lead.id, **_ship(alice))
    waiting, pid = dict(row.waiting_on), await feishu_user_id(db_session, alice.id)
    for ask_id in ("one", "one", "two"):
        await ship.tell_dropped(
            db_session, row, {**waiting, "ask_id": ask_id}, "不做了", str(bob.id), BASE
        )
        await db_session.commit()
    sent = await db_session.scalar(
        select(func.count())
        .select_from(OutboxItem)
        .where(OutboxItem.kind == "send", OutboxItem.target["user_id"].astext == pid)
        .where(OutboxItem.payload["card"].astext.contains("不做了"))
    )
    assert sent == 2
