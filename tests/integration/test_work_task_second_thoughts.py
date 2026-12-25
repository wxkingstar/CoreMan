"""同意合并之后又改口：重新问时不沿用，平台动手之前也看；涉及钱、有表结构改动的只认本人点卡。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import Bot, OutboxItem, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import merge_review, repo_card, service, ship
from coreman.core.work_tasks.service import WorkTaskError
from tests.integration.test_work_task_carry import MERGE_CARD, NEXT, SAND, _again, _case
from tests.integration.test_work_task_github_hooks import HEAD, PR, _event, _turns
from tests.integration.test_work_task_merge_ready import (
    MERGE_URL,
    _a_turn,
    _approval_event,
    _ask,
    _bob_on_github,
    _held_there,
    _hub,
    _no_tables,  # noqa: F401
    _questions,
    _review,
    _turns_green,
    _waits_with_an_earlier_yes,
)
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_pr_news import MINUTE, check, maker, tick
from tests.integration.test_work_task_waits import _lead, _webhook_on  # noqa: F401

NO = "先别合，等财务确认"


def _said(body: str, login: str, association: str, kind: str = "User") -> dict[str, Any]:
    at = utcnow().isoformat()
    return {
        "id": 31,
        "body": body,
        "user": {"login": login, "type": kind},
        "author_association": association,
        "created_at": at,
        "submitted_at": at,
        "commit_id": NEXT,
        "html_url": MERGE_URL,
    }


@pytest.mark.parametrize("option", ["merge_ok", "ship_ok"])
@pytest.mark.parametrize(
    "how,body,login,association,again",
    [
        ("comment", NO, "bob-gh", "MEMBER", True),
        ("comment", NO, "someone", "MEMBER", True),
        ("comment", NO, "passer-by", "NONE", False),
        ("comment", "/merge", "bob-gh", "MEMBER", False),
        ("COMMENTED", "", "someone", "MEMBER", True),
        ("CHANGES_REQUESTED", "", "someone", "NONE", True),
        ("APPROVED", f"代码没问题，但{NO}", "someone", "MEMBER", True),
        ("APPROVED", "LGTM!", "someone", "MEMBER", False),
        ("APPROVED", "", "bob-gh", "MEMBER", False),
    ],
)
async def test_asking_again_after_someone_spoke_on_the_pr(
    db_session, monkeypatch, option, how, body, login, association, again
):
    """上次同意之后有人在 PR 上说过话、要求修改：检查已经是绿的，重新问也发卡请他点。"""
    case, s, hub = await _waits_with_an_earlier_yes(db_session, monkeypatch, option)
    hub.checks[NEXT] = [check("unit", "success", 5)]
    said = _said(body, login, association)
    if how == "comment":
        hub.comments[7] = [said]
    else:
        hub.reviews = [{**said, "state": how}]
    out, _ = await _again(case, MERGE_CARD)
    await case.tick()
    assert (out.get("skipped") != "approved") is again, out
    assert bool(case.github.pr.get("merged")) is not again


@pytest.mark.parametrize("who", ["alice", "bob"])
async def test_what_an_employee_wrote_with_someone_elses_account(db_session, monkeypatch, who):
    """留言那一刻正有一轮以这个人的身份在跑：是员工代发的，不用再点；是放行人自己的账号的分不清，
    照样请他点。"""
    case, s, hub = await _waits_with_an_earlier_yes(db_session, monkeypatch)
    user = case.alice if who == "alice" else case.bob
    user.github_login = f"{who}-gh"
    await _a_turn(s, user, "dispatch", "running")
    await db_session.commit()
    hub.checks[NEXT] = [check("unit", "success", 5)]
    hub.comments[7] = [_said("冲突解决了，说明写在描述里", f"{who}-gh", "MEMBER")]
    out, _ = await _again(case, MERGE_CARD)
    assert (out.get("skipped") == "approved") is (who == "alice"), out


async def test_asking_again_while_waiting_keeps_what_was_said(db_session, monkeypatch):
    """等检查时他在 PR 上说「先别合」，这句话交给了做 PR 的员工；牵头的员工没看到，又问了一次。"""
    case, s, hub = await _waits_with_an_earlier_yes(db_session, monkeypatch, "ship_ok")
    s.turn = case.turn
    s.staff = await case.db.scalar(select(Bot).where(Bot.id != case.lead.id).limit(1))
    await maker(s, MERGE_URL)
    await _held_there(case)
    said = _said(NO, "bob-gh", "MEMBER")
    hub.comments[7] = [said]
    pr = {"number": 7, "html_url": MERGE_URL}
    more = {"issue": {**pr, "pull_request": {"html_url": MERGE_URL}}, "comment": said}
    repo = {"repository": {"full_name": "o/r"}}
    await _event(case.db, "issue_comment", {"action": "created", **more, **repo})
    await tick(s, hub, 2 * MINUTE)
    assert await _turns(case.db, case.row) == []
    await _held_there(case)
    last = await _turns_green(case, s, hub)
    assert last.status == "todo" and last.ask["merge"]
    assert not case.github.pr.get("merged")


async def test_a_refused_card_says_someone_spoke(db_session, monkeypatch):
    """等检查时有人在任务里说过话，自动发卡又没发成：告诉员工重新问时别沿用。"""
    case, s, hub = await _waits_with_an_earlier_yes(db_session, monkeypatch)
    await _held_there(case)
    await service.comment(case.db, case.row, case.bob, NO)
    await case.db.commit()

    async def refuse(*_: Any, **__: Any) -> None:
        raise ValueError("评审报告不是现在的提交")

    monkeypatch.setattr(repo_card, "check_acceptance", refuse)
    await _turns_green(case, s, hub)
    (turn,) = await _turns(case.db, case.row)
    assert "评审报告不是现在的提交" in turn.payload["work_note"]
    assert "recheck=true" in turn.payload["work_note"]
    assert not case.github.pr.get("merged")


async def _as_if(s, code: str, channel: str, **card: Any) -> None:
    """那次同意是从 `channel` 来的、当时卡上还写着这些。"""
    event = await s.db.scalar(
        select(WorkTaskEvent)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(WorkTask.code == code, WorkTaskEvent.kind == "answer")
    )
    detail = event.agent_detail
    event.agent_detail = {**detail, "channel": channel, "merge": {**detail["merge"], **card}}
    await s.db.commit()


@pytest.mark.parametrize(
    "channel,before,now,again",
    [
        ("github", {}, {}, False),
        ("github", {}, {"unchecked": True}, True),
        ("api", {"money": True}, {"money": True}, True),
        ("web", {"money": True}, {"money": True}, False),
        ("web", {"migrations_unknown": True}, {"tables": True}, True),
        ("feishu", {"migrations": ["migrations/1.py"]}, {"tables": True}, False),
    ],
)
async def test_only_a_click_is_carried_to_a_card_that_needs_one(
    db_session, monkeypatch, channel, before, now, again
):
    """现在涉及钱、有表结构改动（或没能核对）的：上次得是在卡上点的，表结构改动上次在卡上看到过。"""
    case, s, hub = await _waits_with_an_earlier_yes(db_session, monkeypatch)
    hub.checks[NEXT] = [check("unit", "success", 5)]
    (first,) = await _questions(s)
    await _as_if(s, first.code, channel, **before)

    async def changed(*_: Any, **__: Any) -> list[str] | None:
        return None if now.get("unchecked") else ["migrations/1.py"] if now.get("tables") else []

    monkeypatch.setattr(merge_review, "migrations", changed)
    money = {"touches_money": True, "money_note": "改了报价"} if now.get("money") else {}
    out, _ = await _again(case, {**MERGE_CARD, **money})
    assert (out.get("skipped") != "approved") is again, out


async def test_money_said_once_needs_a_click_from_then_on(db_session, monkeypatch):
    """第一张卡写了涉及钱，GitHub 上的批准没算数；员工再问时改成不涉及钱：那次批准、之后再批准的
    都不算，还是要点卡。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    assert (await _ask(s, touches_money=True, money_note="改了报价")).get("code")
    hub.reviews = [_review(at=utcnow())]
    await _approval_event(s)
    await tick(s, hub)
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out
    await _approval_event(s)
    await tick(s, hub)
    assert all(card.ask and card.status != "done" for card in await _questions(s))


@pytest.mark.parametrize("channel", ["api", "web", "feishu"])
@pytest.mark.parametrize("money", [True, False])
async def test_a_token_cannot_approve_what_needs_a_click(db_session, monkeypatch, channel, money):
    """命令行、令牌可能在 Agent 手里：涉及钱的不能这样同意，不合并的答复照常。"""
    s = await _lead(db_session, monkeypatch)
    _hub(monkeypatch)
    await _bob_on_github(s)
    await _ask(s, touches_money=money, **({"money_note": "改了报价"} if money else {}))
    (card,) = await _questions(s)

    async def click(option: str) -> None:
        ask_id = card.ask["id"]
        await service.answer(
            s.db, card, s.bob, ask_id=ask_id, option=option, text="再看看", channel=channel
        )

    if money and channel == "api":
        with pytest.raises(WorkTaskError, match="任务页上点同意"):
            await click("merge_ok")
        await click("other")
    else:
        await click("merge_ok")
        assert card.waiting_on["kind"] == "ship"


@pytest.mark.parametrize(
    "channel,login,state,before,stops",
    [
        ("web", "bob-gh", "CHANGES_REQUESTED", False, True),
        ("web", "someone", "CHANGES_REQUESTED", False, True),
        ("web", "someone", "CHANGES_REQUESTED", True, False),
        ("web", "bob-gh", "DISMISSED", False, False),
        ("github", "bob-gh", "DISMISSED", False, True),
        ("github", "bob-gh", "CHANGES_REQUESTED", False, True),
        ("github", "bob-gh", "APPROVED", True, False),
        ("web", "", "", False, False),
    ],
)
async def test_changes_asked_for_after_the_yes_stop_the_merge(
    db_session, monkeypatch, channel, login, state, before, stops
):
    """同意之后、平台动手之前有人要求修改，或他收回了 GitHub 上的批准：不合并。点卡之前就有的要求，
    他点的时候已经看得到，不拦。"""
    case, s, hub = await _waits_with_an_earlier_yes(db_session, monkeypatch)
    at: datetime = utcnow() + timedelta(minutes=-30 if before else 1)
    hub.reviews = [_review(login, state, at=at)] if login else []
    from coreman.core.work_tasks import early_approval

    card = {"pr_url": MERGE_URL}
    back = await early_approval.taken_back(s.db, card, case.bob.id, utcnow(), channel)
    assert bool(back) is stops, back


async def test_the_reminder_goes_to_everyone_who_can_click(db_session, monkeypatch):
    """两位放行人先后在 GitHub 上批准涉及钱的 PR：各提醒一次。点不了这张卡的不提醒。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    await _ask(s, touches_money=True, money_note="改了报价")
    (card,) = await _questions(s)
    key = OutboxItem.dedupe_key.like(f"work-task:{card.id}:click:%")

    async def told() -> int:
        await _approval_event(s)
        await tick(s, hub)
        return len(list(await s.db.scalars(select(OutboxItem).where(key))))

    assert await told() == 1 and await told() == 1
    alice = s.alice
    s.bob.github_login, alice.github_login = None, "bob-gh"
    s.row.owners = {**s.row.owners, "tech": {"id": str(alice.id), "name": "alice"}}
    await s.db.commit()
    assert await told() == 1  # 不在名单里，点不了
    card.ask = {**card.ask, "gate": {**card.ask["gate"], "approvers": [str(alice.id)]}}
    await s.db.commit()
    assert await told() == 2


@pytest.mark.parametrize(
    "body,counts", [("", True), ("LGTM 👍", True), ("lgtm", True), (NO, False)]
)
@pytest.mark.parametrize("sent_first", [True, False])
async def test_an_approval_with_words_needs_a_click(
    db_session, monkeypatch, body, counts, sent_first
):
    """批准时还写了别的话：平台不判断是不是「先别合」，请他点卡。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    if sent_first:
        assert (await _ask(s)).get("code")
        review = {"state": "approved", "commit_id": HEAD, "body": body}
        review |= {"user": {"login": "bob-gh"}, "submitted_at": utcnow().isoformat()}
        pr = {"number": 7, "html_url": PR}
        more = {"action": "submitted", "review": review, "pull_request": pr}
        await _event(s.db, "pull_request_review", more)
        await tick(s, hub)
        (card,) = await _questions(s)
        assert (card.ask is None) is counts
        return
    hub.reviews = [{**_review(), "body": body}]
    assert ((await _ask(s)).get("skipped") == "approved") is counts


async def test_platform_merge_checks_with_where_the_yes_came_from(db_session, monkeypatch):
    """平台动手合并时带着他什么时候、从哪里同意的去看。"""
    seen: list[Any] = []

    async def back(_: Any, card: Any, user_id: Any, at: datetime, channel: str) -> str:
        seen.append((at, channel))
        return "carol 在 GitHub 上要求修改"

    from coreman.core.work_tasks import early_approval

    monkeypatch.setattr(early_approval, "taken_back", back)
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    assert seen and seen[0][1] == "web" and "要求修改" in question.summary
    assert not case.github.pr.get("merged") and ship.ON_CARD
    await _finish_runs(case.db, case.row)
