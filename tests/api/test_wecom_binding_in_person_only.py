"""「我的企业微信」只认本人在管理台的登录：机器人令牌、本机命令行的访问令牌都管不了这份授权。

这两种令牌都代表本人，却拿在 Agent 手里；放行就等于让 Agent 自己把档位调高、把暂停的授权恢复。
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import respx

from coreman.core.auth.system_access import token_subject
from coreman.core.auth.tokens import active_key, issue_token
from coreman.core.crypto import Cipher
from coreman.core.db.models import User, UserIdentity, WecomPersonalBinding
from coreman.core.wecom_personal import service
from tests.api.conftest import MASTER_KEY, login_as
from tests.api.test_oauth_server import bearer_client, tokens
from tests.api.test_wecom_binding import BASE, mock_wecom
from tests.api.test_wecom_bot_provisions import FakeScan, _bound, _fake
from tests.api.test_wecom_personal import SENDER, bind

SCAN_URL = "https://work.weixin.qq.com/ai/qc/c?s=mine"
# 「我的企业微信」页面用到的全部接口。
CALLS: tuple[tuple[str, str, dict[str, Any] | None], ...] = (
    ("GET", "", None),
    ("POST", "/scan", None),
    ("GET", "/scan", None),
    ("DELETE", "/scan", None),
    ("PATCH", "", {"authorization_level": "all", "enabled": True}),
    ("POST", "/check", None),
    ("POST", "/renewed", None),
    ("DELETE", "", None),
)


async def paused_binding(db_session, app, user: User) -> WecomPersonalBinding:  # type: ignore[no-untyped-def]
    """本人绑好、只给了只读档并且暂停着，另有一个扫码会话在等：每个接口被放行都会留下痕迹。"""
    db_session.add(
        UserIdentity(user_id=user.id, platform="wecom", platform_user_id="mine", open_id=SENDER)
    )
    await db_session.flush()
    now = datetime.now(UTC)
    row = await bind(
        db_session,
        app,
        user,
        enabled=False,
        verified_at=now - timedelta(hours=1),
        capabilities={
            "todo:read": {"state": "ok", "authorized_at": (now - timedelta(days=6)).isoformat()}
        },
    )
    row.scan_status = "pending"
    row.scan_expires_at = now + timedelta(minutes=4)
    row.scan_enc = app.state.cipher.encrypt(
        json.dumps({"scode": "mine", "auth_url": SCAN_URL}), service.aad(row, "scan_enc")
    )
    await db_session.commit()
    return row


async def stored(db_session, user: User) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    row = await db_session.get(WecomPersonalBinding, user.id, populate_existing=True)
    return {column.key: getattr(row, column.key) for column in WecomPersonalBinding.__table__.c}


def test_every_binding_endpoint_is_in_the_list_above(app):
    """以后加了新接口，也要一起核对只认本人登录。"""
    served = {
        (method.upper(), path.removeprefix(BASE))
        for path, operations in app.openapi()["paths"].items()
        if path.startswith(BASE)
        for method in operations
    }
    assert served == {(method, path) for method, path, _ in CALLS}


async def refused_everywhere(client: httpx.AsyncClient, fake: FakeScan) -> None:
    """每个接口都回 403，不带出绑定内容，也没有连企业微信。"""
    with respx.mock(assert_all_called=False) as mock:
        mock_wecom(mock)
        for method, path, body in CALLS:
            # 一旦放行，查扫码结果就会拿到另一份凭证。
            fake.results[:] = [_bound("aib-swapped", "swapped-secret")]
            response = await client.request(method, BASE + path, json=body)
            assert response.status_code == 403, (method, path)
            assert "本人的机器人" not in response.text and SCAN_URL not in response.text
        assert mock.calls.call_count == 0
    assert fake.generated == [] and fake.queried == []


async def test_a_bot_token_cannot_read_or_change_its_owners_binding(
    client, db_session, app, monkeypatch
):
    fake = _fake(monkeypatch)
    user = await login_as(client, db_session, display_name="绑定人")
    await paused_binding(db_session, app, user)
    # 与对话里注入给 CLI 的发言者令牌同一种：平台自己签发、audience 是平台、sub 是本人。
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    token = issue_token(
        await active_key(db_session, cipher),
        cipher,
        issuer="coreman",
        login=await token_subject(db_session, user),
        name=user.display_name,
        audience="coreman",
        ttl=3600,
    )
    await db_session.commit()
    before = await stored(db_session, user)
    client.cookies.set("bot_token", token)
    # 令牌本身有效，认的就是本人；下面的 403 不是因为没认出来。
    me = await client.get("/api/admin/auth/me")
    assert me.status_code == 200 and me.json()["data"]["id"] == str(user.id)

    await refused_everywhere(client, fake)
    assert await stored(db_session, user) == before

    # 同一个人回到管理台页面，就能自己恢复。
    client.cookies.delete("bot_token")
    resumed = await client.patch(BASE, json={"enabled": True})
    assert resumed.status_code == 200 and resumed.json()["data"]["enabled"] is True


async def test_a_command_line_login_cannot_read_or_change_the_binding(
    client, db_session, app, monkeypatch
):
    fake = _fake(monkeypatch)
    issued, _, user = await tokens(client, db_session, scope="api")
    await paused_binding(db_session, app, user)
    before = await stored(db_session, user)
    async with bearer_client(app, issued["access_token"]) as agent:
        me = await agent.get("/api/admin/auth/me")
        assert me.status_code == 200 and me.json()["data"]["id"] == str(user.id)
        await refused_everywhere(agent, fake)
    assert await stored(db_session, user) == before
