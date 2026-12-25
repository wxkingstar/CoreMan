"""发出去的就是卡上写的：容易误拦、漏拦、来回停的几种情形。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import WorkTask, WorkTaskEvent
from coreman.core.systems_catalog import mcp_client
from coreman.core.work_tasks import cards, carry, ship
from tests.fakes.github import MERGED
from tests.integration.test_work_task_carry import SAND_CARD, _again
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_ship import MERGE_CARD, _click
from tests.integration.test_work_task_ship_github import PROD, SAND, _case, _push
from tests.integration.test_work_task_ship_repos import _platform_reads
from tests.integration.test_work_task_ship_scope import (
    LIVE,
    MIGRATE,
    OLD,
    PR_5,
    RED,
    SCHEMA,
    _on_main,
    _online,
    _other,
    _shipping,
)

LISTED = {"number": 5, "title": "改 5", "url": PR_5, "by": ""}


async def _answered(case: Any, root: Any, detail: dict[str, Any], status: str) -> None:
    """那件任务里放行人答过的一张卡。"""
    asked = await case.db.scalar(select(WorkTask).where(WorkTask.parent_id == root.id))
    asked.status = status
    event = WorkTaskEvent(
        work_task_id=asked.id,
        kind="answer",
        actor_type="human",
        actor_id=str(case.bob.id),
        agent_detail=detail,
    )
    case.db.add(event)
    await case.db.commit()


# ---- 这个 PR 是哪件任务的 ----


@pytest.mark.parametrize("where", ["listed", "stopped", "failed"])
async def test_a_task_that_only_mentioned_it_does_not_own_it(
    db_session, monkeypatch: pytest.MonkeyPatch, where: str
):
    """别的任务的卡上列过它、为它停下过、发布失败的原因里提到它：都不算那件任务的 PR，照发。"""
    case = await _shipping(db_session, monkeypatch)
    release = {**LIVE["release"], "plan": {"prs": [LISTED], "count": 1}}
    other = await _other(case, 3, card={"release": release}, option="merge_ok")
    if where == "stopped":
        kept = {"env": "sand", "prs": [LISTED], "tables": []}
        other.delivery = {**other.delivery, "stopped": {"o/r": kept}}
    if where == "failed":
        said = {"env": "sand", "conclusion": "failure", "failed": [f"等 {PR_5} 的作者确认"]}
        other.delivery = {**other.delivery, "deployments": [said]}
    await db_session.commit()
    question = await case.approve(MERGE_CARD, "ship_ok")
    _on_main(case, 5, 7)
    await case.tick()
    assert question.status == "waiting", question.summary
    case.github.finish(43)
    await case.tick(10)
    assert "这次还带了：r#5 改 5" in await case.note()


@pytest.mark.parametrize("why", ["before the platform", "on the list", "elsewhere", "cancelled"])
async def test_agreed_on_a_release_card(db_session, monkeypatch: pytest.MonkeyPatch, why: str):
    """那件任务里是在发布卡上同意的：以前的卡没写是不是最后一个环境，按环境名认；卡上列得全、
    没有它的，和后来取消了的，不算同意过它。"""
    case = await _shipping(db_session, monkeypatch)
    other = await _other(case)
    card: dict[str, Any] = {"repo_url": "https://github.com/o/r", "env": "sand", "last": True}
    if why == "before the platform":
        card.pop("last")
    if why == "on the list":
        # 员工记的合并没写是哪个 PR、什么时候：卡上列着它就是看过。
        card["plan"] = {"prs": [LISTED], "count": 1}
        first, last = other.delivery["history"]
        opened = {"stage": "pr_open", "url": PR_5}
        other.delivery = {"history": [first, opened, {k: last[k] for k in ("stage", "at")}]}
    if why == "elsewhere":
        card["plan"] = {"prs": [{**LISTED, "number": 4}], "count": 1}
    status = "cancelled" if why == "cancelled" else "done"
    await _answered(case, other, {"chosen": "release_ok", "release": card}, status)
    question = await case.approve(MERGE_CARD, "ship_ok")
    _on_main(case, 5, 7)
    await case.tick()
    stopped = why in ("elsewhere", "cancelled")
    assert (question.status == "done") is stopped, question.summary
    if stopped:
        note = await case.note()
        assert "T-X5 放行人没同意它上线" in note or "T-X5 还没有放行人同意它上线" in note


# ---- 表结构改动 ----


async def test_tables_nobody_wrote_down_stop_the_official_release_too(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """人自己合的也一样：带表结构改动、卡上没写的，不能不问就上线。"""
    case = await _shipping(db_session, monkeypatch)
    case.github.files[5] = [SCHEMA]
    await case.approve(MERGE_CARD, "ship_ok")
    _on_main(case, 5, 7)
    await case.tick()
    assert case.github.sent("/dispatches") == []
    assert "r#5（带表结构改动，卡上没写）" in await case.note()


async def test_only_what_he_saw_is_run_even_in_an_earlier_environment(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发到前面的环境、这次要执行表结构改动：又多了一个他没看过的，不能跟着一起执行。"""
    case = await _shipping(db_session, monkeypatch, [MIGRATE, PROD])
    case.github.files[7] = case.github.files[5] = [SCHEMA]
    await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    _on_main(case, 7)
    _, question = await _again(case, SAND_CARD)
    assert question is not None
    await _click(db_session, question, case.bob, "release_ok")
    _on_main(case, 5, 7)
    await case.tick(10)
    assert question.status == "done" and case.github.sent("/dispatches") == []
    note = await case.note()
    assert "没有发布到 sand：" in note and "r#5（带表结构改动，卡上没写）" in note

    out, question = await _again(case, SAND_CARD)
    assert "skipped" not in out and question is not None
    assert [pr["number"] for pr in question.ask["release"]["schema"]["prs"]] == [5, 7]
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick(10)
    assert case.github.sent("/dispatches")[0]["inputs"] == {"migrate": "true"}


async def test_going_back_does_not_run_migrations(db_session, monkeypatch: pytest.MonkeyPatch):
    """退回旧版本：这次的改动是撤下来的，不能说会执行它的表结构改动，也不带执行用的参数。"""
    case = await _shipping(db_session, monkeypatch, [{**MIGRATE, "inputs": {"tag": "{tag}"}}])
    case.github.files[7] = [SCHEMA]
    await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    _on_main(case, 7)
    await case.approve(SAND_CARD, "release_ok")
    await case.tick(10)
    case.github.finish(43)
    await case.tick(10)
    assert case.row.delivery["stage"] == "released"

    old = f"{OLD[:12]}-9"
    case.github.compared[f"{MERGED}...{OLD[:12]}"] = {
        "status": "behind",
        "total_commits": 0,
        "commits": [],
    }
    question = await case.ask({**SAND_CARD, "release_tag": old})
    assert question.ask["release"]["schema"]["prs"] == []
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick(10)
    assert case.github.sent("/dispatches")[-1]["inputs"] == {"tag": old}


async def test_an_old_approval_does_not_cover_its_own_tables(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """升级前点的「合并并发布」，卡上没写它带表结构改动：前面的环境重新问时也要写明，不沿用。"""
    case = await _shipping(db_session, monkeypatch, [SAND, PROD])
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(43, "Migrate", "column does not exist")
    await case.tick(10)
    assert question.status == "done"
    case.github.files[7] = [SCHEMA]
    _on_main(case, 7)
    out, question = await _again(case, SAND_CARD)
    assert "skipped" not in out and question is not None
    assert "要先由人执行" in str(cards.ask_elements(question, question.ask))


# ---- 重新发的卡 ----


async def test_the_new_card_counts_as_what_he_saw(db_session, monkeypatch: pytest.MonkeyPatch):
    """沿用不了、重新发的卡：按这张卡上列的比，不能还按上一次看过的，说卡上没列。"""
    case = await _shipping(db_session, monkeypatch)
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(43, "Migrate", "lock timeout")
    await case.tick(10)
    _on_main(case, 5, 7)
    monkeypatch.setattr(carry, "CARRY_MAX", 0)
    out, question = await _again(case, SAND_CARD)
    assert "skipped" not in out and question is not None
    assert [pr["number"] for pr in question.ask["release"]["plan"]["prs"]] == [7, 5]
    await _click(db_session, question, case.bob, "release_ok")
    # 他看着点了同意之后，那件任务里才有人说有问题：这个他已经看过了。
    await _other(case, card=LIVE, option="merge_ok")
    await case.tick(10)
    assert question.status == "waiting", question.summary
    case.github.finish(44)
    await case.tick(10)
    assert "卡上没列" not in await case.note()


# ---- 主干构建没过 ----


async def test_a_superseded_build_is_named_on_the_new_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """这次合并的构建被后来的合并顶掉、最新的那次没过：停下之后，新卡要写出来，点了就发，
    不能沿用同意、也不能点一次停一次。"""
    case = await _shipping(db_session, monkeypatch)
    newer = _push(id=2, head_sha="9" * 40, **RED)
    case.github.pushes = [newer, _push(conclusion="cancelled")]
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert "主干构建没过" in await case.note() and case.github.sent("/dispatches") == []
    out, question = await _again(case, SAND_CARD)
    assert "skipped" not in out and question is not None
    assert "主干构建没过" in str(cards.ask_elements(question, question.ask))
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick(10)
    assert len(case.github.sent("/dispatches")) == 1


async def test_a_broken_build_is_written_down_for_other_kinds_of_tasks(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """不是开发类的任务不记合并的提交：重新问的卡照样写明主干构建没过。"""
    case = await _shipping(db_session, monkeypatch)
    case.row.goal_kind = "operation"
    await db_session.commit()
    case.github.pushes = [_push(**RED)]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert "主干构建没过" in question.summary and case.github.sent("/dispatches") == []
    out, question = await _again(case, SAND_CARD)
    assert "skipped" not in out and question is not None
    assert "主干构建没过" in str(cards.ask_elements(question, question.ask))


async def test_a_retry_that_can_be_checked_is_not_called_unsure(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """第一次触发前没核对成、重发之前核对成了：结果里不再说没能核对。"""
    case = await _shipping(db_session, monkeypatch)
    question = await case.approve(MERGE_CARD, "ship_ok")
    case.github.compared[f"{OLD}...main"] = {"total_commits": 400, "commits": []}
    await case.tick()
    case.github.fail(43, "Deploy", "The self-hosted runner lost communication with the server.")
    await case.tick(10)
    _on_main(case, 7)
    await case.tick(70)
    case.github.finish(44)
    await case.tick(10)
    assert question.status == "done" and "没能核对" not in await case.note()


# ---- 几件事同时上线、经发布服务发 ----


@pytest.mark.parametrize("reask", ["scope", "build", "declined"])
async def test_a_stop_for_other_reasons_does_not_undo_his_approval(
    db_session, monkeypatch: pytest.MonkeyPatch, reask: str
):
    """那件任务里他同意了 #5 上线，平台因为别的改动、主干构建停下了：#5 还是他同意过的，不能让两件事
    互相拦着。他在发布服务那边拒绝了的，不算同意过。"""
    case = await _shipping(db_session, monkeypatch)
    other = await _other(case, card=LIVE)
    asked = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == other.id))
    detail = {"confirm": "declined"} if reask == "declined" else {"reask": reask}
    db_session.add(
        WorkTaskEvent(work_task_id=asked.id, kind="ship", actor_type="system", agent_detail=detail)
    )
    await db_session.commit()
    question = await case.approve(MERGE_CARD, "ship_ok")
    _on_main(case, 5, 7)
    await case.tick()
    assert (question.status == "done") is (reask == "declined"), question.summary


async def test_the_release_service_is_not_called_with_unseen_changes(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """内部系统经发布服务发：等他在那边确认的时候又合并了没同意上线的，不再让它发。"""
    waiting = mcp_client.ToolResult(True, "等本人确认", {"executed": False})
    case = await _case(db_session, monkeypatch, [SAND], token=None, reply=waiting, kind="internal")
    _platform_reads(monkeypatch, case)
    _online(case)
    _on_main(case, 7)
    case.github.pushes = [_push()]
    case.row.delivery = {
        **case.row.delivery,
        "merges": {"o/r": {"sha": MERGED, "pr_url": PR}},
        "history": [*case.row.delivery["history"], {"stage": "merged", "url": PR}],
    }
    await _other(case, card=LIVE, option="merge_ok")
    question = await case.approve(SAND_CARD, "release_ok")
    await case.tick()
    called = [call["name"] for call in case.gateway.calls].count(ship.config().release_tool)
    assert question.status == "waiting" and called == 1, question.summary
    _on_main(case, 5, 7)
    await case.tick(40)
    assert question.status == "done" and "r#5（T-X5 只同意了合并" in await case.note()
    assert [call["name"] for call in case.gateway.calls].count(ship.config().release_tool) == called


async def test_a_release_already_triggered_is_followed_not_called_off(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """触发了发布、还没记下来进程就没了：接着做的先认出那一次，不能因为后来又合并了别的，说没有发布。"""
    case = await _shipping(db_session, monkeypatch)
    question = await case.approve(MERGE_CARD, "ship_ok")
    save, lost = ship._save, []

    async def killed(session: Any, row: Any, job: Any, result: Any, *, base_url: str) -> bool:
        if job.memo.get("run") and not lost:
            lost.append(True)
            raise RuntimeError("killed")
        return await save(session, row, job, result, base_url=base_url)

    monkeypatch.setattr(ship, "_save", killed)
    await case.tick()
    assert lost and len(case.github.sent("/dispatches")) == 1
    await _other(case, card=LIVE, option="merge_ok")
    _on_main(case, 5, 7)
    await case.tick(70)
    assert question.status == "waiting", question.summary
    case.github.finish(43)
    await case.tick(10)
    assert question.status == "done" and "没有发布到" not in question.summary
    assert len(case.github.sent("/dispatches")) == 1
