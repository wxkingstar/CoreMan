"""只对本人在场开放的 `/api/me/` 接口：写操作要防跨站令牌，机器人令牌和管理命令的会话进不来。"""

from __future__ import annotations

import base64
import re
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from coreman.core.auth.system_access import PLATFORM_AUDIENCE, token_subject
from coreman.core.auth.tokens import active_key, issue_token
from coreman.core.crypto import Cipher
from coreman.core.db.models import PersonalAccessToken, UsageAdvice
from tests.api.conftest import MASTER_KEY, login_existing
from tests.api.my_assistant_helpers import as_cli, code
from tests.api.test_csrf import _api_routes
from tests.integration.test_usage_advice import REPORT, seed

ADVICE = "/api/me/advice"
TOKENS = "/api/me/api-tokens"


async def _member(client, db_session):  # type: ignore[no-untyped-def]
    """已登录、对话够多能请求建议、已有一份建议和一枚个人令牌的成员。"""
    user = await seed(db_session)
    user.email = "lin@example.test"
    db_session.add(UsageAdvice(user_id=user.id, status="done", report=REPORT, stats={}))
    token = PersonalAccessToken(
        user_id=user.id,
        name="脚本",
        token_prefix="cmt_demo",
        token_hash="0" * 64,
        bot_ids=[],
        expires_at=datetime.now(UTC) + timedelta(days=30),
    )
    db_session.add(token)
    await db_session.flush()
    await login_existing(client, db_session, user)
    return user, token.id


async def _nothing_changed(db_session, token_id):  # type: ignore[no-untyped-def]
    """没有多排一份建议，没有多出令牌，原来那枚也没被吊销。"""
    assert list(await db_session.scalars(select(UsageAdvice.status))) == ["done"]
    rows = await db_session.execute(select(PersonalAccessToken.id, PersonalAccessToken.revoked_at))
    assert [tuple(row) for row in rows] == [(token_id, None)]


async def test_every_personal_write_needs_the_csrf_header(app, client, db_session):
    _, token_id = await _member(client, db_session)
    del client.headers["X-CSRF-Token"]
    checked = set()
    for route in _api_routes(app.routes):
        for method in sorted(route.methods - {"GET", "HEAD", "OPTIONS"}):
            if not route.path.startswith("/api/me/"):
                continue
            path = re.sub(r"\{[^}]+\}", str(token_id), route.path)
            refused = await client.request(method, path)
            where = f"{method} {route.path}: {refused.status_code} {refused.text}"
            assert refused.status_code == 403 and "CSRF" in refused.json()["message"], where
            checked.add((method, route.path))
    assert {("POST", ADVICE), ("POST", TOKENS), ("DELETE", TOKENS + "/{token_id}")} <= checked
    await _nothing_changed(db_session, token_id)


async def test_a_bot_token_cannot_act_as_the_person(client, db_session):
    """AI 员工手里的机器人令牌能调管理接口，但读不到本人的建议，也不能替本人建或吊销令牌。"""
    user, token_id = await _member(client, db_session)
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    bot_token = issue_token(
        await active_key(db_session, cipher),
        cipher,
        issuer="coreman",
        login=await token_subject(db_session, user),
        name=user.display_name,
        audience=PLATFORM_AUDIENCE,
        ttl=3600,
    )
    await db_session.commit()
    client.cookies.clear()
    del client.headers["X-CSRF-Token"]
    client.cookies.set("bot_token", bot_token)
    me = await client.get("/api/admin/auth/me")
    assert me.status_code == 200 and me.json()["data"]["id"] == str(user.id)

    new_token = {"name": "长期令牌", "bot_ids": [str(uuid.uuid4())], "days": 365}
    for method, path, body in (
        ("GET", ADVICE, None),
        ("POST", ADVICE, None),
        ("GET", TOKENS, None),
        ("GET", "/api/me/api-token-bots", None),
        ("POST", TOKENS, new_token),
        ("DELETE", f"{TOKENS}/{token_id}", None),
    ):
        refused = await client.request(method, path, json=body)
        assert refused.status_code == 403, f"{method} {path}: {refused.text}"
        assert "data" not in refused.json()
    await _nothing_changed(db_session, token_id)


async def test_admin_commands_cannot_read_or_request_someones_advice(client, db_session):
    """管理命令能以任何成员的身份建会话，操作的人却不是本人：建议只给本人看。"""
    user, token_id = await _member(client, db_session)
    assert (await client.get(ADVICE)).json()["data"]["advice"]["report"] == REPORT
    await as_cli(client, db_session, user)
    for method in ("GET", "POST"):
        refused = await client.request(method, ADVICE)
        assert refused.status_code == 403 and code(refused) == "cli_session_refused"
        assert REPORT["headline"] not in refused.text
    await _nothing_changed(db_session, token_id)
