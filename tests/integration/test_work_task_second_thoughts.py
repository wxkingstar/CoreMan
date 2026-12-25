"""同意合并之后又改口：重新问时不沿用，平台动手之前也看；涉及钱、有表结构改动的只认本人点卡。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import Bot, OutboxItem, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import early_approval, merge_review, repo_card, service, ship
from coreman.core.work_tasks.service import WorkTaskError
from tests.integration.test_work_task_carry import (
    MERGE_CARD,
    NEXT,
    SAND,
    SAND_CARD,
    _again,
    _case,
    _push,
)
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
    card = {"pr_url": MERGE_URL, "reviewed": channel == "github"}
    back = await early_approval.taken_back(s.db, card, case.bob.id, utcnow())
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
    s.bob.github_login = None
    await s.db.flush()
    alice.github_login = "bob-gh"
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

    async def back(_: Any, card: Any, user_id: Any, at: datetime) -> str:
        seen.append(at)
        return "carol 在 GitHub 上要求修改"

    monkeypatch.setattr(early_approval, "taken_back", back)
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    assert seen and "要求修改" in question.summary
    assert not case.github.pr.get("merged") and ship.ON_CARD
    await _finish_runs(case.db, case.row)


async def _speaks(
    s, how: str, body: str = NO, login: str = "bob-gh", url: str = MERGE_URL, ago: int = 0
) -> None:
    """GitHub 通知平台：他在 PR 上留言（comment），或交了一次评审。"""
    said = _said(body, login, "MEMBER")
    said |= dict.fromkeys(("created_at", "submitted_at"), (utcnow() - ago * MINUTE).isoformat())
    pr, repo = {"number": 7, "html_url": url}, "/".join(url.split("/")[3:5])
    more: dict[str, Any] = {"action": "submitted", "review": {**said, "state": how}}
    event = "pull_request_review"
    if how == "comment":
        event = "issue_comment"
        more = {"action": "created", "comment": said}
        more["issue"] = {**pr, "pull_request": {"html_url": url}}
    await _event(s.db, event, {**more, "pull_request": pr, "repository": {"full_name": repo}})


@pytest.mark.parametrize("state", ["CHANGES_REQUESTED", "DISMISSED"])
async def test_a_merge_comment_is_not_taken_back_by_an_older_review(db_session, monkeypatch, state):
    """他以前要求过修改（或那次评审作废了），改好后评论 /merge：没有收回，照常合并。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    hub.reviews = [_review(state=state, at=utcnow() - 60 * MINUTE)]
    assert (await _ask(s)).get("code")
    await _speaks(s, "comment", "/merge", url=PR)
    await tick(s, hub)
    (card,) = await _questions(s)
    doing = card.waiting_on
    assert doing["kind"] == "ship"
    agreed, step = datetime.fromisoformat(doing["agreed"]["at"]), doing["steps"][0]["card"]
    assert not await early_approval.taken_back(s.db, step, s.bob.id, agreed)
    hub.reviews.append(_review(state="CHANGES_REQUESTED", at=utcnow() + MINUTE))
    assert await early_approval.taken_back(s.db, step, s.bob.id, agreed)


@pytest.mark.parametrize("who", ["bob-gh", "someone"])
async def test_a_late_approval_looks_at_what_came_after_it(db_session, monkeypatch, who):
    """/merge 当时没处理成，过了几分钟才处理；这中间有人说「先别合」：不算数，请他点卡。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    assert (await _ask(s)).get("code")
    (card,) = await _questions(s)
    card.ask = {**card.ask, "created_at": (utcnow() - 30 * MINUTE).isoformat()}
    await s.db.commit()
    await _speaks(s, "comment", "/merge", url=PR, ago=6)
    await _speaks(s, "comment", NO, who, url=PR, ago=4)
    await tick(s, hub)
    (card,) = await _questions(s)
    assert card.ask is not None and card.status != "done"


async def test_an_objection_already_reported_stops_the_merge_when_github_is_down(
    db_session, monkeypatch
):
    """动手合并前读不到 GitHub：看它通知过平台的，有人要求修改的照样停下。"""
    case, s, hub = await _waits_with_an_earlier_yes(db_session, monkeypatch)
    agreed = utcnow() - MINUTE
    hub.down = True
    card = {"pr_url": MERGE_URL}
    assert not await early_approval.taken_back(s.db, card, case.bob.id, agreed)
    await _speaks(s, "changes_requested", "")
    assert await early_approval.taken_back(s.db, card, case.bob.id, agreed)


async def test_words_before_the_click_that_arrive_late_do_not_count(db_session, monkeypatch):
    """他先留言再点卡，GitHub 的通知在点卡之后才到：不算之后又说过话。"""
    case, s, hub = await _waits_with_an_earlier_yes(db_session, monkeypatch)
    hub.checks[NEXT] = [check("unit", "success", 5)]
    await _speaks(s, "comment", "看过了，我去点同意", ago=5)
    out, _ = await _again(case, MERGE_CARD)
    assert out["skipped"] == "approved", out


async def test_money_said_once_also_stops_a_token(db_session, monkeypatch):
    """第一张卡写了涉及钱、重问时改口的，命令行和令牌也不能同意。"""
    s = await _lead(db_session, monkeypatch)
    _hub(monkeypatch)
    await _bob_on_github(s)
    await _ask(s, touches_money=True, money_note="改了报价")
    await _ask(s)
    card = (await _questions(s))[-1]
    assert not card.ask["merge"].get("money")
    with pytest.raises(WorkTaskError, match="涉及钱"):
        await service.answer(
            s.db, card, s.bob, ask_id=card.ask["id"], option="merge_ok", channel="api"
        )


@pytest.mark.parametrize("how", ["", "comment", "changes_requested"])
async def test_a_release_is_not_carried_after_someone_spoke_on_the_pr(db_session, monkeypatch, how):
    """合并并上线没发成；之后他在 PR 上说先别上线：重新问发布，发卡请他点，不沿用。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push()]
    case.bob.github_login = "bob-gh"
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(42, "Wait for rollout", "health check failed")
    await case.tick(10)
    if how:
        await _speaks(case, how, "先别上线")
    out, _ = await _again(case, SAND_CARD)
    assert (out.get("skipped") == "approved") is not bool(how), out


@pytest.mark.parametrize("option", ["merge_ok", "ship_ok"])
@pytest.mark.parametrize("spoke", [True, False])
async def test_an_employee_is_not_told_he_agreed_after_he_changed_his_mind(
    db_session, monkeypatch, spoke, option
):
    """同意过、没合成，之后他在 PR 上说先别合：派员工去做时不再写「他已同意合并、发布」。"""
    case, s, _ = await _waits_with_an_earlier_yes(db_session, monkeypatch, option)
    case.row.goal_kind = "development"
    if spoke:
        await _speaks(s, "comment")
    await case.db.commit()
    told = await ship.cleared(case.db, case.row, case.bob)
    assert len(told) == (0 if spoke else 2 if option == "ship_ok" else 1)


async def test_one_objection_holds_every_pr_on_the_card(db_session, monkeypatch):
    """一张卡两个 PR，同意后有人对第二个要求修改：两个都不合，不留一半在主干上。"""
    from tests.integration.test_work_task_ship_repos import BOTH, WEB, _repos, _writes

    case, _ = await _repos(db_session, monkeypatch, [SAND])
    question = await case.approve(BOTH, "merge_ok")
    await _speaks(case, "changes_requested", "", "carol", WEB, ago=-1)
    await case.tick()
    assert _writes(case.github, "/merge") == []
    assert "web" in question.summary and "carol 在 GitHub 上要求修改" in question.summary


async def test_one_merged_by_hand_does_not_hold_the_other(db_session, monkeypatch):
    """第二个 PR 被要求修改之后已经有人在 GitHub 上合并了：不拦，接着合另一个。"""
    from tests.integration.test_work_task_ship_repos import BOTH, WEB, _repos, _writes

    case, web = await _repos(db_session, monkeypatch, [SAND])
    question = await case.approve(BOTH, "merge_ok")
    await _speaks(case, "changes_requested", "", "carol", WEB, ago=-1)
    web.pr |= {"merged": True, "state": "closed", "merge_commit_sha": "c" * 40}
    await case.tick()
    assert _writes(case.github, "/merge") == ["o/r"]
    assert "没有合并" not in question.summary


@pytest.mark.parametrize("where", ["7", "9", "11"])
async def test_every_pr_in_the_release_is_looked_at(db_session, monkeypatch, where):
    """同一个仓库先后合并了 #9、#7 再一起发：在哪个上说先别上线都算；别的任务的 #11 不算。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push()]
    case.bob.github_login = "bob-gh"
    earlier = {"stage": "merged", "url": MERGE_URL.replace("/7", "/9"), "at": "2026-01-01"}
    case.row.delivery = {
        **case.row.delivery,
        "history": [earlier, *case.row.delivery["history"]],
    }
    await case.db.commit()
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(42, "Wait for rollout", "health check failed")
    await case.tick(10)
    url = MERGE_URL.replace("/7", f"/{where}")
    said = {**_said("先别上线", "bob-gh", "MEMBER"), "html_url": url}
    more = {"issue": {"number": int(where), "pull_request": {"html_url": url}}, "comment": said}
    repo = {"repository": {"full_name": "o/r"}}
    await _event(case.db, "issue_comment", {"action": "created", **more, **repo})
    out, _ = await _again(case, SAND_CARD)
    assert (out.get("skipped") == "approved") is (where == "11"), out


async def test_a_carried_approval_can_still_be_withdrawn(db_session, monkeypatch):
    """在 GitHub 上正式批准的，沿用之后、平台合并之前他收回了：不合并。"""
    case, s, hub = await _waits_with_an_earlier_yes(db_session, monkeypatch)
    hub.checks[NEXT] = [check("unit", "success", 5)]
    (first,) = await _questions(s)
    await _as_if(s, first.code, "github", reviewed=True)
    out, question = await _again(case, MERGE_CARD)
    assert out["skipped"] == "approved", out
    hub.reviews = [_review(state="DISMISSED")]
    await case.tick()
    assert not case.github.pr.get("merged") and "批准已经作废" in question.summary


async def test_merged_by_hand_is_not_reported_as_stopped(db_session, monkeypatch):
    """有人要求修改之后，放行人自己在 GitHub 上合并了：按已经合并接着走，不说没有合并。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "merge_ok")
    await _speaks(case, "changes_requested", "", "carol", ago=-1)
    case.github.pr |= {"merged": True, "state": "closed", "merge_commit_sha": "c" * 40}
    await case.tick()
    assert "没有合并" not in question.summary and "已经合并" in question.summary
