"""仓库放行登记：合并卡、发布卡问谁由平台按仓库定，名单里任何一位点同意都算数。"""

from __future__ import annotations

import pytest

from coreman.core.db.models import RepoGate
from coreman.core.systems_catalog import mcp_client
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import gate, service, ship
from coreman.core.work_tasks.service import WorkTaskError
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_ship import (
    ISSUANCE,
    MERGE_CARD,
    _ask,
    _click,
    _factory,
    _setup,
)

REPO = "o/r"


async def _gated(db_session, monkeypatch, kind: str, names: list[str]):
    """alice 是需求负责人，bob 是技术负责人；carol 是只在放行名单里的人。"""
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    people = {"alice": alice, "bob": bob, "carol": await _person(db_session, "carol")}
    db_session.add(RepoGate(repo=REPO, kind=kind, approvers=[people[n].id for n in names]))
    await db_session.commit()
    return lead, turn, row, gateway, people


def test_repo_names_are_normalized():
    assert gate.normalize("Example-Org/Web-App") == "example-org/web-app"
    assert gate.normalize("https://github.com/Example-Org/Web-App.git") == "example-org/web-app"
    assert gate.normalize("https://github.com/o/r/pull/7") == "o/r"
    assert gate.normalize("not a repo") == ""


def test_the_reminder_goes_to_the_next_person_on_the_list():
    ask = {"to_user_id": "b", "gate": {"approvers": ["a", "b", "c"]}}
    assert gate.next_approver(ask) == "c"
    assert gate.next_approver({"to_user_id": "c", "gate": {"approvers": ["a", "b", "c"]}}) == "a"
    # 只有一位，或不是按登记问的卡：照旧提醒被问的人。
    assert gate.next_approver({"to_user_id": "a", "gate": {"approvers": ["a"]}}) is None
    assert gate.next_approver({"to_user_id": "a"}) is None


async def test_external_repo_asks_the_tech_owner_and_anyone_listed_can_approve(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, turn, row, gateway, people = await _gated(
        db_session, monkeypatch, "external", ["carol", "bob"]
    )
    # 调度员填了 alice：仓库登记了放行人，平台按登记问技术负责人 bob。
    question = await _ask(db_session, row, lead, turn, people["alice"], MERGE_CARD)
    assert question.ask["to_user_id"] == str(people["bob"].id)
    assert question.ask["gate"]["repo"] == REPO
    assert question.ask["gate"]["approvers"] == [str(people["carol"].id), str(people["bob"].id)]

    # 需求负责人不在名单里：是管理员也不能代点。
    people["alice"].role = "platform_admin"
    with pytest.raises(WorkTaskError) as refused:
        await service.answer(
            db_session, question, people["alice"], ask_id=question.ask["id"], option="merge_ok"
        )
    assert refused.value.status == 403

    # 名单里另一位 carol 点同意：算她自己的份，平台以她的身份合并。
    await _click(db_session, question, people["carol"], "merge_ok")
    assert question.assignee_user_id == people["carol"].id
    assert row.delivery["history"][-1]["approver_id"] == str(people["carol"].id)
    assert await ship.tick(_factory(db_session), utcnow(), ISSUANCE, base_url=BASE) == 1
    assert gateway.subjects == ["carol"]


async def test_tech_owner_outside_the_list_cannot_approve(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, turn, row, gateway, people = await _gated(db_session, monkeypatch, "external", ["carol"])
    question = await _ask(db_session, row, lead, turn, people["bob"], MERGE_CARD)
    assert question.ask["to_user_id"] == str(people["carol"].id)
    with pytest.raises(WorkTaskError) as refused:
        await service.answer(
            db_session, question, people["bob"], ask_id=question.ask["id"], option="merge_ok"
        )
    assert refused.value.status == 403


async def test_internal_repo_asks_the_requirement_owner(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, turn, row, gateway, people = await _gated(
        db_session, monkeypatch, "internal", ["carol", "alice"]
    )
    question = await _ask(db_session, row, lead, turn, people["bob"], MERGE_CARD)
    assert question.ask["to_user_id"] == str(people["alice"].id)


async def test_internal_repo_asks_the_first_listed_when_the_driver_is_not_listed(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, turn, row, gateway, people = await _gated(
        db_session, monkeypatch, "internal", ["carol", "bob"]
    )
    question = await _ask(db_session, row, lead, turn, people["alice"], MERGE_CARD)
    assert question.ask["to_user_id"] == str(people["carol"].id)


async def test_release_card_follows_the_gate_too(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, turn, row, gateway, people = await _gated(db_session, monkeypatch, "external", ["carol"])
    question = await _ask(
        db_session,
        row,
        lead,
        turn,
        people["alice"],
        {"release_repo": "https://github.com/O/R", "release_env": "prod"},
    )
    assert question.ask["to_user_id"] == str(people["carol"].id)
    await _click(db_session, question, people["carol"], "release_ok")
    assert row.delivery["history"][-1]["approver_id"] == str(people["carol"].id)


async def test_gate_with_nobody_active_falls_back_to_the_person_named(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, turn, row, gateway, people = await _gated(db_session, monkeypatch, "external", ["carol"])
    people["carol"].status = "disabled"
    await db_session.commit()
    question = await _ask(db_session, row, lead, turn, people["bob"], MERGE_CARD)
    assert question.ask["to_user_id"] == str(people["bob"].id)
    assert "gate" not in question.ask
