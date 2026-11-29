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


async def test_every_queued_job_ends_in_a_record(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """一次迁出排了几个作业，记录就有几条：做完的、排着时被取消的、进程没了被看护收走的。"""
    from datetime import UTC, datetime, timedelta

    from coreman.core.bots import evacuate, switch_relay
    from coreman.core.db.models import Task
    from coreman.core.db.session import make_session_factory
    from coreman.runtime.scheduler import reaper
    from coreman.runtime.worker.relay_switch import RelaySwitchHandler
    from tests.integration.worker_helpers import build_ctx

    async def not_configured(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)
    bots, _, node = await crew(db_session, 3)
    await other_relay(db_session, "node-2")
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    r = await client.post(f"{BASE}/{node.id}/evacuate")
    assert r.json()["data"]["counts"] == {"queued": 3}
    done, cancelled, lost = await switch_tasks(db_session)

    # 第二个排着时被取消。
    r = await client.post(f"/api/admin/bots/{bots[1].id}/switch-jobs/{cancelled.id}/cancel")
    assert r.status_code == 200, r.text
    # 第一个照常做完。
    done.status = "claimed"
    await db_session.commit()
    await RelaySwitchHandler().run(build_ctx(db_engine, done))
    # 第三个轮到了、做的时候进程没了。
    now = datetime.now(UTC)
    lost = await db_session.get(Task, lost.id, populate_existing=True)
    assert lost is not None
    lost.status = "running"
    lost.heartbeat_at = now - timedelta(seconds=61)
    await db_session.commit()
    assert await reaper.reap_lost_tasks(
        db_session, now, chat_logs_factory=make_session_factory(db_engine)
    )
    await db_session.commit()

    rows = await events(db_session)
    assert [(e.bot_id, e.trigger, e.outcome, e.error) for e in rows] == [
        (bots[1].id, "manual_evacuate", "skipped", evacuate.CANCELLED_WHILE_QUEUED),
        (bots[0].id, "manual_evacuate", "switched", None),
        (bots[2].id, "manual_evacuate", "failed", evacuate.REAPED),
    ]


async def test_cancelling_a_queued_switch_that_is_not_an_evacuation_records_nothing(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    from coreman.core.bus import tasks

    bots, _, _ = await crew(db_session)
    job = await tasks.enqueue(
        db_session,
        tasks.NewTask(bot_id=bots[0].id, kind="relay_switch", payload={"origin": "admin"}),
    )
    assert job is not None
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    r = await client.post(f"/api/admin/bots/{bots[0].id}/switch-jobs/{job.id}/cancel")
    assert r.status_code == 200, r.text
    assert await events(db_session) == []


async def test_report_says_whether_the_node_is_draining(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, _, node = await crew(db_session)
    await other_relay(db_session, "node-2")
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    url = f"{BASE}/{node.id}/evacuate"
    r = await client.post(url, params={"dry_run": "true"})
    assert r.json()["data"]["draining"] is False
    node.draining = True
    await db_session.commit()
    assert (await client.post(url, params={"dry_run": "true"})).json()["data"]["draining"] is True
    assert (await client.post(url)).json()["data"]["draining"] is True
