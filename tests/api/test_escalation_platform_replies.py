"""求助的回复从平台回来：飞书引用回复的附件走完整条路；企微回调内容坏了干净拒绝。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.bus import instances, tasks
from coreman.core.config import reset_settings_cache
from coreman.core.db.models import (
    AuthNonce,
    ChatSession,
    Escalation,
    OutboxItem,
    Task,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuClient
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from coreman.runtime.gateway_feishu.inbound import normalize_event
from coreman.runtime.scheduler.notifications import deliver_one
from coreman.runtime.worker import escalation_media
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from coreman.runtime.worker.escalation_media import EscalationMediaHandler
from tests.api.test_escalations import callback_body, setup
from tests.integration.worker_helpers import build_ctx

APP = "cli_test"


async def _asked_on_feishu(client: Any, session: Any, factory: Any, monkeypatch: Any) -> Any:
    """在飞书上向同事求助，通知已经送到；返回这条求助与 bot、解密器。"""
    bot, recipient, app, cipher = await setup(client, session)
    bot.platform = "feishu"
    bot.credentials_enc = encrypt_json(
        cipher, {"app_id": APP, "app_secret": "synthetic"}, CREDENTIALS_AAD
    )
    app.platform, app.app_id, app.corp_id = "feishu", APP, None
    session.add(
        UserIdentity(user_id=recipient.id, platform="feishu", platform_user_id="u_recipient")
    )
    await session.commit()
    body = {"bot_key": bot.bot_key, "platform": "feishu", "question": "请给附件"}
    created = await client.post(
        "/api/infra/escalations", json={**body, "target_user_ids": [str(recipient.id)]}
    )
    assert created.status_code == 200, created.text

    async def notify(*args: Any, **kwargs: Any) -> str:
        return "om_notification"

    monkeypatch.setattr(FeishuClient, "notify_user", notify)
    assert await deliver_one(factory, cipher)
    return bot, cipher, created.json()["data"]["group_id"]


async def _claim(session: Any) -> Task:
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    task = await tasks.claim(session, lane="normal", instance_id="worker-test")
    await session.commit()
    assert task is not None
    return task


CONTENT = {
    "image": {"image_key": "image_x"},
    "file": {"file_key": "file_x", "file_name": "a.pdf"},
    # 图文混排：一张图加一句说明。
    "post": {
        "content": [[{"tag": "img", "image_key": "image_x"}, {"tag": "text", "text": "见截图"}]]
    },
}


def _quoted_reply(kind: str, mid: str) -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "header": {"app_id": APP, "event_type": "im.message.receive_v1", "event_id": f"ev_{mid}"},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"user_id": "u_recipient"}},
            "message": {
                "message_id": mid,
                "chat_id": "oc_p2p",
                "chat_type": "p2p",
                "message_type": kind,
                "content": json.dumps(CONTENT[kind]),
                "parent_id": "om_notification",
                "create_time": str(int(now.timestamp() * 1000)),
            },
        },
    }


@pytest.mark.parametrize(
    ("kinds", "status"),
    [(["image"], 200), (["file"], 200), (["post", "file"], 200), (["file"], 400)],
    ids=["image", "file", "captioned-image-then-file", "refused"],
)
async def test_attachment_replied_on_feishu_reaches_the_asker(
    app, client, db_session, db_engine, monkeypatch, tmp_path, kinds, status
):
    # 接口侧读附件用的目录与 worker 写入的目录是同一个。
    monkeypatch.setenv("OBJECT_STORAGE_ROOT", str(tmp_path))
    reset_settings_cache()
    app.state.settings.object_storage_root = str(tmp_path)
    factory = make_session_factory(db_engine)
    bot, cipher, group = await _asked_on_feishu(client, db_session, factory, monkeypatch)
    requests: list[httpx.Request] = []

    def feishu(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            assert json.loads(request.content) == {"app_id": APP, "app_secret": "unused"}
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        requests.append(request)
        if status != 200:
            return httpx.Response(status, json={"code": 234003, "msg": "expired"})
        return httpx.Response(200, content=b"attachment " * 20_000)

    class Client(FeishuClient):
        def __init__(self, app_id: str, secret: str) -> None:
            transport = httpx.MockTransport(feishu)
            http = httpx.AsyncClient(base_url="https://open.feishu.cn", transport=transport)
            super().__init__(app_id, secret, http=http)

    monkeypatch.setattr(escalation_media, "FeishuClient", Client)
    async with factory() as session:
        for index, kind in enumerate(kinds):
            message = normalize_event(
                _quoted_reply(kind, f"om_reply{index}"),
                bot_id=bot.id,
                app_id=APP,
                bot_open_id="ou_bot",
                gateway_instance="gw",
                now=datetime.now(UTC),
            )
            assert message is not None
            await enqueue_inbound(session, bot, message, lease_generation=1)
        await session.commit()
    ran = []
    for _ in range(2 * len(kinds)):  # 每条回复先记下来，再单独下载附件
        task = await _claim(db_session)
        ran.append(task.kind)
        ctx = build_ctx(db_engine, task)
        ctx.cipher = cipher
        if task.kind == "escalation_media":
            await EscalationMediaHandler().run(ctx)
            continue
        await ChatTaskHandler().run(ctx)
        await ctx.chat_logs.drain(5)
        # 引用求助通知的回复只归这次求助，不当成和员工聊天。
        async with factory() as session:
            assert await session.scalar(select(ChatSession)) is None
            replies = (await session.scalar(select(Escalation))).replies
            assert replies[-1]["media"]["status"] == "pending"
    assert sorted(ran) == ["chat"] * len(kinds) + ["escalation_media"] * len(kinds)

    resources = {"image": "image", "post": "image", "file": "file"}
    assert sorted((r.url.path, r.url.params["type"]) for r in requests) == [
        (f"/open-apis/im/v1/messages/om_reply{index}/resources/{resource}_x", resource)
        for index, resource in enumerate(resources[kind] for kind in kinds)
    ]
    data = (await client.get(f"/api/infra/escalations/{group}")).json()["data"]
    replies = data["replies"]
    assert [reply["media"]["type"] for reply in replies] == [resources[kind] for kind in kinds]
    if status != 200:
        # 下载不下来就说清楚，不把飞书的错误内容当附件存下来；也请回复的人改用文字。
        [reply] = replies
        assert reply["media"]["status"] == "failed" and "url" not in reply["media"]
        notices = await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.contains(":media_failed_"))
        )
        [notice] = notices
        assert notice.target["platform_user_id"] == "u_recipient"
        assert "媒体下载失败" in notice.payload["content"]
        return
    for kind, reply in zip(kinds, replies, strict=True):
        assert reply["media"]["status"] == "ready"
        assert reply["content"].startswith("见截图\n") == (kind == "post")
        downloaded = await client.get(reply["media"]["url"])
        assert downloaded.status_code == 200 and downloaded.content == b"attachment " * 20_000


@pytest.mark.parametrize(
    "raw",
    [b"<xml><Encrypt>abc", b"", b"<xml><Encrypt>\xff\xfe</Encrypt></xml>", b"\x00\x01"],
    ids=["truncated", "empty", "not-utf8", "binary"],
)
async def test_unreadable_wecom_callback_is_refused_not_a_server_error(client, db_session, raw):
    _, _, app, _ = await setup(client, db_session)
    query, valid = callback_body(app)
    path = f"/api/callbacks/wecom/{app.id}"
    response = await client.post(path, params=query, content=raw)
    assert response.status_code == 403
    assert response.json()["message"] == "回调报文无效"
    assert await db_session.scalar(select(AuthNonce)) is None
    # 同一个应用的正常回调照收。
    assert (await client.post(path, params=query, content=valid)).text == "success"
