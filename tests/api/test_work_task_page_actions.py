"""任务页上的操作什么时候算数：谁能管、任务结束了没有、能不能接手，以及改验收、取消关注。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    BotAllowedUser,
    Task,
    User,
    UserIdentity,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import service
from tests.api.conftest import _attach_session, login_as, login_existing
from tests.api.test_work_tasks import _feishu_bot, _member, _turns, _with_agent
from tests.integration.assistant_helpers import seed_assistant
from tests.integration.worker_helpers import seed_bot

TASKS = "/api/admin/work-tasks"


def _to(kind: str, someone: Any) -> dict[str, Any]:
    return {"assignee": {"type": kind, "id": str(someone.id)}}


async def _make(client: httpx.AsyncClient, title: str = "整理名单", **body: Any) -> str:
    made = await client.post(TASKS, json={"title": title, **body})
    assert made.status_code == 200, made.text
    return made.json()["data"]["code"]


async def _row(db_session: AsyncSession, code: str) -> WorkTask:
    row = await db_session.scalar(
        select(WorkTask).where(WorkTask.code == code).execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def _events(db_session: AsyncSession, row: WorkTask) -> int:
    return await db_session.scalar(
        select(func.count()).select_from(WorkTaskEvent).where(WorkTaskEvent.work_task_id == row.id)
    )


async def _state(db_session: AsyncSession, code: str) -> tuple[Any, ...]:
    """一件任务里别人看得见、会影响怎么做的部分；没被改过就完全一样。"""
    row = await _row(db_session, code)
    return (
        row.title,
        row.brief,
        row.priority,
        row.status,
        row.summary,
        row.closed_at,
        row.assignee_user_id,
        row.assignee_bot_id,
        row.reviewer_user_id,
        row.review_required,
        row.ask,
        await _events(db_session, row),
    )


# ---- 谁能管 ----------------------------------------


@pytest.mark.parametrize(
    "change", [{"brief": "改成全部导出"}, {"title": "换个题目"}, {"review_required": False}]
)
async def test_someone_outside_the_task_cannot_edit_it(
    client: httpx.AsyncClient, db_session: AsyncSession, change: dict[str, Any]
) -> None:
    bob = await _member(db_session, "bob")
    await login_as(client, db_session, display_name="alice")
    code = await _make(client, brief="只要上季度的", review_required=True, **_to("human", bob))
    before = await _state(db_session, code)
    await login_as(client, db_session, display_name="carol")
    refused = await client.patch(f"{TASKS}/{code}", json=change)
    assert refused.status_code == 403
    assert await _state(db_session, code) == before


async def test_someone_outside_the_task_cannot_reopen_it(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await login_as(client, db_session, display_name="alice")
    code = await _make(client, **_to("human", alice))
    done = await client.post(f"{TASKS}/{code}/complete", json={"text": "名单已放好"})
    assert done.json()["data"]["status"] == "done"
    before = await _state(db_session, code)
    await login_as(client, db_session, display_name="carol")
    assert (await client.post(f"{TASKS}/{code}/reopen", json={"text": "重做"})).status_code == 403
    assert await _state(db_session, code) == before


async def test_someone_outside_the_task_cannot_move_it_to_themselves(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """AI 员工牵头、在等验收的，换成自己点就能自己通过；人手上的，转给自己就归了自己。"""
    bot = await _feishu_bot(db_session)
    bob = await _member(db_session, "bob")
    alice = await login_as(client, db_session, display_name="alice")
    led = await _make(client, "查上周退货率", **_to("bot", bot))
    row = await _row(db_session, led)
    service.to_review(row, "4.2%")
    await db_session.commit()
    assert row.ask is not None and row.ask["to_user_id"] == str(alice.id)
    held = await _make(client, **_to("human", bob))

    carol = await login_as(client, db_session, display_name="carol")
    before = await _state(db_session, led), await _state(db_session, held)
    for code, body in (
        (led, {**_to("human", carol), "mode": "card"}),
        (led, {**_to("human", carol), "mode": "whole"}),
        (held, _to("human", carol)),
        (held, _to("bot", bot)),
    ):
        refused = await client.post(f"{TASKS}/{code}/assign", json=body)
        assert refused.status_code == 403, body
    assert (await _state(db_session, led), await _state(db_session, held)) == before
    # 发起人自己换得成：拒绝的是人，不是这个操作。
    await login_existing(client, db_session, alice)
    moved = await client.post(f"{TASKS}/{led}/assign", json={**_to("human", bob), "mode": "card"})
    assert moved.json()["data"]["ask"]["to"]["name"] == "bob"


@pytest.mark.parametrize(
    "part",
    [
        "requester_user_id",
        "principal_user_id",
        "assignee_user_id",
        "reviewer_user_id",
        "ai_committee",
        "platform_admin",
    ],
)
async def test_everyone_with_a_part_in_it_can_edit_it(
    client: httpx.AsyncClient, db_session: AsyncSession, part: str
) -> None:
    role = "member" if part.endswith("_id") else part
    me = await login_as(client, db_session, display_name="dave", role=role)
    row = WorkTask(title="整理名单", status="in_progress")
    if role == "member":
        setattr(row, part, me.id)
    db_session.add(row)
    await db_session.commit()
    changed = await client.patch(f"{TASKS}/{row.code}", json={"brief": "只要上季度的"})
    assert changed.status_code == 200, changed.text
    assert (await _row(db_session, row.code)).brief == "只要上季度的"


# ---- 已经结束的、还没结束的 ----------------------------------------


@pytest.mark.parametrize("status", ["done", "cancelled", "shadow"])
@pytest.mark.parametrize("held_by", ["human", "bot"])
async def test_a_finished_task_is_not_cancelled_or_handed_on(
    client: httpx.AsyncClient, db_session: AsyncSession, status: str, held_by: str
) -> None:
    """页面没刷新、任务其实已经结束：结果不能变成「已取消」，也不能又派给别人做一遍。"""
    bot = await _feishu_bot(db_session)
    bob, carol = await _member(db_session, "bob"), await _member(db_session, "carol")
    alice = await login_as(client, db_session, display_name="alice")
    # 有飞书身份，开得了工：下面开不了只能是因为已经结束。
    db_session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_alice"))
    row = WorkTask(
        title="查上周退货率",
        summary="4.2%",
        status=status,
        requester_user_id=alice.id,
        principal_user_id=alice.id,
        assignee_user_id=bob.id if held_by == "human" else None,
        assignee_bot_id=bot.id if held_by == "bot" else None,
        closed_at=utcnow(),
    )
    db_session.add(row)
    await db_session.commit()
    code = row.code
    before = await _state(db_session, code)
    for action, body in (
        ("cancel", {"text": "不需要了"}),
        ("assign", _to("human", carol)),
        # 只换点卡的人那条路也先说已经结束，不说「没有在等人点的卡」。
        ("assign", {**_to("human", carol), "mode": "card"}),
        ("assign", _to("bot", bot)),
    ):
        refused = await client.post(f"{TASKS}/{code}/{action}", json=body)
        assert refused.status_code == 409 and "任务已结束" in refused.json()["message"], body
    assert (await client.post(f"{TASKS}/{code}/start")).status_code == 409
    assert await _state(db_session, code) == before
    assert await _turns(db_session) == []


async def test_only_a_finished_task_can_be_reopened(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """正在等人回答的重开了，问题会没掉、任务打回没开工：拒绝，原来的问题照样能答。"""
    bob = await _member(db_session, "bob")
    alice = await login_as(client, db_session, display_name="alice")
    code = await _make(client, **_to("human", bob))
    await login_existing(client, db_session, bob)
    ask = (await client.get(f"{TASKS}/{code}")).json()["data"]["ask"]
    await client.post(
        f"{TASKS}/{code}/answer",
        json={"ask_id": ask["id"], "option": "other", "text": "明天再看可以吗"},
    )
    await login_existing(client, db_session, alice)
    before = await _state(db_session, code)
    refused = await client.post(f"{TASKS}/{code}/reopen", json={"text": "重来"})
    assert refused.status_code == 409 and "能重开" in refused.json()["message"]
    assert await _state(db_session, code) == before
    asked = (await client.get(f"{TASKS}/{code}")).json()["data"]["ask"]
    answered = await client.post(
        f"{TASKS}/{code}/answer", json={"ask_id": asked["id"], "option": "again", "text": "可以"}
    )
    assert answered.status_code == 200 and answered.json()["data"]["ask"]["said"] == "alice：可以"


@pytest.mark.parametrize("status", ["review", "shadow"])
async def test_work_handed_in_is_neither_completed_again_nor_reopened(
    client: httpx.AsyncClient, db_session: AsyncSession, status: str
) -> None:
    """已经交给验收人的，执行人再点一次不能覆盖结果，发起人也不能绕过验收卡重开；试运行的同样不动。"""
    bob = await _member(db_session, "bob")
    alice = await login_as(client, db_session, display_name="alice")
    code = await _make(client, review_required=True, **_to("human", bob))
    await login_existing(client, db_session, bob)
    handed_in = await client.post(f"{TASKS}/{code}/complete", json={"text": "名单已放好"})
    assert handed_in.json()["data"]["status"] == "review"
    if status == "shadow":
        await db_session.execute(update(WorkTask).values(status="shadow", ask=None))
        await db_session.commit()
    before = await _state(db_session, code)
    again = await client.post(f"{TASKS}/{code}/complete", json={"text": "又点了一次"})
    assert again.status_code == 409 and "不在进行中" in again.json()["message"]
    await login_existing(client, db_session, alice)
    refused = await client.post(f"{TASKS}/{code}/reopen", json={"text": "重来"})
    assert refused.status_code == 409 and "能重开" in refused.json()["message"]
    assert await _state(db_session, code) == before


async def test_reopening_work_in_progress_does_not_queue_it_twice(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, code = await _with_agent(client, db_session)
    assert (await client.post(f"{TASKS}/{code}/reopen", json={"text": "重来"})).status_code == 409
    assert [turn.status for turn in await _turns(db_session)] == ["queued"]
    assert (await _row(db_session, code)).claimed_at is not None


async def test_a_finished_task_is_not_completed_again(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await login_as(client, db_session, display_name="alice")
    done = await _make(client, **_to("human", alice))
    dropped = await _make(client, "订场地", **_to("human", alice))
    first = await client.post(f"{TASKS}/{done}/complete", json={"text": "名单已放好"})
    assert first.json()["data"]["status"] == "done"
    cancelled = await client.post(f"{TASKS}/{dropped}/cancel", json={"text": "不办了"})
    assert cancelled.status_code == 200, cancelled.text
    for code in (done, dropped):
        before = await _state(db_session, code)
        again = await client.post(f"{TASKS}/{code}/complete", json={"text": "又点了一次"})
        assert again.status_code == 409, code
        assert await _state(db_session, code) == before


async def test_automatic_records_are_completed_where_they_came_from(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """自动记下的求助挂在他名下，也不能在任务页点完成：原处还没答，两边会对不上。"""
    alice = await login_as(client, db_session, display_name="alice")
    db_session.add(
        WorkTask(
            title="求助：库存口径",
            status="in_progress",
            source="collaboration",
            origin_ref="bot_help:1",
            assignee_user_id=alice.id,
        )
    )
    await db_session.commit()
    code = await db_session.scalar(select(WorkTask.code))
    before = await _state(db_session, code)
    refused = await client.post(f"{TASKS}/{code}/complete", json={"text": "答过了"})
    assert refused.status_code == 409 and "原处" in refused.json()["message"]
    assert await _state(db_session, code) == before


# ---- 转派给谁 ----------------------------------------


@pytest.mark.parametrize("running", [False, True])
async def test_assigning_to_the_employee_already_on_it_does_not_stop_its_turn(
    client: httpx.AsyncClient, db_session: AsyncSession, running: bool
) -> None:
    bot, code = await _with_agent(client, db_session)
    if running:
        await db_session.execute(update(Task).values(status="running"))
        await db_session.execute(update(WorkTask).values(status="in_progress", waiting_on=None))
        await db_session.commit()
    before = await _state(db_session, code)
    refused = await client.post(f"{TASKS}/{code}/assign", json=_to("bot", bot))
    assert refused.status_code == 409 and bot.name in refused.json()["message"]
    (turn,) = await _turns(db_session)
    assert (turn.status, turn.cancel_requested_at) == ("running" if running else "queued", None)
    assert await _state(db_session, code) == before


async def test_assigning_to_the_person_who_already_has_it_keeps_the_same_card(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bob = await _member(db_session, "bob")
    await login_as(client, db_session, display_name="alice")
    code = await _make(client, **_to("human", bob))
    before = await _state(db_session, code)
    refused = await client.post(f"{TASKS}/{code}/assign", json=_to("human", bob))
    assert refused.status_code == 409 and "bob" in refused.json()["message"]
    # 问题没换编号：他手上那张卡还点得了。
    assert await _state(db_session, code) == before


@pytest.mark.parametrize("why", ["other platform", "disabled", "assistant", "not allowed"])
async def test_employees_that_cannot_take_tasks_are_refused(
    client: httpx.AsyncClient, db_session: AsyncSession, why: str
) -> None:
    """派给它的话永远开不了工：建的时候、转派的时候都当场说清楚。"""
    if why == "assistant":
        bot, _ = await seed_assistant(db_session)
    else:
        bot, _, _ = await seed_bot(db_session)
        bot.platform = "wecom" if why == "other platform" else "feishu"
        bot.enabled = why != "disabled"
        if why == "not allowed":
            other = await _member(db_session, "other")
            db_session.add(BotAllowedUser(bot_id=bot.id, user_id=other.id))
    bob = await _member(db_session, "bob")
    await login_as(client, db_session, display_name="alice")
    said = {
        "other platform": (422, "只有飞书 AI 员工"),
        "disabled": (422, "已停用"),
        "assistant": (422, "个人助理不接任务"),
        "not allowed": (403, "可用名单"),
    }[why]

    made = await client.post(TASKS, json={"title": "整理名单", **_to("bot", bot)})
    assert made.status_code == said[0] and said[1] in made.json()["message"]
    assert await db_session.scalar(select(func.count()).select_from(WorkTask)) == 0

    code = await _make(client, **_to("human", bob))
    before = await _state(db_session, code)
    moved = await client.post(f"{TASKS}/{code}/assign", json=_to("bot", bot))
    assert moved.status_code == said[0] and said[1] in moved.json()["message"]
    assert await _state(db_session, code) == before


async def test_handing_it_to_an_employee_needs_the_one_handing_it_on_to_be_allowed(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """转给 AI 员工后以转的人的身份做：看他自己在不在可用名单里，发起人在不算。"""
    bot = await _feishu_bot(db_session)
    bob = await _member(db_session, "bob")
    alice = await login_as(client, db_session, display_name="alice")
    db_session.add(BotAllowedUser(bot_id=bot.id, user_id=alice.id))
    await db_session.commit()
    code = await _make(client, **_to("human", bob))
    before = await _state(db_session, code)
    await login_existing(client, db_session, bob)
    refused = await client.post(f"{TASKS}/{code}/assign", json=_to("bot", bot))
    assert refused.status_code == 403 and "可用名单" in refused.json()["message"]
    assert await _state(db_session, code) == before
    await login_existing(client, db_session, alice)
    moved = await client.post(f"{TASKS}/{code}/assign", json=_to("bot", bot))
    assert moved.json()["data"]["assignee"]["name"] == bot.name


async def test_a_task_nobody_took_says_whose_hands_it_is_in(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """被派的人说不该他做：页面和列表上写明现在在提出人手上，不写「未指派」。"""
    bob = await _member(db_session, "bob")
    alice = await login_as(client, db_session, display_name="alice")
    code = await _make(client, **_to("human", bob))

    async def shown() -> list[Any]:
        listed = (await client.get(TASKS)).json()["data"]["items"]
        detail = (await client.get(f"{TASKS}/{code}")).json()["data"]
        return [detail["returned_to"], *(i["returned_to"] for i in listed)]

    assert await shown() == [None, None]
    await login_existing(client, db_session, bob)
    ask = (await client.get(f"{TASKS}/{code}")).json()["data"]["ask"]
    declined = await client.post(
        f"{TASKS}/{code}/answer",
        json={"ask_id": ask["id"], "option": "decline", "text": "不归我管"},
    )
    assert declined.json()["data"]["assignee"] is None
    back = {"type": "human", "id": str(alice.id), "name": "alice"}
    assert await shown() == [back, back]
    # 又有人接了就不再写退回给谁。
    await login_existing(client, db_session, alice)
    again = await client.post(f"{TASKS}/{code}/assign", json=_to("human", bob))
    assert again.status_code == 200, again.text
    assert await shown() == [None, None]


async def test_an_employee_waiting_on_a_person_still_has_the_task(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot = await _feishu_bot(db_session)
    alice = await login_as(client, db_session, display_name="alice")
    row = WorkTask(
        title="查上周退货率",
        status="waiting",
        assignee_bot_id=bot.id,
        requester_user_id=alice.id,
        waiting_on={"kind": "human", "user_id": str(alice.id), "human_text": "等确认"},
    )
    db_session.add(row)
    await db_session.commit()
    detail = (await client.get(f"{TASKS}/{row.code}")).json()["data"]
    assert detail["assignee"]["name"] == bot.name and detail["returned_to"] is None


# ---- 改验收、改优先级、取消关注 ----------------------------------------


@pytest.mark.parametrize("review", [True, False])
async def test_changing_whether_it_needs_a_review_decides_what_done_means(
    client: httpx.AsyncClient, db_session: AsyncSession, review: bool
) -> None:
    bob = await _member(db_session, "bob")
    alice = await login_as(client, db_session, display_name="alice")
    code = await _make(client, review_required=not review, **_to("human", bob))
    changed = await client.patch(f"{TASKS}/{code}", json={"review_required": review})
    data = changed.json()["data"]
    assert data["review_required"] is review
    assert data["events"][-1]["human_text"] == "alice改了是否验收"

    await _attach_session(client, db_session, bob)
    done = await client.post(f"{TASKS}/{code}/complete", json={"text": "名单已放好"})
    data = done.json()["data"]
    assert data["status"] == ("review" if review else "done")
    if review:
        assert data["ask"]["to"]["id"] == str(alice.id)


async def test_a_priority_that_does_not_exist_is_refused(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, display_name="alice")
    made = await client.post(TASKS, json={"title": "整理名单", "priority": "asap"})
    assert made.status_code == 422 and "normal、high、urgent" in made.json()["message"]
    assert await db_session.scalar(select(func.count()).select_from(WorkTask)) == 0

    code = await _make(client, priority="high")
    before = await _state(db_session, code)
    changed = await client.patch(f"{TASKS}/{code}", json={"priority": "asap"})
    assert changed.status_code == 422 and "normal、high、urgent" in changed.json()["message"]
    assert await _state(db_session, code) == before
    raised = await client.patch(f"{TASKS}/{code}", json={"priority": "urgent"})
    assert raised.json()["data"]["events"][-1]["human_text"] == "alice改了优先级"
    assert (await _row(db_session, code)).priority == "urgent"


async def test_unwatching_takes_away_only_my_own_watch_on_that_task(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await login_as(client, db_session, display_name="alice")
    code, other = await _make(client), await _make(client, "订场地")
    carol = await _member(db_session, "carol")

    async def watch(code: str, on: bool) -> dict[str, Any]:
        changed = await client.post(f"{TASKS}/{code}/watch", json={"on": on})
        return changed.json()["data"]

    async def watching(user: User) -> set[str]:
        await login_existing(client, db_session, user)
        listed = (await client.get(TASKS, params={"view": "watching"})).json()["data"]
        return {i["code"] for i in listed["items"]}

    await watch(code, True)
    await login_existing(client, db_session, carol)
    await watch(code, True)
    await watch(other, True)
    seen = await watch(code, False)
    assert seen["watching"] is False
    assert [w["name"] for w in seen["watchers"]] == ["alice"]
    assert await watching(carol) == {other}
    assert await watching(alice) == {code}
