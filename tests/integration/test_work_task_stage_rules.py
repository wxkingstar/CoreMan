"""谁说了算、说过没有：拍板人要真的答过，合并、上线要有人批准过才能记，记批准发布要认对环境，
关掉整件事时平台刚做完的不改成取消。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import func, select, text

from coreman.core.db.models import RepoGate, WorkTask, WorkTaskEvent
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import mcp_client
from coreman.core.work_tasks import delivery, ship
from tests.integration.test_work_task_acceptance import Dev, dev  # noqa: F401  dev 是夹具
from tests.integration.test_work_task_delivery import PR, SUBMIT, _accept, _merge_card
from tests.integration.test_work_task_group_create import _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _use
from tests.integration.test_work_task_people import MERGING, _ask
from tests.integration.test_work_task_ship import MERGE_CARD, RELEASE_CARD, _click
from tests.integration.test_work_task_ship import _ask as _card
from tests.integration.test_work_task_ship import _setup as _shipped
from tests.integration.test_work_task_ship_cards_only import REPO, _merged, _record
from tests.integration.test_work_task_ship_github import PROD, SAND
from tests.integration.test_work_task_waits import _call, _child, _lead

RUN = {"url": "https://ci.example.com/run/1", "version": "1.2.3"}


# ---- 拍板人要真的答过 --------------------------------------------------------------------


async def _asks_carol(dev: Dev) -> tuple[Any, WorkTask, dict[str, Any]]:  # noqa: F811
    """问一件只有 carol 能答的；她不是这件事的负责人、代表人。返回她、那张卡、以她的身份派的活。"""
    carol = await _person(dev.db, "carol")
    asked = await dev.use(
        "ask_human",
        {
            "question": "按新口径改吗？",
            "options": ["改", "不改"],
            "context": "口径有两种",
            "must": "only_he",
            "to_user_id": str(carol.id),
        },
    )
    question = await dev.db.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    task = {
        "title": "按新口径改",
        "brief": "改完给出链接",
        "assignee": {"type": "bot", "id": str(dev.staff[0].id)},
        "on_behalf_of": str(carol.id),
    }
    return carol, question, task


async def _not_as_her(dev: Dev, task: dict[str, Any]) -> None:  # noqa: F811
    refused = await dev.use("create_task", task)
    assert refused.get("error") == "invalid_arguments" and "回答了的同事" in refused["message"]
    handed_out = select(func.count()).where(WorkTask.assignee_bot_id == dev.staff[0].id)
    assert await dev.db.scalar(handed_out) == 0


async def test_work_is_done_as_someone_only_after_she_answered(dev: Dev):  # noqa: F811
    """问了还没答的、答过但已停用的，都不能拿她的身份派活。"""
    carol, question, task = await _asks_carol(dev)
    await _not_as_her(dev, task)

    await _click(dev.db, question, carol, question.ask["options"][0]["key"])
    carol.status = "disabled"
    await dev.db.commit()
    await _not_as_her(dev, task)

    carol.status = "active"
    await dev.db.commit()
    made = await dev.use("create_task", task)
    child = await dev.db.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert child.principal_user_id == carol.id != dev.row.principal_user_id


async def test_a_question_taken_back_before_she_answered_does_not_count(dev: Dev):  # noqa: F811
    _, question, task = await _asks_carol(dev)
    assert (await dev.use("cancel_task", {"code": question.code, "reason": "不用问了"}))["ok"]
    await _not_as_her(dev, task)


async def test_an_acceptance_card_nobody_answered_is_not_an_acceptance(dev: Dev):  # noqa: F811
    question = await dev.ask()
    stage = {"stage": "accepted", "approver_id": str(dev.alice.id), "note": "她说可以了"}
    refused = await dev.use("record_stage", stage)
    assert refused.get("error") == "invalid_arguments" and "回答了的同事" in refused["message"]
    assert dev.accepted() == []

    await dev.click(question, dev.alice)
    assert (await dev.use("record_stage", stage))["ok"]
    assert [entry["approver"] for entry in dev.accepted()] == ["alice", "alice"]


# ---- 没人批准不能记合并、上线 ------------------------------------------------------------


async def test_merged_and_released_need_someone_who_approved(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, _, alice, bob, _, turn, _, row = await _group(db_session, monkeypatch)

    async def record(stage: str, **args: Any) -> dict[str, Any]:
        return await _use(db_session, row, lead, turn, "record_stage", {"stage": stage, **args})

    assert (await record("pr_open", url=PR))["ok"]
    await _accept(db_session, row, lead, turn, alice)
    refused = await record("merged", url=PR)
    assert refused.get("error") == "invalid_arguments" and "先有人批准合并" in refused["message"]
    assert row.delivery["stage"] == "accepted"

    await _merge_card(db_session, row, lead, turn, bob)
    assert (await record("merge_approved", approver_id=str(bob.id)))["ok"]
    assert (await record("merged", url=PR))["ok"]
    refused = await record("released", **RUN)
    assert refused.get("error") == "invalid_arguments" and "先有人批准发布" in refused["message"]
    assert row.delivery["stage"] == "merged" and "version" not in row.delivery
    # 还没上线：整件事也交付不了。
    assert not delivery.released(row)
    assert (await _use(db_session, row, lead, turn, "submit_result", SUBMIT))["error"]


@pytest.fixture
async def approved(db_session, monkeypatch: pytest.MonkeyPatch):
    """bob 在卡上点过同意、平台没配去合并发布：点了只是同意，批准这一步由员工来记。"""
    lead, bob, _, turn, row, _ = await _shipped(
        db_session, monkeypatch, mcp_client.ToolResult(True, "ok")
    )
    monkeypatch.setattr(ship, "config", lambda: ship.Config())
    at = (db_session, row, lead, turn)

    async def agree(card: dict[str, Any], option: str) -> None:
        await _click(db_session, await _card(db_session, row, lead, turn, bob, card), bob, option)

    return at, bob, agree


async def test_the_yes_of_someone_who_left_does_not_approve_the_merge(db_session, approved):
    at, bob, agree = approved
    await agree(MERGE_CARD, "merge_ok")
    bob.status = "disabled"
    await db_session.commit()
    refused = await _record(at, "merge_approved", approver_id=str(bob.id))
    assert (
        refused.get("error") and "已停用" in refused["message"] and "合并卡" in refused["message"]
    )
    assert "merge_approved_by" not in at[1].delivery

    bob.status = "active"
    await db_session.commit()
    assert (await _record(at, "merge_approved", approver_id=str(bob.id)))["ok"]


async def test_the_yes_of_someone_who_left_does_not_approve_the_release(
    db_session, approved, monkeypatch: pytest.MonkeyPatch
):
    at, bob, agree = approved
    await _merged(at, monkeypatch)
    await agree(RELEASE_CARD, "release_ok")
    bob.status = "disabled"
    await db_session.commit()
    given = {"url": REPO, "release_env": "production"}
    refused = await _record(at, "release_approved", **given)
    assert refused.get("error") and "没有查到" in refused["message"]
    assert "用 ask_human 带 release_repo、release_env 发发布卡" in refused["message"]
    assert "release_approved_by" not in at[1].delivery

    bob.status = "active"
    await db_session.commit()
    assert (await _record(at, "release_approved", **given))["ok"]


# ---- 记批准发布说的是哪个环境 ------------------------------------------------------------


async def test_only_the_last_registered_environment_is_recorded_as_released(
    db_session, approved, monkeypatch: pytest.MonkeyPatch
):
    """登记了发布步骤的仓库：前面环境的同意不当成同意发正式，没写环境的按最后一个算。"""
    at, bob, agree = approved
    _, row, _, _ = at
    await _merged(at, monkeypatch)
    await agree(RELEASE_CARD | {"release_env": "sand"}, "release_ok")
    db_session.add(RepoGate(repo="o/r", kind="external", approvers=[bob.id], releases=[SAND, PROD]))
    await db_session.commit()

    early = await _record(at, "release_approved", url=REPO, release_env="sand")
    assert early.get("error") and "发到 prod 才记批准发布" in early["message"]
    unasked = await _record(at, "release_approved", url=REPO)
    assert unasked.get("error") and "没有查到o/r 发到 prod的同意" in unasked["message"]
    assert row.delivery["stage"] == "merged"

    await agree(RELEASE_CARD | {"release_env": "prod"}, "release_ok")
    assert (await _record(at, "release_approved", url=REPO))["ok"]
    assert row.delivery["history"][-1]["env"] == "prod"


async def test_environments_that_look_official_must_be_named(
    db_session, approved, monkeypatch: pytest.MonkeyPatch
):
    """没登记发布步骤、问过两个正式环境的：不替员工猜，写明了才记。"""
    at, bob, agree = approved
    await _merged(at, monkeypatch)
    for env in ("prod-us", "prod-eu"):
        await agree(RELEASE_CARD | {"release_env": env}, "release_ok")
    vague = await _record(at, "release_approved", url=REPO)
    assert vague.get("error") and "release_env 写明是哪个环境" in vague["message"]
    assert "prod-us" in vague["message"] and "prod-eu" in vague["message"]
    assert (await _record(at, "release_approved", url=REPO, release_env="prod-us"))["ok"]
    assert at[1].delivery["history"][-1]["env"] == "prod-us"


# ---- 关掉整件事的同时平台刚好做完 --------------------------------------------------------


async def test_a_merge_finishing_while_the_goal_is_closed_stays_done(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch
):
    """平台正在收尾（锁着那张合并卡）时有人让关掉整件事：等它收完再看，做完了的不改成取消。"""
    s = await _lead(db_session, monkeypatch)
    question, other = await _ask(s, s.bob), await _child(s)
    question.status, question.ask = "waiting", None
    question.waiting_on = {**MERGING, "state": "queued"}
    s.turn.payload = {k: v for k, v in s.turn.payload.items() if k != "work_task_id"}
    s.turn.user_id = s.alice.id
    await s.db.commit()
    question_id = question.id
    factory = make_session_factory(db_engine)

    async def someone_waits_on_a_lock() -> None:
        async with factory() as probe:
            while not await probe.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            ):
                await probe.rollback()
                await asyncio.sleep(0.01)

    async with factory() as platform:
        done = await platform.get(WorkTask, question_id, with_for_update=True)
        done.status, done.waiting_on, done.summary = "done", None, "同意；PR 已合并"
        await platform.flush()
        closing = asyncio.create_task(
            _call(s, "close_task", user_id=str(s.alice.id), quote="这件事不做了", reason="需求撤了")
        )
        await asyncio.wait_for(someone_waits_on_a_lock(), 10)
        assert not closing.done()
        await platform.commit()
    assert (await asyncio.wait_for(closing, 10))["ok"]
    await s.db.commit()

    for row in (s.row, question, other):
        await s.db.refresh(row)
    assert (s.row.status, other.status) == ("cancelled", "cancelled")
    assert (question.status, question.summary) == ("done", "同意；PR 已合并")
    cancelled = await s.db.scalar(
        select(func.count()).where(
            WorkTaskEvent.work_task_id == question_id, WorkTaskEvent.kind == "cancelled"
        )
    )
    assert cancelled == 0
    note = await s.db.scalar(
        select(WorkTaskEvent.agent_detail).where(
            WorkTaskEvent.work_task_id == s.row.id, WorkTaskEvent.kind == "cascade"
        )
    )
    assert note["closed"] == [other.code]
