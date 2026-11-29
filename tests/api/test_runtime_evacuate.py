"""迁出节点的接口：角色、预览与执行、返回的形状、审计。"""

from __future__ import annotations

import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AuditLog, User
from tests.api.conftest import login_as
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.evacuate_helpers import crew, events, switch_tasks

BASE = "/api/admin/runtime-nodes"


async def test_only_managers_can_evacuate_and_unknown_nodes_are_404(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, _, node = await crew(db_session)
    url = f"{BASE}/{node.id}/evacuate"
    for role in ("member", "team_lead"):
        await login_as(client, db_session, role=role)
        assert (await client.post(url, params={"dry_run": "true"})).status_code == 403
        assert (await client.post(url)).status_code == 403
    await login_as(client, db_session, role="ai_committee")
    assert (await client.post(url, params={"dry_run": "true"})).status_code == 200
    missing = f"{BASE}/{uuid.uuid4()}/evacuate"
    assert (await client.post(missing, params={"dry_run": "true"})).status_code == 404
    assert (await client.post(url, json={"provider": "nope"})).status_code == 422
    assert await switch_tasks(db_session) == []


async def test_preview_then_execute(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    from tests.integration.assistant_helpers import into_assistant

    bots, relay, node = await crew(db_session, 3)
    target = await other_relay(db_session, "node-2")
    await db_session.commit()
    admin = await login_as(client, db_session, role="platform_admin", login_name="ops")
    url = f"{BASE}/{node.id}/evacuate"

    r = await client.post(url, params={"dry_run": "true"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["node"] == {"id": str(node.id), "name": "node-1"}
    assert data["dry_run"] is True and data["provider"] is None
    assert data["cross_backend"] is False
    assert data["counts"] == {"planned": 3} and data["assistants"] == 0
    assert data["left_behind"] == {"sessions": 0, "background_runs": 0}
    assert data["items"][0] == {
        "bot_id": str(bots[0].id),
        "bot_key": "sales_bot",
        "bot_name": "演示00",
        "from_runtime": "node-1 / claude",
        "status": "planned",
        "reason": None,
        "target": {
            "relay_id": str(target.id),
            "runtime": "node-2 / claude",
            "provider": "claude",
            "account": "",
            "tier": 3,
            "lossy": False,
            "capacity": "ok",
        },
        "task_id": None,
    }
    # 预览不写任何东西，也不记审计。
    assert await switch_tasks(db_session) == []
    assert await db_session.scalar(select(AuditLog.id).limit(1)) is None

    # 其中一位改成个人助理：执行时不迁它，只报个数。
    owner = await db_session.get(User, bots[2].created_by)
    bots[2].platform = "feishu"
    await into_assistant(db_session, bots[2], owner)
    r = await client.post(url, json={"provider": "claude"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["dry_run"] is False and data["provider"] == "claude"
    assert data["counts"] == {"queued": 2} and data["assistants"] == 1
    queued = await switch_tasks(db_session)
    assert [item["task_id"] for item in data["items"]] == [t.id for t in queued]
    assert {t.payload["user_id"] for t in queued} == {str(admin.id)}
    assert {t.payload["origin"] for t in queued} == {"evacuate"}
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "runtime.evacuate"))
    assert audit is not None and audit.actor_login == "ops"
    assert audit.target_id == str(node.id) and audit.diff["queued"] == [None, 2]
    assert audit.diff["cross_backend"] == [None, False]
    assert await events(db_session) == []

    # 再点一次：都已经在切换中，不再排，也不再记审计。
    r = await client.post(url)
    assert r.json()["data"]["counts"] == {"skipped": 2}
    assert len(await switch_tasks(db_session)) == 2
    rows = await db_session.scalars(select(AuditLog).where(AuditLog.action == "runtime.evacuate"))
    assert len(list(rows)) == 1


async def test_offline_or_disabled_node_is_refused_and_a_draining_one_is_not(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, _, node = await crew(db_session)
    await other_relay(db_session, "node-2")
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    url = f"{BASE}/{node.id}/evacuate"
    # 排空中的节点照常可以迁：维护之前正是先排空再迁出。
    node.draining = True
    await db_session.commit()
    r = await client.post(url, params={"dry_run": "true"})
    assert r.status_code == 200 and r.json()["data"]["counts"] == {"planned": 1}
    for change in ({"is_active": False}, {"heartbeat_at": None}):
        for name, value in change.items():
            setattr(node, name, value)
        await db_session.commit()
        for params in ({"dry_run": "true"}, {}):
            r = await client.post(url, params=params)
            assert r.status_code == 409 and "不在线" in r.json()["message"], r.text
        node.is_active = True
    assert await switch_tasks(db_session) == []


async def test_another_backend_is_only_used_when_asked_for(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, _, node = await crew(db_session)
    await other_relay(db_session, "node-2", "codex")
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    url = f"{BASE}/{node.id}/evacuate"

    r = await client.post(url, params={"dry_run": "true"})
    (item,) = r.json()["data"]["items"]
    assert item["status"] == "no_candidate" and "另一种 AI" in item["reason"]
    assert r.json()["data"]["cross_only"] == 1

    r = await client.post(url, params={"dry_run": "true"}, json={"cross_backend": True})
    data = r.json()["data"]
    assert data["cross_backend"] is True and data["counts"] == {"planned": 1}
    assert data["cross_only"] == 0
    assert data["items"][0]["target"]["lossy"] is True
    assert data["items"][0]["target"]["runtime"] == "node-2 / codex"
