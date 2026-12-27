import asyncio
import base64
import time

import httpx
import pytest
from sqlalchemy import func, select, text, update

from coreman.core.bus import outbox
from coreman.core.crypto import Cipher
from coreman.core.db.models import OutboxItem, PlatformApp, UserIdentity
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuError
from coreman.core.platforms.wecom import WeComError
from coreman.runtime.scheduler import notifications
from tests.api.conftest import MASTER_KEY, login_as
from tests.api.test_infra_actions import signed


async def setup_recipient(client, db_session):
    user = await login_as(client, db_session, role="platform_admin")
    secret = (
        await client.post(
            "/api/admin/api-clients",
            json={"app_key": "actions", "name": "Notify", "scopes": ["notify"]},
        )
    ).json()["data"]["secret"]
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    app = PlatformApp(
        platform="wecom",
        name="Notify",
        capabilities=["notify"],
        corp_id="ww1",
        app_id="1000001",
        secret_enc=cipher.encrypt("synthetic-secret", "platform_apps.secret_enc"),
    )
    db_session.add_all(
        [app, UserIdentity(user_id=user.id, platform="wecom", platform_user_id="recipient")]
    )
    await db_session.commit()
    return user, secret, cipher


async def test_notification_dedupe_and_worker_retry_without_direct_api_send(
    client, db_session, db_engine, monkeypatch
):
    user, secret, cipher = await setup_recipient(client, db_session)
    body = {"wework_user_id": "recipient", "content": "提醒", "request_id": "n1"}
    path = "/api/infra/notify/user"
    for _ in range(2):
        r = await client.post(path, json=body, headers=signed(path, body, secret))
        assert r.status_code == 200, r.text
    item = (await db_session.execute(select(OutboxItem))).scalar_one()
    assert item.status == "pending" and item.bot_id is None and item.kind == "notify"
    factory = make_session_factory(db_engine)

    async def failure(*args):
        raise httpx.ConnectError("url includes synthetic-private-secret")

    monkeypatch.setattr(notifications, "send_notification", failure)
    assert await notifications.deliver_one(factory, cipher)
    await db_session.refresh(item)
    assert item.attempts == 1 and item.status == "pending" and item.last_error == "ConnectError"
    assert not await notifications.deliver_one(factory, cipher)
    await db_session.execute(update(OutboxItem).values(not_before=func.now()))
    await db_session.commit()
    sent = []

    async def success(session, row, cipher):
        sent.append(row.id)
        await asyncio.sleep(0.05)

    monkeypatch.setattr(notifications, "send_notification", success)
    results = await asyncio.gather(
        notifications.deliver_one(factory, cipher), notifications.deliver_one(factory, cipher)
    )
    assert sorted(results) == [False, True] and sent == [item.id]
    await db_session.refresh(item)
    assert item.status == "sent"


async def test_giving_up_a_notification_leaves_a_log_line(
    client, db_session, db_engine, monkeypatch
):
    from structlog.testing import capture_logs

    from coreman.core.platforms.feishu import FeishuError

    user, secret, cipher = await setup_recipient(client, db_session)
    body = {"wework_user_id": "recipient", "content": "提醒", "request_id": "n2"}
    path = "/api/infra/notify/user"
    assert (
        await client.post(path, json=body, headers=signed(path, body, secret))
    ).status_code == 200
    factory = make_session_factory(db_engine)

    async def denied(*args):
        raise FeishuError(99991672, "HTTP failure")

    monkeypatch.setattr(notifications, "send_notification", denied)
    with capture_logs() as logs:
        # 重试用尽之前不出声，放弃的那一次才留日志。
        while True:
            await db_session.execute(update(OutboxItem).values(not_before=func.now()))
            await db_session.commit()
            assert await notifications.deliver_one(factory, cipher)
            item = (await db_session.execute(select(OutboxItem))).scalar_one()
            await db_session.refresh(item)
            if item.status == "failed":
                break
            assert [log for log in logs if log["event"] == "notify_failed"] == []
    (line,) = [log for log in logs if log["event"] == "notify_failed"]
    assert line["outbox_id"] == item.id and line["error"] == "Feishu 99991672: HTTP failure"


async def test_notification_rechecks_disabled_recipient_and_rejects_broadcast(
    client, db_session, db_engine
):
    user, secret, cipher = await setup_recipient(client, db_session)
    path = "/api/infra/notify/user"
    body = {"user_login": user.login_name, "content": "提醒"}
    assert (
        await client.post(path, json=body, headers=signed(path, body, secret))
    ).status_code == 200
    user.status = "disabled"
    await db_session.commit()
    assert await notifications.deliver_one(make_session_factory(db_engine), cipher)
    item = (await db_session.execute(select(OutboxItem))).scalar_one()
    assert item.status == "pending" and item.attempts == 1 and "停用" in item.last_error
    for recipient in ("@all", "user1|user2"):
        body = {"platform_user_id": recipient, "content": "提醒"}
        assert (
            await client.post(path, json=body, headers=signed(path, body, secret))
        ).status_code == 422


async def queue_notices(client, secret, *contents):
    path = "/api/infra/notify/user"
    for content in contents:
        body = {"wework_user_id": "recipient", "content": content, "request_id": content}
        r = await client.post(path, json=body, headers=signed(path, body, secret))
        assert r.status_code == 200, r.text


async def notices(factory):
    async with factory() as session:
        rows = await session.scalars(select(OutboxItem).order_by(OutboxItem.id))
        return [(row.payload["content"], row.status, row.attempts) for row in rows]


async def test_unexpected_error_in_one_notification_does_not_block_the_next(
    client, db_session, db_engine, monkeypatch
):
    from structlog.testing import capture_logs

    _, secret, cipher = await setup_recipient(client, db_session)
    await queue_notices(client, secret, "坏的", "好的")
    factory = make_session_factory(db_engine)
    sent = []

    async def send(session, row, cipher):
        if row.payload["content"] == "坏的":
            [].get("errcode")  # 群机器人回了一个 JSON 数组
        sent.append(row.payload["content"])

    monkeypatch.setattr(notifications, "send_notification", send)
    assert await notifications.deliver_one(factory, cipher)
    assert await notifications.deliver_one(factory, cipher)
    assert sent == ["好的"]
    assert await notices(factory) == [("坏的", "pending", 1), ("好的", "sent", 0)]
    assert not await notifications.deliver_one(factory, cipher)  # 坏的那条已经推迟
    with capture_logs() as logs:
        for _ in range(5):
            await db_session.execute(update(OutboxItem).values(not_before=func.now()))
            await db_session.commit()
            assert await notifications.deliver_one(factory, cipher)
    assert (await notices(factory))[0] == ("坏的", "failed", 6)
    assert [log["error"] for log in logs if log["event"] == "notify_failed"] == ["AttributeError"]


async def test_database_error_while_sending_only_fails_that_notification(
    client, db_session, db_engine, monkeypatch
):
    _, secret, cipher = await setup_recipient(client, db_session)
    await queue_notices(client, secret, "坏的", "好的")
    factory = make_session_factory(db_engine)

    async def send(session, row, cipher):
        if row.payload["content"] == "坏的":
            row.payload = {**row.payload, "_feishu_message_id": "om_1"}
            await session.flush()
            await session.execute(text("SELECT 1/0"))

    monkeypatch.setattr(notifications, "send_notification", send)
    assert await notifications.deliver_one(factory, cipher)
    assert await notifications.deliver_one(factory, cipher)
    assert await notices(factory) == [("坏的", "pending", 1), ("好的", "sent", 0)]


@pytest.mark.parametrize(
    "refusal",
    [FeishuError(99991400, retry_after=40), WeComError(45009, "freq"), WeComError(45033, "busy")],
    ids=["feishu", "wecom-frequency", "wecom-concurrency"],
)
async def test_rate_limited_notification_waits_without_counting_as_failure(
    client, db_session, db_engine, monkeypatch, refusal
):
    _, secret, cipher = await setup_recipient(client, db_session)
    await queue_notices(client, secret, "提醒")
    factory = make_session_factory(db_engine)

    async def limited(*args):
        raise refusal

    monkeypatch.setattr(notifications, "send_notification", limited)
    for _ in range(8):
        assert await notifications.deliver_one(factory, cipher)
        assert await notices(factory) == [("提醒", "pending", 0)]
        assert not await notifications.deliver_one(factory, cipher)
        await db_session.execute(update(OutboxItem).values(not_before=func.now()))
        await db_session.commit()

    async def success(*args):
        pass

    monkeypatch.setattr(notifications, "send_notification", success)
    assert await notifications.deliver_one(factory, cipher)
    assert await notices(factory) == [("提醒", "sent", 0)]


async def test_feishu_app_can_be_used_and_is_the_one_that_sends(
    client, db_session, db_engine, monkeypatch
):
    from coreman.core.platforms.feishu import FeishuClient

    user, secret, cipher = await setup_recipient(client, db_session)
    apps = [
        PlatformApp(
            platform="feishu",
            name=name,
            capabilities=["notify"],
            app_id=f"cli_{name}",
            secret_enc=cipher.encrypt("synthetic-secret", "platform_apps.secret_enc"),
        )
        for name in ("one", "two")
    ]
    db_session.add_all(
        [*apps, UserIdentity(user_id=user.id, platform="feishu", platform_user_id="fs_user")]
    )
    await db_session.commit()
    path = "/api/infra/notify/user"
    body = {"user_login": user.login_name, "platform": "feishu", "content": "提醒"}
    unclear = await client.post(path, json=body, headers=signed(path, body, secret))
    assert unclear.status_code == 409  # 两个应用，没说用哪个
    body["platform_app_id"] = str(apps[1].id)
    r = await client.post(path, json=body, headers=signed(path, body, secret))
    assert r.status_code == 200, r.text
    sent = []

    async def notify_user(self, user_id, content, **kwargs):
        sent.append((self.app_id, user_id, content))
        return "om_1"

    monkeypatch.setattr(FeishuClient, "notify_user", notify_user)
    assert await notifications.deliver_one(make_session_factory(db_engine), cipher)
    assert sent == [("cli_two", "fs_user", "提醒")]
    assert (await notices(make_session_factory(db_engine)))[0][1] == "sent"


async def test_unknown_recipient_and_incomplete_app_are_refused(client, db_session):
    _, secret, _ = await setup_recipient(client, db_session)
    path = "/api/infra/notify/user"
    body = {"wework_user_id": "nobody", "content": "提醒"}
    r = await client.post(path, json=body, headers=signed(path, body, secret))
    assert r.status_code == 404
    await db_session.execute(update(PlatformApp).values(app_id="not-a-number"))
    await db_session.commit()
    body = {"wework_user_id": "recipient", "content": "提醒"}
    r = await client.post(path, json=body, headers=signed(path, body, secret))
    assert r.status_code == 409


async def test_wecom_notification_is_given_up_after_half_an_hour_of_rate_limiting(
    client, db_session, db_engine, monkeypatch
):
    _, secret, cipher = await setup_recipient(client, db_session)
    await queue_notices(client, secret, "提醒")
    factory = make_session_factory(db_engine)

    async def limited(*args):
        raise WeComError(45009, "api freq out of limit")

    monkeypatch.setattr(notifications, "send_notification", limited)
    for minutes, expected in ((29, "pending"), (30, "failed")):
        async with factory() as session:
            row = (await session.scalars(select(OutboxItem))).one()
            row.payload = {**row.payload, outbox.LIMITED_SINCE: time.time() - minutes * 60}
            row.not_before = func.now()
            await session.commit()
        assert await notifications.deliver_one(factory, cipher)
        assert [status for _, status, _ in await notices(factory)] == [expected]
    async with factory() as session:
        error = (await session.scalars(select(OutboxItem.last_error))).one()
    assert "45009" in error and "持续限流，已放弃" in error
