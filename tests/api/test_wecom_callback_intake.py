"""企微回调收信：谁的回复算数、哪个地址可用、什么样的报文拒收或直接回成功。"""

from __future__ import annotations

import hashlib
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from xml.sax.saxutils import escape

import pytest
from sqlalchemy import select, update

from coreman.api.routers import wecom_app_callback
from coreman.core.db.models import (
    AuthNonce,
    Escalation,
    OutboxItem,
    PlatformApp,
    Task,
    UserIdentity,
)
from coreman.core.wecom.callback_crypto import MAX_BODY
from tests.api.test_escalations import setup
from tests.unit.test_callback_crypto import AES_KEY, encrypted_message

LEGACY = ["/weixin/app/callback", "/callbacks/wecom/app"]


def _sealed(plain: bytes) -> tuple[dict[str, str], str]:
    """企业微信签过名的查询参数，和加密后的内容。"""
    now = str(int(time.time()))
    encrypted, _ = encrypted_message(plain)
    parts = "".join(sorted(("token", now, "nonce", encrypted)))
    signature = hashlib.sha1(parts.encode()).hexdigest()
    return {"msg_signature": signature, "timestamp": now, "nonce": "nonce"}, encrypted


def _message(**changes: str | None) -> dict[str, str]:
    """一条合格的文字消息；传 None 表示不带这个字段。"""
    fields: dict[str, str | None] = {
        "ToUserName": "ww-test",
        "AgentID": "1000001",
        "FromUserName": "recipient",
        "MsgType": "text",
        "Content": "收到",
        "MsgId": "m-1",
        "CreateTime": str(int(time.time())),
    }
    return {k: v for k, v in (fields | changes).items() if v is not None}


async def _push(client: Any, path: str, message: dict[str, str]) -> Any:
    inner = "".join(f"<{k}>{escape(v)}</{k}>" for k, v in message.items())
    query, encrypted = _sealed(f"<xml>{inner}</xml>".encode())
    body = f"<xml><Encrypt>{encrypted}</Encrypt></xml>"
    return await client.post(path, params=query, content=body)


async def _challenge(client: Any, path: str) -> Any:
    query, encrypted = _sealed(b"challenge")
    return await client.get(path, params=query | {"echostr": encrypted})


async def _ask(client: Any, session: Any, bot: Any) -> None:
    """建一条求助，并且通知已经送到对方。"""
    body = {"bot_key": bot.bot_key, "to_user_id": "recipient", "question": "请确认"}
    created = await client.post("/api/infra/escalations", json=body)
    assert created.status_code == 200, created.text
    await session.execute(update(OutboxItem).values(status="sent"))
    await session.commit()


async def _replies(session: Any) -> list[str]:
    replies = (await session.scalars(select(Escalation.replies))).one()
    return [reply["content"] for reply in replies]


async def _receipts(session: Any) -> list[str]:
    """去重表里记下的回调；拒收和忽略的都不该留下。"""
    rows = await session.scalars(
        select(AuthNonce.value).where(AuthNonce.kind == "wecom_app_callback")
    )
    return list(rows)


def _callback_app(cipher: Any, name: str, **changes: Any) -> PlatformApp:
    values: dict[str, Any] = {
        "platform": "wecom",
        "name": name,
        "capabilities": ["callback"],
        "corp_id": "ww-test",
        "app_id": "1000002",
        "secret_enc": cipher.encrypt("unused", "platform_apps.secret_enc"),
        "callback_token_enc": cipher.encrypt("token", "platform_apps.callback_token_enc"),
        "callback_aes_key_enc": cipher.encrypt(AES_KEY, "platform_apps.callback_aes_key_enc"),
    }
    return PlatformApp(**(values | changes))


def _disabled(user: Any, _: UserIdentity) -> None:
    user.status = "disabled"


def _bootstrap(user: Any, _: UserIdentity) -> None:
    user.source = "bootstrap"


def _bound_elsewhere(_: Any, identity: UserIdentity) -> None:
    identity.platform = "feishu"


def _unbound(_: Any, identity: UserIdentity) -> None:
    identity.platform_user_id = "someone-else"


@pytest.mark.parametrize("change", [_disabled, _bootstrap, _bound_elsewhere, _unbound])
async def test_only_an_active_bound_member_can_answer(
    client: Any, db_session: Any, change: Callable[[Any, UserIdentity], None]
) -> None:
    bot, recipient, app, _ = await setup(client, db_session)
    await _ask(client, db_session, bot)
    path = f"/api/callbacks/wecom/{app.id}"
    identity = (
        await db_session.scalars(select(UserIdentity).where(UserIdentity.user_id == recipient.id))
    ).one()
    original = (recipient.status, recipient.source)

    change(recipient, identity)
    await db_session.commit()
    refused = await _push(client, path, _message())
    assert refused.status_code == 403
    assert refused.json()["message"] == "回调用户不存在或已停用"
    assert await _replies(db_session) == [] and await _receipts(db_session) == []

    # 同一条消息换回在职且已绑定的状态就能收下：拒收没有把消息标识占掉。
    recipient.status, recipient.source = original
    identity.platform, identity.platform_user_id = "wecom", "recipient"
    await db_session.commit()
    accepted = await _push(client, path, _message())
    assert accepted.status_code == 200 and accepted.text == "success", accepted.text
    assert await _replies(db_session) == ["收到"]


@pytest.mark.parametrize("path", LEGACY)
async def test_old_addresses_work_while_there_is_one_callback_app(
    client: Any, db_session: Any, path: str
) -> None:
    bot, _, _, cipher = await setup(client, db_session)
    # 停用的、没开回调的、飞书的都不算「另一个回调应用」。
    db_session.add_all(
        [
            _callback_app(cipher, "停用", enabled=False),
            _callback_app(cipher, "只发通知", capabilities=["notify"]),
            _callback_app(cipher, "飞书", platform="feishu"),
        ]
    )
    await db_session.commit()
    await _ask(client, db_session, bot)

    verified = await _challenge(client, path)
    assert verified.status_code == 200 and verified.content == b"challenge", verified.text
    pushed = await _push(client, path, _message())
    assert pushed.status_code == 200 and pushed.text == "success", pushed.text
    assert await _replies(db_session) == ["收到"]


@pytest.mark.parametrize("path", LEGACY)
async def test_several_callback_apps_need_their_own_addresses(
    client: Any, db_session: Any, path: str
) -> None:
    bot, _, app, cipher = await setup(client, db_session)
    # 两个应用的密钥一样，随便挑中哪一个都解得开；要靠「不唯一」来拒绝。
    second = _callback_app(cipher, "第二个")
    db_session.add(second)
    await db_session.commit()
    await _ask(client, db_session, bot)

    for refused in (await _challenge(client, path), await _push(client, path, _message())):
        assert refused.status_code == 403
        assert refused.json()["message"] == "回调应用不可用或不唯一"
    assert await _replies(db_session) == []

    for own in (app, second):
        assert (await _challenge(client, f"/api/callbacks/wecom/{own.id}")).status_code == 200
    pushed = await _push(client, f"/api/callbacks/wecom/{app.id}", _message())
    assert pushed.status_code == 200, pushed.text
    assert await _replies(db_session) == ["收到"]


@pytest.mark.parametrize(
    "field", ["corp_id", "app_id", "callback_token_enc", "callback_aes_key_enc"]
)
async def test_app_with_missing_settings_is_refused(
    client: Any, db_session: Any, field: str
) -> None:
    _, _, app, _ = await setup(client, db_session)
    setattr(app, field, None)
    await db_session.commit()
    path = f"/api/callbacks/wecom/{app.id}"
    # 应用没填 AgentID 时，报文里也不带 AgentID，免得「两边都空」被当成对得上。
    message = _message(AgentID=None if field == "app_id" else "1000001")
    for refused in (await _challenge(client, path), await _push(client, path, message)):
        assert refused.status_code == 403
        assert refused.json()["message"] == "回调配置不完整"
    assert await _receipts(db_session) == []


async def test_oversized_body_is_cut_off_while_still_arriving(client: Any, db_session: Any) -> None:
    _, _, app, _ = await setup(client, db_session)
    path = f"/api/callbacks/wecom/{app.id}"
    query, _ = _sealed(b"<xml/>")
    chunk, sent = b"x" * 65536, 0

    async def endless() -> AsyncIterator[bytes]:
        nonlocal sent
        while sent < 4 * MAX_BODY:
            sent += len(chunk)
            yield chunk

    client.auth = None  # 企业微信不带我们的签名；签名器也读不了流式正文
    refused = await client.post(path, params=query, content=endless())
    assert refused.status_code == 413
    # 超过上限就不再往下收，不会先把整份请求读进内存。
    assert sent <= MAX_BODY + 2 * len(chunk)
    # 刚好等于上限的不算过大，只是内容不对。
    exact = await client.post(path, params=query, content=b"x" * MAX_BODY)
    assert exact.status_code == 403


async def test_malformed_xml_is_refused(client: Any, db_session: Any) -> None:
    _, _, app, _ = await setup(client, db_session)
    path = f"/api/callbacks/wecom/{app.id}"
    query, encrypted = _sealed(b"not xml at all")
    for body in ("not xml at all", f"<xml><Encrypt>{encrypted}</Encrypt></xml>"):
        refused = await client.post(path, params=query, content=body)
        assert refused.status_code == 403
        assert refused.json()["message"] == "回调报文无效"


@pytest.mark.parametrize(
    "message",
    [
        # 进入应用、点菜单这类事件本来就没有消息标识。
        {"MsgType": "event", "Event": "enter_agent", "MsgId": None, "Content": None},
        {"MsgType": "location", "Label": "会议室", "Content": None},
        {"Content": " \n\t "},
        {"Content": "长" * 16001},
    ],
    ids=["event", "location", "blank", "too-long"],
)
async def test_messages_that_are_not_answers_are_acknowledged_and_dropped(
    client: Any, db_session: Any, message: dict[str, str | None]
) -> None:
    bot, _, app, _ = await setup(client, db_session)
    await _ask(client, db_session, bot)
    result = await _push(client, f"/api/callbacks/wecom/{app.id}", _message(**message))
    # 不回成功，企业微信会反复重推。
    assert result.status_code == 200 and result.text == "success", result.text
    assert await _replies(db_session) == [] and await _receipts(db_session) == []


@pytest.mark.parametrize(
    ("message", "status", "reason"),
    [
        ({"MsgId": None}, 403, "回调缺少消息标识或时间"),
        ({"MsgId": "9" * 129}, 403, "回调缺少消息标识或时间"),
        ({"CreateTime": None}, 403, "回调缺少消息标识或时间"),
        ({"CreateTime": "yesterday"}, 403, "回调缺少消息标识或时间"),
        ({"CreateTime": "１７０００００００"}, 403, "回调缺少消息标识或时间"),
        ({"CreateTime": "1700000000000"}, 403, "回调缺少消息标识或时间"),
        ({"CreateTime": "999999999999"}, 403, "回调消息时间无效"),
        ({"MsgType": "image", "MediaId": None}, 422, "媒体回调缺少有效 MediaId"),
        ({"MsgType": "file", "MediaId": ""}, 422, "媒体回调缺少有效 MediaId"),
        ({"MsgType": "voice", "MediaId": "m" * 513}, 422, "媒体回调缺少有效 MediaId"),
    ],
)
async def test_incomplete_messages_are_refused_without_a_trace(
    client: Any, db_session: Any, message: dict[str, str | None], status: int, reason: str
) -> None:
    bot, _, app, _ = await setup(client, db_session)
    await _ask(client, db_session, bot)
    refused = await _push(client, f"/api/callbacks/wecom/{app.id}", _message(**message))
    assert refused.status_code == status, refused.text
    assert refused.json()["message"] == reason
    assert await _replies(db_session) == [] and await _receipts(db_session) == []


@pytest.mark.parametrize(
    ("message", "reply"),
    [
        ({"Content": "长" * 16000, "MsgId": "9" * 128}, "长" * 16000),
        ({"MsgType": "image", "MediaId": "m" * 512, "Content": None}, "[image]"),
        ({"MsgType": "voice", "MediaId": "media-1", "Content": None}, "[voice]"),
        ({"MsgType": "video", "MediaId": "media-1", "Content": None}, "[video]"),
        ({"MsgType": "file", "MediaId": "media-1", "Content": None}, "[file]"),
    ],
    ids=["longest-text", "image", "voice", "video", "file"],
)
async def test_every_kind_of_answer_is_kept_up_to_the_limits(
    client: Any, db_session: Any, message: dict[str, str | None], reply: str
) -> None:
    bot, _, app, _ = await setup(client, db_session)
    await _ask(client, db_session, bot)
    result = await _push(client, f"/api/callbacks/wecom/{app.id}", _message(**message))
    assert result.status_code == 200, result.text
    assert await _replies(db_session) == [reply]
    # 媒体要另外排一条下载任务，AI 员工才拿得到文件。
    queued = [
        (payload["media_type"], payload["media_id"])
        for payload in await db_session.scalars(
            select(Task.payload).where(Task.kind == "escalation_media")
        )
    ]
    media_id = message.get("MediaId")
    assert queued == ([(message["MsgType"], media_id)] if media_id else [])


@pytest.mark.parametrize(
    ("age", "accepted"), [(600, True), (601, False), (-600, True), (-601, False)]
)
async def test_messages_ten_minutes_off_are_expired(
    client: Any, db_session: Any, monkeypatch: pytest.MonkeyPatch, age: int, accepted: bool
) -> None:
    _, _, app, _ = await setup(client, db_session)
    now = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(wecom_app_callback, "utcnow", lambda: now)
    sent_at = now - timedelta(seconds=age)
    result = await _push(
        client,
        f"/api/callbacks/wecom/{app.id}",
        _message(CreateTime=str(int(sent_at.timestamp()))),
    )
    assert result.status_code == (200 if accepted else 403), result.text
    assert accepted or result.json()["message"] == "回调消息已过期"
    assert await _receipts(db_session) == ([f"{app.id}:m-1"] if accepted else [])
