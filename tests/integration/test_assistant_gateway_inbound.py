"""助理应用的入站：私聊按人投递，群消息丢弃，进群即退，非所有者的点击无效。"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select
from structlog.testing import capture_logs

from coreman.core.assistants import keys, sealed
from coreman.core.assistants.records import new_assistant_bot
from coreman.core.bus import instances, outbox
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AppLease,
    Bot,
    InboundEvent,
    InteractionState,
    PlatformApp,
    Task,
    User,
    UserIdentity,
    UserReached,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_cards.reply_buttons import reply_value
from coreman.core.platforms.feishu import FeishuClient
from coreman.runtime.gateway_feishu.assistant_inbound import AssistantInbound
from coreman.runtime.gateway_feishu.child import BotInfo
from coreman.runtime.gateway_feishu.inbound import normalize_event
from coreman.runtime.gateway_feishu.reply_buttons import admit
from tests.integration.assistant_helpers import raw as raw_sql

pytestmark = pytest.mark.usefixtures("assistant_master")
APP = "cli_example"
TEXT = "帮我看下今天的日程"


async def _member(session, login, name, feishu_id):
    user = User(login_name=login, display_name=name)
    session.add(user)
    await session.flush()
    session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=feishu_id))
    await session.flush()
    return user


async def _seed(session):
    app = PlatformApp(
        platform="feishu", name="个人助理", capabilities=["assistant"], app_id=APP, secret_enc="x"
    )
    session.add(app)
    await session.flush()
    await session.refresh(app)
    zhang = await _member(session, "zhangsan", "张三", "u_zhang")
    li = await _member(session, "lisi", "李四", "u_li")
    wang = await _member(session, "wangwu", "王五", "u_wang")  # 还没开通
    bots = {}
    for owner in (zhang, li):
        # 开通时签发数据密钥，之后才有助理记录与它的内容行。
        await keys.ensure_key(session, sealed.master(), owner.id)
        bot = new_assistant_bot(
            owner, app, relay_server_id=None, model="m", working_dir="/w", credentials_enc="x"
        )
        session.add(bot)
        bots[owner.id] = bot
    await session.commit()
    return app, zhang, li, wang, bots


def _inbound(db_engine, app, calls, *, leave_code=0):
    def handler(request):
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        calls.append((request.method, request.url.path, json.loads(request.content or b"{}")))
        if request.method == "DELETE" and leave_code:
            return httpx.Response(200, json={"code": leave_code, "msg": "synthetic"})
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_notice"}})

    http = httpx.AsyncClient(
        base_url="https://open.feishu.cn", transport=httpx.MockTransport(handler)
    )

    inbound = AssistantInbound(
        factory=make_session_factory(db_engine),
        client=FeishuClient(APP, "synthetic", http=http),
        app=app.id,
        feishu_app_id=APP,
        instance_id="gw-a",
        generation=1,
        cipher=Cipher(b"\x05" * 32),
    )
    missing = []

    async def record(session, *, platform_user_id, user_id, raw):
        missing.append((platform_user_id, user_id))

    inbound.on_unprovisioned = record
    return inbound, http, missing


def message(user_id, mid, *, chat_type="p2p", chat_id=None):
    return {
        "header": {"app_id": APP, "event_type": "im.message.receive_v1", "event_id": f"ev_{mid}"},
        "event": {
            "sender": {
                "sender_type": "user",
                "sender_id": {"user_id": user_id, "open_id": f"ou_{user_id}"},
            },
            "message": {
                "message_id": mid,
                "chat_id": chat_id or f"oc_{user_id}",
                "chat_type": chat_type,
                "message_type": "text",
                "content": json.dumps({"text": TEXT}),
                "mentions": [],
            },
        },
    }


def click(user_id, chat_id, *, value=None, event_id="ev_click"):
    return {
        "header": {"app_id": APP, "event_type": "card.action.trigger", "event_id": event_id},
        "event": {
            "operator": {"user_id": user_id, "open_id": f"ou_{user_id}"},
            "context": {"open_chat_id": chat_id, "open_message_id": "om_card"},
            "action": {"value": value or {"task_id": "personal:1"}, "form_value": {}},
        },
    }


async def test_private_messages_land_on_the_senders_own_assistant(db_session, db_engine):
    app, zhang, li, _, bots = await _seed(db_session)
    inbound, http, missing = _inbound(db_engine, app, [])
    try:
        assert await inbound.accept(message("u_zhang", "om1")) is None
        assert await inbound.accept(message("u_li", "om2")) is None
        assert await inbound.accept(message("u_zhang", "om1")) is None  # 平台重推
    finally:
        await inbound.aclose()
        await http.aclose()
    events = (await db_session.scalars(select(InboundEvent).order_by(InboundEvent.id))).all()
    assert [(e.bot_id, e.platform_msg_id, e.chat_type) for e in events] == [
        (bots[zhang.id].id, "om1", "single"),
        (bots[li.id].id, "om2", "single"),
    ]
    tasks = (await db_session.scalars(select(Task).order_by(Task.id))).all()
    assert [(t.bot_id, t.kind) for t in tasks] == [
        (bots[zhang.id].id, "chat"),
        (bots[li.id].id, "chat"),
    ]
    await sealed.open_rows(db_session, tasks)
    assert tasks[0].payload["bot_key"] == bots[zhang.id].bot_key
    assert missing == []


async def test_inbound_content_is_sealed_in_the_database(db_session, db_engine):
    app, zhang, _, _, bots = await _seed(db_session)
    inbound, http, _ = _inbound(db_engine, app, [])
    try:
        assert await inbound.accept(message("u_zhang", "om1")) is None
    finally:
        await inbound.aclose()
        await http.aclose()
    # 原生 SQL 看库里存的：入站事件与任务的载荷都是所有者数据密钥的密文，不含明文。
    # 载荷里的中文按 \u 转义与原样两种写法都查一遍。
    escaped = json.dumps(TEXT)[1:-1]
    for table in ("inbound_events", "tasks"):
        stored = str(
            await raw_sql(
                db_session,
                f"SELECT payload::text FROM {table} WHERE bot_id = :b",  # noqa: S608
                b=bots[zhang.id].id,
            )
        )
        assert json.loads(stored)["_sealed"].startswith("enc:v2:d1:")
        assert TEXT not in stored and escaped not in stored
    # 经会话取整行读到的是明文：worker 照常拿到消息正文。
    task = await db_session.scalar(select(Task).where(Task.bot_id == bots[zhang.id].id))
    assert TEXT in json.dumps(task.payload, ensure_ascii=False)


async def test_enqueue_log_links_message_event_and_task_by_id_only(db_session, db_engine):
    """入队成功记一条日志，把平台消息 id、入站事件 id、任务号对上（排障时从消息找到任务）；
    重推不再记。字段只有这些 id：不带消息内容，也不带发送人。"""
    app, zhang, _, _, bots = await _seed(db_session)
    inbound, http, _ = _inbound(db_engine, app, [])
    try:
        with capture_logs() as logs:
            assert await inbound.accept(message("u_zhang", "om1")) is None
            assert await inbound.accept(message("u_zhang", "om1")) is None  # 平台重推
    finally:
        await inbound.aclose()
        await http.aclose()
    bot = bots[zhang.id]
    task = await db_session.scalar(select(Task).where(Task.bot_id == bot.id))
    assert [e for e in logs if e["event"] == "inbound_enqueued"] == [
        {
            "event": "inbound_enqueued",
            "log_level": "info",
            "bot_id": str(bot.id),
            "bot_key": bot.bot_key,
            "platform": "feishu",
            "platform_msg_id": "om1",
            "inbound_event_id": task.inbound_event_id,
            "task_id": task.id,
            "kind": "chat",
            "chat_type": "single",
        }
    ]
    assert TEXT not in str(logs)


async def test_senders_without_an_assistant_only_reach_the_hook(db_session, db_engine):
    app, zhang, _, wang, bots = await _seed(db_session)
    bots[zhang.id].enabled = False  # 停用的助理等于没有
    await db_session.commit()
    inbound, http, missing = _inbound(db_engine, app, [])
    try:
        for user_id, mid in (("u_wang", "om1"), ("u_ghost", "om2"), ("u_zhang", "om3")):
            assert await inbound.accept(message(user_id, mid)) is None
    finally:
        await inbound.aclose()
        await http.aclose()
    assert missing == [("u_wang", wang.id), ("u_ghost", None), ("u_zhang", zhang.id)]
    assert (await db_session.scalars(select(InboundEvent))).all() == []
    assert (await db_session.scalars(select(Task))).all() == []


async def test_group_messages_are_dropped_without_a_trace(db_session, db_engine):
    app, *_ = await _seed(db_session)
    calls: list = []
    inbound, http, missing = _inbound(db_engine, app, calls)
    try:
        raw = message("u_zhang", "om1", chat_type="group", chat_id="oc_group")
        assert await inbound.accept(raw) is None
    finally:
        await inbound.aclose()
        await http.aclose()
    assert missing == [] and calls == []
    # 群消息在归一化之前丢弃：入站事件与任务都没有新增行。
    assert await raw_sql(db_session, "SELECT count(*) FROM inbound_events") == 0
    assert await raw_sql(db_session, "SELECT count(*) FROM tasks") == 0


async def test_added_to_a_group_leaves_and_tells_who_added_it(db_session, db_engine):
    app, *_ = await _seed(db_session)
    calls: list = []
    inbound, http, _ = _inbound(db_engine, app, calls)
    raw = {
        "header": {
            "app_id": APP,
            "event_type": "im.chat.member.bot.added_v1",
            "event_id": "ev_added",
        },
        "event": {"chat_id": "oc_group", "operator_id": {"user_id": "u_li"}},
    }
    try:
        assert await inbound.accept(raw) is None
    finally:
        await inbound.aclose()
        await http.aclose()
    assert calls[0] == ("DELETE", "/open-apis/im/v1/chats/oc_group/members", {"id_list": [APP]})
    method, path, body = calls[1]
    assert (method, path, body["receive_id"]) == ("POST", "/open-apis/im/v1/messages", "u_li")
    assert "私聊" in json.loads(body["content"])["text"]
    assert (await db_session.scalars(select(InboundEvent))).all() == []


async def test_failing_to_leave_does_not_claim_it_left(db_session, db_engine):
    app, *_ = await _seed(db_session)
    calls: list = []
    inbound, http, _ = _inbound(db_engine, app, calls, leave_code=232033)
    raw = {
        "header": {
            "app_id": APP,
            "event_type": "im.chat.member.bot.added_v1",
            "event_id": "ev_added",
        },
        "event": {"chat_id": "oc_group", "operator_id": {"user_id": "u_li"}},
    }
    try:
        assert await inbound.accept(raw) is None
    finally:
        await inbound.aclose()
        await http.aclose()
    # 退群没成功：不私信拉群的人说「已退出」。
    assert [(method, path) for method, path, _ in calls] == [
        ("DELETE", "/open-apis/im/v1/chats/oc_group/members")
    ]


async def test_card_clicks_count_only_in_the_owners_own_private_chat(db_session, db_engine):
    app, zhang, li, _, bots = await _seed(db_session)
    db_session.add(
        UserReached(bot_id=bots[zhang.id].id, user_id=zhang.id, platform_chat_id="oc_zhang")
    )
    await db_session.commit()
    inbound, http, _ = _inbound(db_engine, app, [])
    try:
        # 李四点了张三私聊里的卡片：按李四路由到李四的助理，但这不是李四与它的私聊。
        assert await inbound.accept(click("u_li", "oc_zhang")) == "not_requester"
        assert (await db_session.scalars(select(Task))).all() == []
        assert await inbound.accept(click("u_zhang", "oc_zhang")) is None
    finally:
        await inbound.aclose()
        await http.aclose()
    tasks = (await db_session.scalars(select(Task))).all()
    assert [(t.bot_id, t.kind, t.lane) for t in tasks] == [
        (bots[zhang.id].id, "card_action", "fast")
    ]


async def test_owner_clicking_own_question_card_keeps_the_usual_toast(db_session, db_engine):
    app, zhang, _, _, bots = await _seed(db_session)
    bot = bots[zhang.id]
    prefix = "choice@demo-bot@u_zhang@1700000000abcd1234"
    question = {"header": "h", "question": "q", "options": [{"label": "a"}, {"label": "b"}]}
    db_session.add_all(
        [
            UserReached(bot_id=bot.id, user_id=zhang.id, platform_chat_id="oc_zhang"),
            # 两道题，第一题已经答过。助理的待答状态加密入库，提问人记在密文里。
            InteractionState(
                bot_id=bot.id,
                kind="choice",
                scope_key=f"{bot.id}:u_zhang",
                task_id_prefix=prefix,
                state={
                    "questions": [question, question],
                    "answers": ["a"],
                    "current_index": 1,
                    "context": {"platform_user_id": "u_zhang"},
                },
            ),
        ]
    )
    await db_session.commit()
    stored = await raw_sql(
        db_session, "SELECT state::text FROM interaction_states WHERE bot_id = :b", b=bot.id
    )
    assert "u_zhang" not in stored and "_sealed" in stored
    inbound, http, _ = _inbound(db_engine, app, [])

    def pick(index, event_id):
        value = {
            "task_id": f"{prefix}@{index}",
            "event_key": "submit_choice",
            "question": "choice_answer",
            "option": "opt_0",
        }
        return click("u_zhang", "oc_zhang", value=value, event_id=event_id)

    try:
        # 网关核对点击人时读得出密文里的提问人：本人点照常提交，旧题目提示答过了。
        assert await inbound.accept(pick(1, "ev_now")) == "choice_submit"
        assert await inbound.accept(pick(0, "ev_old")) == "choice_answered"
    finally:
        await inbound.aclose()
        await http.aclose()


async def _sent_card(session, bot, message_id):
    """这条助理记录发出过的一张卡片（出站已发，记下了平台的消息 id）。"""
    item = await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"card:{bot.id}:{message_id}",
        target={"chat_id": "oc_zhang"},
        payload={"card": {"schema": "2.0"}},
    )
    item.status = "sent"
    item.payload = {**item.payload, "_feishu_message_id": message_id}
    await session.commit()


async def test_owner_who_never_messaged_can_click_a_card_the_assistant_sent(db_session, db_engine):
    app, zhang, li, _, bots = await _seed(db_session)
    # 张三没给助理发过私聊（没有 user_reached），助理主动给他发过一张卡片。
    await _sent_card(db_session, bots[zhang.id], "om_card")
    inbound, http, _ = _inbound(db_engine, app, [])
    reply = reply_value("好的", requester="u_zhang", row="row_1", buttons=["btn_1"])
    try:
        # 李四的助理没发过这张卡片：不是李四与自己助理私聊里的卡片。
        assert await inbound.accept(click("u_li", "oc_zhang")) == "not_requester"
        assert await inbound.accept(click("u_zhang", "oc_zhang")) is None
        # 回复按钮：直接按私聊入队，不靠私聊记录判断会话类型。
        assert (
            await inbound.accept(click("u_zhang", "oc_zhang", value=reply, event_id="ev_reply"))
            == "queued"
        )
    finally:
        await inbound.aclose()
        await http.aclose()
    tasks = (await db_session.scalars(select(Task).order_by(Task.id))).all()
    assert [(t.bot_id, t.kind) for t in tasks] == [
        (bots[zhang.id].id, "card_action"),
        (bots[zhang.id].id, "chat"),
    ]
    events = (await db_session.scalars(select(InboundEvent).order_by(InboundEvent.id))).all()
    assert [e.chat_type for e in events][-1] == "single"
    assert (await db_session.scalars(select(UserReached))).all() == []


async def test_cards_nobody_can_vouch_for_are_still_refused(db_session, db_engine):
    app, zhang, _, _, bots = await _seed(db_session)
    inbound, http, _ = _inbound(db_engine, app, [])
    try:
        # 没有私聊记录，助理也没发过这张卡片（比如别处转来的副本）。
        assert await inbound.accept(click("u_zhang", "oc_elsewhere")) == "not_requester"
    finally:
        await inbound.aclose()
        await http.aclose()
    assert (await db_session.scalars(select(Task))).all() == []


async def test_standard_bot_click_still_depends_on_the_private_chat_record(db_session):
    creator = await _member(db_session, "zhaoliu", "赵六", "u_zhao")
    bot = Bot(
        bot_key="demo-bot",
        platform="feishu",
        name="demo-bot",
        created_by=creator.id,
        model="m",
        working_dir="/d",
        credentials_enc="unused",
    )
    db_session.add(bot)
    await db_session.commit()
    reply = reply_value("好的", requester="u_zhao", row="row_1", buttons=["btn_1"])
    clicked = normalize_event(
        click("u_zhao", "oc_zhao", value=reply),
        bot_id=bot.id,
        app_id=APP,
        bot_open_id="",
        gateway_instance="gw-a",
        now=datetime.now(UTC),
    )
    info = BotInfo(bot.id, bot.bot_key, None)
    # 普通机器人：没有私聊记录的点击照旧按群处理。
    assert await admit(db_session, info, clicked, lease_generation=1) == "queued"
    await db_session.commit()
    event = await db_session.scalar(select(InboundEvent).where(InboundEvent.bot_id == bot.id))
    assert event.chat_type == "group" and event.reply_context["chat_type"] == "group"


async def test_event_is_kept_after_the_app_lease_moved(db_session, db_engine):
    """交接时上一任的连接还会收到事件：照收不误（按消息 id 去重），拒收的话飞书要几分钟后才重推。"""
    app, zhang, _, _, bots = await _seed(db_session)
    await instances.register(
        db_session, instance_id="gw-b", service="gateway-feishu", version="t", capacity=None
    )
    db_session.add(AppLease(app_id=app.id, holder_instance="gw-b", generation=2))
    await db_session.commit()
    inbound, http, _ = _inbound(db_engine, app, [])  # 本连接是 gw-a 第 1 代
    try:
        assert await inbound.accept(message("u_zhang", "om1")) is None
    finally:
        await inbound.aclose()
        await http.aclose()
    events = (await db_session.scalars(select(InboundEvent))).all()
    assert [(e.bot_id, e.platform_msg_id) for e in events] == [(bots[zhang.id].id, "om1")]


def test_hook_signature_is_stable_for_the_provisioning_plan():
    import inspect

    parameters = inspect.signature(AssistantInbound.on_unprovisioned).parameters
    assert list(parameters) == ["self", "session", "platform_user_id", "user_id", "raw"]
    assert uuid.UUID  # 类型见实现：user_id: uuid.UUID | None
