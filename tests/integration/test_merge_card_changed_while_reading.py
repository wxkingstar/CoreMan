"""平台正在 GitHub 上核对检查时，登记的合并卡变了：旧的不发，新登记的原样留着，不重复叫人。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import Bot, Task, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import merge_ready, waits
from tests.integration.test_work_task_approval import _use
from tests.integration.test_work_task_github_hooks import HEAD, NEW_HEAD, PR
from tests.integration.test_work_task_merge_ready import (
    _args,
    _held,
    _hub,
    _no_tables,  # noqa: F401 整个文件都当作 PR 改的文件读得到
    _questions,
    _registered,
)
from tests.integration.test_work_task_pr_news import MINUTE, Hub, check, maker, notes, tick
from tests.integration.test_work_task_waits import (
    _lead,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)


def _meanwhile(hub: Hub, act: Callable[[], Awaitable[None]]) -> None:
    """平台第一次读检查结果时，先让 `act` 做完，再按这之前的样子回应。"""
    pending = [act]

    async def reply(request: httpx.Request) -> httpx.Response:
        answer = hub._reply(request)
        if pending and request.url.path.endswith("/check-runs"):
            await pending.pop()()
        return answer

    hub.http = httpx.AsyncClient(transport=httpx.MockTransport(reply))


async def _tick(session: AsyncSession, hub: Hub, after: timedelta = 5 * MINUTE) -> int:
    count = await merge_ready.tick(session, utcnow() + after, hub.cfg, hub.http)
    await session.commit()
    return count


def _the_lead_calls(engine: AsyncEngine, s, name: str, args: dict[str, Any]):
    """牵头的员工这时在另一个进程里用了一次工具。"""

    async def act() -> None:
        async with make_session_factory(engine)() as other:
            row = await other.get(WorkTask, s.row.id)
            lead, turn = await other.get(Bot, s.lead.id), await other.get(Task, s.turn.id)
            await _use(other, row, lead, turn, name, args)

    return act


async def test_a_withdrawn_card_is_not_sent(db_engine, db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = await _registered(s, monkeypatch)
    hub.checks[HEAD] = [check()]
    _meanwhile(hub, _the_lead_calls(db_engine, s, "wait_for", {"drop_ci": True}))

    assert await _tick(s.db, hub) == 0

    await s.db.refresh(s.row)
    assert await _questions(s) == [] and "pending_cards" not in s.row.delivery
    assert not waits.cis(waits.current(s.row))
    assert await _tick(s.db, hub, 10 * MINUTE) == 0 and await _questions(s) == []


async def test_a_card_asked_again_replaces_the_one_being_checked(
    db_engine, db_session, monkeypatch
):
    s = await _lead(db_session, monkeypatch)
    hub = await _registered(s, monkeypatch)
    hub.checks = {HEAD: [check()], NEW_HEAD: [check("unit", None, 8)]}
    again = _the_lead_calls(
        db_engine,
        s,
        "ask_human",
        _args(s, question="按新提交合并吗？", report_commit=NEW_HEAD),
    )
    seen: list[dict[str, Any]] = []

    async def pushed_and_asked_again() -> None:
        hub.prs[7]["head"] = {"sha": NEW_HEAD}
        await again()
        async with make_session_factory(db_engine)() as other:
            row = await other.get(WorkTask, s.row.id)
            seen.extend(row.delivery["pending_cards"])

    _meanwhile(hub, pushed_and_asked_again)

    assert await _tick(s.db, hub) == 0

    assert await _questions(s) == []
    await s.db.refresh(s.row)
    (pending,) = s.row.delivery["pending_cards"]
    assert [pending] == seen and pending["args"]["question"] == "按新提交合并吗？"
    assert [ci["card"] for ci in waits.cis(waits.current(s.row))] == [pending["id"]]
    # 新提交也过了：发出去的是新问的那一张，只有一张。
    hub.checks[NEW_HEAD] = [check("unit", "success", 8)]
    assert await _tick(s.db, hub, 15 * MINUTE) == 1
    (card,) = await _questions(s)
    assert card.ask["question"] == "按新提交合并吗？" and card.ask["merge"]["pr_url"] == PR


@pytest.mark.parametrize("state", ["passed", "stuck"])
async def test_two_schedulers_at_once_act_only_once(db_engine, db_session, monkeypatch, state):
    """发布交接时两个调度器会同时看到同一份登记：卡只发一张，要告诉牵头的话也只说一次。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    if state == "stuck":
        child.status = "done"  # 没过、也没有员工在修：过一阵要叫牵头的看一眼
        await s.db.commit()
        hub.checks[HEAD] = [check("unit", "failure", 5)]
    else:
        hub.checks[HEAD] = [check("unit", None, 5)]
    await _held(s)
    if state == "passed":
        hub.checks[HEAD] = [check()]
    counts: list[int] = []

    async def the_other_one() -> None:
        async with make_session_factory(db_engine)() as other:
            counts.append(await _tick(other, hub, 100 * MINUTE))

    _meanwhile(hub, the_other_one)
    counts.append(await _tick(s.db, hub, 100 * MINUTE))

    await s.db.refresh(s.row)
    if state == "passed":
        assert counts == [1, 0] and len(await _questions(s)) == 1
        assert "pending_cards" not in s.row.delivery
        return
    assert counts == [0, 0] and await _questions(s) == []
    await tick(s, hub, 101 * MINUTE)  # 攒着的话随下一次巡检交给牵头的
    (note,) = await notes(s, s.row)
    assert note.count("还没有发卡") == 1
