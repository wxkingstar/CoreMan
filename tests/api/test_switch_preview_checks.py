"""换运行时弹框的预览：没权限的人、去不了的目标不去连节点；原机器坏了照样能预览。"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, RelayServer, Team, User
from coreman.core.relay import agent_client
from coreman.core.runtime_nodes.transport import NODE_OFFLINE
from tests.api.conftest import login_as, login_existing
from tests.fakes.runtime_node import add_node_relay
from tests.integration.worker_helpers import seed_bot


class Nodes:
    """各实例所在的节点：`seen` 记下发过去的命令，`broken` 里的（实例，命令）换成给定的应答。"""

    def __init__(self) -> None:
        self.seen: list[tuple[uuid.UUID, str]] = []
        self.broken: dict[tuple[uuid.UUID, str], Any] = {}

    def http(self, relay: RelayServer) -> httpx.AsyncClient:
        async def answer(request: httpx.Request) -> httpx.Response:
            operation = json.loads(request.content)["type"]
            self.seen.append((relay.id, operation))
            how = self.broken.get((relay.id, operation))
            if how == "offline":
                return httpx.Response(503, text=NODE_OFFLINE)
            if how == "unreachable":
                raise httpx.ConnectTimeout("")
            if how == "silent":
                await asyncio.Event().wait()
            if how is not None:
                return httpx.Response(200, json={"success": True, **how})
            result = {
                "ping": {"workspace_protocol": 1, "workspace_probe": 1},
                "workspace-info": {"exists": True, "empty": False, "owned": True},
                # 两台机器各有各的盘。
                "workspace-probe": {"found": False},
            }[operation]
            return httpx.Response(200, json={"success": True, **result})

        return httpx.AsyncClient(
            base_url="http://runtime", transport=httpx.MockTransport(answer), trust_env=False
        )


@pytest.fixture
def nodes(monkeypatch: pytest.MonkeyPatch) -> Nodes:
    fake = Nodes()
    monkeypatch.setattr(agent_client, "make_http", fake.http)
    return fake


async def _scene(
    client: httpx.AsyncClient, session: AsyncSession, **values: Any
) -> tuple[Bot, RelayServer, RelayServer]:
    """员工、它现在的实例、一个可去的目标；登录的是创建者。"""
    bot, source, _ = await seed_bot(session, model="claude-sonnet-5-6")
    target = await add_node_relay(session, name="target", **values)
    await session.commit()
    creator = await session.get(User, bot.created_by)
    assert creator is not None
    await login_existing(client, session, creator)
    return bot, source, target


async def _preview(client: httpx.AsyncClient, bot: Bot, relay_id: uuid.UUID) -> httpx.Response:
    return await client.post(
        f"/api/admin/bots/{bot.id}/workspace/switch-preview",
        json={"relay_server_id": str(relay_id)},
    )


async def _team(session: AsyncSession, slug: str) -> Team:
    team = Team(slug=slug, name_zh=slug)
    session.add(team)
    await session.flush()
    return team


async def test_people_who_cannot_switch_get_no_preview(
    client: httpx.AsyncClient, db_session: AsyncSession, nodes: Nodes
) -> None:
    bot, _, target = await _scene(client, db_session)
    team = await _team(db_session, "sales")
    bot.team_id = team.id
    await db_session.commit()
    for role, team_id in (("member", None), ("member", team.id), ("team_lead", team.id)):
        await login_as(client, db_session, role=role, team_id=team_id)
        refused = await _preview(client, bot, target.id)
        assert refused.status_code == 403, refused.text
    assert nodes.seen == []
    # 平台管理者能替别人换运行时，也就能预览；能去哪台按他自己算，不按创建者算。
    target.visibility = "admins"
    target.team_id = (await _team(db_session, "elsewhere")).id
    await db_session.commit()
    await login_as(client, db_session, role="ai_committee")
    allowed = await _preview(client, bot, target.id)
    assert allowed.status_code == 200, allowed.text


@pytest.mark.parametrize(
    "kind", ["missing", "stopped", "no_node", "private", "admins_only", "another_team"]
)
async def test_a_target_the_creator_cannot_use_is_refused_before_any_command(
    client: httpx.AsyncClient, db_session: AsyncSession, nodes: Nodes, kind: str
) -> None:
    bot, _, target = await _scene(client, db_session)
    stranger = User(login_name="stranger", display_name="别人")
    db_session.add(stranger)
    await db_session.flush()
    relay_id = target.id
    if kind == "missing":
        relay_id = uuid.uuid4()
    elif kind == "stopped":
        target.is_active = False
    elif kind == "no_node":
        target.runtime_node_id = None
    elif kind == "private":
        target.visibility, target.owner_id = "private", stranger.id
    elif kind == "admins_only":
        target.visibility = "admins"
    else:
        target.team_id = (await _team(db_session, "elsewhere")).id
    await db_session.commit()
    refused = await _preview(client, bot, relay_id)
    assert refused.status_code == 422, refused.text
    assert refused.json()["message"] == "目标运行时未注册或不可用"
    assert nodes.seen == []


@pytest.mark.parametrize("whose", ["bot", "creator", "current"])
async def test_targets_of_the_right_team_and_the_current_runtime_can_be_previewed(
    client: httpx.AsyncClient, db_session: AsyncSession, nodes: Nodes, whose: str
) -> None:
    """员工所在团队的、创建者所在团队的都能去；留在现在这台不看可见范围和团队。"""
    bot, source, target = await _scene(client, db_session)
    team = await _team(db_session, "sales")
    if whose == "current":
        target = source
        source.visibility, source.team_id = "admins", team.id
    else:
        target.team_id = team.id
        if whose == "bot":
            bot.team_id = team.id
        else:
            creator = await db_session.get(User, bot.created_by)
            assert creator is not None
            creator.team_id = team.id
    await db_session.commit()
    shown = await _preview(client, bot, target.id)
    assert shown.status_code == 200, shown.text
    assert shown.json()["data"]["owned"] is True


@pytest.mark.parametrize("problem", ["offline", "outdated", "silent"])
async def test_the_preview_still_opens_when_the_current_runtime_is_down(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    nodes: Nodes,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    """最需要换机时正是原机器离线、太旧或一直不应答：标明它不在线，目标的情况照样给出来。"""
    from coreman.api.routers import bots_extra

    class Hurried:
        """探测原机器等的那十秒换成一瞬间，其余照旧。"""

        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        @staticmethod
        def timeout(seconds: float) -> asyncio.Timeout:
            return asyncio.timeout(seconds / 200)

    if problem == "silent":
        monkeypatch.setattr(bots_extra, "asyncio", Hurried())
    bot, source, target = await _scene(client, db_session)
    how = {"workspace_protocol": 0} if problem == "outdated" else problem
    nodes.broken[(source.id, "ping")] = how
    shown = await asyncio.wait_for(_preview(client, bot, target.id), 10)
    assert shown.status_code == 200, shown.text
    data = shown.json()["data"]
    assert data["source_online"] is False
    assert (data["exists"], data["empty"], data["owned"]) == (True, False, True)
    # 原机器问不到，不能说两边是同一份目录。
    assert data["shared"] is False and data["rebind"] is False
    assert (source.id, "workspace-probe") not in nodes.seen


async def test_an_employee_without_a_runtime_can_preview_its_first_one(
    client: httpx.AsyncClient, db_session: AsyncSession, nodes: Nodes
) -> None:
    bot, _, target = await _scene(client, db_session)
    bot.relay_server_id = None
    await db_session.commit()
    shown = await _preview(client, bot, target.id)
    assert shown.status_code == 200, shown.text
    assert shown.json()["data"]["source_online"] is False
    assert {relay_id for relay_id, _ in nodes.seen} == {target.id}


@pytest.mark.parametrize(
    ("operation", "problem"), [("ping", "offline"), ("workspace-info", "unreachable")]
)
async def test_an_unreachable_target_is_explained(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    nodes: Nodes,
    operation: str,
    problem: str,
) -> None:
    bot, source, target = await _scene(client, db_session)
    nodes.broken[(target.id, operation)] = problem
    failed = await _preview(client, bot, target.id)
    assert failed.status_code == 502, failed.text
    assert failed.json()["message"] == "无法检查目标目录，请检查运行时连接"
    # 目标恢复后，原机器在线时预览照常，标明它在线。
    nodes.broken.clear()
    shown = await _preview(client, bot, target.id)
    assert shown.status_code == 200, shown.text
    assert shown.json()["data"]["source_online"] is True
