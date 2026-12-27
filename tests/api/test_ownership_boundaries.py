"""归属边界：AI 员工的配置只有它的创建者和协作者能动，个人授权只有本人在网页登录后能动。

平台管理员和员工所在团队的负责人也不例外，所以每条都拿「无关的成员」「同团队的负责人」「无关的
平台管理员」各试一遍，再由有权的人用同样的请求做成一次，证明被拒是因为人不对，而不是请求本身
不成立。
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.routers import bot_workspace
from coreman.core.bots import workspace_transfer
from coreman.core.db.models import (
    AuditLog,
    Bot,
    BotConversationAlias,
    BotHumanPartner,
    BotSkill,
    CronJob,
    InboundEvent,
    Memory,
    Task,
    Team,
    User,
    UserIdentity,
    UserReached,
    WecomPersonalBinding,
)
from tests.api.conftest import login_as, login_existing
from tests.api.my_assistant_helpers import as_bot_token
from tests.api.test_bot_skills import prepare as prepare_skill
from tests.api.test_bot_workspace import setup as setup_workspace
from tests.api.test_infra_memories import prepare as prepare_memory
from tests.api.test_oauth_server import bearer_client, tokens
from tests.api.test_wecom_binding import BASE as WECOM
from tests.api.test_wecom_binding import mock_wecom
from tests.api.test_wecom_bot_provisions import _fake
from tests.api.test_wecom_personal import SENDER, bind
from tests.integration.test_human_collaboration import setup as setup_collaboration
from tests.integration.worker_helpers import seed_bot

OUTSIDERS = pytest.mark.parametrize("role", ["member", "team_lead", "platform_admin"])
Call = tuple[str, str, dict[str, Any]]


async def _unlike(client: httpx.AsyncClient, calls: list[Call], expected: int) -> dict[str, int]:
    """逐个发请求，只留下返回码不对的：一次看全哪几个没拦住（或没做成）。"""
    wrong = {}
    for method, url, options in calls:
        status = (await client.request(method, url, **options)).status_code
        if status != expected:
            wrong[f"{method} {url}"] = status
    return wrong


async def _login_owner(client: httpx.AsyncClient, db_session: AsyncSession, bot: Bot) -> None:
    owner = await db_session.get(User, bot.created_by)
    assert owner is not None
    await login_existing(client, db_session, owner)


async def _login_outsider(
    client: httpx.AsyncClient, db_session: AsyncSession, bot: Bot, role: str
) -> User:
    """与员工同一个团队、但既不是创建者也不是协作者：团队负责人能启停员工，不等于能动这些。"""
    team = Team(slug="demo-team", name_zh="示例团队")
    db_session.add(team)
    await db_session.flush()
    bot.team_id = team.id
    return await login_as(client, db_session, role=role, team_id=team.id)


@OUTSIDERS
async def test_colleagues_an_employee_may_ask_are_managed_by_its_owner(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    bot, _, _, partner, _ = await setup_collaboration(db_session)
    base = f"/api/admin/bots/{bot.id}"
    options: Call = ("GET", f"{base}/human-collaborator-options", {"params": {"q": "库存"}})
    pause: Call = (
        "PATCH",
        f"{base}/human-collaborators/{partner.id}",
        {"json": {"enabled": False}, "headers": {"If-Match": '"1"'}},
    )
    remove: Call = (
        "DELETE",
        f"{base}/human-collaborators/{partner.id}",
        {"headers": {"If-Match": '"1"'}},
    )
    await _login_outsider(client, db_session, bot, role)
    assert await _unlike(client, [options, pause, remove], 403) == {}
    await db_session.refresh(partner)
    assert partner.enabled and not partner.archived and partner.version == 1

    await _login_owner(client, db_session, bot)
    found = await client.request(options[0], options[1], **options[2])
    assert [p["name"] for p in found.json()["data"]] == ["库存专家"]
    assert (await client.request(remove[0], remove[1], **remove[2])).status_code == 204
    kept = await db_session.get(BotHumanPartner, partner.id, populate_existing=True)
    assert kept is not None and kept.archived


@OUTSIDERS
async def test_group_alias_is_unlinked_only_by_the_employees_owner(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    alias = BotConversationAlias(bot_id=bot.id, alias="订单异常", chat_id="oc_g")
    db_session.add(alias)
    await db_session.commit()
    url = f"/api/admin/bots/{bot.id}/api-aliases/{alias.id}"
    await _login_outsider(client, db_session, bot, role)
    assert (await client.delete(url)).status_code == 403
    assert await db_session.scalar(select(BotConversationAlias.alias)) == "订单异常"
    await _login_owner(client, db_session, bot)
    assert (await client.delete(url)).status_code == 200
    assert await db_session.scalar(select(BotConversationAlias.alias)) is None


async def test_managing_one_employee_does_not_reach_anothers_things(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    # 网址里填自己的员工、编号填别人的：归属检查过得去，得靠「这条记录属于这个员工」拦住。
    bot, _, _, partner, _ = await setup_collaboration(db_session)
    alias = BotConversationAlias(bot_id=bot.id, alias="订单异常", chat_id="oc_g")
    db_session.add(alias)
    neighbour = await login_as(client, db_session)
    own = Bot(
        bot_key="own_bot",
        platform="feishu",
        name="自己的员工",
        created_by=neighbour.id,
        model=bot.model,
        working_dir="/data/skills/own_bot",
        credentials_enc="unused",
    )
    db_session.add(own)
    await db_session.commit()
    base, match = f"/api/admin/bots/{own.id}", {"If-Match": '"1"'}
    person = f"{base}/human-collaborators/{partner.id}"
    calls: list[Call] = [
        ("PATCH", person, {"json": {"enabled": False}, "headers": match}),
        ("DELETE", person, {"headers": match}),
        ("DELETE", f"{base}/api-aliases/{alias.id}", {}),
    ]
    assert (await client.get(f"{base}/human-collaborators")).json()["data"] == []
    assert await _unlike(client, calls, 404) == {}
    await db_session.refresh(partner)
    assert partner.enabled and not partner.archived
    assert await db_session.scalar(select(BotConversationAlias.alias)) == "订单异常"


@OUTSIDERS
async def test_memories_are_written_only_by_the_employees_owner(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    bot, _, _ = await prepare_memory(db_session)
    base = f"/api/admin/bots/{bot.id}/memories"
    await _login_owner(client, db_session, bot)
    first = {"file_name": "policy.md", "content": "原来的规则"}
    created = (await client.post(base, json=first)).json()["data"]
    match = {"If-Match": str(created["version"])}
    calls: list[Call] = [
        ("POST", base, {"json": {"file_name": "extra.md", "content": "别人塞的"}}),
        (
            "PUT",
            f"{base}/{created['id']}",
            {"json": {**first, "content": "别人改的"}, "headers": match},
        ),
        ("DELETE", f"{base}/{created['id']}", {"headers": match}),
    ]
    await _login_outsider(client, db_session, bot, role)
    assert await _unlike(client, calls, 403) == {}
    rows = await db_session.execute(select(Memory.file_name, Memory.content, Memory.version))
    assert [tuple(row) for row in rows] == [("policy.md", "原来的规则", 1)]
    assert await db_session.scalar(select(Memory.deleted_at)) is None

    await _login_owner(client, db_session, bot)
    assert await _unlike(client, calls[:2], 200) == {}
    # 改过一次，版本号变了：删除要带新的。
    latest = {"headers": {"If-Match": str(created["version"] + 1)}}
    assert (await client.delete(f"{base}/{created['id']}", **latest)).status_code == 200
    saved = await db_session.execute(select(Memory.file_name, Memory.content, Memory.deleted_at))
    contents = {name: (content, deleted is None) for name, content, deleted in saved}
    assert contents == {"extra.md": ("别人塞的", True), "policy.md": ("", False)}


@OUTSIDERS
async def test_skills_are_listed_and_changed_only_by_the_employees_owner(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    # prepare_skill 会以创建者登录；下面换成无关的人。
    bot, skill, _ = await prepare_skill(client, db_session)
    base = f"/api/admin/bots/{bot.id}/skills"
    install: Call = (
        "POST",
        f"{base}/{skill.id}/install",
        {"json": {"user_env_vars": {"API_KEY": "synthetic"}}},
    )
    await _login_outsider(client, db_session, bot, role)
    assert await _unlike(client, [("GET", base, {}), install], 403) == {}
    assert await db_session.scalar(select(Task.id)) is None
    assert await db_session.scalar(select(BotSkill.status)) is None

    db_session.add(BotSkill(bot_id=bot.id, skill_id=skill.id, status="installed"))
    await db_session.commit()
    uninstall: Call = ("DELETE", f"{base}/{skill.id}", {"headers": {"If-Match": "1"}})
    assert await _unlike(client, [uninstall], 403) == {}
    assert await db_session.scalar(select(BotSkill.status)) == "installed"

    await _login_owner(client, db_session, bot)
    assert [s["name"] for s in (await client.get(base)).json()["data"]["items"]] == ["query"]
    done = await client.request(uninstall[0], uninstall[1], **uninstall[2])
    assert done.status_code == 200 and done.json()["data"]["status"] == "uninstalled", done.text
    assert await db_session.scalar(select(BotSkill.status)) == "uninstalled"
    queued = await client.request(install[0], install[1], **install[2])
    assert queued.status_code == 200, queued.text
    assert await db_session.scalar(select(Task.kind)) == "skill_install"


@OUTSIDERS
async def test_workspace_files_are_reached_only_by_the_employees_owner(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
) -> None:
    node = AsyncMock(
        return_value={"success": True, "workspace_protocol": 1, "initialized": True, "content": "x"}
    )
    monkeypatch.setattr(bot_workspace, "call_agent", node)
    monkeypatch.setattr(workspace_transfer, "call_agent", node)
    bot, base = await setup_workspace(client, db_session)
    owner = await db_session.get(User, bot.created_by)
    assert owner is not None
    write = {"path": "AGENTS.md", "content": "改写", "expected_hash": None}
    calls: list[Call] = [
        ("GET", f"{base}/file", {"params": {"path": "AGENTS.md"}}),
        ("PUT", f"{base}/file", {"json": write}),
        ("GET", f"{base}/git/status", {}),
        ("GET", f"{base}/git/diff", {"params": {"path": "AGENTS.md"}}),
        ("POST", f"{base}/initialize", {}),
    ]
    await _login_outsider(client, db_session, bot, role)
    assert await _unlike(client, calls, 403) == {}
    node.assert_not_called()
    assert await db_session.scalar(select(AuditLog.id)) is None

    await login_existing(client, db_session, owner)
    assert await _unlike(client, calls, 200) == {}
    sent = {c.args[2] for c in node.call_args_list}
    assert {
        "workspace-read",
        "workspace-write",
        "workspace-git-status",
        "workspace-git-diff",
    } <= sent


@OUTSIDERS
async def test_schedules_and_group_names_belong_to_the_employees_owner(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    bot, _, _ = await seed_bot(db_session)
    # 无关的人自己也绑了平台账号：拒绝只能来自归属检查。
    outsider = await _login_outsider(client, db_session, bot, role)
    for user_id, name in ((bot.created_by, "creator"), (outsider.id, "outsider")):
        db_session.add_all(
            [
                UserIdentity(user_id=user_id, platform="wecom", platform_user_id=name),
                UserReached(bot_id=bot.id, user_id=user_id, platform_chat_id=f"private-{name}"),
            ]
        )
    db_session.add(
        InboundEvent(
            bot_id=bot.id,
            platform="wecom",
            platform_msg_id="m1",
            kind="message",
            chat_type="group",
            chat_id="group-1",
            payload={},
            reply_context={},
        )
    )
    await db_session.commit()
    path = "/api/admin/cron-jobs"
    body = {
        "bot_id": str(bot.id),
        "name": "日报",
        "cron_expression": "0 9 * * *",
        "prompt": "写日报",
    }
    chats = {"params": {"bot_id": str(bot.id)}}
    denied = await client.get(f"{path}/notification-chats", **chats)
    assert denied.status_code == 403 and "group-1" not in denied.text
    assert (await client.post(path, json=body)).status_code == 403
    assert await db_session.scalar(select(CronJob.id)) is None

    await _login_owner(client, db_session, bot)
    listed = await client.get(f"{path}/notification-chats", **chats)
    assert listed.json()["data"] == ["group-1"]
    assert (await client.post(path, json=body)).status_code == 201
    assert await db_session.scalar(select(CronJob.created_by)) == bot.created_by


WECOM_CALLS: list[Call] = [
    ("GET", WECOM, {}),
    ("GET", f"{WECOM}/scan", {}),
    ("POST", f"{WECOM}/scan", {}),
    ("DELETE", f"{WECOM}/scan", {}),
    ("PATCH", WECOM, {"json": {"authorization_level": "all"}}),
    ("POST", f"{WECOM}/check", {}),
    ("POST", f"{WECOM}/renewed", {}),
    ("DELETE", WECOM, {}),
]


@pytest.mark.parametrize("credential", ["bot_token", "oauth"])
async def test_wecom_binding_needs_the_member_signed_in_on_the_page(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    credential: str,
) -> None:
    """本人的机器人令牌、OAuth 令牌都可能在 Agent 手里：不能替本人扫码、提档位或解除绑定。"""
    qr = _fake(monkeypatch)
    # 拿 OAuth 令牌要先以本人登录走完授权页，两种情形共用这位成员。
    issued, _, user = await tokens(client, db_session, scope="api")
    db_session.add(
        UserIdentity(user_id=user.id, platform="wecom", platform_user_id="binder", open_id=SENDER)
    )
    await db_session.commit()
    before = await bind(db_session, app, user)
    epoch, credentials = before.context_epoch, before.credentials_enc

    async def state() -> WecomPersonalBinding:
        row = await db_session.get(WecomPersonalBinding, user.id, populate_existing=True)
        assert row is not None
        return row

    with respx.mock(assert_all_called=False) as upstream:
        mock_wecom(upstream)
        if credential == "oauth":
            async with bearer_client(app, issued["access_token"]) as agent:
                assert (await agent.get("/api/admin/auth/me")).status_code == 200
                assert await _unlike(agent, WECOM_CALLS, 403) == {}
        else:
            with monkeypatch.context() as patched:
                as_bot_token(client, patched, user)
                assert (await client.get("/api/admin/auth/me")).status_code == 200
                assert await _unlike(client, WECOM_CALLS, 403) == {}
            client.cookies.delete("bot_token")
        assert not upstream.calls and not qr.generated
        row = await state()
        assert (row.status, row.authorization_level, row.scan_status) == ("bound", "readonly", None)
        assert (row.context_epoch, row.credentials_enc) == (epoch, credentials)

        # 同一位成员在网页登录后，同样的请求全部做得成。
        await login_existing(client, db_session, user)
        assert await _unlike(client, WECOM_CALLS, 200) == {}
    assert len(qr.generated) == 1 and (await state()).status == "unbound"
