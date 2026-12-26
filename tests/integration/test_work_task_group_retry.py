"""点「建群」后飞书没答复、或群建好了任务没存上：再点一次接着做，最后只有一个群和一件任务。"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text

from coreman.core.db.models import InteractionState, OutboxItem, WorkTask
from coreman.core.platforms.feishu import FeishuError
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import chat_create, flow, group_create, tools
from tests.integration.test_work_task_group_create import (
    FakeFeishu,
    _args,
    _click,
    _setup,
    _single,
)

CHATS = "/open-apis/im/v1/chats"


class Feishu(FakeFeishu):
    """按去重号加群主只建一个群；`errors` 里的错误在群已经建好之后才抛出（答复丢了）。"""

    def __init__(self, *errors: FeishuError) -> None:
        super().__init__()
        self.errors = list(errors)
        self.groups: dict[tuple[str, str], tuple[str, str]] = {}

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        answer = await super().call(method, path, **kwargs)
        if path != CHATS:
            return answer
        key = (kwargs["params"]["uuid"], kwargs["json"]["owner_id"])
        chat_id, _ = self.groups.setdefault(
            key, (f"oc_group_{len(self.groups) + 1}", kwargs["json"]["name"])
        )
        if self.errors:
            raise self.errors.pop(0)
        return {"code": 0, "data": {"chat_id": chat_id}}

    def creates(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["path"] == CHATS]

    def members(self) -> list[str]:
        return [
            i for c in self.calls if c["path"].endswith("/members") for i in c["json"]["id_list"]
        ]


async def _propose(db_session, monkeypatch: pytest.MonkeyPatch, fake: Feishu, *, single=False):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    monkeypatch.setattr(group_create, "make_client", fake)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    if single:
        args = _single(staff[0], tech_owner=str(bob.id), goal_kind="development")
        made = await tools.invoke(db_session, cap, lead, "create_task", args)
    else:
        made = await tools.invoke(db_session, cap, lead, "create_task_group", _args(staff, [bob]))
    assert made["status"] == "pending_confirmation", made
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))

    async def click(verb: str = "confirm", *, selected: Any = None, suffix: str = "") -> str:
        return await _click(
            db_session,
            lead,
            cipher,
            turn,
            state.id,
            user="alice",
            verb=verb,
            selected=selected if selected is not None else {},
            suffix=suffix,
        )

    return state, staff, click


async def _shown(db_session) -> dict[str, Any]:
    """用户现在看到的卡：最近一次更新。"""
    item = await db_session.scalar(
        select(OutboxItem)
        .where(OutboxItem.kind == "card_update")
        .order_by(OutboxItem.id.desc())
        .limit(1)
    )
    return item.payload["card"]


def _flat(card: dict[str, Any]) -> str:
    return json.dumps(card, ensure_ascii=False)


async def _only_task(db_session) -> WorkTask:
    assert await db_session.scalar(select(func.count()).select_from(WorkTask)) == 1
    return await db_session.scalar(select(WorkTask))


@pytest.mark.parametrize("code", [-1, 502, 232068])
async def test_clicking_again_after_a_lost_answer_keeps_one_group_and_one_task(
    db_session, monkeypatch: pytest.MonkeyPatch, code: int
):
    fake = Feishu(FeishuError(code))
    state, staff, click = await _propose(db_session, monkeypatch, fake)
    selected = {"bots": [str(staff[0].id)], "people": []}

    await click(selected=selected)
    assert await db_session.scalar(select(WorkTask.id)) is None
    # 卡片没作废：写明群可能已经建好，还能再点，上次去掉的人没有又勾上。
    card = await _shown(db_session)
    assert "群可能已经建好" in _flat(card)
    form = next(e for e in card["body"]["elements"] if e["tag"] == "form")
    assert form["elements"][1]["selected_values"] == [str(staff[0].id)]
    button = form["elements"][-1]
    assert button["behaviors"][0]["value"]["level"] == f"confirm:{state.id}"
    # 飞书的去重只管 10 小时：过了就不能再点。
    await db_session.refresh(state)
    assert state.status == "open"
    assert state.expires_at < utcnow() + timedelta(hours=10)

    assert await click(selected=selected) == "work_task_group_created"
    row = await _only_task(db_session)
    first, second = fake.creates()
    assert first["params"]["uuid"] == second["params"]["uuid"] == str(state.id)
    ((chat_id, name),) = fake.groups.values()
    # 群是第一次建的，群名里的编号就是最后这件任务的编号。
    assert row.chat_id == chat_id and f"{row.code} " in name
    assert row.claimed_at is not None
    assert fake.members() == ["ou_bob", "cli_e0"]
    assert f"openChatId={chat_id}" in _flat(await _shown(db_session))


async def test_a_save_error_after_the_group_is_made_reuses_that_group(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    fake = Feishu()
    _, staff, click = await _propose(db_session, monkeypatch, fake)
    selected = {"bots": [str(b.id) for b in staff], "people": []}
    settle = flow.settle

    async def broken(session, *args: Any, **kwargs: Any) -> None:
        await session.execute(text("select 1/0"))

    monkeypatch.setattr(flow, "settle", broken)
    await click(selected=selected)
    assert await db_session.scalar(select(WorkTask.id)) is None
    assert "群已经建好，但任务没存上" in _flat(await _shown(db_session))

    monkeypatch.setattr(flow, "settle", settle)
    assert await click(selected=selected) == "work_task_group_created"
    row = await _only_task(db_session)
    ((chat_id, name),) = fake.groups.values()
    assert len(fake.creates()) == 1
    assert row.chat_id == chat_id and f"{row.code} " in name
    # 任务页标签只挂一次，指的就是这件任务。
    (tab,) = [c for c in fake.calls if c["path"].endswith("/chat_tabs")]
    assert tab["json"]["chat_tabs"][0]["tab_content"]["url"].endswith(f"/work-tasks/{row.code}")


async def test_the_card_that_offers_a_group_continues_too(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    fake = Feishu(FeishuError(-1), FeishuError(-1))
    _, staff, click = await _propose(db_session, monkeypatch, fake, single=True)
    group = chat_create.GROUP_SUFFIX
    await click(suffix=group)
    # 等答复时又点了旧卡上的两个按钮：「不建群」不另开一件，「建群开工」照原名单接着做。
    assert await click() == "ignored"
    await click(suffix=group)
    card = await _shown(db_session)
    form = next(e for e in card["body"]["elements"] if e["tag"] == "form")
    level = form["elements"][-1]["behaviors"][0]["value"]["level"]
    assert level.endswith(group)
    assert form["elements"][1]["selected_values"] == [str(staff[0].id)]

    done = await click(selected={"bots": [str(staff[0].id)]}, suffix=group)
    assert done == "work_task_group_created"
    row = await _only_task(db_session)
    assert [g[0] for g in fake.groups.values()] == [row.chat_id]
    assert fake.members() == ["ou_bob", "cli_e0"]


@pytest.mark.parametrize("ending", ["cancel", "expired", "refused"])
async def test_giving_up_after_a_lost_answer_names_the_group_left_behind(
    db_session, monkeypatch: pytest.MonkeyPatch, ending: str
):
    fake = Feishu(FeishuError(-1))
    state, _, click = await _propose(db_session, monkeypatch, fake)
    await click()
    ((_, name),) = fake.groups.values()
    if ending == "expired":
        await db_session.refresh(state)
        state.expires_at = utcnow() - timedelta(seconds=1)
        await db_session.commit()
    elif ending == "refused":
        fake.errors = [FeishuError(232024)]
    await click("cancel" if ending == "cancel" else "confirm")
    said = _flat(await _shown(db_session))
    code = name.split("｜")[1].split(" ")[0]
    assert f"可能有一个名字带 {code} 的群" in said and "解散" in said
    assert await db_session.scalar(select(WorkTask.id)) is None


@pytest.mark.parametrize("code", [232019, 99991400, 429])
async def test_a_rate_limited_card_can_be_clicked_again(
    db_session, monkeypatch: pytest.MonkeyPatch, code: int
):
    fake = Feishu(FeishuError(code))
    state, staff, click = await _propose(db_session, monkeypatch, fake)
    selected = {"bots": [str(staff[0].id)], "people": []}
    expires_at = state.expires_at

    assert await click(selected=selected) == "work_task_group_limited"
    assert await db_session.scalar(select(WorkTask.id)) is None
    card = await _shown(db_session)
    assert "飞书限流" in _flat(card) and "再点一次" in _flat(card)
    form = next(e for e in card["body"]["elements"] if e["tag"] == "form")
    assert form["elements"][1]["selected_values"] == [str(staff[0].id)]
    await db_session.refresh(state)
    assert state.status == "open" and state.expires_at == expires_at
    # 这次没有建群：取消时不说可能留下了群。
    assert group_create.leftover(state.state) == ""

    assert await click(selected=selected) == "work_task_group_created"
    row = await _only_task(db_session)
    assert [g[0] for g in fake.groups.values()] == [row.chat_id]


async def test_a_rate_limit_after_a_lost_answer_keeps_the_task_number(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    fake = Feishu(FeishuError(-1), FeishuError(232019))
    state, _, click = await _propose(db_session, monkeypatch, fake)
    await click()
    await db_session.refresh(state)
    tried, expires_at = state.state["tried"], state.expires_at
    assert await click() == "work_task_group_limited"
    await db_session.refresh(state)
    assert state.state["tried"] == tried and state.expires_at == expires_at

    assert await click() == "work_task_group_created"
    row = await _only_task(db_session)
    ((chat_id, name),) = fake.groups.values()
    assert row.chat_id == chat_id and row.code == tried["code"] and f"{row.code} " in name
