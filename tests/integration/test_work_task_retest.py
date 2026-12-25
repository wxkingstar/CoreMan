"""一步就到正式环境的仓库：点了「合并并上线」，合并、构建好以后平台派 AI 在测试环境复测，通过了接着
上线，不再问人；没通过、没等到结论的停下交回。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from coreman.api.routers import work_task_tools
from coreman.core.db.models import Bot, OutboxItem, Task, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools, cards, carry, delivery, flow, retest, ship
from tests.fakes.github import MERGED
from tests.integration.test_work_task_carry import SAND_CARD, _again
from tests.integration.test_work_task_delivery import PR, REPORT
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_ship import MERGE_CARD, _click
from tests.integration.test_work_task_ship_github import Case, _case, _pause, _push
from tests.integration.test_work_task_ship_repos import BOTH, _question, _repos, _tool
from tests.integration.test_work_task_ship_scope import (
    LIVE,
    _on_main,
    _online,
    _other,
    _platform_reads,
)

# 没写 verify 的就是要复测。
STEP = {"env": "sand", "workflow": "promote.yml", "inputs": {"tag": "{tag}"}}
OFF = {**STEP, "verify": False}
NEXT = {"env": "prod", "workflow": "prod.yml", "inputs": {"tag": "{tag}"}}


async def _staff(case: Case, key: str) -> Bot:
    found = await case.db.scalar(select(Bot).where(Bot.bot_key == key))
    assert found is not None
    return found


async def _work(case: Case, bot: Bot, title: str, *urls: str) -> WorkTask:
    """这件事里已经做完的一件：交付了这些链接。"""
    row = WorkTask(
        title=title,
        brief="b",
        status="done",
        source="agent",
        assignee_bot_id=bot.id,
        principal_user_id=case.row.principal_user_id,
        parent_id=case.row.id,
        root_id=case.row.id,
        depth=1,
        artifacts=[{"title": "x", "url": url} for url in urls],
    )
    case.db.add(row)
    await case.db.commit()
    return row


async def _shipping(
    db_session, monkeypatch: pytest.MonkeyPatch, *, tester: bool = True
) -> tuple[Case, WorkTask]:
    """点了「合并并上线」，合并、构建都好了，平台走到复测这一步。"""
    case = await _case(db_session, monkeypatch, [STEP])
    await _work(case, await _staff(case, "e0"), "改退货页面", PR)
    if tester:
        await _work(case, await _staff(case, "e1"), "评审退货页面", REPORT)
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    return case, question


async def _retests(case: Case, question: WorkTask) -> list[WorkTask]:
    return list(
        await case.db.scalars(
            select(WorkTask).where(WorkTask.parent_id == question.id).order_by(WorkTask.id)
        )
    )


async def _submit(case: Case, child: WorkTask, passed: Any, evidence: str = "退货走通了") -> Any:
    bot = await case.db.get(Bot, child.assignee_bot_id)
    args = {"passed": passed, "evidence": evidence}
    return await _use(case.db, child, bot, case.turn, "submit_verification", args)


async def _close(case: Case, child: WorkTask) -> None:
    """它交付完、这一轮收尾。"""
    before, child.status, child.closed_at = child.status, "done", utcnow()
    await flow.settle(
        case.db, child, before_ask=None, before_status=before, actor_id=None, base_url=BASE
    )
    await case.db.commit()


async def _direct(case: Case, user_id: Any) -> list[OutboxItem]:
    rows = await case.db.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("%:ship-wait:%"))
    )
    return list(rows)


# ---- 平台自动派、通过了接着上线 ----


async def test_passing_retest_goes_live_without_asking_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _case(db_session, monkeypatch, [STEP])
    await _work(case, await _staff(case, "e0"), "改退货页面", PR)
    await _work(case, tester := await _staff(case, "e1"), "评审退货页面", REPORT)
    case.github.pushes = [_push(status="in_progress", conclusion=None)]
    question = await case.ask(MERGE_CARD)
    shown = str(cards.ask_elements(question, question.ask))
    assert "构建好先由 AI 员工在测试环境复测，通过了就上线到 `sand`（正式环境）" in shown
    await _click(db_session, question, case.bob, "ship_ok")
    assert "合并后先在测试环境复测" in question.waiting_on["human_text"]
    await case.tick()
    # 主干还在构建：先不派。
    assert await _retests(case, question) == []

    case.github.pushes[0].update(status="completed", conclusion="success")
    await case.tick(20)
    [child] = await _retests(case, question)
    assert child.assignee_bot_id == tester.id and child.status in ("todo", "waiting", "in_progress")
    assert MERGED[:12] in child.brief and PR in child.brief and REPORT in child.brief
    assert "submit_verification" in child.brief
    assert f"{tester.name}正在测试环境复测（{child.code}）" in question.waiting_on["human_text"]
    # 复测完之前不发布；看多少次都只派一次。
    await case.tick(20)
    assert case.github.sent("/dispatches") == [] and len(await _retests(case, question)) == 1

    assert (await _submit(case, child, True))["ok"]
    assert child.status != "done"
    await case.tick(10)
    # 它还没收尾：先等它这一轮结束。
    assert case.github.sent("/dispatches") == []
    await _close(case, child)
    await case.tick(10)
    assert len(case.github.sent("/dispatches")) == 1
    case.github.finish(42)
    await case.tick(20)
    assert question.status == "done" and case.row.delivery["stage"] == "released"
    note = await case.note()
    assert f"{tester.name}在测试环境复测通过（{child.code}）：退货走通了" in note
    asked = await db_session.scalars(
        select(WorkTask.id).where(WorkTask.parent_id == case.row.id, WorkTask.ask.is_not(None))
    )
    assert set(asked) <= {question.id}


async def test_failed_retest_stops_and_a_new_card_is_needed(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, question = await _shipping(db_session, monkeypatch)
    [child] = await _retests(case, question)
    assert (await _submit(case, child, False, "金额列是空的"))["ok"]
    await _close(case, child)
    await case.tick(10)
    assert question.status == "done" and case.github.sent("/dispatches") == []
    assert "复测没通过" in question.summary
    note = await case.note()
    assert "金额列是空的" in note and "派开发员工按上面没过的地方修好" in note
    assert "没有发布到 sand（正式环境）" in note and "沿用这次的同意" not in note
    # 放行人以为点完就上线了：另外告诉他。
    [told] = await _direct(case, case.bob.id)
    assert "复测没通过" in str(told.payload) and "金额列是空的" in str(told.payload)

    # 不沿用那次同意；卡上写明复测没通过，他点了同意就直接发。
    out, again = await _again(case, SAND_CARD)
    assert "skipped" not in out and again is not None
    shown = str(cards.ask_elements(again, again.ask))
    assert "复测没通过" in shown and "点同意就直接上线" in shown
    await _click(db_session, again, case.bob, "release_ok")
    await case.tick(10)
    assert await _retests(case, again) == [] and len(case.github.sent("/dispatches")) == 1


# ---- 派不出去、等不到 ----


async def test_nobody_to_send_wakes_the_lead_then_times_out(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """这件事里没有评审过它的：叫牵头的安排；一小时没有结论，不上线、交回并告诉放行人。"""
    case, question = await _shipping(db_session, monkeypatch, tester=False)
    assert await _retests(case, question) == []
    woken = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{case.row.code}").order_by(Task.id.desc())
    )
    assert woken.payload["work_trigger"] == "retest"
    assert f"verifies 填 {question.code}" in woken.payload["work_note"]
    assert "等牵头的 AI 员工安排测试环境复测" in question.waiting_on["human_text"]
    # 只叫一次。
    await _finish_runs(db_session, case.row)
    await db_session.commit()
    await case.tick(20)
    assert await db_session.scalar(select(Task.id).order_by(Task.id.desc())) == woken.id

    await case.tick(retest.LIMIT.total_seconds() - 30)
    assert question.status == "waiting"
    await case.tick(60)
    assert question.status == "done" and case.github.sent("/dispatches") == []
    assert "等了 60 分钟，没有等到测试环境的复测结论" in question.summary
    note = await case.note()
    assert "换一位员工复测" in note and "点同意直接上" in note
    assert len(await _direct(case, case.bob.id)) == 1
    out, again = await _again(case, SAND_CARD)
    assert again is not None and "没有等到测试环境的复测结论" in str(again.ask["release"]["retest"])


async def test_lead_sends_someone_with_verifies(db_session, monkeypatch: pytest.MonkeyPatch):
    case, question = await _shipping(db_session, monkeypatch, tester=False)
    maker, other = await _staff(case, "e0"), await _staff(case, "e1")

    async def send(bot: Bot, code: str) -> dict[str, Any]:
        args = {
            "title": "复测退货",
            "brief": "把退货走一遍",
            "assignee": {"type": "bot", "id": str(bot.id)},
            "verifies": code,
        }
        return await _use(db_session, case.row, case.lead, case.turn, "create_task", args)

    refused = await send(maker, question.code)
    assert refused["error"] == "invalid_arguments" and "写过这个 PR" in refused["message"]
    refused = await send(other, "T-0")
    assert refused["error"] == "invalid_arguments" and "不在等复测" in refused["message"]
    made = await send(other, question.code)
    assert made.get("code"), made
    [child] = await _retests(case, question)
    assert child.code == made["code"] and "submit_verification" in child.brief
    await db_session.commit()
    await case.tick(20)
    assert "正在测试环境复测" in question.waiting_on["human_text"]
    assert (await _submit(case, child, True))["ok"]
    await _close(case, child)
    await case.tick(10)
    assert len(case.github.sent("/dispatches")) == 1


# ---- 结论只认被派的那一次 ----


async def test_only_the_assigned_retest_counts(db_session, monkeypatch: pytest.MonkeyPatch):
    case, question = await _shipping(db_session, monkeypatch)
    tester = await _staff(case, "e1")
    # 这件事里别的任务、以前的评审都不能提交；工具也不列给它们。
    review = await db_session.scalar(select(WorkTask).where(WorkTask.title == "评审退货页面"))
    refused = await _use(
        db_session,
        review,
        tester,
        case.turn,
        "submit_verification",
        {"passed": True, "evidence": "x"},
    )
    assert refused["error"] == "invalid_arguments" and "只有平台派的复测" in refused["message"]
    [child] = await _retests(case, question)
    assert await retest.assigned(db_session, child)
    assert not await retest.assigned(db_session, review)
    names = {one["name"] for one in agent_tools.definitions()}
    assert "submit_verification" not in names
    listed = agent_tools.definitions(verify=True)
    assert "submit_verification" in {one["name"] for one in listed}
    assert work_task_tools.retest is retest

    # 正文里写「通过」不算；没提交结论也不能就这样交付。
    done = {"result": "复测通过，可以上线", "output": "o", "digest": "d"}
    out = await _use(db_session, child, tester, case.turn, "submit_result", done)
    assert out["error"] == "invalid_arguments" and "submit_verification" in out["message"]
    child.summary = "复测通过，可以上线"
    await _close(case, child)
    await case.tick(20)
    assert case.github.sent("/dispatches") == [] and question.status == "waiting"
    bad = await _submit(case, child, "true")
    assert bad["error"] == "invalid_arguments"

    # 换了人：之前派的那一位再提交不算。
    args = {
        "title": "再复测一次",
        "brief": "b",
        "assignee": {"type": "bot", "id": str(tester.id)},
        "verifies": question.code,
    }
    made = await _use(db_session, case.row, case.lead, case.turn, "create_task", args)
    assert made.get("code"), made
    late = await _submit(case, child, True)
    assert late["error"] == "invalid_arguments" and "另派了别人" in late["message"]
    child = (await _retests(case, question))[-1]
    assert (await _submit(case, child, False, "没过"))["ok"]
    twice = await _submit(case, child, True)
    assert twice["error"] == "invalid_arguments" and "只认第一次" in twice["message"]
    await _close(case, child)
    await case.tick(20)
    assert question.status == "done" and case.github.sent("/dispatches") == []
    # 平台不在等它了：再提交没有用。
    gone = await _submit(case, child, True)
    assert gone["error"] == "invalid_arguments" and "不作数" in gone["message"]


# ---- 哪些不复测 ----


@pytest.mark.parametrize("releases", [[OFF], [STEP, NEXT]])
async def test_switched_off_or_more_environments_do_not_retest(
    db_session, monkeypatch: pytest.MonkeyPatch, releases: list[dict[str, Any]]
):
    case = await _case(db_session, monkeypatch, releases)
    case.github.pushes = [_push()]
    question = await case.ask(MERGE_CARD)
    assert "复测，通过了" not in str(cards.ask_elements(question, question.ask))
    await _click(db_session, question, case.bob, "ship_ok")
    await case.tick()
    assert len(case.github.sent("/dispatches")) == 1 and await _retests(case, question) == []


async def test_cards_sent_before_the_upgrade_go_live_as_written(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """升级前发出去的卡没写复测，他同意的是合并完直接上线：照卡上写的做。"""
    case = await _case(db_session, monkeypatch, [STEP])
    case.github.pushes = [_push()]
    question = await case.ask(MERGE_CARD)
    merge = question.ask["merge"]
    release = {key: value for key, value in merge["release"].items() if key != "verify"}
    old = {key: value for key, value in merge.items() if key != "money"}
    question.ask = {**question.ask, "merge": {**old, "release": release}}
    await db_session.commit()
    assert "复测" not in str(cards.ask_elements(question, question.ask))
    await _click(db_session, question, case.bob, "ship_ok")
    await case.tick()
    assert len(case.github.sent("/dispatches")) == 1


# ---- 暂停、又合并了别的、几个仓库 ----


async def test_paused_while_retesting(db_session, monkeypatch: pytest.MonkeyPatch):
    """复测期间暂停：不发布，停着的时间不算进等结论的时间；继续后按已经提交的结论接着做。"""
    case, question = await _shipping(db_session, monkeypatch)
    [child] = await _retests(case, question)
    await _pause(case, True)
    await case.tick(retest.LIMIT.total_seconds() + 600)
    assert question.status == "waiting" and "任务暂停了" in question.waiting_on["human_text"]
    await _pause(case, False)
    await case.tick(20)
    assert question.status == "waiting"
    assert (await _submit(case, child, True))["ok"]
    await _close(case, child)
    await _pause(case, True)
    await case.tick(20)
    assert case.github.sent("/dispatches") == []
    await _pause(case, False)
    await case.tick(20)
    assert len(case.github.sent("/dispatches")) == 1


@pytest.mark.parametrize("tested", [False, True])
async def test_someone_else_merged_while_retesting(
    db_session, monkeypatch: pytest.MonkeyPatch, tested: bool
):
    """复测期间又有别人合并进来：发布前照样重新核对范围；那个也要先复测的，没过就不带上。"""
    case = await _case(db_session, monkeypatch, [STEP])
    _platform_reads(monkeypatch, case)
    _online(case)
    _on_main(case)
    await _work(case, await _staff(case, "e1"), "评审退货页面", REPORT)
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    [child] = await _retests(case, question)
    root = await _other(case, card={"release": {**LIVE["release"], "verify": True}})
    if tested:
        asked = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == root.id))
        db_session.add(
            WorkTaskEvent(
                work_task_id=asked.id,
                kind="ship",
                actor_type="system",
                agent_detail={"ok": True, "retest": {"passed": True, "commits": {"o/r": "x"}}},
            )
        )
        await db_session.commit()
    _on_main(case, 5, 7)
    assert (await _submit(case, child, True))["ok"]
    await _close(case, child)
    await case.tick(10)
    assert bool(case.github.sent("/dispatches")) is tested
    if not tested:
        assert question.status == "done"
        assert "T-X5 合并了，还没在测试环境复测通过" in await case.note()


async def test_several_repos_are_retested_once_together(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """一张卡上几个仓库：都合并、构建好才派一次，通过后依次上线。"""
    case, web = await _repos(db_session, monkeypatch, [STEP])
    await _work(case, await _staff(case, "e1"), "评审退货页面", REPORT)
    question = await _question(case, await _tool(case, BOTH))
    assert "先由 AI 员工在测试环境复测，都通过了依次上线" in str(
        cards.ask_elements(question, question.ask)
    )
    assert (await _use(db_session, case.row, case.lead, case.turn, "wait_for", {}))["ok"]
    await _finish_runs(db_session, case.row)
    await _click(db_session, question, case.bob, "ship_ok")
    for _ in range(4):
        await case.tick(20)
    [child] = await _retests(case, question)
    assert MERGED[:12] in child.brief and web.merged[:12] in child.brief
    assert case.github.sent("/dispatches") == []
    assert (await _submit(case, child, True))["ok"]
    await _close(case, child)
    await case.tick(20)
    assert len(case.github.sent("/dispatches")) == 1


async def test_carried_release_is_still_retested(db_session, monkeypatch: pytest.MonkeyPatch):
    """停在构建那一步、处理好重新问发布的：沿用他的同意不再问人，但复测还没做，照样先复测。"""
    case = await _case(db_session, monkeypatch, [STEP])
    await _work(case, await _staff(case, "e1"), "评审退货页面", REPORT)
    _platform_reads(monkeypatch, case)
    _online(case)
    _on_main(case)
    case.github.pushes = [_push(conclusion="failure", html_url="https://ci.example.com/1")]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert question.status == "done" and "没过" in question.summary
    case.github.pushes = [_push()]
    out, again = await _again(case, SAND_CARD)
    assert out["skipped"] == "approved"
    again = await db_session.scalar(select(WorkTask).where(WorkTask.code == out["code"]))
    assert [step["do"] for step in again.waiting_on["steps"]] == ["build", "verify", "release"]
    await case.tick(20)
    await db_session.refresh(again)
    [child] = await _retests(case, again)
    assert PR in child.brief and case.github.sent("/dispatches") == []
    assert (await _submit(case, child, True))["ok"]
    await _close(case, child)
    await case.tick(20)
    assert len(case.github.sent("/dispatches")) == 1


def test_plan_without_retest_keeps_the_old_order():
    """不复测的，每个仓库照旧先等自己的构建再发布。"""
    release = {"owner": "o", "workflow": "w.yml", "env": "sand", "last": True}
    cards_ = [
        {
            "pr_url": f"https://github.com/o/{name}/pull/1",
            "migrations": [],
            "release": {**release, "repo": name, "repo_url": f"https://github.com/o/{name}"},
        }
        for name in ("r", "web")
    ]
    ask = {"merge": {**cards_[0], "more": cards_[1:]}}
    order = [step["do"] for step in ship.plan_steps(ask, "ship_ok")]
    assert order == ["ready", "merge", "merge", "build", "release", "build", "release"]


# ---- 派给谁、谁的结论算数 ----


@pytest.mark.parametrize(
    ("title", "checks"),
    [
        ("评审退货页面", True),
        ("评审修复后的退货", True),
        ("[web] 回归退货", True),
        # 写代码的事标题里也会有这些字：不能让他自己复测自己写的。
        ("按评审意见修改退货页面", False),
        ("给退货页面加测试", False),
        ("测试环境登不上", False),
        ("登录验证码接口", False),
    ],
)
async def test_whoever_wrote_the_change_never_retests_it(
    db_session, monkeypatch: pytest.MonkeyPatch, title: str, checks: bool
):
    case = await _case(db_session, monkeypatch, [STEP])
    await _work(case, await _staff(case, "e1"), title, PR)
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert bool(await _retests(case, question)) is checks


async def test_a_retest_cannot_be_passed_on_to_the_author(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, question = await _shipping(db_session, monkeypatch)
    [child] = await _retests(case, question)
    maker, tester = await _staff(case, "e0"), await _staff(case, "e1")
    args = {"to_bot_id": str(maker.id), "reason": "他熟", "handoff": "测退货"}
    out = await _use(db_session, child, tester, case.turn, "handoff_task", args)
    assert out["error"] == "invalid_arguments" and "report_stuck" in out["message"]
    assert child.assignee_bot_id == tester.id
    # 人在任务页上改派给了写这个 PR 的员工：他提交的也不算。
    child.assignee_bot_id = maker.id
    await db_session.commit()
    out = await _submit(case, child, True)
    assert out["error"] == "invalid_arguments" and "写过这个 PR" in out["message"]


async def test_the_lead_does_not_have_to_name_the_commits(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, question = await _shipping(db_session, monkeypatch, tester=False)
    args = {
        "title": "复测退货",
        "brief": "把退货走一遍",
        "assignee": {"type": "bot", "id": str((await _staff(case, "e1")).id)},
        "verifies": question.code,
    }
    await _use(db_session, case.row, case.lead, case.turn, "create_task", args)
    [child] = await _retests(case, question)
    assert MERGED[:12] in child.brief


# ---- 复测期间情况变了 ----


async def test_cancelled_at_the_last_moment_sends_nobody(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """正要派人时这件问题被取消了：不再派。"""
    latest = retest._latest

    async def cancelled(session, question_id, commits):
        await session.execute(
            update(WorkTask)
            .where(WorkTask.id == question_id)
            .values(status="cancelled", waiting_on=None)
            .execution_options(synchronize_session=False)
        )
        return await latest(session, question_id, commits)

    monkeypatch.setattr(retest, "_latest", cancelled)
    case, question = await _shipping(db_session, monkeypatch)
    assert await _retests(case, question) == [] and case.github.sent("/dispatches") == []


@pytest.mark.parametrize("later", [False, True])
async def test_someone_reports_a_problem_while_retesting(
    db_session, monkeypatch: pytest.MonkeyPatch, later: bool
):
    """他点了同意之后又有人在验收卡上说有问题、还没复验：复测通过了也不自动上线。之前说的不算，他是
    看着点的。"""
    case, question = await _shipping(db_session, monkeypatch)
    at = utcnow()
    agreed = {**question.waiting_on["agreed"], "at": at.isoformat()}
    question.waiting_on = {**question.waiting_on, "agreed": agreed}
    said = delivery.Checked(
        "T-X9", case.alice.id, None, "other", "金额不对", at + timedelta(minutes=1 if later else -1)
    )

    async def checked(session, root):
        return [said]

    monkeypatch.setattr(delivery, "_checked", checked)
    # 他点同意之前需求方已经验收过。
    history = [
        {**entry, "at": (at - timedelta(hours=1)).isoformat()}
        for entry in case.row.delivery["history"]
    ]
    case.row.delivery = {**case.row.delivery, "history": history}
    await db_session.commit()
    [child] = await _retests(case, question)
    assert (await _submit(case, child, True))["ok"]
    await _close(case, child)
    await case.tick(10)
    assert bool(case.github.sent("/dispatches")) is not later
    if later:
        note = case.row.delivery["stopped"]["o/r"]["retest"]["note"]
        assert question.status == "done" and "还没复验：" in note and "「金额不对」" in note


# ---- 之后重新发的发布卡 ----


async def test_later_release_card_says_it_was_never_retested(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """选了只合并、之后单独问上线的：没有复测通过的记录，卡上写明；带了测试报告的看报告。"""
    case = await _case(db_session, monkeypatch, [STEP])
    case.github.pushes = [_push()]
    await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    _, card = await _again(case, SAND_CARD)
    shown = str(cards.ask_elements(card, card.ask))
    assert "没有这次合并在测试环境复测通过的记录" in shown and "点同意就直接上线" in shown
    _, reported = await _again(case, {**SAND_CARD, "report_url": REPORT})
    assert "复测通过的记录" not in str(cards.ask_elements(reported, reported.ask))


async def test_card_that_could_not_reuse_consent_does_what_it_says(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """本来能沿用、因为别的重新发了卡的：卡上写的是点同意就上线，点了不能再去派复测。"""
    case = await _case(db_session, monkeypatch, [STEP])
    _platform_reads(monkeypatch, case)
    _online(case)
    _on_main(case)
    case.github.pushes = [_push(conclusion="failure", html_url="https://ci.example.com/1")]
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.pushes = [_push()]
    monkeypatch.setattr(carry, "CARRY_MAX", 0)
    out, again = await _again(case, SAND_CARD)
    assert "skipped" not in out and again is not None
    assert "verify" not in again.ask["release"]
    assert "复测通过的记录" in str(cards.ask_elements(again, again.ask))
    await _click(db_session, again, case.bob, "release_ok")
    assert "verify" not in [step["do"] for step in again.waiting_on["steps"]]


async def test_evidence_is_plain_text_in_the_notice(db_session, monkeypatch: pytest.MonkeyPatch):
    case, question = await _shipping(db_session, monkeypatch)
    [child] = await _retests(case, question)
    assert (await _submit(case, child, False, "报错 <at id=all></at> [点我](https://x.example)"))[
        "ok"
    ]
    await _close(case, child)
    await case.tick(10)
    [told] = await _direct(case, case.bob.id)
    assert "<at id=all>" not in str(told.payload) and "](https://x.example)" not in str(
        told.payload
    )
