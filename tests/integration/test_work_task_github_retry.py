"""GitHub 事件处理不顺时：读不到就过一会儿再读、叫不起来就过一会儿再叫，一件出错不拖累别的；
一件任务登记过几个 PR 时，哪一个有动静都认得。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from coreman.core.chat.dispatch import hand_off
from coreman.core.db.models import InboundEvent, OutboxItem, User, WorkTask, WorkTaskEvent
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import delivery, execute, github_hooks, patrol, pr_watch
from tests.integration.test_work_task_github_hooks import (
    HEAD,
    MERGE_SHA,
    NEW_HEAD,
    PR,
    REPO,
    _ask_merge,
    _event,
    _latest_turn,
    _pr_open,
    _run,
    _turns,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _finish_runs, _use

PR8 = f"https://github.com/{REPO}/pull/8"
DEPLOY = {"*": {"prod": "ship"}}
TOKEN = github_hooks.Config(token="t0ken", deploy=DEPLOY)


def _closed(number: int, *, merged: bool = False) -> dict[str, Any]:
    pr = {
        "number": number,
        "merged": merged,
        "state": "closed",
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "merge_commit_sha": MERGE_SHA if merged else None,
    }
    return {"action": "closed", "pull_request": pr}


def _shipped(run_id: int = 41, conclusion: str = "success") -> dict[str, Any]:
    run = _run(run_id, "ship", "completed", conclusion, MERGE_SHA)
    run["workflow_run"]["pull_requests"] = []
    return run


async def _another(db_session, row: WorkTask, url: str, **extra: Any) -> WorkTask:
    """同一位调度员牵头的另一件事，在跟 `url` 这个 PR。"""
    other = WorkTask(
        title="另一件事",
        status="in_progress",
        platform=row.platform,
        chat_id=row.chat_id,
        source=row.source,
        tracked=True,
        goal_kind="development",
        assignee_bot_id=row.assignee_bot_id,
        dispatcher_bot_id=row.dispatcher_bot_id,
        requester_user_id=row.requester_user_id,
        principal_user_id=row.principal_user_id,
        delivery={
            "stage": "pr_open",
            "pr_url": url,
            "history": [{"stage": "pr_open", "url": url, "at": utcnow().isoformat()}],
        },
        **extra,
    )
    db_session.add(other)
    await db_session.flush()
    other.root_id = other.id
    await db_session.commit()
    return other


async def _tick(db_session, at: datetime | None = None, cfg=None, http=None) -> int:  # type: ignore[no-untyped-def]
    cfg = cfg or github_hooks.Config(deploy=DEPLOY, base_url="https://coreman.example.com")
    count = await github_hooks.tick(db_session, at or utcnow(), cfg, http)
    await db_session.commit()
    return count


async def _said(db_session, row: WorkTask, text: str) -> int:
    """经过里有几条提到这句。"""
    return int(
        await db_session.scalar(
            select(func.count()).where(
                WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.human_text.contains(text)
            )
        )
        or 0
    )


def _http(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ---- 叫不起来 ----------------------------------------------------------------------------------


async def _cannot_start(db_session, row: WorkTask) -> User:
    """代表人停用了：排不了这一轮。"""
    gone = User(login_name="gone", display_name="gone", status="disabled")
    db_session.add(gone)
    await db_session.flush()
    row.principal_user_id = gone.id
    await db_session.commit()
    return gone


async def test_a_task_that_cannot_start_does_not_hold_up_the_others(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    other = await _another(db_session, row, PR8)
    await _cannot_start(db_session, row)
    first = await _event(db_session, "pull_request", _closed(7))
    second = await _event(db_session, "pull_request", _closed(8))
    assert await _tick(db_session) == 1
    assert first.processed_at is not None and second.processed_at is not None
    # 叫不起来的那件：PR 的变化记下了，要说的话留着，经过里写清原因。
    assert await _turns(db_session, row) == [] and len(await _turns(db_session, other)) == 1
    assert delivery.closed(row) == {"acme/shop#7"}
    assert "被关掉了" in row.delivery["github_wake"][0]["note"]
    assert await _said(db_session, row, "代表人已停用") == 1


async def test_a_failed_wake_is_retried_later_and_kept_for_the_next_turn(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    await _cannot_start(db_session, row)
    calls: list[datetime] = []
    real = execute.start

    async def counted(*args: Any, **kwargs: Any) -> None:
        calls.append(at)
        await real(*args, **kwargs)

    monkeypatch.setattr(execute, "start", counted)
    await _event(db_session, "pull_request", _closed(7))
    start = utcnow()
    minutes = [0, 0.1, 0.9, 1.1, 2, 6.2, 10, 21.5, 30, 600]
    for passed in minutes:
        at = start + timedelta(minutes=passed)
        assert await _tick(db_session, at) == 0
    # 第一次之后隔 1、5、15 分钟各再试一次，之后不再试。
    assert [round((c - start).total_seconds() / 60, 1) for c in calls] == [0, 1.1, 6.2, 21.5]
    # 经过里只有开头和放弃各一条，不是每次都写。
    assert await _said(db_session, row, "代表人已停用") == 2
    # 负责的人收到一张卡：没能叫起来的是哪件、为什么。
    cards = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{row.id}:github:%"))
        )
    )
    assert len(cards) == 1 and "代表人已停用" in str(cards[0].payload["card"])
    assert cards[0].target == {"user_id": "ou_bob"}  # 技术负责人

    # 之后因为别的原因开了一轮：留着的话一起交，不再单独叫。
    row.principal_user_id = alice.id
    await db_session.commit()
    await execute.start(
        db_session,
        row,
        bot=lead,
        trigger="patrol",
        triggered_by={"patrol": True},
        note="巡检",
        silent=True,
    )
    await db_session.commit()
    (woke,) = await _turns(db_session, row)
    note = woke.payload["work_note"]
    assert note.startswith("巡检") and "被关掉了" in note
    assert "github_wake" not in row.delivery
    await _finish_runs(db_session, row)
    assert await _tick(db_session, start + timedelta(days=1)) == 0


async def test_an_unexpected_error_while_waking_is_retried_too(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    other = await _another(db_session, row, PR8)
    real = execute.start

    async def broken(session: Any, task: WorkTask, **kwargs: Any) -> None:
        if task.id == row.id:
            raise RuntimeError("bug")
        await real(session, task, **kwargs)

    monkeypatch.setattr(execute, "start", broken)
    for number in (7, 8):
        await _event(db_session, "pull_request", _closed(number))
    now = utcnow()
    assert await _tick(db_session, now) == 1
    assert len(await _turns(db_session, other)) == 1
    assert row.delivery["github_wake"]
    monkeypatch.setattr(execute, "start", real)
    assert await _tick(db_session, now + timedelta(minutes=2)) == 1
    assert "被关掉了" in (await _latest_turn(db_session, row)).payload["work_note"]


async def test_a_ci_result_that_cannot_be_handed_back_is_retried(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _event(
        db_session,
        "pull_request",
        {"action": "synchronize", "pull_request": {"number": 7, "head": {"sha": HEAD}}},
    )
    assert (await _use(db_session, row, lead, turn, "wait_for_ci", {"pr_url": PR}))["ok"]
    await _finish_runs(db_session, row)
    await _event(db_session, "workflow_run", _run(1, "tests", "completed", "failure"))
    await _cannot_start(db_session, row)
    now = utcnow() + timedelta(minutes=2)
    assert await _tick(db_session, now) == 0
    assert await _said(db_session, row, "没能交回") == 1
    row.principal_user_id = alice.id
    await db_session.commit()
    assert await _tick(db_session, now + timedelta(seconds=30)) == 0
    assert await _tick(db_session, now + timedelta(minutes=2)) == 1
    (woke,) = await _turns(db_session, row)
    assert "没通过" in woke.payload["work_note"]


async def test_a_message_from_the_group_carries_what_was_missed(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """没叫起来的话留着：群里有人补充、又开了一轮时一起交；只是汇总讨论的那种不带。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    await _cannot_start(db_session, row)
    await _event(db_session, "pull_request", _closed(7))
    assert await _tick(db_session) == 0
    event = await db_session.scalar(select(InboundEvent).order_by(InboundEvent.id))
    for discussion in (["alice"], None):
        await hand_off(
            db_session,
            row,
            event_id=event.id,
            requester_pid="ou_alice",
            note="补充一点",
            dedupe=str(discussion),
            discussion=discussion,
        )
        await db_session.commit()
        note = (await _latest_turn(db_session, row)).payload["work_note"]
        assert note.startswith("补充一点")
        assert ("被关掉了" in note) is (discussion is None)
    assert "github_wake" not in row.delivery


@pytest.mark.parametrize("paused", [True, False])
async def test_the_newest_notes_survive_when_there_are_too_many(
    db_session, monkeypatch: pytest.MonkeyPatch, paused: bool
):
    """攒了很多条一起交：太长时省略最早的，最新的要在，并说明省略了几条。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    now = utcnow()
    missed = {"tries": 1, "next": now.isoformat()}
    wakes = [
        {"at": now.isoformat(), "note": f"[{i}]" + "x" * 900, **({} if paused else missed)}
        for i in range(12)
    ]
    row.delivery = {**(row.delivery or {}), "github_wake": wakes}
    await db_session.commit()
    if paused:
        note = github_hooks.take_wakes(row)
    else:
        assert await _tick(db_session, now) == 1
        note = (await _latest_turn(db_session, row)).payload["work_note"]
    assert len(note) < github_hooks.NOTE_LIMIT + 100
    assert "[0]" not in note and "[11]" in note and note.index("[10]") < note.index("[11]")
    left = 12 - sum(f"[{i}]" in note for i in range(12))
    assert f"更早的 {left} 条" in note
    assert "github_wake" not in row.delivery


# ---- 登记过几个 PR -----------------------------------------------------------------------------


@pytest.mark.parametrize("merged", [True, False])
async def test_news_on_an_earlier_pr_reaches_the_task(
    db_session, monkeypatch: pytest.MonkeyPatch, merged: bool
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    opened = {"stage": "pr_open", "url": PR8}
    assert (await _use(db_session, row, lead, turn, "record_stage", opened))["ok"]
    await _finish_runs(db_session, row)
    assert set(delivery.open_prs(row)) == {"acme/shop#7", "acme/shop#8"}
    await _event(db_session, "pull_request", _closed(7, merged=merged))
    assert await _tick(db_session) == 1
    note = (await _latest_turn(db_session, row)).payload["work_note"]
    assert PR in note and ("已经合并" if merged else "被关掉了") in note
    assert set(delivery.open_prs(row)) == {"acme/shop#8"}
    assert row.delivery["pr_url"] == PR8
    # 还在跟的那个照样盯着。
    assert pr_watch.watched(row)
    await _finish_runs(db_session, row)
    if not merged:
        assert await _said(db_session, row, "被关掉了") == 1
        return
    assert row.delivery["history"][-1]["url"] == PR
    assert row.delivery["merges"]["acme/shop"]["sha"] == MERGE_SHA
    # 同一条再来一次不重复记、不重复叫。
    await _event(db_session, "pull_request", _closed(7, merged=True))
    assert await _tick(db_session) == 0
    # 之后的发布也认得是这次合并。
    await _event(db_session, "workflow_run", _shipped())
    assert await _tick(db_session) == 1
    assert row.delivery["deployments"][-1]["merge_sha"] == MERGE_SHA
    # 最后一个合并也记。
    await _finish_runs(db_session, row)
    await _event(db_session, "pull_request", _closed(8, merged=True))
    assert await _tick(db_session) == 1 and not delivery.open_prs(row)


async def test_new_commits_on_an_earlier_pr_do_not_replace_the_current_head(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    opened = {"stage": "pr_open", "url": PR8}
    assert (await _use(db_session, row, lead, turn, "record_stage", opened))["ok"]
    for number, head in ((8, HEAD), (7, NEW_HEAD)):
        pr = {"number": number, "head": {"sha": head}}
        await _event(db_session, "pull_request", {"action": "synchronize", "pull_request": pr})
    await _tick(db_session)
    assert row.delivery["head_sha"] == HEAD
    # 关掉过的又打开：接着等它合并。
    await _event(db_session, "pull_request", _closed(7))
    await _tick(db_session)
    assert delivery.closed(row) == {"acme/shop#7"}
    pr = {"number": 7, "head": {"sha": NEW_HEAD}}
    await _event(db_session, "pull_request", {"action": "reopened", "pull_request": pr})
    await _tick(db_session)
    assert delivery.closed(row) == set() and row.delivery["head_sha"] == HEAD


async def test_tasks_that_only_mention_the_pr_are_left_alone(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """只评审、只在产出或说明里引用别人 PR 的事：PR 合并了和它没关系。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    row.artifacts = [{"title": "评审的 PR", "url": PR}]
    row.delivery = {
        "stage": "developing",
        "history": [{"stage": "developing", "note": f"参考 {PR}", "at": utcnow().isoformat()}],
    }
    # 编号是另一个 PR 编号的开头。
    longer = await _another(db_session, row, f"{PR}1")
    event = await _event(db_session, "pull_request", _closed(7, merged=True))
    assert await _tick(db_session) == 0
    assert event.outcome == "ignored: no task"
    assert await _turns(db_session, row) == [] and await _turns(db_session, longer) == []


# ---- 读不到 ------------------------------------------------------------------------------------


def _refused(kind: str) -> httpx.Response:
    if kind == "network":
        raise httpx.ConnectTimeout("timed out")
    if kind == "rate_limit":
        return httpx.Response(403, headers={"x-ratelimit-remaining": "0"})
    if kind == "secondary":
        return httpx.Response(403, headers={"retry-after": "60"})
    if kind == "abuse":
        return httpx.Response(403, json={"message": "You have exceeded a secondary rate limit"})
    return httpx.Response(int(kind))


UNREADABLE = ["network", "rate_limit", "secondary", "abuse", "429", "500", "502"]


@pytest.mark.parametrize("kind", UNREADABLE)
async def test_get_tells_unreadable_from_missing(kind: str):
    async with _http(lambda request: _refused(kind)) as http:
        with pytest.raises(github_hooks.Unreadable):
            await github_hooks._get(http, "t0ken", "/repos/acme/shop/pulls/7")
    for status in (401, 403, 404, 422):
        async with _http(lambda request, status=status: httpx.Response(status)) as http:
            assert await github_hooks._get(http, "t0ken", "/repos/acme/shop/pulls/7") is None


async def test_an_event_github_would_not_answer_is_read_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """技术负责人评论了 /merge，这时读不到 PR 现在的提交：不能就这么算处理过了。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    question = await _ask_merge(db_session, row, lead, turn, bob)
    bob.github_login = "bob-gh"
    answers = ["network", "ok"]
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        answer = answers.pop(0)
        return (
            httpx.Response(200, json={"state": "open", "head": {"sha": HEAD}})
            if answer == "ok"
            else _refused(answer)
        )

    comment = await _event(
        db_session,
        "issue_comment",
        {
            "action": "created",
            "issue": {"number": 7, "pull_request": {"html_url": PR}},
            "comment": {"body": "/merge", "user": {"login": "bob-gh"}},
        },
    )
    # 后面的事件照常处理，不等它。
    later = await _event(db_session, "pull_request", {"action": "labeled", "pull_request": {}})
    now = utcnow()
    async with _http(handler) as http:
        await _tick(db_session, now, TOKEN, http)
        assert comment.processed_at is None and question.status != "done"
        assert later.processed_at is not None
        # 不是每 5 秒读一次。
        await _tick(db_session, now + timedelta(seconds=30), TOKEN, http)
        assert len(seen) == 1
        await _tick(db_session, now + timedelta(minutes=1), TOKEN, http)
    assert comment.outcome == "approved: 1 card(s)" and question.status == "done"


async def test_an_event_that_stays_unreadable_ends_as_an_error(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    from structlog.testing import capture_logs

    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    row.delivery = {**row.delivery, "stage": "merged", "merge_sha": MERGE_SHA}
    seen: list[datetime] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(at)
        return _refused("429")

    run = _shipped()
    run["workflow_run"]["head_sha"] = NEW_HEAD
    event = await _event(db_session, "workflow_run", run)
    start = utcnow()
    with capture_logs() as logs:
        async with _http(handler) as http:
            for minute in range(0, 120):
                at = start + timedelta(minutes=minute)
                await _tick(db_session, at, TOKEN, http)
    # 1、2、5、10、30 分钟后各再读一次。
    assert [round((s - start).total_seconds() / 60) for s in seen] == [0, 1, 3, 8, 18, 48]
    assert event.processed_at is not None and event.outcome.startswith("error")
    assert [log["event"] for log in logs].count("github_hooks_event_given_up") == 1


async def test_an_event_that_raises_is_retried(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    real = pr_watch.apply

    async def broken(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("bug")

    monkeypatch.setattr(pr_watch, "apply", broken)
    event = await _event(db_session, "pull_request", _closed(7))
    now = utcnow()
    assert await _tick(db_session, now) == 0
    assert event.processed_at is None
    monkeypatch.setattr(pr_watch, "apply", real)
    assert await _tick(db_session, now + timedelta(minutes=1)) == 1
    assert event.outcome == "closed: 1 task(s)"


async def test_a_retried_event_does_not_undo_newer_ones(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """「关掉」那条出错要重试，这期间又打开了：晚到的「关掉」不能把打开的盖掉。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    real = pr_watch.apply

    async def broken(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("bug")

    monkeypatch.setattr(pr_watch, "apply", broken)
    stale = await _event(db_session, "pull_request", _closed(7))
    now = utcnow()
    await _tick(db_session, now)
    monkeypatch.setattr(pr_watch, "apply", real)
    pr = {"number": 7, "head": {"sha": HEAD}}
    await _event(db_session, "pull_request", {"action": "reopened", "pull_request": pr})
    await _tick(db_session, now + timedelta(seconds=30))
    await _tick(db_session, now + timedelta(minutes=2))
    assert stale.outcome == "ignored: newer event"
    assert delivery.closed(row) == set()


async def test_an_old_merge_comment_does_not_approve_a_newer_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """评论 /merge 时没读到 GitHub；再读之前 PR 推了新提交、换了新卡：他没看过的提交不能算同意。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    question = await _ask_merge(db_session, row, lead, turn, bob)
    bob.github_login = "bob-gh"
    down = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        if down[0]:
            return _refused("502")
        return httpx.Response(200, json={"state": "open", "head": {"sha": NEW_HEAD}})

    comment = {
        "action": "created",
        "issue": {"number": 7, "pull_request": {"html_url": PR}},
        "comment": {"body": "/merge", "user": {"login": "bob-gh"}},
    }
    old = await _event(db_session, "issue_comment", comment)
    now = utcnow()
    old.received_at = now
    async with _http(handler) as http:
        await _tick(db_session, now, TOKEN, http)
        assert old.processed_at is None
        sent = now + timedelta(seconds=40)
        question.ask = {
            **question.ask,
            "id": "new-card",
            "created_at": sent.isoformat(),
            "merge": {**question.ask["merge"], "head": NEW_HEAD, "report_commit": NEW_HEAD},
        }
        await db_session.commit()
        down[0] = False
        await _tick(db_session, now + timedelta(minutes=2), TOKEN, http)
        assert old.processed_at is not None and question.status != "done"
        assert await _said(db_session, question, "没算数") == 1
        # 看过新卡再评论一次就算。
        again = await _event(db_session, "issue_comment", comment)
        again.received_at = sent + timedelta(minutes=3)
        await _tick(db_session, now + timedelta(minutes=4), TOKEN, http)
    assert question.status == "done"


@pytest.mark.parametrize("rolled_back", [True, False])
async def test_an_old_release_does_not_come_after_a_newer_one(
    db_session, monkeypatch: pytest.MonkeyPatch, rolled_back: bool
):
    """发布成功的事件隔了一会儿才处理成，这期间线上已经换了别的版本：不能说现在跑着的是它。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    delivery.set_merge(row, PR, MERGE_SHA, utcnow().isoformat())
    delivery.record_system(db_session, row, "merged", url=PR)
    down = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        return _refused("502") if down[0] else httpx.Response(200, json={"status": "ahead"})

    run = _shipped()
    run["workflow_run"]["head_sha"] = NEW_HEAD
    event = await _event(db_session, "workflow_run", run)
    now = utcnow()
    event.received_at = now
    async with _http(handler) as http:
        await _tick(db_session, now, TOKEN, http)
        assert event.processed_at is None
        swapped = now + timedelta(seconds=40 if rolled_back else -40)
        entry = {
            "env": "prod",
            "conclusion": "success",
            "repo": REPO,
            "sha": "d" * 40,
            "merge_sha": "",
            "at": swapped.isoformat(),
        }
        delivery.add_deployment(db_session, row, entry, text="换成别的版本")
        await db_session.commit()
        down[0] = False
        woken = await _tick(db_session, now + timedelta(minutes=2), TOKEN, http)
    assert event.processed_at is not None
    live = delivery.deployed(row, REPO, "prod", MERGE_SHA)
    if rolled_back:
        assert live is None and woken == 0
    else:
        # 记的是收到通知的时候，不是处理成的时候。
        assert live is not None and live["at"] == now.isoformat() and woken == 1


async def test_processed_at_is_when_it_was_done(db_session, db_engine, monkeypatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    event = await _event(db_session, "push", {"ref": "refs/heads/x", "after": HEAD})
    began = utcnow() - timedelta(minutes=10)
    await _tick(db_session, began)
    assert event.processed_at > began + timedelta(minutes=9)


async def test_each_event_is_committed_on_its_own(db_session, db_engine, monkeypatch):
    """处理后一条时前一条已经落库：中途进程没了，也不用从头再来。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    first = await _event(db_session, "push", {"ref": "refs/heads/x", "after": HEAD})
    await _event(db_session, "push", {"ref": "refs/heads/y", "after": HEAD})
    await db_session.commit()
    real, stored = github_hooks._on_push, []

    async def look(session: Any, ev: Any, *args: Any) -> str:
        async with make_session_factory(db_engine)() as other:
            row = await other.get(type(ev), first.id)
            stored.append(row.processed_at is not None)
        return await real(session, ev, *args)

    monkeypatch.setattr(github_hooks, "_on_push", look)
    await _tick(db_session)
    assert stored == [False, True]


# ---- 不占着任务行读 GitHub、不多读 -------------------------------------------------------------


async def test_no_task_row_is_locked_while_github_is_asked(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    question = await _ask_merge(db_session, row, lead, turn, bob)
    bob.github_login = "bob-gh"
    waiting = await _another(db_session, row, PR8)
    ci = {
        "pr_url": PR8,
        "repo": REPO,
        "number": 8,
        "head_sha": NEW_HEAD,
        "since": utcnow().isoformat(),
    }
    waiting.status, waiting.waiting_on = "waiting", {"kind": "ci", "ci": ci}
    shipped = await _another(db_session, row, f"https://github.com/{REPO}/pull/9")
    shipped.delivery = {**shipped.delivery, "stage": "merged", "merge_sha": MERGE_SHA}
    await _event(
        db_session,
        "issue_comment",
        {
            "action": "created",
            "issue": {"number": 7, "pull_request": {"html_url": PR}},
            "comment": {"body": "/merge", "user": {"login": "bob-gh"}},
        },
    )
    run = _shipped(conclusion="failure")
    run["workflow_run"]["head_sha"] = NEW_HEAD
    await _event(db_session, "workflow_run", run)
    await _event(db_session, "workflow_run", _run(5, "tests", "completed", "success", NEW_HEAD))
    push = {
        "ref": "refs/heads/main",
        "after": MERGE_SHA,
        "repository": {"full_name": REPO, "default_branch": "main"},
    }
    await _event(db_session, "push", push)
    await db_session.commit()
    ids = {row.id, question.id, waiting.id, shipped.id}
    asked: set[str] = set()

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        async with make_session_factory(db_engine)() as other:
            free = set(
                await other.scalars(
                    select(WorkTask.id)
                    .where(WorkTask.id.in_(ids))
                    .with_for_update(skip_locked=True)
                )
            )
        assert free == ids, path
        asked.add(path.split("/")[4])
        if "/compare/" in path:
            return httpx.Response(200, json={"status": "ahead"})
        if "/check-runs" in path:
            check = {"name": "tests", "status": "completed", "conclusion": "success"}
            return httpx.Response(200, json={"check_runs": [check]})
        if "/pulls/" in path:
            head = NEW_HEAD if path.endswith("/8") else HEAD
            return httpx.Response(200, json={"state": "open", "head": {"sha": head}})
        return httpx.Response(404)

    async with _http(handler) as http:
        await _tick(db_session, utcnow(), TOKEN, http)
    assert asked == {"pulls", "compare", "actions", "commits"}
    assert question.status == "done" and shipped.delivery["deployments"]
    assert "全部通过" in (await _latest_turn(db_session, waiting)).payload["work_note"]


async def test_reading_github_does_not_speed_up_with_the_loop(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """5 秒一轮，没有新事件时不跟着多读：冲突还没算出来的 30 秒左右一次，没答上来的隔一分钟。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    waiting = await _another(db_session, row, PR8)
    now = utcnow()
    ci = {"pr_url": PR8, "repo": REPO, "number": 8, "head_sha": NEW_HEAD, "since": now.isoformat()}
    waiting.status, waiting.waiting_on = "waiting", {"kind": "ci", "ci": ci}
    done = _run(5, "tests", "completed", "success", NEW_HEAD)
    arrived = await _event(db_session, "workflow_run", done)
    arrived.received_at = now
    push = {
        "ref": "refs/heads/main",
        "after": MERGE_SHA,
        "repository": {"full_name": REPO, "default_branch": "main"},
    }
    seen: list[tuple[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, second))
        if "/pulls/" in request.url.path:
            return httpx.Response(200, json={"state": "open", "mergeable": None})
        return httpx.Response(502)

    async with _http(handler) as http:
        for second in range(0, 70, 5):
            if second in (0, 10):
                await _event(db_session, "push", push)
            await _tick(db_session, now + timedelta(seconds=second), TOKEN, http)
    # 默认分支又有推送：当场再读一次，之后重新数 30 秒。
    assert [s for path, s in seen if path == f"/repos/{REPO}/pulls/7"] == [0, 10, 40]
    assert [s for path, s in seen if path.endswith("/check-runs")] == [0, 60]


async def test_a_conflict_is_still_told_after_github_was_limited(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """限流超过「还没算出来」的时限：不能就此不查，恢复后照样说冲突；一直读不到才放弃。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    push = {
        "ref": "refs/heads/main",
        "after": MERGE_SHA,
        "repository": {"full_name": REPO, "default_branch": "main"},
    }
    seen: list[int] = []
    recovers = 12

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(minute)
        if minute < recovers:
            return _refused("rate_limit")
        pr = {"state": "open", "head": {"sha": HEAD}, "mergeable": False}
        return httpx.Response(200, json={**pr, "mergeable_state": "dirty"})

    async with _http(handler) as http:
        now = utcnow()
        await _event(db_session, "push", push)
        for minute in range(0, 30):
            await _tick(db_session, now + timedelta(minutes=minute), TOKEN, http)
        assert seen == [0, 1, 3, 8, 18]
        assert await _said(db_session, row, "冲突") == 1
        assert "mergeable_check" not in row.delivery
        seen.clear()
        recovers = 1000
        now += timedelta(hours=1)
        await _event(db_session, "push", push)
        for minute in range(0, 100):
            await _tick(db_session, now + timedelta(minutes=minute), TOKEN, http)
        assert seen == [0, 1, 3, 8, 18, 48]
        assert "mergeable_check" not in row.delivery


async def test_ci_that_github_would_not_answer_is_read_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """收到的事件看不出跑完没有、GitHub 又没答上来：没有新事件也要再读，不是等到 90 分钟超时。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    waiting = await _another(db_session, row, PR8)
    now = utcnow()
    ci = {"pr_url": PR8, "repo": REPO, "number": 8, "head_sha": NEW_HEAD, "since": now.isoformat()}
    waiting.status, waiting.waiting_on = "waiting", {"kind": "ci", "ci": ci}
    # 「lint」跑完的那条没送到。
    await _event(db_session, "workflow_run", _run(5, "tests", "completed", "success", NEW_HEAD))
    await _event(db_session, "workflow_run", _run(6, "lint", "in_progress", None, NEW_HEAD))
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "/pulls/" in request.url.path:
            # 有了结论，交回之前核对一次还是不是当前提交。
            return httpx.Response(200, json={"state": "open", "head": {"sha": NEW_HEAD}})
        seen.append(minute)
        if minute < 2:
            return _refused("rate_limit")
        check = {"name": "tests", "status": "completed", "conclusion": "success"}
        return httpx.Response(200, json={"check_runs": [check]})

    async with _http(handler) as http:
        for minute in range(0, 6):
            await _tick(db_session, now + timedelta(minutes=minute), TOKEN, http)
    assert seen == [0, 1, 3]
    assert "全部通过" in (await _latest_turn(db_session, waiting)).payload["work_note"]


async def test_a_running_turn_is_not_worth_asking_github(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """等 CI 的这件事自己还有一轮在跑：结果交不回去，先不读。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    assert (await _use(db_session, row, lead, turn, "wait_for_ci", {"pr_url": PR}))["ok"]
    await _event(db_session, "workflow_run", _run(1, "tests", "completed", "success"))
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"check_runs": []})

    async with _http(handler) as http:
        assert await _tick(db_session, utcnow(), TOKEN, http) == 0
    assert seen == [] and row.waiting_on["kind"] == "ci"


# ---- 几个循环同时动同一件事 --------------------------------------------------------------------


async def test_patrol_gives_way_to_a_github_wake(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch
):
    """巡检在问判断模型时，GitHub 的动静先把它叫起来了：巡检不能再排一轮。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    await _event(db_session, "pull_request", _closed(7))
    await db_session.commit()

    async def judge(session: Any, task: WorkTask, now: datetime) -> Any:
        if await patrol.running(session, task):
            return None
        return patrol.Verdict("看一下", review=True)

    class Slow:
        async def should_interject(self, state: Any, *, instruction: str = "") -> Any:
            async with make_session_factory(db_engine)() as other:
                assert await github_hooks.tick(other, utcnow(), github_hooks.Config()) == 1
                await other.commit()
            return type("D", (), {"error": None, "refused": False, "probability": 1.0})()

    monkeypatch.setattr(patrol, "judge", judge)
    async with make_session_factory(db_engine)() as session:
        assert await patrol.tick(session, utcnow(), Slow()) == 0
        await session.commit()
    (woke,) = await _turns(db_session, row)
    assert woke.payload["work_trigger"] == "github"


async def test_a_ci_result_does_not_undo_a_pause(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch
):
    """在读 CI 明细时人点了暂停：不叫它，暂停原样留着。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    waiting = await _another(db_session, row, PR8)
    since = utcnow().isoformat()
    ci = {"pr_url": PR8, "repo": REPO, "number": 8, "head_sha": NEW_HEAD, "since": since}
    waiting.status, waiting.waiting_on = "waiting", {"kind": "ci", "ci": ci}
    await _event(db_session, "workflow_run", _run(5, "tests", "completed", "success", NEW_HEAD))
    await db_session.commit()
    paused = {"kind": "paused", "human_text": "alice 暂停了"}

    async def handler(request: httpx.Request) -> httpx.Response:
        async with make_session_factory(db_engine)() as other:
            (await other.get(WorkTask, waiting.id)).waiting_on = paused
            await other.commit()
        check = {"name": "tests", "status": "completed", "conclusion": "success"}
        return httpx.Response(200, json={"check_runs": [check]})

    async with _http(handler) as http:
        assert await _tick(db_session, utcnow(), TOKEN, http) == 0
    await db_session.refresh(waiting)
    assert waiting.waiting_on == paused and await _turns(db_session, waiting) == []


async def test_patrol_does_not_undo_a_pause(db_session, db_engine, monkeypatch: pytest.MonkeyPatch):
    """巡检判断期间人点了暂停：不能拿之前读到的状态把它盖掉。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    paused = {"kind": "paused", "human_text": "alice暂停了"}
    real, asked = patrol.judge, []

    async def judge(session: Any, task: WorkTask, now: datetime) -> Any:
        if asked:
            return await real(session, task, now)
        asked.append(task.id)
        return patrol.Verdict("看一下", review=True)

    class Slow:
        async def should_interject(self, state: Any, *, instruction: str = "") -> Any:
            async with make_session_factory(db_engine)() as other:
                mine = await other.get(WorkTask, row.id, with_for_update=True)
                mine.status, mine.waiting_on = "waiting", paused
                await other.commit()
            return type("D", (), {"error": None, "refused": False, "probability": 1.0})()

    monkeypatch.setattr(patrol, "judge", judge)
    async with make_session_factory(db_engine)() as session:
        assert await patrol.tick(session, utcnow(), Slow()) == 0
        await session.commit()
    await db_session.refresh(row)
    assert row.waiting_on == paused and await _turns(db_session, row) == []


@pytest.mark.parametrize("first", ["github", "wakeups"])
async def test_github_and_wakeups_together_start_one_turn(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch, first: str
):
    """到点该重试的事同时来了 GitHub 动静：两个循环一起跑，只排一轮，话也没丢。"""
    import asyncio

    from coreman.core.work_tasks import wakeups

    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    await _finish_runs(db_session, row)
    row.status = "waiting"
    row.waiting_on = {
        "kind": wakeups.RETRY,
        "reason": "error",
        "resume_at": (utcnow() - timedelta(minutes=1)).isoformat(),
    }
    await _event(db_session, "pull_request", _closed(7))
    await db_session.commit()
    monkeypatch.setattr(wakeups, "_up", lambda node, now: True)
    real, inside, gone_on = execute.start, asyncio.Event(), asyncio.Event()
    mine = {"github": "github", "wakeups": "retry"}[first]

    async def slow(session: Any, task: WorkTask, **kwargs: Any) -> None:
        if kwargs["trigger"] == mine:
            # 先动手的那个锁着这一行、还没提交时，另一个循环也走到这件事。
            inside.set()
            await gone_on.wait()
        await real(session, task, **kwargs)

    monkeypatch.setattr(execute, "start", slow)

    async def run(which: str) -> None:
        async with make_session_factory(db_engine)() as session:
            if which == "github":
                await github_hooks.tick(session, utcnow(), github_hooks.Config())
            else:
                await wakeups.tick(session, utcnow(), "")
            await session.commit()

    leading = asyncio.create_task(run(first))
    await asyncio.wait_for(inside.wait(), 10)
    other = asyncio.create_task(run("wakeups" if first == "github" else "github"))
    await asyncio.sleep(0.5)
    gone_on.set()
    await asyncio.wait_for(asyncio.gather(leading, other), 10)
    (woke,) = await _turns(db_session, row)
    assert woke.payload["work_trigger"] == mine
    await db_session.refresh(row)
    if first == "wakeups":
        # 重试的这一轮结束后，GitHub 的话再交给它。
        assert row.delivery["github_wake"]
        await _finish_runs(db_session, row)
        assert await _tick(db_session) == 1
    assert "被关掉了" in (await _latest_turn(db_session, row)).payload["work_note"]
