"""团队：归队规则整体替换、只有管理角色能改、按团队列出成员。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AuditLog, Team, TeamRule, User
from tests.api.conftest import login_as


async def _rules(session: AsyncSession, team: Team) -> list[str]:
    rows = await session.scalars(
        select(TeamRule.dept_path_contains)
        .where(TeamRule.team_id == team.id)
        .order_by(TeamRule.sort_order)
    )
    return list(rows)


async def _team(session: AsyncSession, slug: str, *depts: str) -> Team:
    team = Team(slug=slug, name_zh=slug)
    session.add(team)
    await session.flush()
    session.add_all(
        [TeamRule(team_id=team.id, dept_path_contains=d, sort_order=i) for i, d in enumerate(depts)]
    )
    await session.commit()
    return team


async def test_saving_rules_replaces_the_old_ones(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    team = await _team(db_session, "backend", "服务端", "后端")
    other = await _team(db_session, "design", "设计")
    await login_as(client, db_session, role="ai_committee")
    path = f"/api/admin/teams/{team.id}/rules"

    saved = await client.put(path, json=[{"platform": "wecom", "dept_path_contains": "平台"}])
    assert saved.status_code == 200, saved.text
    [rule] = saved.json()["data"]["rules"]
    # 平台丢了，这条规则就会连飞书的同名部门也一起收进来。
    assert (rule["platform"], rule["dept_path_contains"]) == ("wecom", "平台")
    assert await _rules(db_session, team) == ["平台"]

    # 页面上把最后一条也删掉再保存。
    emptied = await client.put(path, json=[])
    assert emptied.status_code == 200 and emptied.json()["data"]["rules"] == []
    assert await _rules(db_session, team) == []
    assert await _rules(db_session, other) == ["设计"]


@pytest.mark.parametrize("role", ["member", "team_lead"])
async def test_teams_are_changed_only_by_managers(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    team = await _team(db_session, "backend", "服务端")
    path = f"/api/admin/teams/{team.id}"
    body: dict[str, Any] = {"slug": "backend", "name_zh": "改名", "is_default": True}
    rules = [{"dept_path_contains": "全公司"}]
    await login_as(client, db_session, role=role)

    assert (await client.put(path, json=body)).status_code == 403
    assert (await client.put(f"{path}/rules", json=rules)).status_code == 403
    assert (await client.delete(path)).status_code == 403
    await db_session.refresh(team)
    assert (team.name_zh, team.is_default) == ("backend", False)
    assert await _rules(db_session, team) == ["服务端"]
    assert await db_session.scalar(select(AuditLog.id)) is None

    # 同样的请求换成管理角色都能做成，说明上面是被角色挡下的。
    await login_as(client, db_session, role="ai_committee")
    assert (await client.put(path, json=body)).status_code == 200
    assert (await client.put(f"{path}/rules", json=rules)).status_code == 200
    assert (await client.delete(path)).status_code == 200


@pytest.mark.parametrize("role", ["member", "ai_committee"])
async def test_users_can_be_listed_by_team(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    backend, design = await _team(db_session, "backend"), await _team(db_session, "design")
    db_session.add_all(
        [
            User(login_name="in-backend", display_name="甲", team_id=backend.id),
            User(login_name="in-design", display_name="乙", team_id=design.id),
            User(login_name="unassigned", display_name="丙"),
        ]
    )
    await db_session.commit()
    await login_as(client, db_session, role=role)
    for team, name in ((backend, "in-backend"), (design, "in-design")):
        page = (await client.get("/api/admin/users", params={"team_id": str(team.id)})).json()
        assert [u["login_name"] for u in page["data"]["items"]] == [name]
        assert page["data"]["total"] == 1
