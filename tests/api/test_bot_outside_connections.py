"""员工对外的几样设置：API 驱动与群别名、告警来源、可求助的同事、求助凭证、工作文件的留痕。"""

from __future__ import annotations

import time
import uuid
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.api.routers import bot_workspace
from coreman.core.bots import workspace_transfer
from coreman.core.chat import collaboration_setup
from coreman.core.chat.bot_collaboration import issue_capability
from coreman.core.db.models import (
    AuditLog,
    Bot,
    BotAlertSource,
    BotCollaboration,
    BotConversationAlias,
    BotHumanPartner,
    User,
)
from tests.api.conftest import login_as, login_existing
from tests.api.test_api_tasks_api import _member_with_token
from tests.api.test_bot_workspace import setup as setup_workspace
from tests.integration.test_collaboration_tools import fresh
from tests.integration.test_human_collaboration import call, handoff, register
from tests.integration.test_human_collaboration import setup as setup_colleagues
from tests.integration.worker_helpers import seed_bot


async def _feishu_bot(session: AsyncSession) -> Bot:
    bot, _, _ = await seed_bot(session)
    bot.platform = "feishu"
    await session.commit()
    return bot


async def _neighbour(session: AsyncSession, like: Bot) -> Bot:
    """归另一个人管的另一位员工。"""
    owner = User(login_name="neighbour", display_name="另一位创建者")
    session.add(owner)
    await session.flush()
    bot = Bot(
        bot_key="other_bot",
        name="另一位员工",
        platform="feishu",
        created_by=owner.id,
        relay_server_id=like.relay_server_id,
        model=like.model,
        working_dir="/data/skills/other_bot",
        credentials_enc="unused",
    )
    session.add(bot)
    await session.commit()
    return bot


async def _login_owner(client: httpx.AsyncClient, session: AsyncSession, bot: Bot) -> User:
    owner = await session.get(User, bot.created_by)
    assert owner is not None
    return await login_existing(client, session, owner)


async def _audits(session: AsyncSession, prefix: str) -> list[AuditLog]:
    return list(
        await session.scalars(
            select(AuditLog).where(AuditLog.action.like(f"{prefix}%")).order_by(AuditLog.id)
        )
    )


# ---- API 驱动与群别名 ----


async def test_turning_api_access_off_stops_new_calls_and_is_audited_once(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot = await _feishu_bot(db_session)
    _, token = await _member_with_token(client, db_session, bot)
    auth = {"Authorization": f"Bearer {token['token']}"}
    owner = await _login_owner(client, db_session, bot)

    async def switch(enabled: bool) -> None:
        reply = await client.patch(
            f"/api/admin/bots/{bot.id}/api-access", json={"enabled": enabled}
        )
        assert reply.status_code == 200 and reply.json()["data"]["enabled"] is enabled
        await db_session.refresh(bot)
        assert bot.api_access is enabled

    async def drive(request_id: str) -> httpx.Response:
        body = {"bot_key": bot.bot_key, "prompt": "整理告警", "request_id": request_id}
        return await client.post("/api/infra/tasks", json=body, headers=auth)

    await switch(True)
    assert (await drive("r-1")).status_code == 202
    await switch(False)
    refused = await drive("r-2")
    assert refused.status_code == 403 and "允许 API 驱动" in refused.json()["message"]
    # 已经关着再点一次关闭：不多记一笔。
    await switch(False)
    rows = await _audits(db_session, "bot.api_access")
    assert [(row.actor_id, row.target_id, row.diff) for row in rows] == [
        (owner.id, str(bot.id), {"api_access": True}),
        (owner.id, str(bot.id), {"api_access": False}),
    ]


async def test_group_alias_is_unlinked_only_through_its_own_employee(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot = await _feishu_bot(db_session)
    other = await _neighbour(db_session, bot)
    own = BotConversationAlias(bot_id=bot.id, alias="订单异常", chat_id="oc_own")
    foreign = BotConversationAlias(bot_id=other.id, alias="退款提醒", chat_id="oc_other")
    db_session.add_all([own, foreign])
    await db_session.commit()
    own_id, foreign_id = own.id, foreign.id
    owner = await _login_owner(client, db_session, bot)

    base = f"/api/admin/bots/{bot.id}/api-aliases"
    assert (await client.delete(f"{base}/{foreign_id}")).status_code == 404
    left = await db_session.scalars(select(BotConversationAlias.alias))
    assert set(left) == {"订单异常", "退款提醒"}
    assert await _audits(db_session, "bot.api_alias") == []

    assert (await client.delete(f"{base}/{own_id}")).status_code == 200
    assert list(await db_session.scalars(select(BotConversationAlias.alias))) == ["退款提醒"]
    [row] = await _audits(db_session, "bot.api_alias")
    assert row.action == "bot.api_alias.unbind"
    assert (row.actor_id, row.actor_login) == (owner.id, owner.login_name)
    assert (row.target_id, row.diff) == (str(bot.id), {"alias": "订单异常", "chat_id": "oc_own"})


# ---- 告警来源 ----


async def _alert_source(session: AsyncSession, bot: Bot, service: User) -> BotAlertSource:
    row = BotAlertSource(
        bot_id=bot.id, chat_id="oc_alert", sender_union_id="on_x", service_user_id=service.id
    )
    session.add(row)
    await session.commit()
    return row


async def _users(session: AsyncSession, *rows: User) -> None:
    session.add_all(rows)
    await session.commit()


async def test_alert_source_only_switches_to_a_member_in_service(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot = await _feishu_bot(db_session)
    service = User(login_name="svc-a", display_name="服务账号甲")
    successor = User(login_name="svc-b", display_name="服务账号乙")
    left = User(login_name="svc-off", display_name="已停用", status="disabled")
    first_run = User(login_name="setup-admin", display_name="引导账号", source="bootstrap")
    await _users(db_session, service, successor, left, first_run)
    row = await _alert_source(db_session, bot, service)
    await login_as(client, db_session, role="platform_admin")
    url = f"/api/admin/bots/{bot.id}/alert-sources/{row.id}"

    for who in (left.id, first_run.id, uuid.uuid4()):
        reply = await client.patch(
            url, json={"service_user_id": str(who), "dedupe_seconds": 60, "enabled": False}
        )
        assert reply.status_code == 422, (who, reply.text)
        await db_session.refresh(row)
        assert (row.service_user_id, row.dedupe_seconds, row.enabled) == (service.id, 600, True)

    reply = await client.patch(url, json={"service_user_id": str(successor.id)})
    assert reply.status_code == 200, reply.text
    # 去重窗口可以改成 0（不去重），没提到的几项保持原样。
    reply = await client.patch(url, json={"dedupe_seconds": 0})
    assert reply.status_code == 200 and reply.json()["data"]["dedupe_seconds"] == 0
    await db_session.refresh(row)
    assert (row.service_user_id, row.dedupe_seconds, row.enabled) == (successor.id, 0, True)


async def test_alert_source_is_changed_only_through_its_own_employee(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot = await _feishu_bot(db_session)
    other = await _neighbour(db_session, bot)
    service = User(login_name="svc-a", display_name="服务账号甲")
    await _users(db_session, service)
    row = await _alert_source(db_session, other, service)
    await login_as(client, db_session, role="platform_admin")
    wrong = f"/api/admin/bots/{bot.id}/alert-sources/{row.id}"
    assert (await client.patch(wrong, json={"enabled": False})).status_code == 404
    assert (await client.delete(wrong)).status_code == 404
    await db_session.refresh(row)
    assert row.enabled is True
    right = f"/api/admin/bots/{other.id}/alert-sources/{row.id}"
    assert (await client.patch(right, json={"enabled": False})).status_code == 200


async def test_alert_source_changes_are_audited(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot = await _feishu_bot(db_session)
    service = User(login_name="svc-a", display_name="服务账号甲")
    successor = User(login_name="svc-b", display_name="服务账号乙")
    await _users(db_session, service, successor)
    actor = await login_as(client, db_session, role="platform_admin")
    base = f"/api/admin/bots/{bot.id}/alert-sources"
    body = {
        "chat_id": "oc_alert",
        "sender_union_id": "on_x",
        "service_user_id": str(service.id),
    }
    created = await client.post(base, json=body)
    assert created.status_code == 200, created.text
    url = f"{base}/{created.json()['data']['id']}"
    changed = await client.patch(url, json={"service_user_id": str(successor.id)})
    assert changed.status_code == 200
    assert (await client.delete(url)).status_code == 200

    rows = await _audits(db_session, "bot.alert_source")
    # 以谁的身份处理告警换过人，要能查出是谁、什么时候换的。
    assert [(row.action, (row.diff or {})["service_user_id"]) for row in rows] == [
        ("bot.alert_source.create", str(service.id)),
        ("bot.alert_source.update", str(successor.id)),
        ("bot.alert_source.delete", str(successor.id)),
    ]
    for row in rows:
        assert (row.actor_id, row.actor_login) == (actor.id, actor.login_name)
        assert (row.target_type, row.target_id) == (
            "bot_alert_source",
            created.json()["data"]["id"],
        )
        assert (row.diff or {})["bot_id"] == str(bot.id)


# ---- 可以求助的同事 ----


def _colleagues(bot: Bot, suffix: str = "") -> str:
    return f"/api/admin/bots/{bot.id}/human-collaborators{suffix}"


async def test_a_paused_colleague_can_be_asked_again_after_resuming(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, origin, helper, partner, task = await setup_colleagues(db_session)
    owner = await _login_owner(client, db_session, bot)
    url = _colleagues(bot, f"/{partner.id}")

    async def can_ask() -> list[str]:
        """员工这一轮能找到的同事。"""
        found = await call(db_session, task, origin, "search_collaborators", {})
        return [item["id"] for item in found["items"]]

    paused = await client.patch(url, json={"enabled": False}, headers={"If-Match": '"1"'})
    assert paused.status_code == 200 and paused.json()["data"]["enabled"] is False
    assert await can_ask() == []

    resumed = await client.patch(url, json={"enabled": True}, headers={"If-Match": '"2"'})
    assert resumed.status_code == 200 and resumed.json()["data"]["enabled"] is True
    [listed] = (await client.get(_colleagues(bot))).json()["data"]
    assert listed["id"] == str(partner.id) and listed["enabled"] is True
    assert await can_ask() == [f"human:{helper.id}"]
    assert (await register(db_session, task, origin, helper)).status == "pending"

    rows = await _audits(db_session, "bot.collaboration.human_")
    assert [(row.action, row.actor_id, (row.diff or {})["enabled"]) for row in rows] == [
        ("bot.collaboration.human_pause", owner.id, False),
        ("bot.collaboration.human_enable", owner.id, True),
    ]


async def test_a_removed_colleague_can_be_added_back(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, origin, helper, partner, task = await setup_colleagues(db_session)
    await _login_owner(client, db_session, bot)
    # 先停用再移除：重新添加后应当是启用的，不能带着旧状态回来。
    url = _colleagues(bot, f"/{partner.id}")
    paused = await client.patch(url, json={"enabled": False}, headers={"If-Match": '"1"'})
    assert paused.status_code == 200
    assert (await client.delete(url, headers={"If-Match": '"2"'})).status_code == 204
    assert (await client.get(_colleagues(bot))).json()["data"] == []

    added = await client.post(
        _colleagues(bot), json={"user_id": str(helper.id), "responsibility": " 改管盘点 "}
    )
    assert added.status_code == 201, added.text
    # 沿用原来那一行：同一位员工和同事只能有一条，历史求助也还挂在它上面。
    assert added.json()["data"]["id"] == str(partner.id)
    [listed] = (await client.get(_colleagues(bot))).json()["data"]
    assert (listed["id"], listed["enabled"], listed["responsibility"]) == (
        str(partner.id),
        True,
        "改管盘点",
    )
    assert (await register(db_session, task, origin, helper)).partner_id == partner.id


async def test_colleagues_are_changed_only_through_their_own_employee(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, origin, helper, partner, task = await setup_colleagues(db_session)
    waiting = await register(db_session, task, origin, helper)
    await handoff(db_session, db_engine, task, waiting)
    other = await _neighbour(db_session, bot)
    # 登录的是另一位员工的创建者：地址写自己的员工，编号写别人的。
    await _login_owner(client, db_session, other)
    wrong, match = _colleagues(other, f"/{partner.id}"), {"If-Match": '"1"'}
    body = {"responsibility": "别人改的", "enabled": False}
    assert (await client.patch(wrong, json=body, headers=match)).status_code == 404
    assert (await client.delete(wrong, headers=match)).status_code == 404
    kept = await db_session.get(BotHumanPartner, partner.id, populate_existing=True)
    assert kept is not None
    assert (kept.responsibility, kept.enabled, kept.archived) == ("负责库存口径", True, False)
    await db_session.refresh(waiting)
    assert waiting.status == "waiting"

    await _login_owner(client, db_session, bot)
    right = _colleagues(bot, f"/{partner.id}")
    assert (await client.patch(right, json=body, headers=match)).status_code == 200


# ---- 求助凭证 ----


@pytest.mark.parametrize("entry", ["help", "mcp"])
@pytest.mark.parametrize("kind", ["expired", "altered", "made_up"])
async def test_an_unusable_help_credential_is_refused_as_such(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    entry: str,
) -> None:
    # 只假掉要问飞书的几步：机器人在不在群、应用能不能用。
    for name in ("in_chat", "available", "check_current_group", "begin_runtime"):
        monkeypatch.setattr(collaboration_setup, name, AsyncMock(return_value=True))
    _, peer, actor, _, task = await fresh(db_session)
    cipher = app.state.cipher
    good = issue_capability(cipher, task_id=task.id, user_id=str(actor.id))
    if kind == "expired":
        # 凭证 30 分钟有效，长回合真的会用到过期的。
        token = issue_capability(
            cipher, task_id=task.id, user_id=str(actor.id), now=time.time() - 1801
        )
    elif kind == "altered":
        middle = len(good) - 20
        token = good[:middle] + ("A" if good[middle] != "A" else "B") + good[middle + 1 :]
    else:
        token = "not-a-credential"
    question = {"target_bot_key": peer.bot_key, "question": "库存还有多少"}
    url, body = "/api/runtime/bot-help", question
    if entry == "mcp":
        url = "/api/runtime/collaboration/mcp"
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "request_collaboration",
                "arguments": {"collaborator_id": peer.bot_key, "question": question["question"]},
            },
        }

    async def asked() -> int:
        count = select(func.count()).select_from(BotCollaboration)
        return await db_session.scalar(count.where(BotCollaboration.source_task_id == task.id)) or 0

    reply = await client.post(url, json=body, headers={"Authorization": f"Bearer {token}"})
    assert reply.status_code == 401, reply.text
    assert reply.json()["message"] == "求助凭证无效或已过期"
    assert await asked() == 0
    # 对照：换成有效凭证，同样的请求真的会登记一条。
    reply = await client.post(url, json=body, headers={"Authorization": f"Bearer {good}"})
    assert reply.status_code == 200, reply.text
    assert await asked() == 1


# ---- 工作文件 ----


async def test_writing_and_initializing_the_workspace_are_audited(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer: dict[str, Any] = {"success": True, "workspace_protocol": 1}
    for module in (bot_workspace, workspace_transfer):
        monkeypatch.setattr(module, "call_agent", AsyncMock(return_value=answer))
    bot, url = await setup_workspace(client, db_session)
    written = await client.put(
        url + "/file",
        json={"path": "AGENTS.md", "content": "PRIVATE-RULES", "expected_hash": "a" * 64},
    )
    assert written.status_code == 200, written.text
    assert (await client.post(url + "/initialize")).status_code == 200
    # 只是看看不用留痕。
    assert (await client.get(url + "/file", params={"path": "AGENTS.md"})).status_code == 200

    rows = await _audits(db_session, "workspace.")
    owner = await db_session.get(User, bot.created_by)
    assert owner is not None
    assert [(row.action, row.actor_id, row.actor_login, row.target_id) for row in rows] == [
        ("workspace.write", owner.id, owner.login_name, str(bot.id)),
        ("workspace.initialize", owner.id, owner.login_name, str(bot.id)),
    ]
    assert "PRIVATE-RULES" not in str([row.diff for row in rows])
