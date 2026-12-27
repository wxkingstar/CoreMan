"""组织管理的规则：不能改比自己高的人、部门树按平台分开、团队改动留记录。"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AuditLog, Department, Team, User
from tests.api.conftest import login_as

CHANGES = {"role": {"role": "member"}, "status": {"status": "disabled"}, "job": {"position": "x"}}


async def _person(db_session: AsyncSession, role: str, team: Team) -> User:
    user = User(login_name=f"t_{role}", display_name="目标", role=role, team_id=team.id)
    db_session.add(user)
    await db_session.commit()
    return user


async def _team(db_session: AsyncSession) -> Team:
    team = Team(slug="a", name_zh="甲")
    db_session.add(team)
    await db_session.commit()
    return team


@pytest.mark.parametrize(
    ("actor", "target", "change"),
    [
        ("ai_committee", "platform_admin", "role"),
        ("ai_committee", "platform_admin", "status"),
        ("ai_committee", "platform_admin", "job"),
        ("team_lead", "ai_committee", "role"),
        ("team_lead", "ai_committee", "job"),
        ("team_lead", "platform_admin", "role"),
        ("team_lead", "platform_admin", "job"),
    ],
)
async def test_nobody_edits_someone_with_a_higher_role(
    client: httpx.AsyncClient, db_session: AsyncSession, actor: str, target: str, change: str
) -> None:
    team = await _team(db_session)
    person = await _person(db_session, target, team)
    await login_as(client, db_session, role=actor, team_id=team.id)
    r = await client.patch(f"/api/admin/users/{person.id}", json=CHANGES[change])
    assert r.status_code == 403, r.text
    await db_session.refresh(person)
    assert (person.role, person.status, person.position) == (target, "active", None)
    assert list(await db_session.scalars(select(AuditLog))) == []


@pytest.mark.parametrize("role", ["ai_committee", "team_lead"])
async def test_peers_with_the_same_role_can_be_edited(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    team = await _team(db_session)
    person = await _person(db_session, role, team)
    await login_as(client, db_session, role=role, team_id=team.id)
    r = await client.patch(f"/api/admin/users/{person.id}", json=CHANGES["job"])
    assert r.status_code == 200, r.text
    await db_session.refresh(person)
    assert person.position == "x"


async def test_department_tree_keeps_platforms_apart(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    db_session.add_all(
        [
            Department(platform="wecom", platform_dept_id="1", name="公司", path="公司"),
            Department(platform="feishu", platform_dept_id="0", name="集团", path="集团"),
        ]
    )
    await db_session.commit()
    await login_as(client, db_session)

    async def roots(**params: str) -> list[str]:
        r = await client.get("/api/admin/departments", params=params)
        assert r.status_code == 200, r.text
        return [node["name"] for node in r.json()["data"]]

    assert await roots(platform="wecom") == ["公司"]
    assert await roots(platform="feishu") == ["集团"]
    assert await roots() == ["公司"]  # 不带参数是企业微信


async def test_team_and_rule_changes_are_audited(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    actor = await login_as(client, db_session, role="ai_committee", login_name="keeper")
    team = {"slug": "backend", "name_zh": "服务端", "sort_order": 1, "enabled": True}
    created = await client.post("/api/admin/teams", json=team)
    assert created.status_code == 201, created.text
    tid = created.json()["data"]["id"]
    first = {"platform": None, "dept_path_contains": "服务端", "sort_order": 1}
    second = {"platform": "wecom", "dept_path_contains": "后端", "sort_order": 2}
    for r in (
        await client.put(f"/api/admin/teams/{tid}", json={**team, "is_default": True}),
        await client.put(f"/api/admin/teams/{tid}/rules", json=[first]),
        await client.put(f"/api/admin/teams/{tid}/rules", json=[second]),
    ):
        assert r.status_code == 200, r.text

    rows = list(
        await db_session.scalars(
            select(AuditLog).where(AuditLog.target_id == tid).order_by(AuditLog.id)
        )
    )
    assert [row.action for row in rows] == [
        "team.create",
        "team.update",
        "team.rules",
        "team.rules",
    ]
    assert {(row.actor_id, row.actor_login, row.target_type) for row in rows} == {
        (actor.id, "keeper", "team")
    }
    assert {str(row.ip).split("/")[0] for row in rows} == {"127.0.0.1"}
    assert rows[0].diff is not None and rows[0].diff["name_zh"] == [None, "服务端"]
    assert rows[1].diff == {"is_default": [False, True]}
    # 归队规则是整份替换：每次都要看得出换之前、换之后各是什么。
    assert rows[2].diff == {"rules": [[], [first]]}
    before, after = rows[3].diff["rules"]
    assert [{k: v for k, v in rule.items() if k != "id"} for rule in before] == [first]
    assert after == [second]
