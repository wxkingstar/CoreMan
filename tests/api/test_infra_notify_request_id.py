"""通知接口的请求号只能对应一条通知：同号换了内容要报冲突，不能悄悄丢掉第二条。"""

import pytest
from sqlalchemy import select

from coreman.core.db.models import OutboxItem, UserIdentity
from tests.api.conftest import login_as
from tests.api.test_infra_actions import signed
from tests.api.test_infra_notify import setup_recipient

PATH = "/api/infra/notify/user"


@pytest.mark.parametrize(
    "changed",
    [{"content": "改成别的内容"}, {"msgtype": "text"}, {"wework_user_id": "colleague"}],
    ids=["content", "format", "recipient"],
)
async def test_reusing_a_request_id_for_another_notification_conflicts(client, db_session, changed):
    _, secret, _ = await setup_recipient(client, db_session)
    mate = await login_as(client, db_session)
    db_session.add(UserIdentity(user_id=mate.id, platform="wecom", platform_user_id="colleague"))
    await db_session.commit()
    body = {"wework_user_id": "recipient", "content": "库存不足", "request_id": "alert-1"}
    first = await client.post(PATH, json=body, headers=signed(PATH, body, secret))
    assert first.status_code == 200, first.text

    reused = {**body, **changed}
    conflict = await client.post(PATH, json=reused, headers=signed(PATH, reused, secret))
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["message"] == "request_id 已用于不同的通知内容"
    [item] = (await db_session.scalars(select(OutboxItem))).all()
    assert item.id == first.json()["data"]["outbox_id"]
    assert item.target["platform_user_id"] == "recipient"
    assert item.payload == {"content": "库存不足", "msgtype": "markdown"}

    # 换一个请求号就是另一条通知。
    fresh = {**reused, "request_id": "alert-2"}
    accepted = await client.post(PATH, json=fresh, headers=signed(PATH, fresh, secret))
    assert accepted.status_code == 200, accepted.text
    assert len((await db_session.scalars(select(OutboxItem))).all()) == 2


async def test_repeating_a_delivered_notification_is_accepted(client, db_session):
    """发出去之后平台在载荷里记了飞书消息号：调用方没收到应答再报一次，还是同一条。"""
    _, secret, _ = await setup_recipient(client, db_session)
    body = {"wework_user_id": "recipient", "content": "库存不足", "request_id": "alert-1"}
    first = await client.post(PATH, json=body, headers=signed(PATH, body, secret))
    [item] = (await db_session.scalars(select(OutboxItem))).all()
    item.status, item.payload = "sent", {**item.payload, "_feishu_message_id": "om_1"}
    await db_session.commit()

    again = await client.post(PATH, json=body, headers=signed(PATH, body, secret))
    assert again.status_code == 200, again.text
    assert again.json()["data"] == {
        "outbox_id": first.json()["data"]["outbox_id"],
        "status": "sent",
    }
