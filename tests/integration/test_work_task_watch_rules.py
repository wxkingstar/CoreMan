"""线上验收的规矩：哪些算看过了、什么时候该交结论、整件事暂停时不叫、退回旧版本不用先写计划。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from coreman.core.crypto import Cipher
from coreman.core.db.models import RepoGate, WorkTask
from coreman.core.work_tasks import cards, delivery, watch
from tests.integration.test_work_task_acceptance import WEB, Dev, dev  # noqa: F401  dev 是夹具
from tests.integration.test_work_task_batches import _by_batch, _live, _turns
from tests.integration.test_work_task_control import _click as _control
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_ship_back import BACK, _both_live
from tests.integration.test_work_task_ship_fixes import SHA_7
from tests.integration.test_work_task_ship_live import SHIP_PROD, V7, _ships
from tests.integration.test_work_task_ship_repos import _question, _tool
from tests.integration.test_work_task_watch import (
    DONE,
    PLAN,
    TOLD,
    _again,
    _ago,
    _by,
    _gate,
    _handed,
    _send,
    _told,
    _working,
)
from tests.integration.worker_helpers import MASTER

# 和 PR 同一个仓库、后来又开的一个。
PR_9 = "https://github.com/o/r/pull/9"
LAST = "这是最后一次"


async def _owed(dev: Dev) -> list[str]:  # noqa: F811
    """交付前还差线上验收的仓库。"""
    return (await watch.owed(dev.db, dev.row))[0]


async def _merged(dev: Dev, url: str) -> None:  # noqa: F811
    """又开了一个 PR 并且合并了，还没上线。"""
    await dev.opened(url, merged=True)
    delivery.record_system(dev.db, dev.row, "merged", url=url)
    await dev.db.commit()


async def _sending(dev: Dev) -> dict[str, Any]:  # noqa: F811
    """派人去看线上：工具的答复。"""
    return await dev.use(
        "create_task",
        {
            "title": "看线上",
            "brief": "退货页刚上线",
            "assignee": {"type": "bot", "id": str(dev.staff[0].id)},
            "watch": PLAN,
        },
    )


async def _woken(dev: Dev, child: WorkTask) -> str:  # noqa: F811
    """到点叫起来的那一轮的说明。"""
    (turn,) = await _turns(dev.db, child)
    return str(turn.payload["work_note"])


# ---- 哪些算看过了 ----------------------------------------------------------------------------


async def test_a_cancelled_watch_does_not_count(dev: Dev):  # noqa: F811
    """派出去又取消了：没人看过，交付照样被拦。"""
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    assert await _owed(dev) == []
    assert (await dev.use("cancel_task", {"code": child.code, "reason": "换一位去看"}))["ok"]
    await dev.db.refresh(child)
    assert child.status == "cancelled"
    assert await _owed(dev) == ["o/r"]
    refused = await _handed(dev)
    assert refused["error"] and "o/r 上线后要做线上验收" in refused["message"]


async def test_the_last_batchs_verdict_says_nothing_about_this_batch(dev: Dev):  # noqa: F811
    """上一批没看完的跟过来、在这一批上线之后才交结论：它看的是上一批，这一批还得自己看。"""
    await _gate(dev)
    await _live(dev, PR)
    late = await _send(dev)
    await _by_batch(dev)
    await dev.opened(PR_9)
    await _live(dev, PR_9)
    await dev.db.refresh(late)
    assert late.root_id == dev.row.id
    await _told(dev, late)
    assert late.status == "done"
    assert await _owed(dev) == ["o/r"] and not await watch.closed(dev.db, dev.row)

    await _told(dev, await _send(dev))
    assert await _owed(dev) == [] and await watch.closed(dev.db, dev.row)


async def test_what_is_merged_but_not_live_yet_is_not_looked_at(dev: Dev):  # noqa: F811
    """之前上线过、后来又合并的还没发上去：不算已上线，不派人去看还没有的东西。"""
    await _gate(dev)
    await _gate(dev, "o/web")
    await _live(dev, PR)
    await _merged(dev, WEB)
    # 两个仓库只有一个上线了：只看那一个。
    assert watch.of(await _send(dev))["repos"] == ["o/r"]

    await _merged(dev, PR_9)
    refused = await _sending(dev)
    assert refused["error"] and "没有已经上线、又要做线上验收的仓库" in refused["message"]
    delivery.record_system(dev.db, dev.row, "released")
    await dev.db.commit()
    assert watch.of(await _send(dev))["repos"] == ["o/r", "o/web"]


# ---- 交结论 ----------------------------------------------------------------------------------


async def test_not_enough_must_say_what_is_missing(dev: Dev):  # noqa: F811
    """写「没看够」要写明差什么，调度员才定得了还等不等。"""
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    for missing in ({}, {"unchecked": "  "}):
        refused = await _by(dev, child, "submit_watch", {**TOLD, "verdict": "short", **missing})
        assert refused["error"] and "unchecked" in refused["message"]
    # 没收下：还是没有结论，不能交付。
    assert watch.owes_verdict(child)
    assert (await _by(dev, child, "submit_result", DONE))["error"]
    await _told(dev, child, verdict="short", unchecked="还差 160 次访问")
    assert child.status == "done"


async def test_three_days_after_release_it_has_to_conclude(dev: Dev):  # noqa: F811
    """只看过一次、但上线满三天了：不再约下次，要它交结论。"""
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    _ago(child, 71)
    await _again(dev, child, 40)
    await _working(dev, child)
    _ago(child, 73)
    refused = await _by(dev, child, "wait_for", {"seen": 40})
    assert refused["error"] and "最后一次" in refused["message"]
    assert "submit_watch" in refused["message"]
    assert child.status == "in_progress" and child.waiting_on is None


async def test_the_turn_for_the_last_look_is_told_so(dev: Dev):  # noqa: F811
    """最多看四次：前面几次说明还可以再约，第四次直接说要交结论。"""
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    notes = []
    for look in range(1, watch.LOOKS):
        at = await _again(dev, child, 10 * look)
        assert await watch.tick(dev.db, at + timedelta(minutes=1)) == 1
        await dev.db.refresh(child)
        notes.append(await _woken(dev, child))
        await _working(dev, child)
    assert [LAST in note for note in notes] == [False, False, True]
    assert "wait_for" in notes[0] and "wait_for" not in notes[-1]
    assert "要看到 200 次真实访问，上次看到 30 次" in notes[-1]


async def test_the_turn_at_the_time_limit_is_told_so(dev: Dev):  # noqa: F811
    """访问太少、约到了第三天的期限：才看第二次，也是最后一次。"""
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev, {**PLAN, "per_day": 67})
    at = await _again(dev, child, 0)
    assert at == watch.deadline(child)
    assert await watch.tick(dev.db, at + timedelta(minutes=1)) == 1
    assert LAST in await _woken(dev, child)


# ---- 暂停 ------------------------------------------------------------------------------------


async def test_a_paused_task_is_not_looked_at_until_it_goes_on(dev: Dev):  # noqa: F811
    """整件事暂停着：约好的时间到了也不叫；继续之后照常叫。"""
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    at = await _again(dev, child, 40)
    due, cipher = at + timedelta(minutes=1), Cipher(MASTER)
    assert await _control(dev.db, dev.lead, cipher, dev.row, "alice", "pause") == "work_task_paused"
    assert await watch.tick(dev.db, due) == 0
    await dev.db.refresh(child)
    assert watch.waiting(child) and child.waiting_on["wake_at"] == at.isoformat()
    assert await _turns(dev.db, child) == []

    out = await _control(dev.db, dev.lead, cipher, dev.row, "alice", "resume")
    assert out == "work_task_resumed"
    assert await watch.tick(dev.db, due) == 1
    assert "再看一次线上" in await _woken(dev, child)


# ---- 退回旧版本 ------------------------------------------------------------------------------


async def test_going_back_is_not_held_up_by_a_plan(db_session, monkeypatch: pytest.MonkeyPatch):
    """要赶紧退回旧版本：不用先写上线后盯什么，卡直接发出去。再发新版的照旧要写。"""
    case, _ = await _both_live(db_session, monkeypatch)
    gate = await db_session.get(RepoGate, "o/web")
    gate.watch_live = True
    await db_session.commit()
    out = await _tool(case, BACK)
    question = await _question(case, out)
    assert question.ask["release"]["tag"] == V7
    assert "上线后盯" not in str(cards.ask_elements(question, question.ask))
    await db_session.commit()

    await _ships(case, BACK, "release_ok", 46, sha=SHA_7, tag=V7)
    refused = await _tool(case, SHIP_PROD)
    assert refused["error"] and "带 watch 写明盯什么" in refused["message"]
