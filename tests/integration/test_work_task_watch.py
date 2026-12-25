"""线上验收：打开了的仓库上线后派人盯日志和数据，看够真实访问再由调度员收尾，不请人确认。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import RepoGate, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    cards,
    delivery,
    nobody,
    patrol,
    watch,
)
from tests.integration.test_work_task_acceptance import WEB, Dev, dev  # noqa: F401  dev 是夹具
from tests.integration.test_work_task_batches import _by_batch, _get, _live
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_lead_turns import _turn_ends
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_ship import MERGE_CARD, _click
from tests.integration.test_work_task_ship_github import PROD, SAND, _case, _push

PLAN = {
    "look": "搜索接口的错误日志",
    "before": "每小时 2 条报错",
    "normal": "每小时不超过 5 条",
    "visits": 200,
    "per_day": 480,
    "rollback": "报错超过每小时 20 条",
}
DONE = {"result": "退货改成两步提交，已经上线", "output": "o/r#7", "digest": "两步提交"}
REPORT = "退货改成两步提交，已经上线，线上也看过了"
TOLD = {"verdict": "ok", "expected": "每小时不超过 5 条", "actual": "看到 230 次访问，1 条报错"}


async def _gate(dev: Dev, repo: str = "o/r", **fields: Any) -> None:  # noqa: F811
    dev.db.add(RepoGate(repo=repo, **{"kind": "external", "watch_live": True, **fields}))
    await dev.db.commit()


async def _send(dev: Dev, plan: Any = PLAN) -> WorkTask:  # noqa: F811
    """派一位 AI 员工去做线上验收，正在做。"""
    made = await dev.use(
        "create_task",
        {
            "title": "看线上",
            "brief": "退货页刚上线",
            "assignee": {"type": "bot", "id": str(dev.staff[0].id)},
            "watch": plan,
        },
    )
    assert made.get("code"), made
    child = await _get(dev.db, made["code"])
    await _working(dev, child)
    return child


async def _working(dev: Dev, child: WorkTask) -> None:  # noqa: F811
    await _finish_runs(dev.db, child)
    child.status, child.waiting_on = "in_progress", None
    await dev.db.commit()


async def _by(dev: Dev, child: WorkTask, name: str, args: dict[str, Any]) -> dict[str, Any]:  # noqa: F811
    made = await _use(dev.db, child, dev.staff[0], dev.turn, name, args)
    await dev.db.commit()
    return made


async def _told(dev: Dev, child: WorkTask, **told: Any) -> None:  # noqa: F811
    """交结论、交付，这一轮结束。"""
    assert (await _by(dev, child, "submit_watch", {**TOLD, **told}))["ok"]
    made = await _by(dev, child, "submit_result", {**DONE, "result": "报错没有变多"})
    assert "error" not in made, made
    await _turn_ends(dev.db, child, dev.staff[0], dev.turn, "看完了")


async def _output(dev: Dev, child: WorkTask) -> str:  # noqa: F811
    detail = await dev.db.scalar(
        select(WorkTaskEvent.agent_detail)
        .where(WorkTaskEvent.work_task_id == child.id, WorkTaskEvent.kind == "submitted")
        .order_by(WorkTaskEvent.id.desc())
    )
    return str(detail["output"])


async def _handed(dev: Dev, **extra: Any) -> dict[str, Any]:  # noqa: F811
    await _finish_runs(dev.db, dev.row)
    dev.row.status, dev.row.waiting_on = "in_progress", None
    await dev.db.commit()
    return await dev.use("submit_result", {**DONE, "report": REPORT, **extra})


async def test_delivery_waits_for_the_watch_and_the_lead_closes_it(dev: Dev):  # noqa: F811
    await _gate(dev)
    await _live(dev, PR)
    refused = await _handed(dev)
    assert refused["error"] and "o/r 上线后要做线上验收" in refused["message"]

    child = await _send(dev)
    assert watch.of(child)["repos"] == ["o/r"] and not child.review_required
    assert "要看到的真实访问：200 次" in child.brief and "搜索接口的错误日志" in child.brief
    # 没有结论不能交付；没看够不能写 ok。
    early = await _by(dev, child, "submit_result", DONE)
    assert early["error"] and "submit_watch" in early["message"]
    unsure = await _by(dev, child, "submit_watch", {**TOLD, "unchecked": "移动端没查"})
    assert unsure["error"] and "short" in unsure["message"]

    await _told(dev, child)
    # 没有卡要人点，结论原样交回调度员。
    assert child.status == "done" and child.ask is None
    output = await _output(dev, child)
    assert "线上验收结论：正常" in output and "实际：看到 230 次访问，1 条报错" in output
    # 看过、由调度员收尾：交付时也不请需求负责人验收。
    dev.row.review_required, dev.row.reviewer_user_id = True, dev.alice.id
    assert "error" not in await _handed(dev)
    await _turn_ends(dev.db, dev.row, dev.lead, dev.turn, "完成")
    assert dev.row.status == "done" and dev.row.ask is None


async def test_repositories_that_did_not_turn_it_on_are_left_alone(dev: Dev):  # noqa: F811
    await _gate(dev, watch_live=False)
    await _live(dev, PR)
    refused = await dev.use(
        "create_task",
        {
            "title": "看线上",
            "brief": "看",
            "assignee": {"type": "bot", "id": str(dev.staff[0].id)},
            "watch": PLAN,
        },
    )
    assert refused["error"] and "没有已经上线、又要做线上验收的仓库" in refused["message"]
    extra = {"watch_skip": {"skip": "backstage", "reason": "只改了后台"}}
    assert "不用写 watch_skip" in (await _handed(dev, **extra))["message"]
    assert "error" not in await _handed(dev)


@pytest.mark.parametrize(
    ("skip", "said"),
    [("backstage", "这次只影响后台，没做线上验收"), ("no_traffic", "新功能还没有流量，未验收")],
)
async def test_skipping_is_written_into_the_result(dev: Dev, skip: str, said: str):  # noqa: F811
    await _gate(dev)
    await _live(dev, PR)
    no_reason = await _handed(dev, watch_skip={"skip": skip, "reason": ""})
    assert no_reason["error"] and "reason" in no_reason["message"]
    assert "error" not in await _handed(dev, watch_skip={"skip": skip, "reason": "开关还没打开"})
    detail = await dev.db.scalar(
        select(WorkTaskEvent.agent_detail)
        .where(WorkTaskEvent.work_task_id == dev.row.id, WorkTaskEvent.kind == "submitted")
        .order_by(WorkTaskEvent.id.desc())
    )
    assert detail["watch_skip"] == [{"skip": skip, "reason": "开关还没打开", "repo": "o/r"}]
    await _turn_ends(dev.db, dev.row, dev.lead, dev.turn, "完成")
    assert said in f"{dev.row.summary}{(dev.row.ask or {}).get('question', '')}"


async def _again(dev: Dev, child: WorkTask, seen: int) -> datetime:  # noqa: F811
    """这次没看够：返回平台定的下次的时间。"""
    made = await _by(dev, child, "wait_for", {"seen": seen})
    assert "error" not in made, made
    await _turn_ends(dev.db, child, dev.staff[0], dev.turn, f"看到 {seen} 次，还不够")
    assert child.status == "waiting" and watch.waiting(child)
    return datetime.fromisoformat(child.waiting_on["wake_at"])


def _ago(child: WorkTask, hours: float) -> None:
    """当作 `hours` 小时以前上线的。"""
    since = (utcnow() - timedelta(hours=hours)).isoformat()
    child.delivery = {**child.delivery, "watch": {**watch.of(child), "since": since}}


def _hours(at: datetime) -> float:
    return (at - utcnow()).total_seconds() / 3600


async def test_the_platform_sets_when_to_look_again(dev: Dev):  # noqa: F811
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    # 什么时候再看不由它定；看够了的不用再等。
    for args, why in (({"wake_at": utcnow().isoformat()}, "seen"), ({"seen": 200}, "交结论")):
        refused = await _by(dev, child, "wait_for", args)
        assert refused["error"] and why in refused["message"]
    # 每天 480 次，还差 160 次：8 小时，多留两成。
    at = await _again(dev, child, 40)
    assert _hours(at) == pytest.approx(9.6, abs=0.1)
    # 在等时间：不算没人管，也不为它复盘。
    assert await patrol._with_human(dev.db, child)
    found = await nobody.find(dev.db, utcnow() + timedelta(hours=1))
    assert child.code not in {left.code for left in found}
    assert await watch.tick(dev.db, at - timedelta(minutes=1)) == 0
    assert await watch.tick(dev.db, at + timedelta(minutes=1)) == 1
    await dev.db.refresh(child)
    assert child.waiting_on["kind"] == "queue" and not watch.waiting(child)
    assert await watch.tick(dev.db, at + timedelta(minutes=2)) == 0

    # 之后按上线后实际的速度算：10 小时看到 100 次，再要 10 小时，多留两成。
    await _working(dev, child)
    _ago(child, 10)
    assert _hours(await _again(dev, child, 100)) == pytest.approx(12, abs=0.1)
    # 一次都没有的，隔的时间翻倍；最多看 4 次，到了就要交结论。
    await _working(dev, child)
    _ago(child, 20)
    assert _hours(await _again(dev, child, 0)) == pytest.approx(20, abs=0.1)
    await _working(dev, child)
    refused = await _by(dev, child, "wait_for", {"seen": 150})
    assert refused["error"] and "最后一次" in refused["message"]


async def test_busy_pages_are_checked_soon_and_quiet_ones_no_later_than_the_limit(dev: Dev):  # noqa: F811
    await _gate(dev)
    await _live(dev, PR)
    busy = await _send(dev, {**PLAN, "per_day": 48000})
    assert _hours(await _again(dev, busy, 0)) == pytest.approx(0.5, abs=0.05)
    quiet = await _send(dev, {**PLAN, "per_day": 67})
    assert _hours(await _again(dev, quiet, 0)) == pytest.approx(72, abs=0.1)


async def test_a_plan_nobody_can_finish_is_refused():
    with pytest.raises(watch.Refused, match="把 visits 写小"):
        watch.plan({**PLAN, "per_day": 60})
    with pytest.raises(watch.Refused, match="per_day"):
        watch.plan({**PLAN, "per_day": None})


async def test_too_little_traffic_is_for_the_lead_to_decide(dev: Dev):  # noqa: F811
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    await _told(dev, child, verdict="short", unchecked="只看到 40 次访问，差 160 次")
    assert child.status == "done" and child.ask is None
    output = await _output(dev, child)
    assert "差 160 次" in output and "由你定" in output
    # 可以收尾，也可以再派一次接着看；再派的没看完就不算看过。
    assert (await watch.owed(dev.db, dev.row))[0] == [] and await watch.closed(dev.db, dev.row)
    again = await _send(dev)
    assert watch.owes_verdict(again)


async def test_trouble_goes_back_to_the_lead_without_a_card(dev: Dev):  # noqa: F811
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    await _told(dev, child, verdict="abnormal", actual="每小时 90 条报错")
    assert child.status == "done" and child.ask is None
    refused = await _handed(dev)
    assert refused["error"] and "线上验收" in refused["message"]
    # 修好重新看过的才算。
    assert not await watch.closed(dev.db, dev.row)
    again = await _send(dev)
    await _told(dev, again)
    assert await watch.closed(dev.db, dev.row) and "error" not in await _handed(dev)


async def test_a_later_release_needs_another_look(dev: Dev):  # noqa: F811
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    await _told(dev, child)
    assert (await watch.owed(dev.db, dev.row))[0] == []
    delivery.record_system(dev.db, dev.row, "released")
    await dev.db.commit()
    assert (await watch.owed(dev.db, dev.row))[0] == ["o/r"]


async def test_an_unfinished_watch_moves_on_with_the_next_batch(dev: Dev):  # noqa: F811
    await _gate(dev)
    await _gate(dev, "o/web", watch_live=False)
    await dev.opened(WEB)
    await _live(dev, PR, WEB)
    child = await _send(dev)
    old = await _by_batch(dev)
    await dev.db.refresh(child)
    assert child.root_id == dev.row.id and child.status == "in_progress"
    # 上一批的不算数到这一批。
    assert watch.of(child)["batch"] == old.code
    await _told(dev, child)
    assert child.status == "done"


async def test_the_release_card_shows_the_plan(db_session, monkeypatch: pytest.MonkeyPatch):
    """只有正式环境的合并卡、发到最后环境的发布卡都要写；前面的环境不用。"""
    case = await _case(db_session, monkeypatch, [SAND, PROD])
    gate = await db_session.get(RepoGate, "o/r")
    gate.watch_live = True
    await db_session.commit()
    question = await case.approve(MERGE_CARD, "ship_ok")
    case.github.pushes = [_push()]
    await case.tick()
    case.github.finish(42)
    await case.tick(10)
    assert question.status == "done"

    release = {"release_repo": "https://github.com/o/r", "release_env": "prod"}
    args = {"question": "发吗？", "context": "c", **release}
    refused = await _use(db_session, case.row, case.lead, case.turn, "ask_human", args)
    assert refused["error"] and "带 watch 写明盯什么" in refused["message"]
    question = await case.ask({**release, "watch": PLAN})
    shown = str(cards.ask_elements(question, question.ask))
    assert (
        "看到 200 次真实访问为止（平时每天约 480 次，约 10 小时看够）" in shown
        and "报错超过每小时 20 条" in shown
    )
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick(10)
    case.github.finish(43)
    await case.tick(10)
    assert case.row.delivery["stage"] == "released"
    # 派人去看时不用重写。
    (repos, skips) = await watch.owed(db_session, case.row)
    assert (repos, skips) == (["o/r"], [])
    child = WorkTask(brief="看线上", code="T-X", title="t")
    await watch.begin(db_session, case.row, child, {})
    assert watch.of(child)["plan"] == PLAN


async def test_a_skip_on_the_card_counts_at_delivery(db_session, monkeypatch: pytest.MonkeyPatch):
    case = await _case(db_session, monkeypatch, [SAND])
    gate = await db_session.get(RepoGate, "o/r")
    gate.watch_live = True
    await db_session.commit()
    said = {"skip": "backstage", "reason": "只改了运营后台的列表"}
    question = await case.ask({**MERGE_CARD, "watch": said})
    assert "只改了运营后台的列表" in str(cards.ask_elements(question, question.ask))
    await _click(db_session, question, case.bob, "ship_ok")
    case.github.pushes = [_push()]
    await case.tick()
    case.github.finish(42)
    await case.tick(10)
    assert await watch.owed(db_session, case.row) == ([], [{**said, "repo": "o/r"}])
