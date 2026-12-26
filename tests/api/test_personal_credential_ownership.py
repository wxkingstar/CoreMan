"""「我的凭证」归本人管：只认本人的登录、换值后叫醒等它的任务、每次改动留审计、记录留满 90 天。"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.auth.system_access import PLATFORM_AUDIENCE, token_subject
from coreman.core.auth.tokens import active_key, issue_token
from coreman.core.db.models import (
    AuditLog,
    Bot,
    CredentialRequest,
    PersonalCredential,
    User,
    WorkTask,
)
from coreman.core.db.session import make_session_factory
from coreman.core.personal_credentials import store
from coreman.core.timeutils import utcnow
from coreman.runtime.scheduler import reaper
from tests.api.conftest import login_existing
from tests.api.test_browser_secret_deliver import TICKET, link_nonce, open_card, session_form
from tests.api.test_credential_deliver import URL, fake, headers  # noqa: F401 pytest 夹具
from tests.api.test_csrf import _api_routes
from tests.api.test_oauth_server import REDIRECT, authorize, bearer_client, register, token
from tests.fakes import browser_bridge
from tests.fakes.browser_bridge import FakeBridge
from tests.integration.credential_helpers import BODY, VALUES, cap_for, owner
from tests.integration.test_group_dispatch import another_bot
from tests.integration.test_work_task_stuck import _fresh, _queued, _started
from tests.integration.test_work_task_wakeups import _settle, _turn

ITEMS = "/api/me/credential-items"
REQUESTS = "/api/me/credential-requests"
PIN = {"key": "DEMO_PIN", "label": "PIN", "secret": True}


async def saved(
    session: AsyncSession, app: Any, bot: Bot, user: User, key: str, value: str
) -> PersonalCredential:
    """`user` 名下的一条凭证，绑给 `bot`。"""
    row = await store.create(
        session,
        app.state.cipher,
        user_id=user.id,
        env_key=key,
        label=key,
        secret=True,
        value=value,
    )
    await store.bind(session, row, bot_id=bot.id, env_key=key)
    await session.commit()
    return row


# 只认本人在管理台里的登录 -----------------------------------------------------------------------


async def stored(session: AsyncSession) -> list[str]:
    """凭证、绑定、索取请求与任务在库里的全部内容。"""
    found: list[str] = []
    for table in (
        "personal_credential_items",
        "personal_credential_bindings",
        "credential_requests",
        "tasks",
    ):
        rows = await session.execute(
            text(f"SELECT row_to_json(t)::text FROM {table} t ORDER BY t.id")
        )
        found += [str(r[0]) for r in rows]
    await session.commit()
    return found


async def with_bot_token(
    client: httpx.AsyncClient, app: FastAPI, session: AsyncSession, user: User
) -> httpx.AsyncClient:
    """AI 员工手里那种以本人身份签发的令牌：放进 bot_token 就能认成本人。"""
    cipher = app.state.cipher
    value = issue_token(
        await active_key(session, cipher),
        cipher,
        issuer="coreman",
        login=await token_subject(session, user),
        name=user.display_name,
        audience=PLATFORM_AUDIENCE,
        ttl=3600,
    )
    await session.commit()
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"bot_token": value},
    )


async def with_oauth(
    client: httpx.AsyncClient, app: FastAPI, session: AsyncSession, user: User
) -> httpx.AsyncClient:
    """成员本机的 Agent：本人登录授权过、能调管理接口的访问令牌。"""
    client_id = await register(client)
    query, verifier = await authorize(client, client_id, scope="api")
    granted = await token(
        client,
        grant_type="authorization_code",
        code=query["code"][0],
        client_id=client_id,
        redirect_uri=REDIRECT,
        code_verifier=verifier,
    )
    assert granted.status_code == 200, granted.text
    return bearer_client(app, granted.json()["access_token"])


@pytest.mark.usefixtures("fake")
@pytest.mark.parametrize("carrier", [with_bot_token, with_oauth])
async def test_tokens_held_by_agents_reach_none_of_the_owners_credentials(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    carrier: Any,
) -> None:
    bridge = FakeBridge()
    bridge.add(TICKET, "app-code-778899xyz")
    browser_bridge.install(monkeypatch, bridge)
    # 一张等本人在网页上确认的（一次性口令都已经拿到），一张等本人填写的。
    bot, user, task, confirming, _ = await open_card(client, app, db_session, platform="wecom")
    nonce = link_nonce((await session_form(db_session)).payload["markdown"])
    asked = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert asked.status_code == 202, asked.text
    form = asked.json()["data"]["request_id"]
    other = await another_bot(db_session, bot, "ops_bot", "运营")
    other.platform = "wecom"
    await saved(db_session, app, bot, user, "FIRST_KEY", "value-111111")
    item = await saved(db_session, app, bot, user, "SECOND_KEY", "value-222222")

    change = {"value": "value-333333"}
    calls: dict[tuple[str, str], tuple[str, dict[str, Any] | None]] = {
        ("GET", "/api/me/credentials"): ("/api/me/credentials", None),
        ("GET", ITEMS): (ITEMS, None),
        ("GET", "/api/me/credential-bots"): ("/api/me/credential-bots", None),
        ("GET", REQUESTS + "/{request_id}"): (f"{REQUESTS}/{form}", None),
        ("PUT", "/api/me/credentials/{bot_id}/{env_key}"): (
            f"/api/me/credentials/{bot.id}/FIRST_KEY",
            change,
        ),
        ("PUT", ITEMS + "/{credential_id}"): (f"{ITEMS}/{item.id}", change),
        ("PUT", ITEMS + "/{credential_id}/label"): (f"{ITEMS}/{item.id}/label", {"label": "新"}),
        ("PUT", ITEMS + "/{credential_id}/bots"): (
            f"{ITEMS}/{item.id}/bots",
            {"bot_ids": [str(bot.id), str(other.id)]},
        ),
        ("DELETE", "/api/me/credentials/{bot_id}/{env_key}"): (
            f"/api/me/credentials/{bot.id}/FIRST_KEY",
            None,
        ),
        ("DELETE", ITEMS + "/{credential_id}"): (f"{ITEMS}/{item.id}", None),
        ("POST", REQUESTS + "/{request_id}/submit"): (
            f"{REQUESTS}/{form}/submit",
            {"values": VALUES},
        ),
        ("POST", REQUESTS + "/{request_id}/confirm"): (
            f"{REQUESTS}/{confirming.id}/confirm",
            {"nonce": nonce},
        ),
        ("POST", REQUESTS + "/{request_id}/cancel"): (f"{REQUESTS}/{confirming.id}/cancel", None),
    }
    # 新增一条「我的凭证」接口而不登记进来，这里先失败：想清楚它能不能让 Agent 调。
    assert set(calls) == {
        (method, route.path)
        for route in _api_routes(app.routes)
        for method in route.methods
        if route.path.startswith("/api/me/credential")
    }

    await login_existing(client, db_session, user)
    async with await carrier(client, app, db_session, user) as agent:
        # 令牌本身有效、认的就是本人：被拒只因为不是本人在管理台里的登录。
        me = await agent.get("/api/admin/auth/me")
        assert me.status_code == 200, me.text
        assert me.json()["data"]["id"] == str(user.id)
        before = await stored(db_session)
        for (method, route), (path, body) in calls.items():
            r = await agent.request(method, path, json=body)
            refused = r.status_code == 403 and "Interactive login required" in r.text
            assert refused, (method, route, r.text)
            assert await stored(db_session) == before, (method, route)

    # 同样的请求换成本人登录都走得通（最后一条是已经确认过、不能再取消）。
    for (method, route), (path, body) in calls.items():
        r = await client.request(method, path, json=body)
        expected = 409 if route.endswith("/cancel") else 200
        assert r.status_code == expected, (method, route, r.text)


# 换了值之后叫醒等它的任务 -----------------------------------------------------------------------


async def waiting_for_token(session: AsyncSession) -> tuple[Bot, WorkTask, User]:
    """停下等 bob 提供 GH_TOKEN 的一件任务。"""
    bot, row, _, _, bob, _ = await _started(session)
    turn = await _turn(session, row)
    session.add(
        CredentialRequest(
            bot_id=bot.id,
            user_id=bob.id,
            origin_kind="chat",
            origin_task_id=turn.id,
            origin_chat_id=f"work:{row.code}",
            origin_chat_type="single",
            fields=[{"key": "GH_TOKEN", "label": "GitHub 令牌", "secret": True}],
            expires_at=utcnow() + timedelta(hours=1),
        )
    )
    await session.flush()
    await _settle(session, row, bot, turn, "令牌失效了，已经请 bob 换一个", status="success")
    row = await _fresh(session, row)
    assert row.status == "waiting" and row.waiting_on["credential"]["keys"] == ["GH_TOKEN"]
    await session.commit()
    return bot, row, bob


@pytest.mark.parametrize("by_item", [False, True])
async def test_replacing_a_value_resumes_the_task_waiting_for_it(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession, by_item: bool
) -> None:
    bot, row, bob = await waiting_for_token(db_session)
    credential = await saved(db_session, app, bot, bob, "GH_TOKEN", "ghp-old-111111")
    await login_existing(client, db_session, bob)
    path = f"{ITEMS}/{credential.id}" if by_item else f"/api/me/credentials/{bot.id}/GH_TOKEN"
    r = await client.put(path, json={"value": "ghp-new-222222"})
    assert r.status_code == 200, r.text

    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "credential"
    assert queued.payload["platform_user_id"] == "ou_b"
    assert "GH_TOKEN" in queued.payload["work_note"]
    assert "ghp-new-222222" not in json.dumps(queued.payload)
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "queue" and row.principal_user_id == bob.id


async def test_a_shared_credential_replaced_under_another_employee_resumes_the_task(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    """两位 AI 员工共用一条凭证：在另一位名下换值，等着的这位同样拿到新值。"""
    bot, row, bob = await waiting_for_token(db_session)
    other = await another_bot(db_session, bot, "ops_bot", "运营")
    credential = await saved(db_session, app, bot, bob, "GH_TOKEN", "ghp-old-111111")
    await store.bind(db_session, credential, bot_id=other.id, env_key="GITHUB_TOKEN")
    await login_existing(client, db_session, bob)
    path = f"/api/me/credentials/{other.id}/GITHUB_TOKEN"
    r = await client.put(path, json={"value": "ghp-new-222222"})
    assert r.status_code == 200, r.text
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "credential"


@pytest.mark.parametrize("by_item", [False, True])
async def test_replacing_a_value_the_waiting_employee_does_not_use_resumes_nothing(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession, by_item: bool
) -> None:
    """同名的凭证绑在另一位 AI 员工上：等着的这位拿不到新值，叫起来也做不下去。"""
    bot, row, bob = await waiting_for_token(db_session)
    other = await another_bot(db_session, bot, "ops_bot", "运营")
    elsewhere = await saved(db_session, app, other, bob, "GH_TOKEN", "ghp-old-111111")
    # 等着的员工也用着 bob 的另一条凭证，只是不是任务要的那个。
    await saved(db_session, app, bot, bob, "DB_PASSWORD", "db-111111")
    await login_existing(client, db_session, bob)
    path = f"{ITEMS}/{elsewhere.id}" if by_item else f"/api/me/credentials/{other.id}/GH_TOKEN"
    r = await client.put(path, json={"value": "ghp-new-222222"})
    assert r.status_code == 200, r.text
    assert await _queued(db_session, row) == []
    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.waiting_on["kind"] == "human"


# 审计 -------------------------------------------------------------------------------------------


async def test_every_change_is_audited_without_the_value(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    bot, user, _, _ = await owner(db_session)
    other = await another_bot(db_session, bot, "ops_bot", "运营")
    row = await saved(db_session, app, bot, user, "DEMO_PIN", "pin-000000")
    await saved(db_session, app, bot, user, "DEMO_TOKEN", "token-000000")
    await login_existing(client, db_session, user)
    flat, item = f"/api/me/credentials/{bot.id}", f"{ITEMS}/{row.id}"
    both = {"bot_ids": [str(bot.id), str(other.id)]}
    steps: list[tuple[str, str, dict[str, Any] | None]] = [
        ("PUT", f"{flat}/DEMO_PIN", {"value": "pin-111111"}),
        ("PUT", item, {"value": "pin-222222"}),
        ("PUT", f"{item}/label", {"label": "运营 PIN"}),
        ("PUT", f"{item}/bots", both),
        ("PUT", f"{item}/bots", both),  # 没有变化，不算一次改绑定
        ("PUT", f"{item}/bots", {"bot_ids": [str(other.id)]}),
        ("DELETE", item, None),
        ("DELETE", f"{flat}/DEMO_TOKEN", None),
    ]
    for method, path, body in steps:
        r = await client.request(method, path, json=body)
        assert r.status_code == 200, (path, r.text)

    logs = list(
        await db_session.scalars(
            select(AuditLog)
            .where(AuditLog.action.startswith("personal_credential."))
            .order_by(AuditLog.id)
        )
    )
    me, pin, ref = ("user", str(user.id)), {"keys": ["DEMO_PIN"]}, {"credential_id": str(row.id)}
    assert [(a.action.split(".")[1], (a.target_type, a.target_id), a.diff) for a in logs] == [
        ("updated", ("bot", str(bot.id)), pin),
        ("updated", me, pin),
        ("renamed", me, {**pin, **ref}),
        ("bound", me, {**pin, **ref, "added": [str(other.id)], "removed": []}),
        ("bound", me, {**pin, **ref, "added": [], "removed": [str(bot.id)]}),
        ("deleted", me, {**pin, **ref}),
        ("deleted", ("bot", str(bot.id)), {"keys": ["DEMO_TOKEN"]}),
    ]
    assert {(a.actor_id, a.actor_login) for a in logs} == {(user.id, "owner")}
    written = json.dumps([a.diff for a in logs], ensure_ascii=False)
    for value in ("pin-000000", "pin-111111", "pin-222222", "token-000000"):
        assert value not in written


# 索取记录的留存 ---------------------------------------------------------------------------------


async def test_finished_requests_are_kept_for_ninety_days(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, user, task, _ = await owner(db_session)
    now = utcnow()
    ages = {"young": timedelta(days=89, hours=23), "old": timedelta(days=90, hours=1)}
    ids: dict[str, uuid.UUID] = {}
    for name, age in ages.items():
        row = CredentialRequest(
            bot_id=bot.id,
            user_id=user.id,
            origin_kind="chat",
            origin_task_id=task.id,
            origin_chat_id="oc_private",
            origin_chat_type="single",
            fields=[PIN],
            status="submitted",
            expires_at=now - age + timedelta(hours=1),
        )
        db_session.add(row)
        await db_session.flush()
        await db_session.execute(
            update(CredentialRequest)
            .where(CredentialRequest.id == row.id)
            .values(created_at=now - age)
        )
        ids[name] = row.id
    await db_session.commit()
    counts = await reaper.run_retention(make_session_factory(db_engine), now)
    assert counts["old_credential_requests"] == 1
    assert list(await db_session.scalars(select(CredentialRequest.id))) == [ids["young"]]
