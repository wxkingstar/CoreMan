"""建任务群的把关与兜底：名单里拉不进的人先打回，飞书的次要接口出错不拖累建群。"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import delete, select

from coreman.core.db.models import (
    BotAllowedUser,
    InteractionState,
    OutboxItem,
    Task,
    User,
    UserIdentity,
    WorkTask,
)
from coreman.core.platforms.feishu import FeishuError
from coreman.core.work_tasks import group_create, tools
from tests.integration.test_work_task_group_create import (
    FakeFeishu,
    _args,
    _click,
    _person,
    _setup,
)

SCOPES = "/open-apis/application/v6/applications/me"
CHATS = "/open-apis/im/v1/chats"
GROUP = f"{CHATS}/oc_task_group"


class PartlyDown(FakeFeishu):
    """指定的几个接口报错，别的照常；`no_chat_id` 时建群返回里没有群号。"""

    def __init__(self, *down: str, no_chat_id: bool = False) -> None:
        super().__init__()
        self.down = down
        self.no_chat_id = no_chat_id

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = await super().call(method, path, **kwargs)
        if path in self.down:
            raise FeishuError(99991672, "Access denied")
        if path == CHATS and self.no_chat_id:
            return {"code": 0, "data": {}}
        return body

    @property
    def paths(self) -> list[str]:
        return [c["path"] for c in self.calls]


async def _offer(db_session, lead, alice, turn, args, cipher=None) -> dict[str, Any]:
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    result = await tools.invoke(db_session, cap, lead, "create_task_group", args, cipher=cipher)
    await db_session.commit()
    return result


async def _confirm(db_session, lead, cipher, turn, *, bots, people) -> tuple[str, str]:
    """提需求的人点「建群并开工」：返回处理结果和卡上最后写的内容。"""
    state = await db_session.scalar(select(InteractionState))
    selected = {"bots": [str(b.id) for b in bots], "people": [str(p.id) for p in people]}
    result = await _click(
        db_session, lead, cipher, turn, state.id, user="alice", verb="confirm", selected=selected
    )
    updated = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    return result, json.dumps(updated.payload["card"], ensure_ascii=False)


async def _forget_feishu(db_session, user: User) -> None:
    await db_session.execute(delete(UserIdentity).where(UserIdentity.user_id == user.id))


async def _only_for(db_session, bot, user: User) -> None:
    """这位员工只给 `user` 用。"""
    db_session.add(BotAllowedUser(bot_id=bot.id, user_id=user.id))


# ---- 出卡前 --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("problem", "says"),
    [
        ("bot_disabled", "「员工e1」已停用"),
        ("bot_not_for_him", "「员工e1」的可用名单里"),
        ("person_inactive", "carol的账号没有启用；去掉这位"),
        ("person_without_feishu", "carol没有飞书身份，拉不进群；去掉这位"),
        ("owner_inactive", "技术负责人：bob的账号没有启用；换一位"),
        ("owner_without_feishu", "技术负责人bob没有飞书身份，拉不进群"),
        ("owner_not_an_id", "tech_owner 要用 find_assignees 返回的同事 id"),
        ("other_owner_without_feishu", "需求负责人carol没有飞书身份，拉不进群"),
    ],
)
async def test_someone_who_cannot_join_is_sent_back_before_the_card(db_session, problem, says):
    lead, _, alice, bob, staff, turn = await _setup(db_session)
    carol = await _person(db_session, "carol")
    args = _args(staff, [bob, carol])
    if problem == "bot_disabled":
        staff[1].enabled = False
    elif problem == "bot_not_for_him":
        await _only_for(db_session, staff[1], bob)
    elif problem == "person_inactive":
        carol.status = "disabled"
    elif problem == "person_without_feishu":
        await _forget_feishu(db_session, carol)
    elif problem == "owner_inactive":
        bob.status, args["people"] = "disabled", []
    elif problem == "owner_without_feishu":
        await _forget_feishu(db_session, bob)
        args["people"] = []
    elif problem == "other_owner_without_feishu":
        await _forget_feishu(db_session, carol)
        args["people"], args["other_requirement_owners"] = [], [str(carol.id)]
    else:
        args["tech_owner"] = "bob"
    await db_session.commit()

    result = await _offer(db_session, lead, alice, turn, args)
    # 不停下这一轮：调度员换掉这位就能重出一张。
    assert result["error"] and result["stop"] is False
    assert says in result["message"]
    assert await db_session.scalar(select(InteractionState.id)) is None
    assert await db_session.scalar(select(OutboxItem.id)) is None


async def test_the_person_asking_must_be_able_to_own_the_group(db_session):
    lead, _, alice, bob, staff, turn = await _setup(db_session)
    # 他用不了这位调度员。
    await _only_for(db_session, lead, bob)
    await db_session.commit()
    result = await _offer(db_session, lead, alice, turn, _args(staff, [bob]))
    assert (result["error"], result["stop"]) == ("not_usable", True)

    await db_session.execute(delete(BotAllowedUser))
    # 飞书里认不出他：他要当群主，建不了。
    await _forget_feishu(db_session, alice)
    await db_session.commit()
    result = await _offer(db_session, lead, alice, turn, _args(staff, [bob]))
    assert (result["error"], result["stop"]) == ("no_feishu", True)
    assert await db_session.scalar(select(InteractionState.id)) is None


async def test_a_failing_scope_lookup_does_not_block_the_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    fake = PartlyDown(SCOPES)
    monkeypatch.setattr(group_create, "make_client", fake)
    result = await _offer(db_session, lead, alice, turn, _args(staff, [bob]), cipher)
    assert fake.paths == [SCOPES]
    assert result["status"] == "pending_confirmation"
    assert await db_session.scalar(select(OutboxItem.id).where(OutboxItem.kind == "send"))


async def test_a_dispatcher_without_a_feishu_app_is_told_before_the_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    fake = FakeFeishu()
    monkeypatch.setattr(group_create, "make_client", fake)
    lead.credentials_enc = ""
    await db_session.commit()
    result = await _offer(db_session, lead, alice, turn, _args(staff, [bob]), cipher)
    assert result["stop"] is True and "飞书应用凭证" in result["message"]
    assert fake.calls == []
    assert await db_session.scalar(select(InteractionState.id)) is None


# ---- 出卡之后、点确认之前变了 --------------------------------------------------------------


@pytest.mark.parametrize(
    ("problem", "says"),
    [
        ("bot_disabled", "「员工e1」已停用"),
        ("bot_not_for_him", "「员工e1」的可用名单里"),
        ("bot_without_app", "「员工e1」没有配好飞书应用，去掉它再试"),
        ("person_without_feishu", "carol没有飞书身份，去掉这位再试"),
    ],
)
async def test_a_member_who_dropped_out_after_the_card_stops_the_group(
    db_session, monkeypatch: pytest.MonkeyPatch, problem, says
):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    carol = await _person(db_session, "carol")
    await db_session.commit()
    fake = FakeFeishu()
    monkeypatch.setattr(group_create, "make_client", fake)
    result = await _offer(db_session, lead, alice, turn, _args(staff, [bob, carol]))
    assert result["status"] == "pending_confirmation"

    if problem == "bot_disabled":
        staff[1].enabled = False
    elif problem == "bot_not_for_him":
        await _only_for(db_session, staff[1], bob)
    elif problem == "bot_without_app":
        staff[1].credentials_enc = ""
    else:
        await _forget_feishu(db_session, carol)
    await db_session.commit()
    outcome, shown = await _confirm(db_session, lead, cipher, turn, bots=staff, people=[bob, carol])
    assert outcome == "work_task_group_failed" and says in shown
    # 没建群，也没留下一件没有群的任务。
    assert fake.calls == []
    assert await db_session.scalar(select(WorkTask.id)) is None


# ---- 建群时飞书出错 ------------------------------------------------------------------------


@pytest.mark.parametrize("down", [("chat_tabs",), ("menu_tree",), ("chat_tabs", "menu_tree")])
async def test_a_group_without_its_tab_or_menu_still_gets_going(
    db_session, monkeypatch: pytest.MonkeyPatch, down
):
    """群已经建出来了：标签页、菜单挂不上，任务照建、照开工，不留一个没人管的空群。"""
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    fake = PartlyDown(*(f"{GROUP}/{name}" for name in down))
    monkeypatch.setattr(group_create, "make_client", fake)
    await _offer(db_session, lead, alice, turn, _args(staff, [bob]))
    outcome, shown = await _confirm(db_session, lead, cipher, turn, bots=staff, people=[bob])
    assert outcome == "work_task_group_created" and "我在群里牵头开工" in shown
    row = await db_session.scalar(select(WorkTask))
    assert row.chat_id == "oc_task_group" and row.claimed_at is not None
    assert await db_session.scalar(select(Task.id).where(Task.session_key == f"work:{row.code}"))
    # 一个挂不上，另一个照挂。
    assert {f"{GROUP}/chat_tabs", f"{GROUP}/menu_tree"} <= set(fake.paths)


async def test_no_group_id_from_feishu_means_no_task(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    fake = PartlyDown(no_chat_id=True)
    monkeypatch.setattr(group_create, "make_client", fake)
    await _offer(db_session, lead, alice, turn, _args(staff, [bob]))
    outcome, shown = await _confirm(db_session, lead, cipher, turn, bots=staff, people=[bob])
    assert outcome == "work_task_group_unsettled" and "飞书没有返回群号" in shown
    assert await db_session.scalar(select(WorkTask.id)) is None
    # 不拿空群号接着拉人、挂标签页。
    assert fake.paths == [CHATS]


async def test_a_dispatcher_whose_app_was_removed_cannot_open_the_group(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    fake = FakeFeishu()
    monkeypatch.setattr(group_create, "make_client", fake)
    await _offer(db_session, lead, alice, turn, _args(staff, [bob]))
    lead.credentials_enc = ""
    await db_session.commit()
    outcome, shown = await _confirm(db_session, lead, cipher, turn, bots=staff, people=[bob])
    assert outcome == "work_task_group_failed" and "飞书应用凭证" in shown
    assert fake.calls == []
    assert await db_session.scalar(select(WorkTask.id)) is None
