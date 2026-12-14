"""重新分配运行时的接口：角色、方案的形状、保存选中的员工、审计。"""

from __future__ import annotations

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AuditLog
from tests.api.conftest import login_as
from tests.integration.auto_switch_helpers import account_quota, other_relay
from tests.integration.evacuate_helpers import crew, switch_tasks
from tests.integration.test_rebalance import _log

BASE = "/api/admin/runtime-rebalance"


async def test_only_managers_can_plan_or_apply(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await crew(db_session)
    for role in ("member", "team_lead"):
        await login_as(client, db_session, role=role)
        assert (await client.get(BASE)).status_code == 403
        assert (await client.post(f"{BASE}/apply", json={"moves": []})).status_code == 403
    await login_as(client, db_session, role="ai_committee")
    assert (await client.get(BASE)).status_code == 200
    assert (await client.post(f"{BASE}/apply", json={"moves": []})).status_code == 422


async def test_plan_then_apply_the_checked_moves(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bots, claude, _ = await crew(db_session, 3)
    codex = await other_relay(db_session, "node-2", "codex", used=(5, 5))
    await account_quota(db_session, "claude", "a@example.com", used=(10, 60))
    db_session.add_all([_log(bots[0], claude, 600), _log(bots[1], claude, 300)])
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")

    resp = await client.get(BASE)
    data = resp.json()["data"]
    assert resp.status_code == 200 and data["target_pct"] == 90
    assert data["priority"][:3] == ["claude", "antigravity", "codex"]
    changed = [i for i in data["items"] if i["changed"]]
    assert [i["name"] for i in changed] == ["演示01"]
    item = changed[0]
    assert item["reason"] == "over" and item["to"]["relay_id"] == str(codex.id)
    assert item["from"]["runtime"] == "node-1 / claude" and item["weekly_tokens"] == 300
    assert {p["provider"] for p in data["pools"]} == {"claude", "codex"}
    # 只看方案什么都不改。
    assert await switch_tasks(db_session) == []

    move = {
        "bot_id": item["bot_id"],
        "from_relay_id": item["from"]["relay_id"],
        "to_relay_id": item["to"]["relay_id"],
        "model": item["to"]["model"],
    }
    resp = await client.post(f"{BASE}/apply", json={"moves": [move, move]})
    result = resp.json()["data"]
    assert resp.status_code == 200 and result["counts"] == {"queued": 1}
    (task,) = await switch_tasks(db_session)
    assert str(task.bot_id) == item["bot_id"] and task.payload["origin"] == "admin"
    audit = (
        await db_session.scalars(select(AuditLog).where(AuditLog.action == "runtime.rebalance"))
    ).one()
    assert audit.diff["queued"] == [None, 1]
