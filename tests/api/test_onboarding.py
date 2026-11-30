from datetime import timedelta

from sqlalchemy import select

from coreman.core.db.models import AuditLog, BotLease, ChatLog
from coreman.core.runtime_nodes.transport import now
from tests.api.conftest import login_as
from tests.fakes.runtime_node import add_node
from tests.integration.worker_helpers import seed_bot


async def _status(client):
    res = await client.get("/api/admin/onboarding")
    assert res.status_code == 200
    return res.json()["data"]


def _log(bot, status, **kw):
    return ChatLog(
        bot_id=bot.id,
        bot_key=bot.bot_key,
        platform=bot.platform,
        chat_type="single",
        chat_id="c1",
        message_type="text",
        status=status,
        request_at=now(),
        **kw,
    )


async def test_fresh_install_has_nothing_done(admin_client):
    data = await _status(admin_client)
    assert data["completed_at"] is None
    assert data["deployment"] == "standard"
    assert not data["steps"]["runtime"]["done"]
    assert not data["steps"]["bot"]["done"]
    assert not data["steps"]["first_message"]["done"]


async def test_runtime_done_needs_online_node_with_ready_login(admin_client, db_session):
    await add_node(
        db_session,
        heartbeat_at=now(),
        capabilities={"claude": {"installed": True, "login": "required"}},
    )
    await db_session.commit()
    assert not (await _status(admin_client))["steps"]["runtime"]["done"]
    await add_node(
        db_session,
        name="n2",
        heartbeat_at=now(),
        capabilities={"codex": {"installed": True, "login": "ready"}},
    )
    await db_session.commit()
    assert (await _status(admin_client))["steps"]["runtime"]["done"]


async def test_ready_node_counts_behind_newer_unready_nodes(admin_client, db_session):
    await add_node(db_session, name="ready", heartbeat_at=now())
    await db_session.flush()
    base = now()
    for i in range(5):
        node = await add_node(
            db_session,
            name=f"newer{i}",
            heartbeat_at=now(),
            is_active=i % 2 == 0,
            capabilities={"claude": {"installed": True, "login": "required"}},
        )
        node.created_at = base + timedelta(minutes=i + 1)
    await db_session.commit()
    runtime = (await _status(admin_client))["steps"]["runtime"]
    assert runtime["done"]
    # 只列启用的节点，最多 5 个。
    names = [n["name"] for n in runtime["nodes"]]
    assert names == ["newer4", "newer2", "newer0", "ready"]


async def test_inactive_node_does_not_count(admin_client, db_session):
    await add_node(db_session, heartbeat_at=now(), is_active=False)
    await db_session.commit()
    runtime = (await _status(admin_client))["steps"]["runtime"]
    assert not runtime["done"]
    assert runtime["nodes"] == []


async def test_offline_node_does_not_count(admin_client, db_session):
    await add_node(db_session, heartbeat_at=now() - timedelta(minutes=5))
    await db_session.commit()
    assert not (await _status(admin_client))["steps"]["runtime"]["done"]


async def test_bot_and_first_message(admin_client, db_session):
    bot, _relay, _cipher = await seed_bot(db_session)
    db_session.add(
        BotLease(
            bot_id=bot.id,
            platform=bot.platform,
            connection_state="subscribed",
            heartbeat_at=now(),
        )
    )
    await db_session.commit()
    data = await _status(admin_client)
    assert data["steps"]["bot"]["done"]
    assert data["steps"]["bot"]["bot"]["id"] == str(bot.id)
    assert not data["steps"]["first_message"]["done"]

    db_session.add(_log(bot, "error", error_code="runtime_busy", error_message="busy"))
    await db_session.commit()
    data = await _status(admin_client)
    assert not data["steps"]["first_message"]["done"]
    assert data["steps"]["first_message"]["last"]["error_code"] == "runtime_busy"

    db_session.add(_log(bot, "success"))
    await db_session.commit()
    assert (await _status(admin_client))["steps"]["first_message"]["done"]


async def test_complete_marks_time_and_is_idempotent(admin_client, db_session):
    first = (await admin_client.post("/api/admin/onboarding/complete")).json()["data"][
        "completed_at"
    ]
    assert first
    second = (await admin_client.post("/api/admin/onboarding/complete")).json()["data"][
        "completed_at"
    ]
    assert second == first
    assert (await _status(admin_client))["completed_at"] == first
    audits = await db_session.scalars(
        select(AuditLog).where(AuditLog.action == "onboarding.complete")
    )
    assert len(list(audits)) == 1


async def test_members_forbidden(client, db_session):
    await login_as(client, db_session, role="member")
    assert (await client.get("/api/admin/onboarding")).status_code == 403
