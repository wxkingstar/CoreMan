"""两个人同时改同一份配置，或一边改一边有别的变化还没落定：后到的按最新状态处理。

先到的一方停在提交之前，等后到的一方停在数据库的锁上（或漏了锁、自己做完），再放先到的提交。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.api.routers import (
    alert_settings,
    api_tasks,
    auth_feishu,
    auth_wecom,
    batch_alert,
    bot_api_access,
    bot_collaboration_admin,
    bot_memories,
)
from coreman.api.routers import feishu_apps as feishu_app_routes
from coreman.api.security import SESSION_COOKIE
from coreman.core.db.models import (
    AdminSession,
    AssistantRelease,
    AuditLog,
    AuthNonce,
    Bot,
    BotCollaboration,
    BotConversationAlias,
    BotSkill,
    Memory,
    OutboxItem,
    Setting,
    Skill,
    SkillSource,
    User,
)
from coreman.core.errors import VERSION_CONFLICT
from coreman.core.platforms.feishu import FeishuClient
from coreman.core.platforms.wecom import WeComClient
from coreman.core.timeutils import utcnow
from tests.api import test_auth_feishu as feishu_login
from tests.api import test_auth_wecom as wecom_login
from tests.api import test_batch_alert as batch_alerts
from tests.api.conftest import login_as, login_existing
from tests.api.test_api_tasks_api import _bot, _member_with_token
from tests.api.test_assistant_extension_releases import (
    Repositories,
    candidate,
    git_skill,
    put,
    refused,
    releases,
    repos,
)
from tests.api.test_bot_skills import prepare as prepare_skill
from tests.api.test_infra_memories import prepare as prepare_memories
from tests.integration.held_back import TIMEOUT, Pause, release, settle, uncommitted
from tests.integration.test_bot_collaboration import setup as setup_collaboration

__all__ = ["repos"]


async def one_after_another(
    monkeypatch: pytest.MonkeyPatch,
    engine: AsyncEngine,
    router: Any,
    first: Callable[[], Awaitable[httpx.Response]],
    second: Callable[[], Awaitable[httpx.Response]],
) -> tuple[httpx.Response, httpx.Response]:
    """`first` 写完记录、提交之前停住，这时发出 `second`；它停下（或做完）后再放 `first` 提交。"""
    pause, real = Pause(), router.record_audit
    held = pause.after(real)

    async def only_the_first(*args: Any, **kwargs: Any) -> Any:
        return await (real if pause.reached.is_set() else held)(*args, **kwargs)

    monkeypatch.setattr(router, "record_audit", only_the_first)
    running = [asyncio.ensure_future(first())]
    try:
        async with asyncio.timeout(TIMEOUT):
            reached = asyncio.ensure_future(pause.reached.wait())
            await asyncio.wait({reached, running[0]}, return_when=asyncio.FIRST_COMPLETED)
            reached.cancel()
            assert not running[0].done(), f"没有走到提交前就返回了：{running[0].result().text}"
            running.append(asyncio.ensure_future(second()))
            await settle(engine, running[1])
            pause.go.set()
            one, two = await asyncio.gather(*running)
            return one, two
    finally:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)


async def audits(session: AsyncSession, action: str) -> int:
    return (
        await session.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == action)
        )
        or 0
    )


@pytest.mark.parametrize("version", [0, 1], ids=["first-save", "later-save"])
@pytest.mark.parametrize("page", ["alert-channels", "batch-alert"])
async def test_the_second_of_two_saves_has_to_refresh_first(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    page: str,
    version: int,
) -> None:
    """包括还没有人保存过的那一次：后到的都是「请刷新后重试」，先到的内容不被盖掉。"""
    await login_as(client, db_session, role="platform_admin")
    router: Any
    if page == "batch-alert":
        router, key = batch_alert, batch_alerts.batch_alert.SETTING

        async def save(at: int, threshold: int) -> httpx.Response:
            return await batch_alerts.save(client, at, threshold=threshold)
    else:
        router, key = alert_settings, "alert_channels"

        async def save(at: int, threshold: int) -> httpx.Response:
            return await client.put(
                "/api/admin/alert-settings", json={"channels": []}, headers={"If-Match": f'"{at}"'}
            )

    if version:
        assert (await save(0, 10)).status_code == 200
    one, two = await one_after_another(
        monkeypatch, db_engine, router, lambda: save(version, 20), lambda: save(version, 30)
    )
    assert one.status_code == 200, one.text
    assert (two.status_code, two.json()["code"]) == (409, VERSION_CONFLICT)
    row = await db_session.get(Setting, key, populate_existing=True)
    assert row is not None and row.value["version"] == version + 1
    assert row.value.get("threshold", 20) == 20
    # 刷新拿到新版本号之后就能存。
    assert (await save(version + 1, 30)).status_code == 200


async def test_revoking_a_token_twice_at_once_happens_once(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, token = await _member_with_token(client, db_session, await _bot(db_session))

    async def revoke() -> httpx.Response:
        return await client.delete(f"/api/me/api-tokens/{token['id']}")

    one, two = await one_after_another(monkeypatch, db_engine, api_tasks, revoke, revoke)
    assert (one.status_code, two.status_code) == (200, 200)
    assert one.json()["data"] == two.json()["data"]
    assert one.json()["data"]["status"] == "revoked"
    assert await audits(db_session, "api_token.revoke") == 1


@pytest.fixture
async def managed(client: httpx.AsyncClient, db_session: AsyncSession) -> Bot:
    """一位飞书 AI 员工；当前登录的是它的创建者。"""
    bot: Bot = await _bot(db_session)
    owner = await db_session.get(User, bot.created_by)
    assert owner is not None
    await login_existing(client, db_session, owner)
    return bot


async def test_opening_api_access_twice_at_once_happens_once(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    managed: Bot,
) -> None:
    async def enable() -> httpx.Response:
        return await client.patch(
            f"/api/admin/bots/{managed.id}/api-access", json={"enabled": True}
        )

    one, two = await one_after_another(monkeypatch, db_engine, bot_api_access, enable, enable)
    assert (one.status_code, two.status_code) == (200, 200), two.text
    assert two.json()["data"]["enabled"] is True
    assert await audits(db_session, "bot.api_access") == 1


async def test_removing_a_chat_alias_twice_at_once_happens_once(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    managed: Bot,
) -> None:
    alias = BotConversationAlias(bot_id=managed.id, alias="值班群", chat_id="oc_demo")
    db_session.add(alias)
    await db_session.commit()
    path = f"/api/admin/bots/{managed.id}/api-aliases/{alias.id}"

    async def remove() -> httpx.Response:
        return await client.delete(path)

    one, two = await one_after_another(monkeypatch, db_engine, bot_api_access, remove, remove)
    assert (one.status_code, two.status_code) == (200, 404)
    assert await audits(db_session, "bot.api_alias.unbind") == 1


@pytest.fixture
async def asked(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[Bot, BotCollaboration]:
    """正被别的 AI 员工求助的一位员工，和那次求助；当前登录的是它的创建者。"""
    _, helper, _, _, _, ledger = await setup_collaboration(db_session)
    await login_existing(client, db_session, await db_session.get(User, helper.created_by))

    async def granted(*_: Any) -> str:
        return "granted"

    monkeypatch.setattr(feishu_app_routes, "collaboration_permission", granted)
    return helper, ledger


async def closed_notices(session: AsyncSession, row_id: uuid.UUID) -> int:
    return (
        await session.scalar(
            select(func.count())
            .select_from(OutboxItem)
            .where(OutboxItem.dedupe_key == f"collaboration:{row_id}:closed")
        )
        or 0
    )


async def test_refusing_help_twice_at_once_cancels_and_notifies_once(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    asked: tuple[Bot, BotCollaboration],
) -> None:
    helper, ledger = asked

    async def refuse() -> httpx.Response:
        return await client.patch(f"/api/admin/bots/{helper.id}/bot-help", json={"enabled": False})

    one, two = await one_after_another(
        monkeypatch, db_engine, bot_collaboration_admin, refuse, refuse
    )
    assert (one.status_code, two.status_code) == (200, 200), two.text
    assert two.json()["data"]["accept_bot_help"] is False
    await db_session.refresh(ledger)
    assert ledger.status == "cancelled"
    assert await audits(db_session, "bot.collaboration.accept_bot_help") == 1
    assert await closed_notices(db_session, ledger.id) == 1


@pytest.mark.parametrize(
    ("moved_to", "ends_as", "notices"),
    [("completed", "completed", 0), ("waiting_helper", "cancelled", 1)],
    ids=["just-finished", "still-going"],
)
async def test_refusing_help_goes_by_where_the_request_has_just_got_to(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    asked: tuple[Bot, BotCollaboration],
    moved_to: str,
    ends_as: str,
    notices: int,
) -> None:
    """求助正往前走、还没提交时关掉开关：刚完成的不动，还在进行的照样停掉并告诉对方。"""
    helper, ledger = asked
    async with uncommitted(db_engine) as gate:
        moving = await gate.get(BotCollaboration, ledger.id)
        assert moving is not None
        moving.status = moved_to
        await gate.flush()
        call = client.patch(f"/api/admin/bots/{helper.id}/bot-help", json={"enabled": False})
        [reply] = await release(db_engine, gate, asyncio.ensure_future(call))
    assert reply.status_code == 200, reply.text
    assert reply.json()["data"]["accept_bot_help"] is False
    await db_session.refresh(ledger)
    assert ledger.status == ends_as
    assert await closed_notices(db_session, ledger.id) == notices


@pytest.mark.parametrize("action", ["create", "edit", "delete", "deploy"])
async def test_memory_is_left_alone_once_the_employee_starts_moving(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    bot, _, _ = await prepare_memories(db_session)
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    sent: list[str] = []

    async def node(_relay: Any, _cipher: Any, operation: str, *_: Any) -> dict[str, Any]:
        sent.append(operation)
        return {"success": True, "memory_protocol": 2, "protocol_version": 2}

    monkeypatch.setattr(bot_memories, "call_agent", node)
    base = f"/api/admin/bots/{bot.id}/memories"
    kept = {"file_name": "kept.md", "content": "原来的"}
    made = await client.post(base, json=kept)
    assert made.status_code == 200, made.text
    one, latest = f"{base}/{made.json()['data']['id']}", {"If-Match": "1"}
    async with uncommitted(db_engine) as gate:
        moving = await gate.get(Bot, bot.id)
        assert moving is not None
        moving.workspace_state = "migrating"
        await gate.flush()
        call = {
            "create": lambda: client.post(base, json={"file_name": "new.md", "content": "x"}),
            "edit": lambda: client.put(one, json={**kept, "content": "x"}, headers=latest),
            "delete": lambda: client.delete(one, headers=latest),
            "deploy": lambda: client.post(f"{base}/deploy"),
        }[action]()
        [reply] = await release(db_engine, gate, asyncio.ensure_future(call))
    refused(reply, 409, "工作目录正在处理中")
    rows = await db_session.execute(select(Memory.file_name, Memory.content, Memory.deleted_at))
    assert [tuple(row) for row in rows] == [("kept.md", "原来的", None)]
    assert sent == []


async def test_a_skill_being_deleted_cannot_be_installed(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, skill, _ = await prepare_skill(client, db_session)
    async with uncommitted(db_engine) as gate:
        going = await gate.get(Skill, skill.id)
        assert going is not None
        going.deleted_at = utcnow()
        await gate.flush()
        call = client.post(
            f"/api/admin/bots/{bot.id}/skills/{skill.id}/install",
            json={"user_env_vars": {"API_KEY": "synthetic-user-secret"}},
        )
        [reply] = await release(db_engine, gate, asyncio.ensure_future(call))
    assert reply.status_code == 404, reply.text
    assert await db_session.scalar(select(func.count()).select_from(BotSkill)) == 0


@pytest.mark.parametrize("edited", ["skill", "source"])
async def test_a_release_checked_against_the_old_catalog_is_not_published(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    repos: Repositories,
    edited: str,
) -> None:
    await login_as(client, db_session, role="platform_admin")
    skill = await git_skill(db_session)
    made = await candidate(client, skill)
    async with uncommitted(db_engine) as gate:
        if edited == "skill":
            changing = await gate.get(Skill, skill.id)
            assert changing is not None
            changing.description = "改过的说明"
        else:
            source = await gate.get(SkillSource, skill.source_id)
            assert source is not None
            source.label = "改过的来源"
        await gate.flush()
        [reply] = await release(db_engine, gate, asyncio.ensure_future(put(client, made)))
    refused(reply, 409, "目录或授权已变化")
    assert await releases(db_session) == {made["id"]: False}
    assert await db_session.get(AssistantRelease, uuid.UUID(made["id"])) is not None


async def test_one_feishu_login_attempt_signs_in_once_even_when_sent_twice(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一次登录的回调几乎同时到两次：另一次正在用掉 state 时，这一次等它的结果再决定。"""
    await feishu_login.seed(db_session)

    async def info(*_: Any) -> dict[str, str]:
        return {"user_id": "employee1", "open_id": "ou"}

    monkeypatch.setattr(FeishuClient, "user_info_by_code", info)
    state = await feishu_login.start(client)
    async with uncommitted(db_engine) as gate:
        used = await gate.get(AuthNonce, {"kind": "feishu_state", "value": state})
        assert used is not None
        await gate.delete(used)
        await gate.flush()
        call = client.get("/api/auth/feishu/callback", params={"code": "c-2", "state": state})
        [reply] = await release(db_engine, gate, asyncio.ensure_future(call))
    assert reply.headers["location"] == "/login?error=invalid_state"
    assert SESSION_COOKIE not in reply.cookies
    assert await db_session.scalar(select(func.count()).select_from(AdminSession)) == 0


@pytest.mark.parametrize("platform", ["feishu", "wecom"])
async def test_one_login_code_signs_in_once_even_from_two_attempts_at_once(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    """两个浏览器各自发起登录、几乎同时带回同一个 code：先到的登录，后到的被告知已用过。"""
    router: Any
    if platform == "feishu":
        router = auth_feishu
        await feishu_login.seed(db_session)

        async def info(*_: Any) -> dict[str, str]:
            return {"user_id": "employee1", "open_id": "ou"}

        monkeypatch.setattr(FeishuClient, "user_info_by_code", info)
    else:
        router = auth_wecom
        await wecom_login._seed(db_session)
        found = wecom_login._fake_userinfo("zhangsan")
        monkeypatch.setattr(WeComClient, "user_info_by_code", found)

    async def state_for(browser: httpx.AsyncClient) -> str:
        begun = await browser.get(f"/api/auth/{platform}/start", params={"redirect": "/bots"})
        return parse_qs(urlparse(begun.headers["location"]).query)["state"][0]

    async def back(browser: httpx.AsyncClient, state: str) -> httpx.Response:
        return await browser.get(
            f"/api/auth/{platform}/callback", params={"code": "code-1", "state": state}
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as other:
        mine, theirs = await state_for(client), await state_for(other)
        one, two = await one_after_another(
            monkeypatch, db_engine, router, lambda: back(client, mine), lambda: back(other, theirs)
        )
    assert one.headers["location"] == "/bots"
    assert two.headers["location"] == "/login?error=code_replayed"
    assert SESSION_COOKIE in one.cookies and SESSION_COOKIE not in two.cookies
    assert await db_session.scalar(select(func.count()).select_from(AdminSession)) == 1
