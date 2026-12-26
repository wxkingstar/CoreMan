"""私聊里平台自己处理的几句话真的接在对话流程上：连接本人工具、助理的托管与授权范围、首次上手
认领管理员、已转成文字的语音。都从对话处理器进，看发出去的卡片、答复与有没有请求模型。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import settings
from coreman.core.chat import interactions
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    ChatLog,
    FeishuPersonalGrant,
    InboundEvent,
    OutboxItem,
    RelayServer,
    RuntimeNode,
    Task,
    TaskStream,
    User,
    UserIdentity,
    WecomPersonalBinding,
)
from coreman.core.i18n.messages import msg
from coreman.core.platforms.feishu import BASE_URL
from coreman.core.timeutils import utcnow
from coreman.runtime.worker import assistant_range, assistant_scope
from tests.api import test_feishu_personal as feishu_personal
from tests.api import test_wecom_personal as wecom_personal
from tests.fakes.fake_relay import FakeRelay
from tests.integration import test_onboarding_claim as onboarding
from tests.integration import watch_helpers
from tests.integration.shift_helpers import last_sent, say
from tests.integration.test_ask_user_flow import Q
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.worker_helpers import MASTER, seed_bot, turn_block, user_input

# 造「本人私聊」的公共函数只用到接口进程的加密器。
APP = SimpleNamespace(state=SimpleNamespace(cipher=Cipher(MASTER)))


async def saying(session: AsyncSession, task: Task, text: str) -> Task:
    """把造好的那条私聊换成这句话。"""
    parts = [{"type": "text", "text": text}]
    task.payload = {**task.payload, "message": {**task.payload["message"], "parts": parts}}
    await session.commit()
    return task


async def sent(session: AsyncSession) -> list[OutboxItem]:
    return list(await session.scalars(select(OutboxItem).order_by(OutboxItem.id)))


async def supported(session: AsyncSession, bot: Any, capability: str) -> None:
    relay = await session.get(RelayServer, bot.relay_server_id)
    assert relay is not None
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    node.capabilities = {"claude": {**node.capabilities["claude"], capability: True}}
    await session.commit()


# ---- 连接本人工具 --------------------------------------------------------


async def test_connecting_feishu_in_a_private_chat_sends_the_consent_card(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, user, task = await feishu_personal.setup(db_session, APP)
    await supported(db_session, bot, "feishu_personal_tools_v1")
    relay = FakeRelay("normal")
    await run(db_engine, await saying(db_session, task, "连接飞书"), relay)
    assert relay.requests == []
    (item,) = await sent(db_session)
    assert item.kind == "send" and item.target == {"chat_id": "oc_private"}
    assert item.payload["card"]["task_id"] == f"personal:{task.id}"
    await db_session.refresh(task)
    assert task.status == "succeeded" and task.result == {"personal_authorization_flow": True}
    grant = await db_session.get(FeishuPersonalGrant, (bot.id, user.id))
    assert grant is not None and grant.status == "selecting"


async def test_connecting_wecom_in_a_private_chat_offers_the_binding_link(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, user, task = await wecom_personal.setup(db_session, APP)
    await supported(db_session, bot, "wecom_personal_tools_v1")
    relay = FakeRelay("normal")
    await run(db_engine, await saying(db_session, task, "连接企业微信"), relay)
    assert relay.requests == []
    said = (await stream_of(db_session, task.id)).final_text
    assert said and "(http://localhost/my-wecom?authorize=1)" in said
    row = await db_session.get(WecomPersonalBinding, user.id)
    # 记下了这个私聊：本人授权完，结果发回这里。
    assert row is not None and row.scan_notify["task_id"] == task.id


# ---- 个人助理：托管设置、授权范围 ----------------------------------------


@pytest.fixture
def assistant_ready(assistant_master: None, runtime_settings: None) -> None:
    return None


@pytest.mark.usefixtures("assistant_ready")
async def test_the_owner_gets_the_chat_scope_card_without_the_model(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = watch_helpers.install(monkeypatch)
    api.chats = [
        {"chat_id": "oc_team", "name": "项目群", "chat_mode": "group"},
        {"chat_id": "oc_old", "name": "旧群", "chat_mode": "group"},
    ]
    who = await watch_helpers.assistant(db_session)
    await settings.update(db_session, who.bot.id, now=utcnow(), ignored_chats=["oc_old"])
    await db_session.commit()

    done, relay = await say(
        db_engine, db_session, who.bot, "托管设置", sender=who.pid, chat_id=who.chat_id
    )
    assert done.result == {"assistant": "scope_offered"} and relay.requests == []
    item = await last_sent(db_session, who.bot)
    assert item is not None and item.target == {"chat_id": who.chat_id}
    select_box, button = item.payload["card"]["body"]["elements"][1]["elements"]
    assert [o["value"] for o in select_box["options"]] == ["oc_team", "oc_old"]
    # 已经不托管的会话预先勾上，勾选提交回托管设置的处理。
    assert select_box["selected_values"] == ["oc_old"]
    assert button["behaviors"][0]["value"]["event_key"] == assistant_scope.EVENT_KEY


@pytest.mark.usefixtures("assistant_ready")
async def test_unreadable_chat_list_points_the_owner_to_the_page(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """授权过期、列不出会话：告诉所有者去哪儿改，不发一张空卡片。"""
    who = await watch_helpers.assistant(db_session)
    grant = await db_session.get(FeishuPersonalGrant, (who.bot.id, who.owner.id))
    assert grant is not None
    grant.status, grant.token_enc = "expired", None
    await db_session.commit()
    done, relay = await say(
        db_engine, db_session, who.bot, "托管设置", sender=who.pid, chat_id=who.chat_id
    )
    assert done.result == {"assistant": "scope_list_failed"} and relay.requests == []
    item = await last_sent(db_session, who.bot)
    assert item is not None
    body = json.dumps(item.payload["card"], ensure_ascii=False)
    assert "到「我的助理」页设置托管范围" in body and "multi_select_static" not in body


@pytest.mark.usefixtures("assistant_ready")
async def test_the_owner_gets_the_message_range_card_without_the_model(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    who = await watch_helpers.assistant(db_session)
    done, relay = await say(
        db_engine, db_session, who.bot, "授权范围", sender=who.pid, chat_id=who.chat_id
    )
    assert done.result == {"assistant": "range_offered"} and relay.requests == []
    item = await last_sent(db_session, who.bot)
    assert item is not None and item.target == {"chat_id": who.chat_id}
    buttons = [e for e in item.payload["card"]["body"]["elements"] if e["tag"] == "button"]
    values = [b["behaviors"][0]["value"] for b in buttons]
    assert values and {v["event_key"] for v in values} == {assistant_range.EVENT_KEY}
    assert {v["task_id"] for v in values} == {f"personal:{done.id}"}


@pytest.mark.usefixtures("assistant_ready")
@pytest.mark.parametrize(
    ("text", "result"), [("托管设置", "scope_not_owner"), ("授权范围", "range_not_owner")]
)
async def test_someone_else_cannot_open_the_owners_settings(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    result: str,
) -> None:
    watch_helpers.install(monkeypatch)
    who = await watch_helpers.assistant(db_session)
    done, relay = await say(
        db_engine, db_session, who.bot, text, sender="stranger_pid", chat_id="oc_stranger"
    )
    assert done.result == {"assistant": result} and relay.requests == []
    assert await last_sent(db_session, who.bot) is None


# ---- 首次上手认领管理员 --------------------------------------------------


def contact_directory(mock: respx.MockRouter) -> None:
    """飞书通讯录：扫码人在应用的可见范围里。"""
    mock.post(BASE_URL + "/open-apis/auth/v3/tenant_access_token/internal").mock(
        return_value=httpx.Response(
            200, json={"code": 0, "tenant_access_token": "t-demo", "expire": 7200}
        )
    )
    mock.get(BASE_URL + "/open-apis/contact/v3/users/u_owner").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "user": {
                        "user_id": "u_owner",
                        "open_id": "ou_owner",
                        "union_id": "on_owner",
                        "name": "张三",
                        "email": "zhangsan@example.com",
                        "department_ids": [],
                        "status": {"is_activated": True},
                    }
                },
            },
        )
    )


@pytest.mark.parametrize(
    ("open_id", "chat_type"),
    [("ou_owner", "single"), ("ou_other", "single"), ("ou_owner", "group")],
)
async def test_the_first_private_message_claims_the_admin_and_is_answered_as_them(
    db_engine: AsyncEngine, db_session: AsyncSession, open_id: str, chat_type: str
) -> None:
    """扫码建员工的人第一次私聊它：当场成为平台管理员，这一轮就以他的身份回答；
    别人私聊、或他只是在群里说话，都不认领。"""
    _, bot, _ = await onboarding._setup(db_session)
    task = await chat_task(
        db_session, bot, "你好", sender="u_owner", chat_id="oc1", chat_type=chat_type
    )
    message = {**task.payload["message"], **onboarding._payload(open_id)}
    if chat_type == "group":
        message["raw"]["event"]["message"]["chat_type"] = "group"
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    assert event is not None
    event.platform_msg_id, event.sender_open_id, event.payload = "om1", open_id, message
    task.payload = {**task.payload, "message": message}
    await db_session.commit()

    relay = FakeRelay("normal")
    with respx.mock(assert_all_called=False) as mock:
        contact_directory(mock)
        await run(db_engine, task, relay)
    assert user_input(relay.requests[0]) == "你好"
    ident = await db_session.scalar(
        select(UserIdentity).where(UserIdentity.platform_user_id == "u_owner")
    )
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None
    if (open_id, chat_type) != ("ou_owner", "single"):
        assert ident is None and log.user_id is None
        assert "identity_unknown" in turn_block(relay.requests[0])
        return
    assert ident is not None
    user = await db_session.get(User, ident.user_id, populate_existing=True)
    await db_session.refresh(bot)
    assert user is not None and user.role == "platform_admin" and bot.created_by == user.id
    # 这一轮的对话记录、交给模型的发言人都已经是他，不再是陌生人。
    assert (log.user_id, log.user_name) == (user.id, "张三")
    said = turn_block(relay.requests[0])
    assert "identity_unknown" not in said and "张三" in said


# ---- 已转成文字的语音 ----------------------------------------------------


def voice(kind: str, text: str) -> list[dict[str, Any]]:
    return [{"type": kind, "ref": {}, "transcript": text}]


@pytest.mark.parametrize("kind", ["audio", "voice"])
async def test_a_transcribed_voice_message_is_asked_as_text(
    db_engine: AsyncEngine, db_session: AsyncSession, kind: str
) -> None:
    bot, _, _ = await seed_bot(db_session)
    relay = FakeRelay("normal")
    task = await chat_task(db_session, bot, "", parts=voice(kind, "上周退货率多少"))
    await run(db_engine, task, relay)
    assert user_input(relay.requests[0]) == "上周退货率多少"
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None and log.message_content == "上周退货率多少" and log.status == "success"


@pytest.mark.parametrize("kind", ["audio", "voice"])
async def test_a_spoken_command_is_a_command(
    db_engine: AsyncEngine, db_session: AsyncSession, kind: str
) -> None:
    bot, _, _ = await seed_bot(db_session)
    relay = FakeRelay("normal")
    task = await chat_task(db_session, bot, "", parts=voice(kind, "停止"))
    await run(db_engine, task, relay)
    assert relay.requests == []
    assert (await stream_of(db_session, task.id)).final_text == msg("nothing_running")
    await db_session.refresh(task)
    assert task.result == {"command": "stop"}


async def test_a_spoken_answer_fills_in_the_pending_question(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """员工出的选择题点了「其他」、在等文字：用语音说的答案一样算数。"""
    bot, _, _ = await seed_bot(db_session)
    state = await interactions.open_state(
        db_session,
        bot_id=bot.id,
        kind="choice",
        scope_key=interactions.choice_scope(bot.id, "zs"),
        state={
            "questions": [Q, {**Q, "question": "第二题"}],
            "answers": [],
            "current_index": 0,
            "waiting_for_text": True,
            "waiting_since": "2999-01-01T00:00:00+00:00",
            "context": {"chat_id": "zs", "chat_type": "single"},
        },
        task_id_prefix="choice@sales_bot@zs@1x",
    )
    await db_session.commit()
    relay = FakeRelay("normal")
    task = await chat_task(db_session, bot, "", parts=voice("audio", "我要 B 方案"))
    await run(db_engine, task, relay)
    assert relay.requests == []
    await db_session.refresh(state)
    assert state.state["answers"] == ["我要 B 方案"] and state.state["current_index"] == 1
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == task.id))
    assert stream is not None and stream.final_text == msg("answer_recorded", answer="我要 B 方案")
