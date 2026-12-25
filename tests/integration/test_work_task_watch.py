"""线上验收：打开了的仓库上线后派人盯日志和数据，看够真实访问再请需求负责人确认收尾。"""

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
    flow,
    nobody,
    patrol,
    progress,
    review_pass,
    service,
    view,
    watch,
)
from tests.integration.test_work_task_acceptance import WEB, Dev, dev  # noqa: F401  dev 是夹具
from tests.integration.test_work_task_batches import _by_batch, _get, _live
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_lead_turns import _turn_ends
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_ship import MERGE_CARD, _click
from tests.integration.test_work_task_ship_github import PROD, SAND, _case, _push

PLAN = {
    "look": "搜索接口的错误日志",
    "before": "每小时 2 条报错",
    "normal": "每小时不超过 5 条",
    "visits": 200,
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


async def _says(dev: Dev, child: WorkTask, option: str, text: str = "") -> None:  # noqa: F811
    before = child.ask
    await service.answer(dev.db, child, dev.alice, ask_id=before["id"], option=option, text=text)
    await flow.settle(
        dev.db,
        child,
        before_ask=before,
        before_status="review",
        actor_id=dev.alice.id,
        base_url=BASE,
    )
    await dev.db.commit()


async def _handed(dev: Dev, **extra: Any) -> dict[str, Any]:  # noqa: F811
    await _finish_runs(dev.db, dev.row)
    dev.row.status, dev.row.waiting_on = "in_progress", None
    await dev.db.commit()
    return await dev.use("submit_result", {**DONE, "report": REPORT, **extra})


async def test_delivery_waits_for_the_watch_and_one_confirmation_closes_it(dev: Dev):  # noqa: F811
    await _gate(dev)
    await _live(dev, PR)
    refused = await _handed(dev)
    assert refused["error"] and "o/r 上线后要做线上验收" in refused["message"]

    child = await _send(dev)
    assert watch.of(child)["repos"] == ["o/r"] and child.reviewer_user_id == dev.alice.id
    assert "要看到的真实访问：200 次" in child.brief and "搜索接口的错误日志" in child.brief
    # 没有结论不能交付；没看够不能写 ok。
    early = await _by(dev, child, "submit_result", DONE)
    assert early["error"] and "submit_watch" in early["message"]
    unsure = await _by(dev, child, "submit_watch", {**TOLD, "unchecked": "移动端没查"})
    assert unsure["error"] and "short" in unsure["message"]

    await _told(dev, child)
    assert child.status == "review"
    labels = [o["label"] for o in service.options_of(child, child.ask)]
    assert labels == ["确认收尾", "有问题"] and service.other_label(child, child.ask) == "再盯一段"
    shown = str(cards.ask_elements(child, child.ask))
    assert "确认收尾吗" in shown and "看到 230 次访问，1 条报错" in shown
    seen = (await view.detail(dev.db, child, dev.alice))["ask"]["watch"]
    assert [line["label"] for line in seen] == ["预期", "实际"]
    rendered = await progress.render(dev.db, dev.row, BASE)
    assert "等确认收尾" in str(rendered.card)

    await _says(dev, child, "pass")
    assert child.status == "done"
    # 同一位需求负责人确认过收尾：交付时不再请他验收一次。
    dev.row.review_required, dev.row.reviewer_user_id = True, dev.alice.id
    assert "error" not in await _handed(dev)
    await _turn_ends(dev.db, dev.row, dev.lead, dev.turn, "完成")
    assert dev.row.status == "done"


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


async def test_it_looks_again_at_the_time_it_set(dev: Dev):  # noqa: F811
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    late = (utcnow() + timedelta(days=4)).isoformat()
    refused = await _by(dev, child, "wait_for", {"wake_at": late})
    assert refused["error"] and "最晚看到" in refused["message"]
    at = utcnow() + timedelta(hours=5)
    assert "error" not in await _by(dev, child, "wait_for", {"wake_at": at.isoformat()})
    await _turn_ends(dev.db, child, dev.staff[0], dev.turn, "先看到 40 次，晚点再看")
    assert child.status == "waiting" and watch.waiting(child)
    # 在等时间：不算没人管，也不为它复盘。
    assert await patrol._with_human(dev.db, child)
    found = await nobody.find(dev.db, utcnow() + timedelta(hours=1))
    assert child.code not in {left.code for left in found}
    assert await watch.tick(dev.db, at - timedelta(minutes=1)) == 0
    assert await watch.tick(dev.db, at + timedelta(minutes=1)) == 1
    await dev.db.refresh(child)
    assert child.waiting_on["kind"] == "queue" and not watch.waiting(child)
    assert await watch.tick(dev.db, at + timedelta(minutes=2)) == 0


async def test_too_little_traffic_waits_for_a_person(dev: Dev):  # noqa: F811
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    await _told(dev, child, verdict="short", unchecked="只看到 40 次访问，差 160 次")
    assert child.status == "review" and "差 160 次" in str(cards.ask_elements(child, child.ask))
    after = datetime.fromisoformat(child.ask[service.PASS_AT]) + timedelta(days=2)
    await review_pass.tick(dev.db, after, BASE)
    await dev.db.refresh(child)
    assert child.status == "review"

    # 再盯一段：结论作废，重新算最长时间，交回它接着看。
    since = watch.of(child)["since"]
    await _says(dev, child, "other", "周末再看两天")
    assert child.status != "review" and watch.owes_verdict(child)
    assert watch.of(child)["since"] > since


async def test_a_good_result_passes_by_itself(dev: Dev):  # noqa: F811
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    await _told(dev, child)
    after = datetime.fromisoformat(child.ask[service.PASS_AT]) + timedelta(minutes=1)
    assert await review_pass.tick(dev.db, after - timedelta(days=1, hours=1), BASE) == 0
    assert await review_pass.tick(dev.db, after, BASE) >= 0
    await dev.db.refresh(child)
    if child.status == "review":  # 到点那天先提醒一次。
        await review_pass.tick(dev.db, after + timedelta(days=1), BASE)
        await dev.db.refresh(child)
    assert child.status == "done"


async def test_trouble_goes_back_to_the_lead_without_a_card(dev: Dev):  # noqa: F811
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    await _told(dev, child, verdict="abnormal", actual="每小时 90 条报错")
    assert child.status == "done" and child.ask is None
    refused = await _handed(dev)
    assert refused["error"] and "线上验收" in refused["message"]
    # 修好重新看过的才算。
    again = await _send(dev)
    await _told(dev, again)
    await _says(dev, again, "reject", "结果页还是报错")
    assert again.status == "done" and "线上有问题" in again.summary
    assert (await _handed(dev))["error"]


async def test_a_later_release_needs_another_look(dev: Dev):  # noqa: F811
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    await _told(dev, child)
    await _says(dev, child, "pass")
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
    # 上一批的不算数到这一批；看完照常请需求负责人确认。
    assert watch.of(child)["batch"] == old.code
    await _told(dev, child)
    assert child.status == "review"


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
    assert "看到 200 次真实访问为止" in shown and "报错超过每小时 20 条" in shown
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
