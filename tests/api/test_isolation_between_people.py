"""几个人、几位 AI 员工同时在用：凭证、表单、限流、挂载各算各的，互不影响。"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.api.routers import systems_catalog as catalog_router
from coreman.core.auth.system_access import (
    MCP_MOUNTS_ENV,
    MCP_RUNTIME_CAPABILITY,
    token_env_var,
)
from coreman.core.db.models import (
    Bot,
    BotSkill,
    BusinessSystem,
    CredentialRequest,
    FeishuAppRegistration,
    RelayServer,
    RuntimeNode,
    Skill,
    SkillMcpPool,
    SystemCall,
    Task,
    User,
    UserIdentity,
    UserReached,
    WecomBotProvision,
)
from coreman.core.db.models.oauth import OAuthClient, OAuthGrant
from coreman.core.feishu_apps import service as feishu_apps
from coreman.core.knowledge import mcp_pool
from coreman.core.oauth import server as oauth
from coreman.core.personal_credentials import service as credentials
from coreman.core.systems_catalog import context as catalog_context
from coreman.core.timeutils import utcnow
from coreman.core.wecom_bots import service as wecom_bots
from coreman.core.wecom_personal import gateway
from coreman.core.wecom_personal import service as wecom_personal
from tests.api.conftest import login_existing
from tests.api.test_feishu_app_registrations import _fake as fake_feishu
from tests.api.test_mcp_oauth import prepare
from tests.api.test_systems_catalog_member import agent
from tests.api.test_systems_catalog_member import call as catalog_call
from tests.api.test_systems_catalog_member import setup as catalog_setup
from tests.api.test_wecom_bot_provisions import _fake as fake_wecom
from tests.api.test_wecom_bot_provisions import _member
from tests.api.test_wecom_personal import URL as WECOM_TOOLS
from tests.api.test_wecom_personal import bind, envelope, headers, value
from tests.api.test_wecom_personal import call as wecom_call
from tests.api.test_wecom_personal import setup as wecom_setup
from tests.fakes.business_system import FakeBusinessSystem, install
from tests.fakes.fake_relay import FakeRelay
from tests.integration.credential_helpers import VALUES, cap_for, owner, seed_chat_session
from tests.integration.test_chat_handler import chat_task, run
from tests.integration.test_personal_credentials_submit import _resumes, _waiting

BINDING = "/api/me/wecom-binding"
OTHER_SENDER = "wo-sender-111111111111111111111111"
ALMOST_AN_HOUR_AGO = timedelta(minutes=59)
AN_HOUR_AGO = timedelta(minutes=61)


async def _colleague(session: AsyncSession, bot: Bot, key: str) -> Bot:
    """同一个运行时上的另一位 AI 员工。"""
    other = Bot(
        bot_key=key,
        platform=bot.platform,
        name=key,
        created_by=bot.created_by,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir=f"/data/skills/{key}",
        credentials_enc=bot.credentials_enc,
        env_vars_enc=bot.env_vars_enc,
    )
    session.add(other)
    await session.commit()
    return other


# ---- 企业微信授权机器人 ----


async def _second_person(session: AsyncSession, app: Any, bot: Bot) -> tuple[User, Task]:
    """乙：同一位 AI 员工的另一个人，绑的是自己的授权机器人。"""
    user = User(login_name="second", display_name="乙", source="sync")
    session.add(user)
    await session.flush()
    session.add(
        UserIdentity(
            user_id=user.id, platform="wecom", platform_user_id="second", open_id=OTHER_SENDER
        )
    )
    task = await chat_task(session, bot, "看看我的待办", sender=OTHER_SENDER, chat_id=OTHER_SENDER)
    event = await session.get(credentials.InboundEvent, task.inbound_event_id)
    assert event is not None
    body = {
        "msgid": "m2",
        "aibotid": "aib-test-bot",
        "chattype": "single",
        "from": {"userid": OTHER_SENDER},
    }
    event.payload = {
        **event.payload,
        "raw": {"cmd": "aibot_msg_callback", "headers": {"req_id": "r2"}, "body": body},
    }
    row = await bind(
        session,
        app,
        user,
        authorizer=OTHER_SENDER,
        wecom_bot_id="aib-second",
        bot_name="乙的机器人",
        bot_fingerprint=wecom_personal.fingerprint("aib-second", "second-secret"),
    )
    cipher = app.state.cipher
    row.credentials_enc = cipher.encrypt(
        json.dumps({"bot_id": "aib-second", "secret": "second-secret"}),
        wecom_personal.aad(row, "credentials_enc"),
    )
    row.token_enc = cipher.encrypt("tok-second", wecom_personal.aad(row, "token_enc"))
    await session.commit()
    return user, task


async def test_each_person_uses_their_own_wecom_binding(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession
) -> None:
    """甲乙各绑一个授权机器人：各看各的、各用各的令牌；甲解绑不影响乙，也不会用上乙的。"""
    bot, first, first_task = await wecom_setup(db_session, app)
    await bind(db_session, app, first)
    second, second_task = await _second_person(db_session, app, bot)
    people = [
        (first, first_task, "本人的机器人", "tok-1"),
        (second, second_task, "乙的机器人", "tok-second"),
    ]
    for user, task, name, token in people:
        await login_existing(client, db_session, user)
        mine = (await client.get(BINDING)).json()["data"]
        assert (mine["status"], mine["bot_name"]) == ("bound", name)
        auth = await headers(app, task, user)
        with respx.mock as mock:
            route = mock.post(gateway.BASE_URL + "/todo/list").mock(
                return_value=envelope({"items": [name]})
            )
            out = value(await client.post(WECOM_TOOLS, headers=auth, json=wecom_call("todo.list")))
            assert out["items"] == [name]
            assert route.calls.last.request.headers["Authorization"] == f"Bearer {token}"

    await login_existing(client, db_session, first)
    # 解绑过了再点一次：碰到的也只能是自己那份。
    for _ in range(2):
        assert (await client.delete(BINDING)).json()["data"]["status"] == "unbound"
    assert (await client.get(BINDING)).json()["data"]["status"] == "unbound"
    auth = await headers(app, first_task, first)
    with respx.mock as mock:
        out = value(await client.post(WECOM_TOOLS, headers=auth, json=wecom_call("todo.list")))
        assert out["error"] == "authorization_changed" and not mock.calls
    await login_existing(client, db_session, second)
    left = (await client.get(BINDING)).json()["data"]
    assert (left["status"], left["bot_name"]) == ("bound", "乙的机器人")
    auth = await headers(app, second_task, second)
    with respx.mock as mock:
        mock.post(gateway.BASE_URL + "/todo/list").mock(return_value=envelope({"items": [1]}))
        out = value(await client.post(WECOM_TOOLS, headers=auth, json=wecom_call("todo.list")))
        assert out["items"] == [1]


# ---- 扫码创建机器人的频次 ----


@pytest.mark.parametrize("platform", ["wecom", "feishu"])
async def test_scans_are_counted_per_person_and_per_hour(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    """一个人扫满了只拦他自己；一小时前扫的不再算。"""
    rows: Any
    if platform == "wecom":
        fake_wecom(monkeypatch)
        url, body, rows = "/api/admin/wecom-bot-provisions", {"reuse": False}, WecomBotProvision
        limit = wecom_bots.STARTS_PER_HOUR
    else:
        fake_feishu(monkeypatch)
        url, rows = "/api/admin/feishu-app-registrations", FeishuAppRegistration
        body = {"purpose": "create", "reuse": False}  # type: ignore[dict-item]
        limit = feishu_apps.STARTS_PER_HOUR

    async def scan() -> int:
        return (await client.post(url, json=body)).status_code

    first = await _member(client, db_session, "first")
    assert [await scan() for _ in range(limit + 1)] == [201] * limit + [429]
    await _member(client, db_session, "second")
    assert await scan() == 201

    await login_existing(client, db_session, first)
    for ago, answer in ((ALMOST_AN_HOUR_AGO, 429), (AN_HOUR_AGO, 201)):
        await db_session.execute(
            update(rows).where(rows.user_id == first.id).values(created_at=utcnow() - ago)
        )
        await db_session.commit()
        assert await scan() == answer


# ---- 个人凭证表单 ----


async def test_a_filled_form_only_settles_forms_of_the_same_person_and_bot(
    db_session: AsyncSession,
) -> None:
    """要的是同名变量，但别人的、别的 AI 员工那里的表单还没人填：不能跟着算填过、把任务续起来。"""
    bot, user, task, cipher = await owner(db_session)
    await seed_chat_session(db_session, bot, task)
    other_bot = await _colleague(db_session, bot, "other_bot")
    stranger = User(login_name="stranger", display_name="乙", source="sync")
    db_session.add(stranger)
    await db_session.flush()
    db_session.add_all(
        [
            UserIdentity(user_id=stranger.id, platform="feishu", platform_user_id="stranger_pid"),
            UserReached(bot_id=bot.id, user_id=stranger.id, platform_chat_id="oc_stranger"),
            UserReached(bot_id=other_bot.id, user_id=user.id, platform_chat_id="oc_elsewhere"),
        ]
    )
    await db_session.commit()
    theirs = await chat_task(
        db_session, bot, "帮我查订单", sender="stranger_pid", chat_id="oc_stranger"
    )
    await seed_chat_session(db_session, bot, theirs, uuid.uuid4())
    elsewhere = await chat_task(
        db_session, other_bot, "帮我查订单", sender="owner_pid", chat_id="oc_elsewhere"
    )
    await seed_chat_session(db_session, other_bot, elsewhere, uuid.uuid4())

    mine = await _waiting(db_session, cipher, cap_for(bot, user, task))
    waiting = [
        await _waiting(db_session, cipher, cap_for(bot, stranger, theirs)),
        await _waiting(db_session, cipher, cap_for(other_bot, user, elsewhere)),
    ]
    result = await credentials.submit(db_session, cipher, mine.id, actor_id=user.id, values=VALUES)
    await db_session.commit()
    assert result.status == "saved"
    for form in waiting:
        left = await db_session.get(CredentialRequest, form.id, populate_existing=True)
        assert left is not None
        assert (left.status, left.submitted_at, left.resume_task_id) == ("open", None, None)
    assert list(await _resumes(db_session)) == [str(mine.id)]


# ---- 成员代理调用的次数上限 ----


@pytest.fixture
def stock(monkeypatch: pytest.MonkeyPatch) -> FakeBusinessSystem:
    system = FakeBusinessSystem(permissions=["stock:doc:read", "stock:doc:write"])
    install(monkeypatch, system)
    # 进程内的缓存与限流计数不带进别的用例。
    monkeypatch.setattr(catalog_context, "_own_tokens", {})
    monkeypatch.setattr(catalog_context, "_own_perms", {})
    monkeypatch.setattr(catalog_router, "_member_limit", catalog_router._RateLimit(120))
    return system


async def _access(session: AsyncSession, user: User) -> str:
    """这位成员本机 Agent 的访问令牌。"""
    client_id = f"cli-{uuid.uuid4().hex}"
    session.add(OAuthClient(client_id=client_id, client_name="Agent", redirect_uris=[]))
    await session.flush()
    grant = OAuthGrant(
        client_id=client_id,
        user_id=user.id,
        scope="mcp",
        refresh_hash=uuid.uuid4().hex,
        refresh_expires_at=utcnow() + timedelta(days=30),
    )
    session.add(grant)
    await session.flush()
    access = await oauth._mint_access(session, grant)
    await session.commit()
    return access


async def test_the_member_call_limit_is_per_person_system_and_hour(
    app: Any, db_session: AsyncSession, stock: FakeBusinessSystem
) -> None:
    """上限只数本人、这个系统、最近一小时、自己的 Agent 直接调的。"""
    bot, member, _, access = await catalog_setup(db_session)
    system = await db_session.get(BusinessSystem, "stock")
    assert system is not None
    system.proxy_calls_per_turn = 1
    colleague = User(login_name="lisi", display_name="李四", email="lisi@example.test")
    db_session.add(colleague)
    # 本人调过别的系统；本人在和 AI 员工的对话里也用过这个系统：都不占这份次数。
    base = {"user_id": member.id, "method": "GET", "risk": "read", "outcome": "ok"}
    db_session.add_all(
        [
            SystemCall(system_key="ledger", operation_id="listEntries", **base),
            SystemCall(
                system_key="stock", operation_id="listDocuments", task_id=1, bot_id=bot.id, **base
            ),
        ]
    )
    await db_session.commit()
    colleague_access = await _access(db_session, colleague)
    listing = {
        "system": "stock",
        "operation_id": "listDocuments",
        "query": {"status": "draft"},
    }
    async with agent(app, access) as mine, agent(app, colleague_access) as theirs:
        assert (await catalog_call(mine, "systems_call", listing))["ok"] is True
        spent = await catalog_call(mine, "systems_call", listing)
        assert spent["error"] == "catalog_budget_exhausted" and "1 次" in spent["message"]
        assert (await catalog_call(theirs, "systems_call", listing))["ok"] is True

        for ago, allowed in ((ALMOST_AN_HOUR_AGO, None), (AN_HOUR_AGO, True)):
            await db_session.execute(
                update(SystemCall)
                .where(SystemCall.user_id == member.id)
                .values(called_at=utcnow() - ago)
            )
            await db_session.commit()
            assert (await catalog_call(mine, "systems_call", listing)).get("ok") is allowed


# ---- 账号池技能的挂载 ----


async def test_a_pooled_skill_is_only_mounted_where_it_is_installed(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """公司共用的账号只给装了这个技能的员工：没装的、没装成的，那一轮里拿不到入口和令牌。

    装了、但没开账号池或已经停用的技能也不挂。"""
    bot, skill, relay = await prepare(client, db_session)
    db_session.add(SkillMcpPool(skill_id=skill.id, set_by=bot.created_by))
    relay_row = await db_session.get(RelayServer, relay.id)
    assert relay_row is not None
    node = await db_session.get(RuntimeNode, relay_row.runtime_node_id)
    assert node is not None
    node.capabilities = {"claude": {"installed": True, MCP_RUNTIME_CAPABILITY: True}}
    plain, disabled = (
        Skill(name=name, source_id=skill.source_id, enabled=enabled, install_type="mcp")
        for name, enabled in (("plain", True), ("disabled", False))
    )
    db_session.add_all([plain, disabled])
    await db_session.flush()
    db_session.add(SkillMcpPool(skill_id=disabled.id, set_by=bot.created_by))
    for extra in (plain, disabled):
        db_session.add(BotSkill(bot_id=bot.id, skill_id=extra.id, status="installed"))
    without = await _colleague(db_session, bot, "without")
    broken = await _colleague(db_session, bot, "broken")
    db_session.add(BotSkill(bot_id=broken.id, skill_id=skill.id, status="failed"))
    await db_session.commit()

    key = mcp_pool.mount_key(skill)
    mounted: dict[str, tuple[set[str], bool]] = {}
    for each in (bot, without, broken):
        task = await chat_task(db_session, each, "看下设计稿", chat_id=f"chat-{each.bot_key}")
        relay_fake = FakeRelay("normal")
        await run(db_engine, task, relay_fake)
        env = relay_fake.requests[0]["env_vars"]
        entries = {m["key"] for m in json.loads(env.get(MCP_MOUNTS_ENV) or "[]")}
        mounted[each.bot_key] = (entries, token_env_var(key) in env)
    assert mounted == {
        bot.bot_key: ({key}, True),
        "without": (set(), False),
        "broken": (set(), False),
    }
