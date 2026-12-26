"""飞书私聊卡片的几种结局：引用求助卡回附件、授权链接生成不了、定时任务确认卡重复点或已无权。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
import respx
from sqlalchemy import func, select, text, update

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.bus import instances, tasks
from coreman.core.config import reset_settings_cache
from coreman.core.db.models import (
    ChatSession,
    CronJob,
    Escalation,
    FeishuPersonalGrant,
    InteractionState,
    OutboxItem,
    Task,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import permissions
from coreman.core.platforms.feishu import FeishuClient
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from coreman.runtime.gateway_feishu.inbound import normalize_event
from coreman.runtime.scheduler.notifications import deliver_one
from coreman.runtime.worker.card_actions import CardActionHandler
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from coreman.runtime.worker.escalation_media import EscalationMediaHandler
from tests.api.test_escalations import setup as escalation_setup
from tests.api.test_feishu_personal_cards import prepare
from tests.api.test_personal_schedules import click, propose
from tests.fakes.fake_relay import FakeRelay
from tests.integration.worker_helpers import build_ctx

APP = "cli_test"
OPEN = "https://open.feishu.cn/open-apis"


@pytest.fixture
def feishu() -> Iterator[respx.MockRouter]:
    """飞书开放平台：先只会发应用令牌，其余接口由用例自己加。"""
    with respx.mock(assert_all_called=False) as router:
        router.post(OPEN + "/auth/v3/tenant_access_token/internal").respond(
            json={"code": 0, "tenant_access_token": "t-test", "expire": 7200}
        )
        yield router


async def updates(session: Any) -> list[str]:
    """换到卡片上的内容，按先后。"""
    rows = await session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    return [json.dumps(row.payload["card"], ensure_ascii=False) for row in rows]


async def press(engine: Any, session: Any, task: Task) -> str:
    """worker 处理这一次点击；返回走到了哪个分支。"""
    await CardActionHandler().run(build_ctx(engine, task))
    done = await session.get(Task, task.id, populate_existing=True)
    assert done.status == "succeeded"
    return done.result["card"]


# ---- 引用求助卡回附件 -------------------------------------------------------


async def ask_on_feishu(client: Any, session: Any, factory: Any, monkeypatch: Any) -> Any:
    """在飞书上向同事求助，通知已经送到。"""
    bot, recipient, app, cipher = await escalation_setup(client, session)
    bot.platform = "feishu"
    bot.credentials_enc = encrypt_json(
        cipher, {"app_id": APP, "app_secret": "synthetic"}, CREDENTIALS_AAD
    )
    app.platform, app.app_id, app.corp_id = "feishu", APP, None
    session.add(
        UserIdentity(user_id=recipient.id, platform="feishu", platform_user_id="u_recipient")
    )
    await session.commit()
    created = await client.post(
        "/api/infra/escalations",
        json={
            "bot_key": bot.bot_key,
            "platform": "feishu",
            "question": "报错页面长什么样？",
            "target_user_ids": [str(recipient.id)],
        },
    )
    assert created.status_code == 200, created.text

    async def notify(*_args: Any, **_kwargs: Any) -> str:
        return "om_notification"

    monkeypatch.setattr(FeishuClient, "notify_user", notify)
    assert await deliver_one(factory, cipher)
    return bot, created.json()["data"]["group_id"]


async def reply_with(
    session: Any, factory: Any, bot: Any, lines: list[Any], files: list[Any] | None = None
) -> Task:
    """同事引用求助通知回一条图文消息；返回认领到的这条消息。"""
    raw = {
        "header": {"app_id": APP, "event_type": "im.message.receive_v1", "event_id": "ev_1"},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"user_id": "u_recipient"}},
            "message": {
                "message_id": "om_reply",
                "chat_id": "oc_p2p",
                "chat_type": "p2p",
                "message_type": "post",
                "content": json.dumps({"content": [lines], "files": files or []}),
                "parent_id": "om_notification",
                "create_time": str(int(datetime.now(UTC).timestamp() * 1000)),
            },
        },
    }
    message = normalize_event(
        raw,
        bot_id=bot.id,
        app_id=APP,
        bot_open_id="ou_bot",
        gateway_instance="gw",
        now=datetime.now(UTC),
    )
    assert message is not None
    async with factory() as other:
        await enqueue_inbound(other, bot, message, lease_generation=1)
        await other.commit()
    return await claim(session)


async def claim(session: Any) -> Task:
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    task = await tasks.claim(session, lane="normal", instance_id="worker-test")
    await session.commit()
    assert task is not None
    return task


def image(key: str) -> dict[str, str]:
    return {"tag": "img", "image_key": key}


@pytest.mark.parametrize("kind", ["image", "file"])
async def test_a_captioned_attachment_answers_the_question(
    app, client, db_session, db_engine, monkeypatch, tmp_path, feishu, kind
):
    """回一张带说明的截图或一个文件：问的人看到说明和能打开的链接，而不是一条空答复。"""
    monkeypatch.setenv("OBJECT_STORAGE_ROOT", str(tmp_path))
    reset_settings_cache()
    # 接口侧读附件用的目录与 worker 写入的是同一个。
    app.state.settings.object_storage_root = str(tmp_path)
    factory = make_session_factory(db_engine)
    bot, group = await ask_on_feishu(client, db_session, factory, monkeypatch)
    resource = feishu.get(OPEN + "/im/v1/messages/om_reply/resources/res_1").respond(
        200, content=b"some bytes"
    )
    said = {"tag": "text", "text": "就是这个"}
    if kind == "image":
        task = await reply_with(db_session, factory, bot, [said, image("res_1")])
    else:
        attached = {"file_key": "res_1", "file_name": "app.log", "is_folder": False}
        task = await reply_with(db_session, factory, bot, [said], [attached])
    await ChatTaskHandler().run(build_ctx(db_engine, task))
    asked = (await client.get(f"/api/infra/escalations/{group}")).json()["data"]
    assert asked["replies"][0]["media"] == {"type": kind, "status": "pending"}
    # 归这次求助，不当成和员工聊天。
    assert await db_session.scalar(select(ChatSession)) is None

    download = await claim(db_session)
    assert download.kind == "escalation_media"
    await EscalationMediaHandler().run(build_ctx(db_engine, download))
    assert resource.call_count == 1
    sent = resource.calls.last.request
    assert sent.url.params["type"] == kind and sent.headers["authorization"] == "Bearer t-test"
    [reply] = (await client.get(f"/api/infra/escalations/{group}")).json()["data"]["replies"]
    assert reply["media"]["status"] == "ready"
    url = reply["media"]["url"]
    assert reply["content"] == f"就是这个\n{url}"
    opened = await client.get(url)
    assert opened.status_code == 200 and opened.content == b"some bytes"


async def test_several_images_go_to_the_chat_instead_of_a_partial_answer(
    client, db_session, db_engine, monkeypatch, feishu
):
    """一条答复只收一个附件：带两张图的不拿去当答复（会丢一张），照常交给员工处理。"""
    factory = make_session_factory(db_engine)
    bot, _ = await ask_on_feishu(client, db_session, factory, monkeypatch)
    feishu.get(url__startswith=OPEN + "/im/v1/messages/om_reply/resources/").respond(
        200, content=b"\x89PNG\r\n\x1a\n", headers={"content-type": "image/png"}
    )
    feishu.route(host="open.feishu.cn").respond(json={"code": 230002, "msg": "not found"})
    task = await reply_with(db_session, factory, bot, [image("img_a"), image("img_b")])
    relay = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _r: relay.client())
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    async with factory() as session:
        assert (await session.scalar(select(Escalation))).replies == []
        kinds = set(await session.scalars(select(Task.kind)))
    assert "escalation_media" not in kinds
    [request] = relay.requests
    content = request["messages"][-1]["content"]
    assert [part["type"] for part in content].count("image_url") == 2


# ---- 授权链接生成不了 -------------------------------------------------------


SCOPES = [*permissions.MESSAGE_SCOPES, "im:message", "im:message.send_as_user"]
# 卡片上三种说法各自的关键字：缺查询权限、缺代发权限、别的原因。
CANNOT_LIST = "application:application:self_manage"
CANNOT_SEND = "im:message.send_as_user"
TRY_LATER = "请稍后重新发送"


def app_detail(*scopes: str) -> dict[str, Any]:
    """飞书的应用详情：开通了哪些以本人身份使用的权限。"""
    listed = [{"scope": scope, "token_types": ["user"]} for scope in scopes]
    return {"code": 0, "data": {"app": {"scopes": listed}}}


@pytest.mark.parametrize(
    ("detail", "named"),
    [
        ({"code": 99991672, "msg": "no permission"}, CANNOT_LIST),
        (app_detail(*permissions.MESSAGE_SCOPES), CANNOT_SEND),
        (app_detail(*SCOPES), TRY_LATER),
    ],
    ids=["cannot_list_scopes", "cannot_send_as_user", "feishu_refused"],
)
async def test_the_card_says_what_is_missing_when_no_link_can_be_made(
    app, db_session, db_engine, feishu, detail, named
):
    """应用没开通某项权限：卡片写出要管理员开通哪一项；别的原因才是「稍后重试」。"""
    bot, user, _, _, task, _ = await prepare(db_session, app, db_engine)
    feishu.get(f"{OPEN}/application/v6/applications/{APP}").respond(json=detail)
    feishu.post("https://accounts.feishu.cn/oauth/v1/device_authorization").respond(
        400, json={"error": "invalid_scope", "code": 20084}
    )
    assert await press(db_engine, db_session, task) == "personal_authorization_unavailable"
    [card] = await updates(db_session)
    assert [said for said in (CANNOT_LIST, CANNOT_SEND, TRY_LATER) if said in card] == [named]
    # 没有链接可点，授权也没往下走。
    assert "open_url" not in card
    grant = await db_session.get(FeishuPersonalGrant, (bot.id, user.id), populate_existing=True)
    assert grant.status == "selecting" and grant.token_enc is None


async def test_pressing_a_level_again_keeps_the_link_already_on_the_card(
    app, db_session, db_engine, feishu
):
    """连点两次：第二次不把已经换上的授权链接改成「生成不了」。"""
    bot, _, original, event, task, _ = await prepare(db_session, app, db_engine)
    feishu.get(f"{OPEN}/application/v6/applications/{APP}").respond(json=app_detail(*SCOPES))
    feishu.post("https://accounts.feishu.cn/oauth/v1/device_authorization").respond(
        json={
            "device_code": "secret",
            "verification_uri_complete": "https://accounts.feishu.cn/verify",
            "expires_in": 600,
        }
    )
    assert await press(db_engine, db_session, task) == "personal_authorization_pending"
    again = Task(
        bot_id=bot.id,
        kind="card_action",
        lane="fast",
        payload=task.payload,
        session_key=task.session_key,
        inbound_event_id=event.id,
        status="running",
    )
    db_session.add(again)
    await db_session.commit()
    assert await press(db_engine, db_session, again) == "expired"
    [card] = await updates(db_session)
    assert "前往飞书授权" in card and "open_url" in card


# ---- 定时任务的确认卡 -------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "status", "shown"),
    [("confirm", "submitted", "已创建定时任务"), ("cancel", "cancelled", "已取消")],
    ids=["confirmed", "cancelled"],
)
async def test_pressing_a_settled_schedule_card_changes_nothing(
    client, app, db_session, db_engine, first, status, shown
):
    """处理过的卡片再点一下：不改成「已过期，没有创建」，也不会多建或补建一个任务。"""
    bot, _, origin, _ = await propose(client, app, db_session)
    state = await db_session.scalar(select(InteractionState))
    await press(db_engine, db_session, await click(db_session, bot, origin, first, state.id))
    for verb in ("confirm", "cancel"):
        pressed = await click(db_session, bot, origin, verb, state.id)
        assert await press(db_engine, db_session, pressed) == "expired"
    await db_session.refresh(state)
    assert state.status == status
    [card] = await updates(db_session)
    assert shown in card
    jobs = await db_session.scalar(select(func.count()).select_from(CronJob))
    assert jobs == (1 if first == "confirm" else 0)


async def wait_until_blocked(session: Any) -> None:
    """等到这个库里有一条连接在等锁。"""
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    async with asyncio.timeout(10):
        while not await session.scalar(waiting):  # noqa: ASYNC110 等的是别的连接，没有事件可等
            # 同一个事务里反复查只会看到第一次的快照。
            await session.rollback()
            await asyncio.sleep(0.01)


async def test_a_schedule_is_refused_when_access_ends_during_the_click(
    client, app, db_session, db_engine
):
    """点确认的同时账号被停用：等那边提交后按新状态判断，说清没有创建，不报错也不建任务。"""
    bot, user, origin, _ = await propose(client, app, db_session)
    state = await db_session.scalar(select(InteractionState))
    pressed = await click(db_session, bot, origin, "confirm", state.id)
    factory: Callable[[], Any] = make_session_factory(db_engine)
    async with factory() as admin, factory() as watcher:
        await admin.execute(update(User).where(User.id == user.id).values(status="disabled"))
        running = asyncio.create_task(CardActionHandler().run(build_ctx(db_engine, pressed)))
        try:
            await wait_until_blocked(watcher)
            await admin.commit()
            await asyncio.wait_for(running, 10)
        finally:
            running.cancel()
    done = await db_session.get(Task, pressed.id, populate_existing=True)
    assert done.status == "succeeded" and done.result == {"card": "personal_schedule_rejected"}
    [card] = await updates(db_session)
    assert "没有创建「未读汇总」" in card and "不能使用这个机器人的定时任务" in card
    assert await db_session.scalar(select(CronJob)) is None
    await db_session.refresh(state)
    assert state.status == "cancelled"
