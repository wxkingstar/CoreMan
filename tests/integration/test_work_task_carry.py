"""同意过、验收过，之后没有要人再看的变化：平台沿用，不再发卡。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update

from coreman.core.db.models import RepoGate, WorkTask, WorkTaskEvent
from coreman.core.systems_catalog import mcp_client
from coreman.core.work_tasks import (
    agent_tools,
    cards,
    carry,
    delivery,
    flow,
    github_person,
    merge_review,
    service,
    ship,
    ship_scope,
)
from tests.fakes.github import HEAD, TAG
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_ship import (
    CONFIG,
    MERGE_CARD,
    _click,
    _compare,
    _fake_github,
    _patch,
)
from tests.integration.test_work_task_ship_github import (
    DECLINED,
    PROD,
    SAND,
    UNCONFIRMED,
    Case,
    _agreed,
    _case,
    _gateway_case,
    _push,
    _stages,
)

NEXT = "b" * 40
WEB = "https://github.com/o/web/pull/3"
CLOSED = "https://github.com/o/old/pull/1"
SAND_CARD = {"release_repo": "https://github.com/o/r", "release_env": "sand"}
PROD_CARD = {"release_repo": "https://github.com/o/r", "release_env": "prod"}
CODE = _patch("app/x.py", "+fix")
SYNCED = {
    f"{HEAD}...{NEXT}": _compare([_patch("app/other.py", "+main")]),
    f"main...{HEAD}": _compare([CODE]),
    f"main...{NEXT}": _compare([CODE]),
}
CHANGED = {**SYNCED, f"main...{NEXT}": _compare([_patch("app/x.py", "+fix differently")])}
# 合并主干时在同一个文件上解决了冲突：评审员要复审，人不用再看。
BASES = "1" * 40, "2" * 40
RESOLVED = {
    f"{HEAD}...{NEXT}": _compare([_patch("app/x.py", "+both")]),
    # 同步进来的主干也改了它。
    "{}...{}".format(*BASES): _compare([_patch("app/x.py", "+main")]),
    f"main...{HEAD}": {
        **_compare([CODE]),
        "merge_base_commit": {"sha": BASES[0]},
        "commits": [{"sha": HEAD, "parents": [{}]}],
    },
    f"main...{NEXT}": {
        **_compare([_patch("app/x.py", "+both")]),
        "merge_base_commit": {"sha": BASES[1]},
        "commits": [{"sha": HEAD, "parents": [{}]}, {"sha": NEXT, "parents": [{}, {}]}],
    },
}
REPORTED = {**MERGE_CARD, "report_commit": NEXT}


async def _again(case: Case, args: dict[str, Any]) -> tuple[dict[str, Any], WorkTask | None]:
    """调度员再问一次：返回工具的答复和问题子任务。"""
    out = await _use(
        case.db,
        case.row,
        case.lead,
        case.turn,
        "ask_human",
        {"question": "同意吗？", "context": "看过再定", "to_user_id": str(case.bob.id), **args},
    )
    if out.get("code"):
        assert (await _use(case.db, case.row, case.lead, case.turn, "wait_for", {}))["ok"]
        await _finish_runs(case.db, case.row)
    await case.db.commit()
    return out, await case.db.scalar(
        select(WorkTask).where(WorkTask.code == str(out.get("code") or ""))
    )


def _moved(monkeypatch: pytest.MonkeyPatch, case: Case, head: str = NEXT) -> None:
    """PR 到了新的提交；平台读到的和假 GitHub 一致。"""
    case.github.pr["head"] = {"sha": head}

    async def read(url: str, **_: Any) -> merge_review.PullRequest:
        return merge_review.pull_request(case.github.pr)

    monkeypatch.setattr(merge_review, "read", read)


async def _bind(case: Case, head: str) -> None:
    """需求负责人验收的是这个提交（`_setup` 里的那条没有绑定提交）。"""
    history = [h for h in case.row.delivery["history"] if h["stage"] != "accepted"]
    seen = {"stage": "accepted", "approver_id": str(case.alice.id), "heads": {"o/r#7": head}}
    case.row.delivery = {**case.row.delivery, "history": [*history, seen]}
    await case.db.commit()


async def _conflicted(case: Case, monkeypatch: pytest.MonkeyPatch, option: str) -> WorkTask:
    """他点了同意、平台去合并时有冲突，交回了调度员；之后员工解决了冲突，PR 有新提交。"""
    case.github.pr["mergeable_state"] = "dirty"
    question = await case.approve(MERGE_CARD, option)
    await case.tick()
    assert question.status == "done" and "冲突" in question.summary
    assert "沿用这次的同意" in await case.note()
    case.github.pr["mergeable_state"] = "clean"
    _moved(monkeypatch, case)
    return question


async def test_conflict_resolved_is_merged_without_asking_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """同意过、平台合并时有冲突：解决之后重新问，不发卡，接着合并、发布，写明沿用了哪次。"""
    case = await _case(db_session, monkeypatch, [SAND])
    await _bind(case, HEAD)
    first = await _conflicted(case, monkeypatch, "ship_ok")
    await _fake_github(monkeypatch, RESOLVED)
    case.github.pushes = [_push()]
    out, question = await _again(case, REPORTED)
    assert out["skipped"] == "approved" and first.code in out["next"], out
    assert question is not None and question.ask is None
    assert question.waiting_on["kind"] == "ship" and question.assignee_user_id == case.bob.id
    asked = await db_session.scalar(
        select(func.count())
        .select_from(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == question.id, WorkTaskEvent.kind == "asked")
    )
    assert asked == 0
    # 经过里记着沿用的是哪一次：同一次同意最多沿用几次靠它数。
    given = await db_session.scalar(
        select(WorkTaskEvent.id).where(
            WorkTaskEvent.work_task_id == first.id, WorkTaskEvent.kind == "answer"
        )
    )
    note = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == question.id, WorkTaskEvent.kind == "ship"
        )
    )
    assert note.agent_detail["carried"] == given and first.code in note.human_text
    # 没有发卡，也不占这件事问人的次数。
    assert await agent_tools._asked(db_session, case.row.id, lead=True) == 0
    history = case.row.delivery["history"]
    assert history[-1]["stage"] == "merge_approved" and history[-1]["approver"] == "bob"
    assert "解决了冲突（改到 app/x.py）" in history[-1]["note"] and history[-1]["head"] == NEXT
    assert history[-2]["stage"] == "accepted" and history[-2]["heads"] == {"o/r#7": NEXT}

    await case.tick()
    assert case.github.sent("/merge") == [{"sha": NEXT, "merge_method": "merge"}]
    case.github.finish(42)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"
    # 他没看过解决冲突改了什么：结果里写明改到了哪几个文件。
    assert "沿用上次的同意，之后解决冲突改到了 app/x.py" in await case.note()


async def test_merge_only_stays_merge_only(db_session, monkeypatch: pytest.MonkeyPatch):
    """上次选的是「只合并，先不上线」：沿用时也只合并。"""
    case = await _case(db_session, monkeypatch, [SAND])
    await _conflicted(case, monkeypatch, "merge_ok")
    await _fake_github(monkeypatch, SYNCED)
    out, question = await _again(case, MERGE_CARD)
    assert out["skipped"] == "approved" and question is not None
    await case.tick()
    assert case.github.pr["merged"] and question.status == "done"
    assert case.github.sent("/dispatches") == [] and _stages(case.row)[-1] == "merged"


async def test_changed_code_needs_a_new_look(db_session, monkeypatch: pytest.MonkeyPatch):
    """改了代码：验收、同意都不沿用，写明之后改了什么。"""
    case = await _case(db_session, monkeypatch, [SAND])
    await _bind(case, HEAD)
    await _conflicted(case, monkeypatch, "ship_ok")
    await _fake_github(monkeypatch, CHANGED)
    out, _ = await _again(case, REPORTED)
    assert out["error"] == "invalid_arguments" and "按当前提交复验" in out["message"]
    assert "改了 app/x.py" in out["message"] and "/compare/" in out["message"]

    await _bind(case, NEXT)
    out, question = await _again(case, REPORTED)
    assert "skipped" not in out and question is not None and question.ask is not None
    # 新卡上写明他上次同意之后变了哪几个文件。
    assert question.ask["merge"]["changed"] == "改了 app/x.py"
    shown = str(cards.ask_elements(question, question.ask))
    assert "**上次同意之后**：改了 app/x.py" in shown


@pytest.mark.parametrize("why", ["recheck", "said no", "cancelled", "old", "removed", "used up"])
async def test_approval_that_no_longer_counts(
    db_session, monkeypatch: pytest.MonkeyPatch, why: str
):
    """要他重新看、后来说了先不合、那张卡取消了、太久、不再是放行人、沿用够了：照常发卡。"""
    case = await _case(db_session, monkeypatch, [SAND])
    first = await _conflicted(case, monkeypatch, "ship_ok")
    await _fake_github(monkeypatch, SYNCED)
    args = dict(MERGE_CARD)
    answered = select(WorkTaskEvent).where(
        WorkTaskEvent.work_task_id == first.id, WorkTaskEvent.kind == "answer"
    )
    if why == "recheck":
        args["recheck"] = True
    elif why == "said no":
        _, second = await _again(case, {**MERGE_CARD, "recheck": True})
        assert second is not None
        before = second.ask
        await service.answer(
            db_session, second, case.bob, ask_id=before["id"], option="other", text="先不合"
        )
        await flow.settle(
            db_session,
            second,
            before_ask=before,
            before_status="waiting",
            actor_id=case.bob.id,
            base_url=BASE,
        )
        await _finish_runs(db_session, case.row)
    elif why == "cancelled":
        first.status = "cancelled"
    elif why == "old":
        await db_session.execute(
            update(WorkTaskEvent)
            .where(WorkTaskEvent.id == (await db_session.scalar(answered)).id)
            .values(created_at=WorkTaskEvent.created_at - carry.KEEP - timedelta(minutes=1))
        )
    elif why == "removed":
        gate = await db_session.scalar(select(RepoGate).where(RepoGate.repo == "o/r"))
        gate.approvers = [case.alice.id]
    else:
        used = (await db_session.scalar(answered)).id
        for _ in range(carry.CARRY_MAX):
            detail = {"carried": used}
            db_session.add(
                WorkTaskEvent(
                    work_task_id=case.row.id,
                    kind="ship",
                    actor_type="system",
                    agent_detail=detail,
                )
            )
    await db_session.commit()
    out, question = await _again(case, args)
    assert "skipped" not in out and question is not None and question.ask is not None, out
    assert question.waiting_on is None or question.waiting_on.get("kind") != "ship"


async def _typed_no(case: Case, args: dict[str, Any], tool: str) -> WorkTask:
    """又发了一张卡，他没点、打字说先别；调度员照提示记下来，或把卡取消了。"""
    out, card = await _again(case, {**args, "recheck": True})
    assert card is not None, out
    word = "result" if tool == "resolve_task" else "reason"
    done = await _use(
        case.db, case.row, case.lead, case.turn, tool, {"code": card.code, word: "他说先别"}
    )
    assert done.get("ok"), done
    return card


@pytest.mark.parametrize("tool", ["resolve_task", "cancel_task"])
async def test_a_typed_no_takes_the_earlier_merge_approval_back(
    db_session, monkeypatch: pytest.MonkeyPatch, tool: str
):
    """同意过、没合成，再问的那张他打字说先别合，按提示收掉了：下次照常发卡，不沿用更早的同意，
    也查不到他批准过合并、发布，不叫员工替他去做。"""
    case = await _case(db_session, monkeypatch, [SAND])
    await _conflicted(case, monkeypatch, "ship_ok")
    await _fake_github(monkeypatch, SYNCED)
    assert await carry.approved_merge(db_session, case.row, PR) is not None
    assert await ship.cleared(db_session, case.row, case.bob)
    await _typed_no(case, MERGE_CARD, tool)
    assert await carry.approved_merge(db_session, case.row, PR) is None
    assert await carry.approved_release(db_session, case.row, "o/r", "sand") is None
    assert await ship.cleared(db_session, case.row, case.bob) == []

    out, question = await _again(case, MERGE_CARD)
    assert "skipped" not in out and question is not None and question.ask is not None, out
    await case.tick()
    assert not case.github.pr["merged"]


async def test_a_typed_no_about_something_else_keeps_the_approval(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """先别发 prod：发 sand 的同意照旧算数。"""
    case = await _case(db_session, monkeypatch, [SAND, PROD])
    await _live_on_sand(case)
    await _typed_no(case, PROD_CARD, "resolve_task")
    assert await carry.approved_release(db_session, case.row, "o/r", "sand") is not None
    assert await carry.approved_merge(db_session, case.row, PR) is not None


@pytest.mark.parametrize("stage", ["merge", "release"])
@pytest.mark.parametrize("how", ["declined", "missed", "declined later"])
async def test_not_carried_after_he_declined_at_the_gateway(
    db_session, monkeypatch: pytest.MonkeyPatch, stage: str, how: str
):
    """他在发布服务那边拒绝了、或一直没确认（包括沿用那次同意再做的时候）：照常发卡请他点，
    不拿原来的同意再去要他确认一次。"""
    case = await _case(db_session, monkeypatch, [SAND], token=None, reply=DECLINED, kind="internal")
    if how == "missed":
        case.gateway.result = UNCONFIRMED
    elif how == "declined later":
        case.gateway.result = mcp_client.ToolResult(False, "连不上")
    call = case.gateway.call

    async def answer(url: str, token: str, name: str, *args: Any, **kwargs: Any) -> Any:
        if stage == "release" and name == CONFIG.merge_tool:
            return mcp_client.ToolResult(True, "merged")
        return await call(url, token, name, *args, **kwargs)

    monkeypatch.setattr(case.gateway, "call", answer)
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    args = MERGE_CARD if stage == "merge" else SAND_CARD
    if how == "missed":
        await case.tick(ship.CONFIRM_WAIT.total_seconds())
    elif how == "declined later":
        case.gateway.result = DECLINED
        out, _ = await _again(case, args)
        assert out["skipped"] == "approved", out
        await case.tick()
    note = await case.note()
    assert "这次要发卡请他重新点" in note and "沿用这次的同意" not in note
    assert await ship.cleared(db_session, case.row, case.bob) == []
    out, question = await _again(case, args)
    assert "skipped" not in out and question is not None and question.ask is not None, out


async def test_carried_even_if_the_next_card_would_go_to_someone_else(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """放行人不止一位：这次按登记该问的是需求负责人，上次点的是另一位，照样沿用，验收也跟着沿用。"""
    case = await _case(db_session, monkeypatch, [SAND])
    await _bind(case, HEAD)
    await _conflicted(case, monkeypatch, "merge_ok")
    gate = await db_session.scalar(select(RepoGate).where(RepoGate.repo == "o/r"))
    gate.kind, gate.approvers = "internal", [case.alice.id, case.bob.id]
    await db_session.commit()
    await _fake_github(monkeypatch, SYNCED)
    out, question = await _again(case, MERGE_CARD)
    assert out["skipped"] == "approved" and question is not None, out
    assert question.assignee_user_id == case.bob.id
    await case.tick()
    assert case.github.pr["merged"]


async def test_not_carried_when_the_platform_cannot_merge_for_him(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """仓库没登记发布步骤、他把令牌删了：平台做不了，照常发卡，答复交回调度员派人做。"""
    case = await _case(db_session, monkeypatch, [])
    await _conflicted(case, monkeypatch, "merge_ok")
    await _fake_github(monkeypatch, SYNCED)
    monkeypatch.setattr(github_person, "has_token", _no)
    out, question = await _again(case, MERGE_CARD)
    assert "skipped" not in out and question is not None and question.ask is not None


async def test_not_carried_from_someone_who_has_left(db_session, monkeypatch: pytest.MonkeyPatch):
    """没登记放行人的仓库，上次点同意的技术负责人已经停用：平台不能再用他的身份做。"""
    case = await _case(db_session, monkeypatch, [])
    gate = await db_session.scalar(select(RepoGate).where(RepoGate.repo == "o/r"))
    gate.approvers = []
    await _conflicted(case, monkeypatch, "merge_ok")
    await _fake_github(monkeypatch, SYNCED)
    case.bob.status = "disabled"
    await db_session.commit()
    out, question = await _again(case, {**MERGE_CARD, "to_user_id": str(case.alice.id)})
    assert "skipped" not in out and question is not None and question.ask is not None


async def _no(*_: Any) -> bool:
    return False


async def _live_on_sand(case: Case) -> None:
    case.github.pushes = [_push()]
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.finish(42)
    await case.tick(10)


async def test_failed_release_goes_on_with_the_approval_on_the_merge_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """合并卡上同意了发到第一个环境、没发成：处理好重新问，不用再点；下一个环境照常要问。"""
    case = await _case(db_session, monkeypatch, [SAND, PROD])
    case.github.pushes = [_push()]
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(42, "Wait for rollout", "health check failed")
    await case.tick(10)
    assert "同一个版本沿用这次的同意" in await case.note()

    out, question = await _again(case, SAND_CARD)
    assert out["skipped"] == "approved" and question is not None, out
    await case.tick(10)
    case.github.finish(43)
    await case.tick(10)
    assert question.status == "done" and "发布到 sand" in question.summary

    out, question = await _again(case, PROD_CARD)
    assert "skipped" not in out and question is not None and question.ask is not None


async def test_failed_release_goes_on_with_the_approval_on_the_release_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """只同意了合并、再单独同意发布的：没写版本，按是不是同一次合并认。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push()]
    await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    await case.approve(SAND_CARD, "release_ok")
    await case.tick(10)
    case.github.fail(42, "Migrate", "lock timeout")
    await case.tick(10)
    out, question = await _again(case, SAND_CARD)
    assert out["skipped"] == "approved" and question is not None, out
    await case.tick(10)
    case.github.finish(43)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"


async def test_release_is_carried_only_for_the_same_version(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """正式环境没发成：还是同一个版本就接着发；换了版本的照常请他点。"""
    case = await _case(db_session, monkeypatch, [SAND, PROD])
    await _live_on_sand(case)
    question = await case.approve(PROD_CARD, "release_ok")
    await case.tick(10)
    case.github.fail(43, "Migrate", "lock timeout")
    await case.tick(10)
    assert question.status == "done" and "没成功" in question.summary

    out, _ = await _again(case, {**PROD_CARD, "release_tag": "0123456789ab-9"})
    assert "skipped" not in out
    out, question = await _again(case, PROD_CARD)
    # 换版本的那张他还没答：最近一次答复仍是同意，版本又和那次一样。
    assert out["skipped"] == "approved" and question is not None, out
    await case.tick(10)
    assert case.github.writes[-1][2]["inputs"]["tag"] == TAG
    case.github.finish(44)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"


@pytest.mark.parametrize("channel", ["feishu", "api"])
async def test_carried_approval_tells_the_gateway_when_he_gave_it(
    db_session, monkeypatch: pytest.MonkeyPatch, channel: str
):
    """沿用时带给发布服务的是他原来点的那次；那次不是在卡片上点的，沿用也不带。"""
    case = await _gateway_case(db_session, monkeypatch)
    case.gateway.result = mcp_client.ToolResult(False, "sand 上有别的发布在跑")
    card = {**SAND_CARD, "release_tag": TAG}
    first = await case.ask(card)
    await _click(db_session, first, case.bob, "release_ok", channel)
    await case.tick()
    assert first.status == "done" and "没触发成功" in first.summary
    # 三小时前点的。
    clicked = update(WorkTaskEvent).where(
        WorkTaskEvent.work_task_id == first.id, WorkTaskEvent.kind == "answer"
    )
    earlier = WorkTaskEvent.created_at - timedelta(hours=3)
    await db_session.execute(clicked.values(created_at=earlier))

    case.gateway.result = mcp_client.ToolResult(True, "done", {"executed": True})
    out, question = await _again(case, card)
    assert out["skipped"] == "approved" and question is not None, out
    await case.tick()
    before, after = _agreed(case.gateway)
    if channel == "api":
        assert before is after is None
    else:
        assert before is not None and after is not None and after["task"] == first.code
        ago = before.pop("at") - after.pop("at")
        assert abs(ago - 3 * 3600) <= 1 and after == before


LIGHT = {"pr_url": PR, "light": True, "digest": "d1"}
FULL = {"pr_url": PR, "head": HEAD, "base": "main"}


@pytest.mark.parametrize(
    ("before", "after", "since"),
    [
        (FULL, FULL, "之后没有新提交"),
        (FULL, {**FULL, "head": NEXT}, "之后只同步了主干"),
        # 发卡时读不到提交的，不知道他看的是哪个。
        ({**FULL, "head": ""}, FULL, ""),
        (FULL, {**FULL, "head": ""}, ""),
        # 改了目标分支：合进的是另一条分支。
        (FULL, {**FULL, "base": "release/9", "into": "release/9"}, ""),
        ({**LIGHT, "into": "release/9"}, LIGHT, ""),
        # 轻量通道看的是 diff：没变才算；换了通道的不算。
        (LIGHT, {**LIGHT, "head": NEXT}, "改动没变"),
        (LIGHT, {**LIGHT, "digest": "d2"}, ""),
        (LIGHT, FULL, ""),
        (FULL, {**FULL, **LIGHT}, ""),
        # 一起同意发布的，登记改成了先发别的环境。
        (
            {**FULL, "release": {"env": "sand"}},
            {**FULL, "release": {"env": "sand"}},
            "之后没有新提交",
        ),
        ({**FULL, "release": {"env": "sand"}}, {**FULL, "release": {"env": "prod"}}, ""),
        ({**FULL, "release": {"env": "sand"}}, FULL, ""),
        # 合并后发出去会是回滚。
        (
            {**FULL, "release": {"env": "sand"}},
            {**FULL, "release": {"env": "sand", "plan": {"rolled_back_commits": 2}}},
            "",
        ),
    ],
)
async def test_what_counts_as_the_same_merge(
    db_session,
    monkeypatch: pytest.MonkeyPatch,
    before: dict[str, Any],
    after: dict[str, Any],
    since: str,
):
    await _fake_github(monkeypatch, SYNCED)
    given = carry.Given(1, "T-1-Q1", None, "ship_ok", before, [])  # type: ignore[arg-type]
    row = WorkTask(delivery={"merges": MERGES})
    assert await carry._same_change(db_session, row, given, dict(after)) == since


MERGES = {"o/r": {"sha": "c" * 40, "pr_url": PR}}
PR_8 = "https://github.com/o/r/pull/8"


def _plan(*numbers: int, **more: Any) -> dict[str, Any]:
    return {"count": len(numbers), "prs": [{"number": n} for n in numbers], **more}


def _others(*commits: str, total: int = 0) -> dict[str, Any]:
    return {"others": list(commits), "others_count": total or len(commits)}


PLAN_ONE, PLAN_TWO = _plan(1), _plan(1, 2)


@pytest.mark.parametrize(
    ("on_merge_card", "before", "after", "same"),
    [
        # 在合并卡上一起同意发布的：这个仓库最近合并的还是那个 PR；不看一起上线的多了没有。
        ([PR], {}, {}, True),
        ([PR], {"plan": PLAN_ONE}, {"plan": PLAN_TWO}, True),
        ([PR_8], {}, {}, False),
        # 那张卡上这个仓库有几个 PR：最近合并的是其中哪一个都算。
        ([PR_8, PR], {}, {}, True),
        # 在发布卡上同意的：还是同一次合并。
        ([], {"merge_sha": "c" * 40}, {"merge_sha": "c" * 40}, True),
        ([], {"merge_sha": "d" * 40}, {"merge_sha": "c" * 40}, False),
        ([], {}, {}, False),
        # 写了版本的看版本。
        ([], {"tag": TAG}, {"tag": TAG}, True),
        ([], {"tag": TAG}, {"tag": "v2"}, False),
        ([], {"tag": TAG, "merge_sha": "c" * 40}, {"merge_sha": "c" * 40}, False),
    ],
)
async def test_what_counts_as_the_same_release(
    db_session, on_merge_card: list[str], before: dict[str, Any], after: dict[str, Any], same: bool
):
    given = carry.Given(1, "T-1-Q1", None, "release_ok", before, on_merge_card)  # type: ignore[arg-type]
    row = WorkTask(delivery={"merges": MERGES})
    assert await carry._same_release(db_session, row, "o/r", given, dict(after)) is same


@pytest.mark.parametrize(
    ("before", "after", "same"),
    [
        (None, _plan(1), False),
        ({"error": "超时"}, _plan(1), False),
        (_plan(1, 2), _plan(1, 2), True),
        (_plan(1, 2), _plan(2), True),
        # 多出来的是那件任务里只同意了合并的；没有任务记过的照样沿用，写进结果。
        (_plan(2), _plan(1, 2), False),
        (_plan(1), _plan(1, 2), True),
        # 这次查不到、没列全的不拦，结果里写明没能核对。
        (_plan(1), {"error": "超时"}, True),
        (_plan(1), _plan(1, count=3), True),
        (_plan(1), _plan(1, **_others("abc1234")), True),
        # 他同意之后线上又更新了，现在发会变成回滚。
        (_plan(1), _plan(rolled_back=[{"number": 2}], rolled_back_count=1), False),
        (None, _plan(rolled_back_commits=2), False),
    ],
)
async def test_release_with_more_changes_needs_a_new_look(db_session, before, after, same: bool):
    """一起上线的改动比他同意时多了：和触发发布之前同一条规则。发到前面的环境的都沿用。"""
    db_session.add(
        WorkTask(
            code="T-1",
            title="t",
            goal_kind="development",
            status="in_progress",
            delivery={
                "history": [
                    {"stage": "accepted", "heads": {"o/r#1": HEAD}},
                    {"stage": "merged", "url": "https://github.com/o/r/pull/1"},
                ]
            },
        )
    )
    await db_session.flush()
    old = {"tag": TAG, "plan": before}
    given = carry.Given(1, "T-1-Q1", None, "release_ok", old, [])  # type: ignore[arg-type]
    row = WorkTask(delivery={})
    for last in (True, False):
        card = {"tag": TAG, "plan": after, "last": last}
        kept = await carry._same_release(db_session, row, "o/r", given, card)
        assert kept is (same or (not last and not ship.rolls_back(after)))
        # 沿用的，之后拿去比的是他那次看过的，多带的才写得进结果。
        assert not kept or card["seen"] == ship_scope.seen(before)


# ---- 验收 ----


async def _accept(
    case: Case, heads: dict[str, str], monkeypatch: pytest.MonkeyPatch, **which: Any
) -> None:
    """需求负责人验收通过（`which` 里的 url 写明是哪个 PR）；这时开着的 PR 各在 `heads` 里的提交
    上，别的都关掉了。"""

    async def read(url: str, **_: Any) -> merge_review.PullRequest | None:
        head = heads.get(merge_review.pr_key(url))
        state = "open" if head else "closed"
        return merge_review.PullRequest("t", head or HEAD, state, False, base="main")

    monkeypatch.setattr(merge_review, "read", read)
    stage = {"stage": "accepted", "approver_id": str(case.alice.id), **which}
    case.row.delivery = {**case.row.delivery, "history": case.row.delivery["history"][:-1]}
    asked = await _use(
        case.db,
        case.row,
        case.lead,
        case.turn,
        "ask_human",
        {
            "question": "验收过了吗？",
            "context": "c",
            "must": "only_he",
            "to_user_id": str(case.alice.id),
        },
    )
    question = await case.db.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    question.status, question.ask = "done", None
    await case.db.flush()
    done = await _use(case.db, case.row, case.lead, case.turn, "record_stage", stage)
    assert done["ok"], done
    await case.db.commit()


@pytest.mark.parametrize("opened", [WEB, CLOSED])
async def test_acceptance_covers_only_the_pr_he_looked_at(
    db_session, monkeypatch: pytest.MonkeyPatch, opened: str
):
    """一次验收只管他看的那个 PR：别的开着的、之后才开的，各自请人看。另一个已经关掉的，不用写明
    是哪个。"""
    case = await _case(db_session, monkeypatch, [SAND])
    data = case.row.delivery
    case.row.delivery = {
        **data,
        "history": [{"stage": "pr_open", "url": opened}, *data["history"]],
    }
    which = {"url": PR} if opened == WEB else {}
    await _accept(case, {"o/r#7": HEAD, "o/web#3": NEXT}, monkeypatch, **which)
    entry = case.row.delivery["history"][-1]
    assert entry["heads"] == {"o/r#7": HEAD} and entry["head"] == HEAD
    assert not delivery.needs_acceptance(case.row, PR, HEAD)
    for other in (opened, "https://github.com/o/api/pull/9"):
        gap = delivery.acceptance_gap(case.row, case.bob.id, other, HEAD)
        assert "还没有记到这个 PR" in gap


@pytest.mark.parametrize("kind", ["synced", "changed"])
async def test_acceptance_follows_the_pr_when_nothing_to_see(
    db_session, monkeypatch: pytest.MonkeyPatch, kind: str
):
    """验收之后只同步了主干：平台把验收记到新提交上，直接出合并卡；改了代码的要复验。"""
    case = await _case(db_session, monkeypatch, [SAND])
    await _accept(case, {"o/r#7": HEAD}, monkeypatch)
    _moved(monkeypatch, case)
    await _fake_github(monkeypatch, SYNCED if kind == "synced" else CHANGED)
    out, question = await _again(case, REPORTED)
    last = case.row.delivery["history"][-1]
    if kind == "changed":
        assert out["error"] == "invalid_arguments" and "复验" in out["message"]
        assert last["heads"] == {"o/r#7": HEAD}
        return
    assert question is not None and question.ask["merge"]["head"] == NEXT
    assert last["stage"] == "accepted" and last["heads"] == {"o/r#7": NEXT}
    assert last["approver_id"] == str(case.alice.id)
    assert last["note"] == "沿用提交 aaaaaaa 的验收，之后只同步了主干"


def _root(*history: dict[str, Any]) -> WorkTask:
    return WorkTask(goal_kind="development", owners={}, delivery={"history": list(history)})


def test_acceptance_recorded_before_the_upgrade_still_counts():
    """以前的记录只写了当时在跟的那个 PR 的提交，没有写是哪个 PR。"""
    opened, seen = {"stage": "pr_open", "url": PR}, {"stage": "accepted", "head": HEAD}
    root = _root(opened, seen)
    assert not delivery.needs_acceptance(root, PR, HEAD)
    assert delivery.needs_acceptance(root, PR, NEXT)
    assert delivery.needs_acceptance(root, WEB, HEAD)
    # 当时读不到提交的，不知道验的是哪个：不拦。
    assert not delivery.needs_acceptance(_root(opened, {"stage": "accepted"}), WEB, HEAD)
    # 之后又验收过一次的，按最近管到它的那一次。
    later = {"stage": "accepted", "heads": {"o/r#7": NEXT}}
    assert not delivery.needs_acceptance(_root(opened, seen, later), PR, NEXT)


async def test_the_closed_mark_stays_with_the_pr_that_was_closed(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """以前只记「在跟的那个关掉了」：换跟另一个以后，关掉的还是原来那个，不算到新的头上。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.row.delivery = {**case.row.delivery, "pr_closed": True}
    await db_session.commit()
    stage = {"stage": "pr_open", "url": WEB}
    done = await _use(db_session, case.row, case.lead, case.turn, "record_stage", stage)
    assert done["ok"], done
    assert "pr_closed" not in case.row.delivery and case.row.delivery["pr_url"] == WEB
    assert delivery.closed(case.row) == {"o/r#7"}


async def test_someone_sent_to_merge_is_not_told_what_the_platform_is_doing(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """沿用上次的同意、平台正在做时，写进员工这一轮的「他同意过、还没做成的」里不列它。"""
    case = await _case(db_session, monkeypatch, [SAND])
    await _conflicted(case, monkeypatch, "ship_ok")
    assert any("合并" in line for line in await ship.cleared(db_session, case.row, case.bob))
    await _fake_github(monkeypatch, SYNCED)
    await _again(case, MERGE_CARD)
    assert await ship.cleared(db_session, case.row, case.bob) == []
