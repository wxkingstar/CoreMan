"""合并、发布到测试以外的环境只认合并卡、发布卡上放行人的点击：记阶段要查得到那次同意，打字不算但当场
给卡，直接派给 AI 员工的也一样，普通问题问不了，说过有问题的不能自己免验收。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import func, select

from coreman.core.chat import dispatch
from coreman.core.db.models import RepoGate, WorkTask, WorkTaskRun
from coreman.core.prompting.defaults import DEV_MODE_RULE, DEV_PREVIEW_RULE
from coreman.core.systems_catalog import mcp_client
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    agent_tools,
    approval,
    cards,
    live_check,
    merge_review,
    patrol,
    service,
    ship,
    ship_steps,
)
from coreman.core.work_tasks.service import WorkTaskError
from tests.integration.test_work_task_acceptance import (  # noqa: F401  dev 是夹具
    PR,
    PREVIEW,
    REVIEW,
    Dev,
    dev,
)
from tests.integration.test_work_task_acceptance_prs import _wrong
from tests.integration.test_work_task_approval import PLAN, _ends, _queued
from tests.integration.test_work_task_approval_led import _idle, _lead_turn, _note, _started
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_progress import _setup as _direct
from tests.integration.test_work_task_progress import _subtask
from tests.integration.test_work_task_ship import (
    ISSUANCE,
    MERGE_CARD,
    RELEASE_CARD,
    _click,
    _factory,
    _resumed,
)
from tests.integration.test_work_task_ship import _ask as _card
from tests.integration.test_work_task_ship import _setup as _led

REPO = "https://github.com/o/r"
SAID = {"question": "同意吗？", "context": "看过再定"}


async def _setup(db_session, monkeypatch, result: mcp_client.ToolResult | None = None):
    return await _led(db_session, monkeypatch, result or mcp_client.ToolResult(True, "ok"))


async def _record(at, stage: str, **args: Any) -> dict[str, Any]:
    db, row, lead, turn = at
    return await _use(db, row, lead, turn, "record_stage", {"stage": stage, **args})


async def _merged(at, monkeypatch) -> None:
    async def read(url, *, http=None):
        return merge_review.PullRequest(
            "t", "a" * 40, "closed", True, base="main", merge_commit="c" * 40
        )

    monkeypatch.setattr(merge_review, "read", read)
    db, row, *_ = at
    done = [
        {"stage": stage, "at": utcnow().isoformat(), "url": PR}
        for stage in ("merge_approved", "merged")
    ]
    history = [*row.delivery["history"], *done]
    row.delivery = {**row.delivery, "stage": "merged", "history": history}
    await db.commit()


# ---- 记批准发布、批准合并 ----------------------------------------------------------------------


async def test_a_release_is_approved_only_by_its_own_card(db_session, monkeypatch):
    """同一个仓库、同一个环境、能放行的人点的、没有改口：差一样都记不了。"""
    lead, bob, alice, turn, row, _ = await _setup(db_session, monkeypatch)
    at = (db_session, row, lead, turn)
    await _merged(at, monkeypatch)
    live = {"url": REPO, "release_env": "production", "approver_id": str(bob.id)}

    none = await _record(at, "release_approved", **live)
    assert none["error"] and "release_repo" in none["message"] and "ask_human" in none["message"]
    # 只同意了发预发。
    await _click(
        db_session,
        await _card(db_session, row, lead, turn, bob, RELEASE_CARD | {"release_env": "sand"}),
        bob,
        "release_ok",
    )
    assert (await _record(at, "release_approved", **live))["error"]
    # 没写环境的，不拿预发的同意当成正式的。
    assert (await _record(at, "release_approved", url=REPO, approver_id=str(bob.id)))["error"]

    await _click(
        db_session, await _card(db_session, row, lead, turn, bob, RELEASE_CARD), bob, "release_ok"
    )
    # 别的仓库、没点过的人都不算。
    other = live | {"url": "https://github.com/o/web"}
    assert (await _record(at, "release_approved", **other))["error"]
    wrong = await _record(at, "release_approved", **(live | {"approver_id": str(alice.id)}))
    assert wrong["error"] and "点同意的是bob" in wrong["message"]
    assert (await _record(at, "release_approved", **live))["ok"]
    entry = row.delivery["history"][-1]
    assert (entry["approver"], entry["env"]) == ("bob", "production")


@pytest.mark.parametrize("later", ["said_no", "cancelled"])
async def test_a_release_approval_taken_back_no_longer_counts(db_session, monkeypatch, later: str):
    lead, bob, alice, turn, row, _ = await _setup(db_session, monkeypatch)
    at = (db_session, row, lead, turn)
    await _merged(at, monkeypatch)
    # 平台没配去发：点了只是同意，由员工去发，记阶段要员工自己来。
    monkeypatch.setattr(ship, "config", lambda: ship.Config())
    first = await _card(db_session, row, lead, turn, bob, RELEASE_CARD)
    await _click(db_session, first, bob, "release_ok")
    if later == "said_no":
        report = {"report_url": "https://files.example.com/again.html", "recheck": True}
        second = await _card(db_session, row, lead, turn, bob, RELEASE_CARD | report)
        await service.answer(
            db_session, second, bob, ask_id=second.ask["id"], option="other", text="先别发"
        )
    else:
        first.status = "cancelled"
    await db_session.commit()
    refused = await _record(
        at, "release_approved", url=REPO, release_env="production", approver_id=str(bob.id)
    )
    assert refused["error"] and "改口" in refused["message"]


async def test_a_later_no_on_the_merge_card_takes_the_yes_back(db_session, monkeypatch):
    """合并同意过、后来在新卡上说先别合：批准合并也记不了。"""
    lead, bob, alice, turn, row, _ = await _setup(db_session, monkeypatch)
    at = (db_session, row, lead, turn)
    monkeypatch.setattr(ship, "config", lambda: ship.Config())
    await _click(
        db_session, await _card(db_session, row, lead, turn, bob, MERGE_CARD), bob, "merge_ok"
    )
    second = await _card(
        db_session, row, lead, turn, bob, MERGE_CARD | {"recheck": True, "why": "再看一次"}
    )
    await service.answer(
        db_session, second, bob, ask_id=second.ask["id"], option="other", text="先别合"
    )
    await db_session.commit()
    assert (await _record(at, "merge_approved", url=PR, approver_id=str(bob.id)))["error"]


@pytest.mark.parametrize("chosen", [merge_review.SHIP_KEY, merge_review.APPROVE["key"]])
async def test_merge_and_go_live_card_approves_the_release_too(
    db_session, monkeypatch, chosen: str
):
    """合并卡上选了「同意合并并上线」：这一次也算批准发布；只选了合并的不算。"""
    lead, bob, alice, turn, row, _ = await _setup(db_session, monkeypatch)
    at = (db_session, row, lead, turn)
    await _merged(at, monkeypatch)
    release = {"repo": "r", "repo_url": REPO, "env": "prod"}
    service.add_event(
        db_session,
        row,
        kind="answer",
        actor_type="human",
        actor_id=str(bob.id),
        human_text="bob：看过了",
        detail={
            "chosen": chosen,
            "merge": {"pr_url": PR, "head": "a" * 40, "release": release},
        },
    )
    await db_session.commit()
    done = await _record(
        at, "release_approved", url=REPO, release_env="prod", approver_id=str(bob.id)
    )
    assert bool(done.get("ok")) is (chosen == merge_review.SHIP_KEY), done


# ---- 打字不算，当场给卡 -----------------------------------------------------------------------


async def test_typing_yes_gets_the_link_of_the_card_that_is_waiting(db_session, monkeypatch):
    lead, bob, alice, turn, row, _ = await _setup(db_session, monkeypatch)
    card = await _card(db_session, row, lead, turn, bob, MERGE_CARD)

    async def heard(user, said: str) -> str:
        return await dispatch._waiting_notes(
            db_session, row, [str(user.id)], said=said, base_url=BASE
        )

    note = await heard(bob, "合并吧")
    assert dispatch.task_link(card.code, BASE) in note and "打字说同意不算" in note
    assert dispatch.SHIP_CARD_NOTE not in note
    # 放行名单里不是卡上问的那位，说了同意也给他这张卡。
    card.ask = {**card.ask, "gate": {"repos": ["r"], "approvers": [str(bob.id), str(alice.id)]}}
    await db_session.commit()
    assert card.code in await heard(alice, "可以上线了")


async def test_the_same_card_is_not_sent_twice(db_session, monkeypatch):
    lead, bob, alice, turn, row, _ = await _setup(db_session, monkeypatch)
    card = await _card(db_session, row, lead, turn, bob, MERGE_CARD)
    again = await _use(
        db_session, row, lead, turn, "ask_human", {**SAID, "to_user_id": str(bob.id), **MERGE_CARD}
    )
    assert again["skipped"] == "already_asked" and again["code"] == card.code
    assert again["url"] == cards.task_url(BASE, card.code) and again["url"] in again["next"]
    assert await _count(db_session, row) == 1


async def _count(db_session, row) -> int:
    query = select(func.count()).select_from(WorkTask).where(WorkTask.parent_id == row.id)
    return int(await db_session.scalar(query) or 0)


@pytest.mark.parametrize(
    ("said", "wanted"),
    [
        ("合并吧", True),
        ("上线我批准了", True),
        ("可以上线了，辛苦", True),
        ("那就发正式吧", True),
        ("OK，合并并上线", True),
        ("可以，合并", True),
        ("都没问题，上线", True),
        # 群里的话转过来时每行带着谁说的。
        ("alice：上线", True),
        ("alice：合并", True),
        ("Alice Wang: 合并", True),
        ("alice：上线\nbob：好的", True),
        ("bob：看过了\nalice：上线", True),
        ("alice：上线了", False),
        ("alice：先别合", False),
        ("alice：合并吗", False),
        ("可以上线了吗？", False),
        ("先别上线吧", False),
        ("不同意合并", False),
        ("上线后导出报错", False),
        ("合并单元格不对", False),
        ("可以先不上线", False),
        ("不要直接合并", False),
        ("现在还没上线", False),
        ("上线时间可以改到明天", False),
        ("发布后可以通知客服", False),
    ],
)
async def test_typing_yes_without_a_card_asks_for_one_right_away(
    db_session, monkeypatch, said: str, wanted: bool
):
    lead, bob, alice, turn, row, _ = await _setup(db_session, monkeypatch)
    note = await dispatch._waiting_notes(db_session, row, [str(bob.id)], said=said, base_url=BASE)
    assert (dispatch.SHIP_CARD_NOTE in note) is wanted


async def test_a_discussion_turn_may_only_send_ship_cards(db_session, monkeypatch):
    """讨论汇总那一轮：别的不能问，合并卡、发布卡能当场发。"""
    lead, bob, alice, turn, row, _ = await _setup(db_session, monkeypatch)
    turn.payload = {**turn.payload, "work_mode": dispatch.DISCUSSION}
    await db_session.commit()
    plain = {**SAID, "options": ["按新口径", "按旧口径"], "to_user_id": str(bob.id)}
    refused = await _use(db_session, row, lead, turn, "ask_human", plain)
    assert refused["error"] == "refused" and "propose_plan" in refused["message"]
    accept = {**SAID, "acceptance": True, "pr_url": PR, "to_user_id": str(bob.id)}
    assert (await _use(db_session, row, lead, turn, "ask_human", accept))["error"] == "refused"
    ship_it = {**SAID, "to_user_id": str(bob.id), **MERGE_CARD}
    # 发完接下来做什么，只写这一轮做得到的。
    sent = await _use(db_session, row, lead, turn, "ask_human", ship_it)
    assert sent.get("code") and "不用 wait_for" in sent["next"]
    again = await _use(db_session, row, lead, turn, "ask_human", ship_it)
    assert again["skipped"] == "already_asked" and again["url"] in again["next"]
    assert "不用 wait_for" in again["next"] and "cancel_task" not in again["next"]
    waited = await _use(db_session, row, lead, turn, "wait_for", {})
    assert waited["error"] == "refused" and "propose_plan" not in waited["message"]


async def test_a_discussion_turn_is_told_what_it_can_do_when_no_card_is_sent(
    db_session, monkeypatch
):
    """沿用上次的同意、线上已经有了：都不发卡，回话里也不叫它调用这一轮用不了的工具。"""
    carried = {"skipped": "approved", "code": "Q", "next": "在做。调用 wait_for 后结束这一轮"}
    assert "wait_for" not in agent_tools._in_discussion(carried)["next"]
    lead, bob, turn, row, ask = await _live_case(db_session, monkeypatch)
    _online(monkeypatch, True)
    turn.payload = {**turn.payload, "work_mode": dispatch.DISCUSSION}
    await db_session.commit()
    out = await _use(db_session, row, lead, turn, "ask_human", ask)
    assert out["skipped"] in ("released", "deployed")
    assert "等平台下次交回你再做" in out["next"]


# ---- 平台误判已经上线 -------------------------------------------------------------------------


def _online(monkeypatch, covered: bool | None) -> None:
    async def running(release: dict[str, Any]):
        return ship_steps.Record("d" * 40), covered

    async def latest(repo: str, env: str, sha: str):
        return "https://example.com/run/1", "f" * 12

    monkeypatch.setattr(ship, "running", running)
    monkeypatch.setattr(live_check, "_latest", latest)


async def _live_case(db_session, monkeypatch):
    lead, bob, alice, turn, row, _ = await _setup(db_session, monkeypatch)
    row.delivery = {**row.delivery, "merge_sha": "c" * 40, "merge_pr": PR}
    await db_session.commit()
    ask = {**SAID, "to_user_id": str(bob.id), **RELEASE_CARD}
    return lead, bob, turn, row, ask


@pytest.mark.parametrize("covered", [True, None])
async def test_already_live_says_how_to_go_on_when_it_is_not(db_session, monkeypatch, covered):
    lead, bob, turn, row, ask = await _live_case(db_session, monkeypatch)
    _online(monkeypatch, covered)
    out = await _use(db_session, row, lead, turn, "ask_human", ask)
    assert out["skipped"] in ("released", "deployed") and "release_evidence" in out["next"]

    # 带上依据再问：照常发卡，卡上写明；太长的不收。
    told = "线上返回的版本号还是上周的，页面上也没有新按钮"
    long = await _use(
        db_session, row, lead, turn, "ask_human", ask | {"release_evidence": "长" * 201}
    )
    assert long["error"] and "release_evidence" in long["message"]
    made = await _use(db_session, row, lead, turn, "ask_human", ask | {"release_evidence": told})
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert question.ask["release"]["evidence"] == told
    assert told in str(cards.release_elements(question.ask["release"]))


async def test_the_release_record_overrules_a_guess(db_session, monkeypatch):
    """GitHub 的发布记录明确不包含这次合并：不管别处怎么像已经上线，照常发卡。"""
    lead, bob, turn, row, ask = await _live_case(db_session, monkeypatch)
    _online(monkeypatch, False)
    assert (await _use(db_session, row, lead, turn, "ask_human", ask)).get("code")


# ---- 直接派给 AI 员工的 -----------------------------------------------------------------------


async def test_direct_work_goes_through_the_same_card_and_approvers(db_session, monkeypatch):
    """没有调度员牵头、也没标成开发类：同样按放行名单问，不在名单里的点不了，点了平台去合并。"""
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    row.dispatcher_bot_id, row.goal_kind, row.delivery = None, None, None
    row.owners, row.principal_pinned = None, False
    db_session.add(RepoGate(repo="o/r", kind="external", approvers=[bob.id]))
    await db_session.commit()
    ask = {**SAID, "to_user_id": str(alice.id), **MERGE_CARD}
    made = await _use(db_session, row, lead, turn, "ask_human", ask)
    assert made.get("code"), made
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert question.assignee_user_id == bob.id
    assert question.ask["gate"]["approvers"] == [str(bob.id)]
    assert (await _use(db_session, row, lead, turn, "wait_for", {}))["ok"]
    await _finish_runs(db_session, row)
    # 管理员、代表人能代答别的问题，这张卡不行。
    alice.role, row.principal_user_id = "platform_admin", alice.id
    await db_session.commit()
    with pytest.raises(WorkTaskError) as refused:
        await _click(db_session, question, alice, "merge_ok")
    assert refused.value.status == 403 and "不能代点" in refused.value.message
    await db_session.rollback()
    for one in (question, row):
        await db_session.refresh(one)

    await _click(db_session, question, bob, "merge_ok")
    await ship.tick(_factory(db_session), utcnow(), ISSUANCE, base_url=BASE)
    assert gateway.subjects == ["bob"] and [call["name"] for call in gateway.calls] == ["pr_merge"]
    resumed = await _resumed(db_session, row)
    assert resumed is not None and "提交 ccccccc" in resumed.payload["work_note"]
    # 平台做过的，不再叫员工做一遍。
    assert await ship.cleared(db_session, row, bob) == []


async def test_direct_work_replaces_its_own_card(db_session, monkeypatch):
    """PR 有了新提交要换一张卡：直接接活的员工能取消自己那张没答的，旧卡收掉，不会一直等下去。
    只限这两种卡，别的子任务照旧只有牵头的能取消。"""
    lead, bob, alice, turn, row, _ = await _setup(db_session, monkeypatch)
    row.dispatcher_bot_id, row.goal_kind, row.delivery = None, None, None
    row.owners, row.principal_pinned = None, False
    await db_session.commit()
    old = await _card(db_session, row, lead, turn, bob, MERGE_CARD)
    closed: list[tuple[str, str]] = []

    async def close(session, task, ask_id, text, base_url, **_: Any) -> None:
        closed.append((task.code, ask_id))

    monkeypatch.setattr(cards, "close_ask", close)
    before = old.ask["id"]
    drop = {"code": old.code, "reason": "PR 有新提交，换一张"}
    done = await _use(db_session, row, lead, turn, "cancel_task", drop)
    assert done.get("ok"), done
    assert old.status == "cancelled" and closed == [(old.code, before)]
    with pytest.raises(WorkTaskError):
        await service.answer(db_session, old, bob, ask_id=before, option="merge_ok")
    await db_session.rollback()
    for one in (old, row, turn, lead, bob, alice):
        await db_session.refresh(one)

    ask = {"question": "按哪个口径？", "options": ["新", "旧"], "must": "only_he", "context": "x"}
    plain = await _use(
        db_session, row, lead, turn, "ask_human", ask | {"to_user_id": str(alice.id)}
    )
    refused = await _use(
        db_session, row, lead, turn, "cancel_task", {"code": plain["code"], "reason": "不问了"}
    )
    assert refused["error"] == "refused", refused


async def test_direct_work_that_only_writes_the_question_is_told_to_send_the_card(db_session):
    """只在回复里写「待确认：合并 …」：没有能点的同意按钮，马上再叫它把卡发出来，只叫一次。"""
    lead, helper, alice, root = await _direct(db_session, source="web")
    turn = await _lead_turn(db_session, root, lead)
    db_session.add(
        WorkTaskRun(
            work_task_id=root.id,
            bot_id=lead.id,
            trigger="start",
            chat_task_id=turn.id,
            session_key="k",
        )
    )
    await db_session.commit()
    await _ends(db_session, root, lead, turn, f"{root.code} 待确认：合并 PR #12 到默认分支")
    assert root.ask is None
    (queued,) = await _queued(db_session, root)
    assert queued.payload["work_trigger"] == patrol.KIND
    assert "ask_human" in queued.payload["work_note"]
    assert "touches_money" in queued.payload["work_note"]

    again = await _started(db_session, root, lead)
    await _ends(db_session, root, lead, again, f"{root.code} 待确认：合并 PR #12 到默认分支")
    assert root.status == "waiting"
    assert await _queued(db_session, root) == []


async def test_a_subtask_hands_the_card_back(db_session):
    lead, helper, alice, root = await _direct(db_session)
    turn = await _lead_turn(db_session, root, lead)
    made = await _use(db_session, root, lead, turn, "create_task", _subtask(helper, "修退货页"))
    await _use(db_session, root, lead, turn, "wait_for", {})
    await _idle(db_session, root)
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    mine = await _started(db_session, child, helper)
    refused = await _use(
        db_session,
        child,
        helper,
        mine,
        "ask_human",
        {**SAID, "to_user_id": str(alice.id), "pr_url": PR, "preview_url": PREVIEW, **REVIEW},
    )
    assert refused["error"] and "submit_result" in refused["message"]
    note = await _note(db_session, child, helper, alice.id)
    assert "submit_result" in note and "request_approval" not in note.split("合并 PR")[1][:80]


# ---- 普通问题、请批准 -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        {"question": "退货页改动合并吗？", "options": ["同意合并", "先不合并"]},
        {"question": "退货页可以上线了吗？", "options": ["同意", "不"]},
        {
            "question": "两件事请你定",
            "items": [
                {"question": "列按哪个口径？", "options": ["新口径", "旧口径"], "must": "his_call"},
                {"question": "退货页要不要发正式？", "options": ["发", "先不发"], "must": "risky"},
            ],
        },
        {
            "question": "先这样定了",
            "settled": [
                {"question": "怎么收尾？", "decision": "直接合并上线", "others": ["再等等"]}
            ],
        },
    ],
)
async def test_ordinary_questions_cannot_ask_to_ship(db_session, args: dict[str, Any]):
    lead, helper, alice, root = await _direct(db_session)
    turn = await _lead_turn(db_session, root, lead)
    ask = {"context": "背景", "must": "only_he", "to_user_id": str(alice.id), **args}
    refused = await _use(db_session, root, lead, turn, "ask_human", ask)
    assert refused["error"] == "invalid_arguments", refused
    assert "pr_url" in refused["message"] and "release_repo" in refused["message"]
    assert await _count(db_session, root) == 0


async def test_stuck_choices_cannot_ask_to_ship(db_session):
    lead, helper, alice, root = await _direct(db_session, source="web")
    turn = await _lead_turn(db_session, root, lead)
    stuck = {"handler_id": str(alice.id), "reason": "要 alice 定", "human_only": ""}
    refused = await _use(
        db_session,
        root,
        lead,
        turn,
        "report_stuck",
        stuck | {"choices": ["发布到正式", "先不发布"]},
    )
    assert refused["error"] == "invalid_arguments" and "release_repo" in refused["message"]


@pytest.mark.parametrize(
    ("reason", "only", "asks"),
    [
        ("等 alice 确认合并 PR #12", "要她拍板", True),
        ("请 alice 确认合并 https://github.com/o/r/pull/12", "要她拍板", True),
        ("测试都过了，能上线吗？", "要她拍板", True),
        ("PR #12 做好了", "是否合并要她点头", True),
        ("GitHub 要求 alice 批准 PR #12 才能合并", "只有她是评审人", False),
        ("合并 PR #12 没有权限，要管理员同意开通", "只有管理员能开通", False),
        ("等 alice 给一份退货样例", "样例只有她有", False),
        # 平台自己叫它写缺什么：顺带说了因此合不了的，不是在问要不要合。
        ("没有分支测试环境，技术负责人看不到效果，没法同意合并", "环境要她搭", False),
        ("缺分支测试环境，无法确认能不能合并", "环境要她搭", False),
        ("没有评审报告，还不能请人确认合并", "报告要她补", False),
        ("缺评审报告链接，还不能问能否合并", "报告要她补", False),
        ("没有评审报告，能不能直接合并 PR #12", "要她拍板", True),
        ("没有评审报告，能不能先同意合并 PR #12", "要她拍板", True),
        ("没人点头，不能合并 PR #12，请 alice 同意合并", "要她拍板", True),
        ("没有测试环境，没法确认能不能合并 PR #12，请 alice 拍板", "要她拍板", True),
    ],
)
async def test_stuck_without_choices_cannot_ask_to_ship(
    db_session, reason: str, only: str, asks: bool
):
    """卡住了的卡上写「确认合并」、只有「已完成」一个按钮：点了说不清同意了什么，也没核对放行人。"""
    lead, helper, alice, root = await _direct(db_session, source="web")
    turn = await _lead_turn(db_session, root, lead)
    stuck = {
        "handler_id": str(alice.id),
        "reason": reason,
        "human_only": only,
        "human_reason": "account",
        "todo": "看一下，处理好",
        "where": "对应的系统里",
    }
    out = await _use(db_session, root, lead, turn, "report_stuck", stuck)
    assert (out.get("error") == "invalid_arguments") is asks, out
    assert not asks or ("pr_url" in out["message"] and "只写缺什么" in out["message"])
    if not asks:
        # 问在「要他做什么」里的一样。
        out = await _use(
            db_session, root, lead, turn, "report_stuck", stuck | {"todo": "确认要不要合并 PR #12"}
        )
        assert out["error"] == "invalid_arguments" and "pr_url" in out["message"]


@pytest.mark.parametrize(
    ("question", "options"),
    [
        ("退货页改动合并吗？", ["同意合并", "先不合并"]),
        ("要不要合并 PR #12？", ["要", "不要"]),
        ("退货页要不要发正式？", []),
        ("PR 准备好了", ["合并并上线", "先不上线"]),
        ("是否合并 PR #12", []),
        # 说到测试通过、说到测试环境的，问的仍然是合不合、上不上。
        ("测试通过了，能上线吗？", []),
        ("评审、测试都过了，能不能直接合掉？", []),
        ("合并并上线？", ["是", "否"]),
        ("请确认：合并 PR #12 并发布正式", []),
        ("请确认合并", []),
        ("合并 PR #12 需要你点头", []),
        ("这个版本可以发了吗？", []),
        ("PR #12 在测试环境验过了", ["同意合并", "再等等"]),
        ("测试环境验过了", ["现在上线", "再等等"]),
        # 要做什么写在上一句，逗号后面只剩「可以吗」。
        ("要发布到正式环境，可以吗？", []),
        ("准备合并 PR #12，行吗", ["行", "再等等"]),
        ("现在上线，请确认", []),
        ("把改动合并到主干，你同意吗？", []),
        ("评审过了，直接合并，好不好？", []),
        # 选项只写一个「发」「合」。
        ("这个版本测完了", ["发", "先不发"]),
        ("PR #12 评审过了", ["合", "先不合"]),
    ],
)
def test_questions_that_ask_to_ship(question: str, options: list[str]):
    assert approval.asks_ship(question, options)


@pytest.mark.parametrize(
    ("question", "options"),
    [
        ("退货页什么时候上线？", ["周四", "周五"]),
        ("合并后要不要通知客服？", ["要", "不要"]),
        ("要不要发布这篇公告？", ["发布", "先不发布"]),
        ("要不要合并单元格？", ["合并", "不合并"]),
        ("PR 的合并冲突怎么解？", ["保留新的", "保留旧的"]),
        ("要不要部署到测试环境？", ["部署到测试环境", "先不部署"]),
        ("要不要发测试环境？", ["发布", "先不发布"]),
        ("是否可以在测试环境部署？", ["部署", "先不部署"]),
        ("要不要先把主干合并到你的分支再验？", ["要", "不要"]),
        ("这条通知可以发了吗？", ["发", "不发"]),
        ("请确认 PR #12 是否已经合并", []),
        ("上线后发一条通知，可以吗？", []),
        ("先部署到测试环境，可以吗？", []),
        ("先不合并 PR #12，可以吗？", []),
        ("PR #12 合并时间改到周四，可以吗？", []),
        ("公告发布到线上，可以吗？", ["可以", "不行"]),
        ("这条通知写好了", ["发", "先不发"]),
    ],
)
def test_questions_that_only_mention_it(question: str, options: list[str]):
    assert not approval.asks_ship(question, options)


@pytest.mark.parametrize(
    ("action", "ships"),
    [
        ("推送到生产环境", True),
        ("直接 push 到 main 分支", True),
        ("把正式环境回滚到上一个版本", True),
        ("把线上镜像更新到 v1.2.3", True),
        ("同步主干后合并 PR #12", True),
        ("把 main 合并到 staging 分支", True),
        # 把主干同步进自己的分支，不是合并 PR。
        ("把 main 合并到 feature 分支并解决冲突", False),
        ("合并主干到 PR 分支", False),
        ("把主干最新代码合并进这个分支", False),
        ("推送到生产线上的 3 位同事", False),
        ("回滚线上那 3 条订单状态", False),
        ("核对发布结果", False),
        ("盯发布", False),
        ("合并单元格", False),
    ],
)
def test_actions_that_ship_code(action: str, ships: bool):
    assert approval.ships_code(action) is ships


@pytest.mark.parametrize("ships", [None, "false", True])
async def test_an_approval_has_to_say_whether_it_ships_code(db_session, ships: Any):
    """说法认不出来的也漏不掉：不写、写得不对都退回，写会的指到合并卡、发布卡。"""
    lead, helper, alice, root = await _direct(db_session, source="web")
    turn = await _lead_turn(db_session, root, lead)
    plan = {**PLAN, "action": "把退货页那份改动弄到大家都能用"}
    plan |= {"ships_code": ships}
    if ships is None:
        del plan["ships_code"]
    refused = await _use(db_session, root, lead, turn, "request_approval", plan)
    assert refused["error"] == "invalid_arguments"
    assert ("pr_url" if ships is True else "ships_code") in refused["message"]
    person = {
        "title": "用上新退货页",
        "brief": "改好了",
        "assignee": {"type": "human", "id": str(alice.id)},
        "proposal": plan | {"bot_id": str(helper.id)},
    }
    refused = await _use(db_session, root, lead, turn, "create_task", person)
    assert refused["error"] == "invalid_arguments"


def test_the_tools_say_the_field_is_required():
    made = {t["name"]: t["inputSchema"] for t in agent_tools.definitions(group_lead=True)}
    assert "ships_code" in made["request_approval"]["required"]
    assert "ships_code" in made["create_task"]["properties"]["proposal"]["required"]


async def test_an_approval_card_from_before_the_field_still_works(db_session):
    """升级时还没答的批准卡没有这个字段：照旧能点，点了照旧交给员工去做。"""
    lead, helper, alice, root = await _direct(db_session, source="web")
    turn = await _lead_turn(db_session, root, lead)
    assert (await _use(db_session, root, lead, turn, "request_approval", PLAN))["ok"]
    await _ends(db_session, root, lead, turn, f"{root.code} 待确认：改测试库状态")
    old = dict(root.ask)
    if isinstance(old.get("proposal"), dict):
        old["proposal"] = {k: v for k, v in old["proposal"].items() if k != "ships_code"}
    root.ask = old
    await db_session.commit()
    await _click(db_session, root, alice, service.APPROVE)
    note = await approval.note(db_session, root, alice.id)
    assert note is not None and PLAN["action"] in note


# ---- 免验收 -----------------------------------------------------------------------------------


async def _waive(dev: Dev, note: str) -> dict[str, Any]:  # noqa: F811
    return await dev.use(
        "record_stage", {"stage": "accepted", "url": PR, "waived": True, "note": note}
    )


async def test_the_merge_card_says_nobody_accepted_it(dev: Dev):  # noqa: F811
    assert (await _waive(dev, "只改了日志格式"))["ok"]
    made = await dev.merge()
    question = await dev.db.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    merge = question.ask["merge"]
    assert merge["waived"] == "只改了日志格式"
    shown = str(cards.merge_elements(merge))
    assert "这次没有人验收" in shown and "只改了日志格式" in shown


async def test_a_pr_someone_accepted_does_not_say_that(dev: Dev):  # noqa: F811
    assert (await _waive(dev, "只改了日志格式"))["ok"]
    await dev.click(await dev.ask(), dev.alice)
    made = await dev.merge()
    question = await dev.db.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert "waived" not in question.ask["merge"]


async def test_an_owner_noted_by_hand_does_not_settle_what_was_wrong(dev: Dev):  # noqa: F811
    """负责人要自己在卡上点：员工记一条「负责人说可以」不能盖过别人说的问题。"""
    carol = await _person(dev.db, "carol")
    await dev.click(await dev.ask(), dev.alice)
    await _wrong(dev, await dev.ask(to_user_id=str(carol.id)), carol, "导出还是少一列")
    await dev.use(
        "record_stage",
        {"stage": "accepted", "url": PR, "approver_id": str(dev.alice.id), "note": "alice：可以"},
    )
    refused = await dev.merge()
    assert refused["error"] and "导出还是少一列" in refused["message"]


# ---- 提示词、工具说明一致 ---------------------------------------------------------------------


def test_what_the_employees_are_told_matches():
    told = agent_tools.DESCRIPTIONS
    # 派任务的说明里同一条规则只说一遍，清单怎么写只在 request_approval 里写全。
    assert told["create_task"].count("把代码发布到测试以外的环境") == 1
    assert agent_tools.WRITES_HELP in told["request_approval"]
    assert agent_tools.WRITES_HELP not in told["create_task"]
    assert "writes" in told["create_task"] and "ships_code" in told["create_task"]
    # 开发环境预览：任务里能直接加的表和字段，不再叫人先走一遍测试环境发布。
    preview = " ".join(DEV_PREVIEW_RULE.split())
    assert "follow those rules" in preview and "the repository's own migration" in preview
    assert "no schema changes)" not in preview
    assert "已经有没答的" in told["ask_human"] and "release_evidence" in told["ask_human"]
    assert "不能免" in told["record_stage"] and "打字" in told["record_stage"]
    for text in (dispatch.LEAD_POLICY, dispatch.DISCUSSION_NOTE):
        assert "发一张填好的卡" in text
    assert "不能自己免" in dispatch.LEAD_POLICY
    # 开发模式允许说话的人当面叫它合并：在任务里不适用。
    merging = " ".join(DEV_MODE_RULE.split()).split("The one exception", 1)[1]
    assert "does not apply in a turn of a task" in merging
    for text in (dispatch.LEAD_POLICY, agent_tools.TASK_POLICY, *told.values()):
        assert "回复「合并并上线」" not in text and "例如「同意合并」" not in text
