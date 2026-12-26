"""调度员私聊里一键建任务群：出方案、卡上改名单、确认后建任务和飞书群，由调度员在群里牵头开工。"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.bus import tasks
from coreman.core.db.models import (
    Bot,
    InboundEvent,
    InteractionState,
    OutboxItem,
    Task,
    User,
    UserIdentity,
    WorkTask,
)
from coreman.core.platforms.feishu import FeishuError
from coreman.core.work_tasks import agent_tools, chat_create, gate, group_create, tools
from coreman.runtime.worker import work_task_create_cards
from tests.integration.worker_helpers import seed_bot

BASE = "https://coreman.example.com"
CHAT = "oc_dm_alice"


class FakeFeishu:
    def __init__(
        self,
        fail: FeishuError | None = None,
        missed: dict[str, list[str]] | None = None,
        *,
        scopes: list[str] | None = None,
        add_fail: FeishuError | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail
        self.add_fail = add_fail
        # 应用身份已开通的权限（查权限时用）。
        self.scopes = (
            scopes if scopes is not None else ["im:chat:create", "im:chat.members:write_only"]
        )
        # 拉成员时飞书拒收的：字段 → id。
        self.missed = missed or {}

    def __call__(self, app_id: str, secret: str) -> FakeFeishu:
        self.app_id = app_id
        return self

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"method": method, "path": path, **kwargs})
        if path == "/open-apis/application/v6/applications/me":
            items = [{"scope": s, "token_types": ["tenant"]} for s in self.scopes]
            return {"code": 0, "data": {"app": {"scopes": items}}}
        if path == "/open-apis/application/v6/scopes":
            return {"code": 0, "data": {"scopes": []}}
        if self.fail is not None:
            raise self.fail
        if path.endswith("/members"):
            if self.add_fail is not None:
                raise self.add_fail
            ids = set(kwargs["json"]["id_list"])
            return {
                "code": 0,
                "data": {k: [i for i in v if i in ids] for k, v in self.missed.items()},
            }
        return {"code": 0, "data": {"chat_id": "oc_task_group"}}

    async def aclose(self) -> None:
        return None


async def _person(db_session, name: str) -> User:
    user = User(login_name=name, display_name=name, email=f"{name}@example.test")
    db_session.add(user)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=f"ou_{name}"))
    return user


def _creds(cipher, app_id: str) -> str:
    return cipher.encrypt(json.dumps({"app_id": app_id, "app_secret": "s"}), CREDENTIALS_AAD)


async def _employee(db_session, base: Bot, cipher, key: str) -> Bot:
    bot = Bot(
        bot_key=key,
        name=f"员工{key}",
        platform="feishu",
        relay_server_id=base.relay_server_id,
        created_by=base.created_by,
        model=base.model,
        working_dir=f"/data/skills/{key}",
        system_prompt="你是员工",
        merged_system_prompt="你是员工",
        credentials_enc=_creds(cipher, f"cli_{key}"),
    )
    db_session.add(bot)
    await db_session.flush()
    return bot


async def _setup(db_session, *, employees: int = 2):
    lead, _, cipher = await seed_bot(db_session)
    lead.platform, lead.group_role = "feishu", "dispatcher"
    lead.credentials_enc = _creds(cipher, "cli_lead")
    alice, bob = await _person(db_session, "alice"), await _person(db_session, "bob")
    staff = [await _employee(db_session, lead, cipher, f"e{i}") for i in range(employees)]
    message = InboundEvent(
        bot_id=lead.id,
        platform="feishu",
        platform_msg_id="om_ask",
        kind="message",
        chat_type="single",
        chat_id=CHAT,
        sender_platform_user_id="ou_alice",
        payload={},
        reply_context={"chat_id": CHAT, "message_id": "om_ask"},
    )
    db_session.add(message)
    await db_session.flush()
    turn = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=lead.id,
            kind="chat",
            user_id=alice.id,
            session_key=CHAT,
            inbound_event_id=message.id,
        ),
    )
    await db_session.commit()
    return lead, cipher, alice, bob, staff, turn


def _args(
    staff: list[Bot], people: list[User], *, need: str = "requester", tech: str | None = None
) -> dict[str, Any]:
    return {
        "goal_kind": "development",
        "requirement_owner": need,
        "tech_owner": tech or (str(people[0].id) if people else "requester"),
        "title": "上线退货新流程",
        "summary": "改退货页面和运营后台，周五前上线",
        "brief": (
            "目标：退货改成两步提交。需要前端改页面、后端改接口、运营确认文案。验收：测试环境走通。"
        ),
        "ai_employees": [str(b.id) for b in staff],
        "people": [str(p.id) for p in people],
    }


async def _click(
    db_session, bot, cipher, turn, state_id, *, user: str, verb: str, selected, suffix: str = ""
):
    inbound = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="single",
        chat_id=CHAT,
        sender_platform_user_id=f"ou_{user}",
        payload={},
        reply_context={"chat_id": CHAT, "message_id": "om_card"},
    )
    db_session.add(inbound)
    await db_session.flush()
    action = {
        "task_id": f"personal:{turn.id}",
        "event_key": chat_create.CARD_EVENT,
        "level": f"{verb}:{state_id}{suffix}",
        "selected": selected,
    }
    ctx = SimpleNamespace(
        public_base_url=BASE,
        cipher=cipher,
        task=SimpleNamespace(kind="card_action", status="running", cancel_requested_at=None),
    )
    result = await work_task_create_cards.handle(db_session, ctx, bot, inbound, action)
    await db_session.commit()
    return result


async def test_several_requirement_owners_join_and_are_registered(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """对方说了还有别人也能定需求：卡上写全，都拉进群，都登记成需求负责人。"""
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    carol, dave = await _person(db_session, "carol"), await _person(db_session, "dave")
    await db_session.commit()
    fake = FakeFeishu()
    monkeypatch.setattr(group_create, "make_client", fake)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)

    async def propose(others: Any) -> dict[str, Any]:
        args = {
            **_args(staff, [bob, carol], need=str(dave.id)),
            "other_requirement_owners": others,
        }
        return await tools.invoke(db_session, cap, lead, "create_task_group", args)

    for wrong in ("requester", [str(uuid.uuid4())], ["requester"] * gate.OWNERS_MAX):
        assert (await propose(wrong)).get("status") != "pending_confirmation"
    # 主的写重了不算两位。
    made = await propose(["requester", str(carol.id), str(dave.id)])
    assert made["status"] == "pending_confirmation", made
    state = await db_session.scalar(select(InteractionState))
    sent = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    flat = json.dumps(sent.payload["card"], ensure_ascii=False)
    assert "需求负责人：dave、alice、carol\\n技术负责人：bob" in flat
    # 负责人一定进群，不在可去掉的名单里。
    assert state.state["people"] == []

    await _click(
        db_session,
        lead,
        cipher,
        turn,
        state.id,
        user="alice",
        verb="confirm",
        selected={"bots": [], "people": []},
    )
    row = await db_session.scalar(select(WorkTask))
    assert gate.requirement_owners(row) == [str(dave.id), str(alice.id), str(carol.id)]
    assert row.principal_user_id == bob.id
    assert row.brief.startswith("需求负责人：dave、alice、carol\n技术负责人：bob\n")
    assert fake.calls[1]["json"] == {"id_list": ["ou_dave", "ou_carol", "ou_bob"]}


async def test_only_a_dispatcher_offers_the_group_tool(db_session):
    lead, _, alice, bob, staff, turn = await _setup(db_session)
    names = {t["name"] for t in tools.definitions(private=True, dispatcher=True)}
    assert "create_task_group" in names
    assert "create_task_group" not in {t["name"] for t in tools.definitions(private=True)}
    assert "create_task_group" not in {
        t["name"] for t in tools.definitions(private=False, dispatcher=True)
    }

    lead.group_role = "member"
    await db_session.commit()
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    refused = await tools.invoke(db_session, cap, lead, "create_task_group", _args(staff, [bob]))
    assert refused["error"] == "not_dispatcher"


async def test_confirm_creates_the_task_and_the_group_and_starts_leading(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session, employees=7)
    carol = await _person(db_session, "carol")
    await db_session.commit()
    fake = FakeFeishu()
    monkeypatch.setattr(group_create, "make_client", fake)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)

    dave = await _person(db_session, "dave")
    await db_session.commit()
    # 名单里带了提需求的人自己和调度员：自动去掉。技术负责人 dave 不在名单里也一定进群。
    args = _args([*staff, lead], [bob, carol, alice], tech=str(dave.id))
    result = await tools.invoke(db_session, cap, lead, "create_task_group", args)
    assert result["status"] == "pending_confirmation"
    # 同一轮同样的方案只出一张卡。
    await tools.invoke(db_session, cap, lead, "create_task_group", args)
    await db_session.commit()
    sent = list(await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send")))
    assert len(sent) == 1 and sent[0].target == {"chat_id": CHAT}
    flat = json.dumps(sent[0].payload["card"], ensure_ascii=False)
    assert "建群并开工" in flat and "员工e0" in flat and "carol" in flat
    assert "需求负责人：alice" in flat and "技术负责人：dave" in flat
    assert str(alice.id) not in flat and str(lead.id) not in flat
    assert await db_session.scalar(select(WorkTask.id)) is None
    state = await db_session.scalar(select(InteractionState))
    assert state.state["mode"] == "group"

    # 去掉一位员工和 carol；夹带一个卡上没列的 id 不算数。
    keep = [str(b.id) for b in staff[:6]] + [str(uuid.uuid4())]
    selected = {"bots": keep, "people": [str(bob.id)]}
    assert (
        await _click(
            db_session, lead, cipher, turn, state.id, user="bob", verb="confirm", selected=selected
        )
        == "ignored"
    )
    assert (
        await _click(
            db_session,
            lead,
            cipher,
            turn,
            state.id,
            user="alice",
            verb="confirm",
            selected=selected,
        )
        == "work_task_group_created"
    )

    row = await db_session.scalar(select(WorkTask))
    assert row.assignee_bot_id == lead.id and row.dispatcher_bot_id == lead.id
    assert row.chat_id == "oc_task_group" and row.platform == "feishu" and row.tracked
    assert row.goal_kind == "development"
    # 开发类：代表人固定为技术负责人 dave，别人补充不换人。
    dave = await db_session.scalar(select(User).where(User.login_name == "dave"))
    assert row.requester_user_id == alice.id and row.principal_user_id == dave.id
    assert row.principal_pinned
    assert row.owners["tech"] == {"id": str(dave.id), "name": "dave"}
    assert row.owners["requirement"]["id"] == str(alice.id)
    assert row.brief.startswith("需求负责人：alice\n技术负责人：dave\n")
    # 已经开工：排进了调度员在任务会话里的一轮，回复落在新群。
    assert row.claimed_at is not None
    work_turn = await db_session.scalar(select(Task).where(Task.session_key == f"work:{row.code}"))
    assert work_turn is not None and work_turn.bot_id == lead.id
    start_event = await db_session.get(InboundEvent, work_turn.inbound_event_id)
    assert start_event.chat_id == "oc_task_group" and start_event.chat_type == "group"

    # 先只带群主建群，再分批拉人、拉 AI 员工（每批最多 5 个机器人），拉不进的逐个列出。
    create, users, first, second, tab, menu = fake.calls
    assert menu["path"] == "/open-apis/im/v1/chats/oc_task_group/menu_tree"
    names = [m["chat_menu_item"]["name"] for m in menu["json"]["menu_tree"]["chat_menu_top_levels"]]
    assert names == ["任务页", "所有任务"]
    assert tab["path"] == "/open-apis/im/v1/chats/oc_task_group/chat_tabs"
    assert tab["json"]["chat_tabs"][0]["tab_content"]["url"] == f"{BASE}/work-tasks/{row.code}"
    assert create["path"] == "/open-apis/im/v1/chats"
    assert create["params"]["uuid"] == str(state.id)
    assert create["json"] == {
        "name": f"🛠 开发中｜{row.code} 上线退货新流程",
        "owner_id": "ou_alice",
    }
    members = "/open-apis/im/v1/chats/oc_task_group/members"
    assert users["path"] == members and users["params"]["member_id_type"] == "user_id"
    assert users["params"]["succeed_type"] == "1"
    assert users["json"] == {"id_list": ["ou_bob", "ou_dave"]}
    assert first["params"]["member_id_type"] == "app_id"
    assert first["json"] == {"id_list": [f"cli_e{i}" for i in range(5)]}
    assert second["json"] == {"id_list": ["cli_e5"]}

    updated = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id.desc())
    )
    done = json.dumps(updated.payload["card"], ensure_ascii=False)
    assert "我在群里牵头开工" in done and "openChatId=oc_task_group" in done
    # 点过了：再点不会重复建。
    assert (
        await _click(
            db_session,
            lead,
            cipher,
            turn,
            state.id,
            user="alice",
            verb="confirm",
            selected=selected,
        )
        == "expired"
    )
    assert len(fake.calls) == 6


def _single(employee: Bot, **extra: Any) -> dict[str, Any]:
    return {
        "title": "查搜索页系列筛选",
        "summary": "PC 搜品牌后系列筛选不见了",
        "brief": "线上 PC 搜品牌后系列图文筛选不见了，查原因并恢复。",
        "assignee": {"type": "bot", "id": str(employee.id)},
        **extra,
    }


def test_an_explicit_request_for_a_group_goes_to_the_group_tool():
    # 对方说了要建群：一位员工能做完也用 create_task_group，不再出让人二选一的卡。
    assert "always use create_task_group, even if one AI employee" in group_create.POLICY
    listed = {t["name"]: t for t in tools.definitions(private=True, dispatcher=True)}
    assert "对方说了要建群" in listed["create_task_group"]["description"]
    assert "用 create_task_group" in listed["create_task"]["description"]


async def test_one_employee_card_lets_the_person_pick_a_group(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session, employees=1)
    fake = FakeFeishu()
    monkeypatch.setattr(group_create, "make_client", fake)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    listed = {t["name"]: t for t in tools.definitions(private=True, dispatcher=True)}
    assert "tech_owner" in listed["create_task"]["inputSchema"]["properties"]
    plain = {t["name"]: t for t in tools.definitions(private=True)}
    assert "tech_owner" not in plain["create_task"]["inputSchema"]["properties"]

    # 调度员派给一位员工：要带技术负责人和类型，卡上才能选建群。
    missing = await tools.invoke(db_session, cap, lead, "create_task", _single(staff[0]))
    assert missing["stop"] is False and "tech_owner" in missing["message"]
    args = _single(staff[0], tech_owner=str(bob.id), goal_kind="operation")
    result = await tools.invoke(db_session, cap, lead, "create_task", args)
    assert result["status"] == "pending_confirmation"
    await db_session.commit()
    sent = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    flat = json.dumps(sent.payload["card"], ensure_ascii=False)
    assert "建群时的技术负责人：bob" in flat
    # 建不建群两个按钮一样醒目，字面上就分得清。
    buttons = [
        (e["text"]["content"], e["type"])
        for e in sent.payload["card"]["body"]["elements"]
        if e["tag"] == "button"
    ]
    assert buttons == [
        ("建群开工", "primary"),
        ("不建群，直接开工", "primary"),
        ("取消", "default"),
    ]
    state = await db_session.scalar(select(InteractionState))

    assert (
        await _click(
            db_session,
            lead,
            cipher,
            turn,
            state.id,
            user="alice",
            verb="confirm",
            selected={},
            suffix=chat_create.GROUP_SUFFIX,
        )
        == "work_task_group_created"
    )
    row = await db_session.scalar(select(WorkTask))
    # 走建群流程：调度员牵头，任务归到新群，接手的员工和技术负责人进群。
    assert row.assignee_bot_id == lead.id and row.dispatcher_bot_id == lead.id
    assert row.chat_id == "oc_task_group" and row.goal_kind == "operation"
    assert row.owners["tech"]["id"] == str(bob.id) and row.claimed_at is not None
    member_calls = [c for c in fake.calls if c["path"].endswith("/members")]
    assert [c["json"]["id_list"] for c in member_calls] == [["ou_bob"], ["cli_e0"]]


async def test_one_employee_card_starts_right_away_without_a_group(db_session):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session, employees=1)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    args = _single(staff[0], tech_owner="requester", goal_kind="development")
    assert (await tools.invoke(db_session, cap, lead, "create_task", args))["status"] == (
        "pending_confirmation"
    )
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))
    assert (
        await _click(
            db_session, lead, cipher, turn, state.id, user="alice", verb="confirm", selected={}
        )
        == "work_task_created"
    )
    row = await db_session.scalar(select(WorkTask))
    assert row.assignee_bot_id == staff[0].id and row.chat_id is None
    assert row.claimed_at is not None and row.waiting_on["kind"] == "queue"
    updated = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id.desc())
    )
    assert "员工e0已开工" in json.dumps(updated.payload["card"], ensure_ascii=False)
    # 选过了：「建群开工」不能再点出一个群。
    assert (
        await _click(
            db_session,
            lead,
            cipher,
            turn,
            state.id,
            user="alice",
            verb="confirm",
            selected={},
            suffix=chat_create.GROUP_SUFFIX,
        )
        == "expired"
    )


async def test_members_feishu_refuses_are_named_and_the_rest_still_join(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    fake = FakeFeishu(missed={"invalid_id_list": ["cli_e1"], "not_existed_id_list": ["ou_bob"]})
    monkeypatch.setattr(group_create, "make_client", fake)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    await tools.invoke(db_session, cap, lead, "create_task_group", _args(staff, [bob]))
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))
    selected = {"bots": [str(b.id) for b in staff], "people": []}
    result = await _click(
        db_session, lead, cipher, turn, state.id, user="alice", verb="confirm", selected=selected
    )
    assert result == "work_task_group_created"
    assert (await db_session.scalar(select(WorkTask))).chat_id == "oc_task_group"
    updated = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    done = json.dumps(updated.payload["card"], ensure_ascii=False)
    assert "bob（飞书里找不到）" in done and "员工e1（不在可用范围" in done


async def test_owners_are_required(db_session):
    lead, _, alice, bob, staff, turn = await _setup(db_session)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    args = _args(staff, [bob])
    del args["tech_owner"]
    result = await tools.invoke(db_session, cap, lead, "create_task_group", args)
    assert "tech_owner" in json.dumps(result, ensure_ascii=False)
    assert await db_session.scalar(select(InteractionState.id)) is None


async def test_a_failed_group_creates_no_task(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    fake = FakeFeishu(fail=FeishuError(232024, "no visibility"))
    monkeypatch.setattr(group_create, "make_client", fake)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    await tools.invoke(db_session, cap, lead, "create_task_group", _args(staff, [bob]))
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))

    result = await _click(
        db_session,
        lead,
        cipher,
        turn,
        state.id,
        user="alice",
        verb="confirm",
        selected={"bots": [str(staff[0].id)], "people": [str(bob.id)]},
    )
    assert result == "work_task_group_failed"
    assert await db_session.scalar(select(WorkTask.id)) is None
    await db_session.refresh(state)
    assert state.status == "cancelled"
    updated = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    assert "可用范围" in json.dumps(updated.payload["card"], ensure_ascii=False)
    assert len(fake.calls) == 1


async def test_missing_member_scope_stops_before_the_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    fake = FakeFeishu(scopes=["im:chat:create"])
    monkeypatch.setattr(group_create, "make_client", fake)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    result = await tools.invoke(
        db_session, cap, lead, "create_task_group", _args(staff, [bob]), cipher=cipher
    )
    assert result["error"] == "missing_app_scope"
    assert "添加、移除群成员" in result["message"] and "创建群" not in result["message"]
    assert await db_session.scalar(select(InteractionState.id)) is None

    # 开通了 im:chat 也算够。
    fake.scopes = ["im:chat"]
    result = await tools.invoke(
        db_session, cap, lead, "create_task_group", _args(staff, [bob]), cipher=cipher
    )
    assert result["status"] == "pending_confirmation"


async def test_add_without_scope_says_which_permission(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    fake = FakeFeishu(add_fail=FeishuError(99991672, "Access denied"))
    monkeypatch.setattr(group_create, "make_client", fake)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    await tools.invoke(db_session, cap, lead, "create_task_group", _args(staff, [bob]))
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))
    selected = {"bots": [str(b.id) for b in staff], "people": []}
    result = await _click(
        db_session, lead, cipher, turn, state.id, user="alice", verb="confirm", selected=selected
    )
    assert result == "work_task_group_created"
    updated = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    done = json.dumps(updated.payload["card"], ensure_ascii=False)
    assert "员工e0、员工e1（我的飞书应用缺少应用身份的「添加、移除群成员」权限" in done


async def test_lead_pulls_people_into_the_task_group(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    carol = await _person(db_session, "carol")
    await db_session.commit()
    fake = FakeFeishu(missed={"invalid_id_list": ["cli_e1"]})
    monkeypatch.setattr(group_create, "make_client", fake)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    await tools.invoke(db_session, cap, lead, "create_task_group", _args(staff, [bob]))
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))
    selected = {"bots": [], "people": []}
    await _click(
        db_session, lead, cipher, turn, state.id, user="alice", verb="confirm", selected=selected
    )
    row = await db_session.scalar(select(WorkTask))
    assert "add_to_group" in {t["name"] for t in agent_tools.definitions(group_lead=True)}
    assert "add_to_group" not in {t["name"] for t in agent_tools.definitions()}
    fake.calls.clear()

    ids = [str(carol.id), str(staff[0].id), str(staff[1].id), str(lead.id)]
    result = await agent_tools.invoke(
        db_session,
        row,
        lead,
        "add_to_group",
        {"ids": ids},
        chat_task_id=turn.id,
        base_url=BASE,
        cipher=cipher,
    )
    assert result["ok"] and result["added"] == ["carol", "员工e0"]
    assert result["missed"] == ["员工e1（不在可用范围、已离职或应用没启用）"]
    users, bots = fake.calls
    assert users["path"] == "/open-apis/im/v1/chats/oc_task_group/members"
    assert users["json"] == {"id_list": ["ou_carol"]}
    assert bots["json"] == {"id_list": ["cli_e0", "cli_e1"]}

    # 不是牵头的调度员：拉不了。
    other = staff[0]
    refused = await agent_tools.invoke(
        db_session,
        row,
        other,
        "add_to_group",
        {"ids": [str(carol.id)]},
        chat_task_id=turn.id,
        base_url=BASE,
        cipher=cipher,
    )
    assert refused["error"] == "refused"


async def test_a_disabled_colleague_is_named_before_the_card(db_session):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    carol = await _person(db_session, "carol")
    carol.status = "disabled"
    await db_session.commit()
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    args = _args(staff, [bob, carol])
    result = await tools.invoke(db_session, cap, lead, "create_task_group", args)
    assert "carol" in result["message"]
