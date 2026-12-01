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


async def _feishu_turn(db_session):
    """一个飞书员工 + 一轮已做完的对话（任务、流），返回 (bot, task_id)。"""
    from coreman.core.bus import streams, tasks
    from coreman.core.bus.tasks import NewTask
    from coreman.core.db.models import Bot, User

    user = User(display_name="scanner")
    db_session.add(user)
    await db_session.flush()
    bot = Bot(
        bot_key="feishu-guide",
        platform="feishu",
        name="guide",
        created_by=user.id,
        model="vllm/test",
        working_dir="/d",
        credentials_enc="unused",
    )
    db_session.add(bot)
    await db_session.flush()
    db_session.add(
        BotLease(
            bot_id=bot.id, platform="feishu", connection_state="subscribed", heartbeat_at=now()
        )
    )
    task = await tasks.enqueue(db_session, NewTask(bot_id=bot.id, kind="chat", payload={}))
    await streams.create(
        db_session,
        task_id=task.id,
        bot_id=bot.id,
        platform="feishu",
        stream_id="s",
        reply_context={"chat_id": "oc1", "message_id": "om_in"},
        lease_generation=1,
        running_since=now(),
    )
    db_session.add(_log(bot, "success", task_id=task.id))
    await db_session.commit()
    return bot, task.id


async def test_feishu_first_message_counts_only_once_the_reply_reaches_the_chat(
    admin_client, db_session
):
    from coreman.core.db.models import FeishuDelivery

    _bot, task_id = await _feishu_turn(db_session)
    step = (await _status(admin_client))["steps"]["first_message"]
    assert not step["done"] and step["last"]["delivery"] == {"state": "sending", "error": None}

    # 飞书拒发令牌：回复做完了却发不出去，不能打勾，要把原因带回来。
    db_session.add(
        FeishuDelivery(task_id=task_id, failures=2, last_error="Feishu 21001: API request failed")
    )
    await db_session.commit()
    step = (await _status(admin_client))["steps"]["first_message"]
    assert not step["done"]
    assert step["last"]["delivery"]["state"] == "failed"
    assert "21001" in step["last"]["delivery"]["error"]

    delivery = await db_session.get(FeishuDelivery, task_id)
    delivery.message_id = "om_reply"
    await db_session.commit()
    step = (await _status(admin_client))["steps"]["first_message"]
    assert step["done"] and step["last"]["delivery"]["state"] == "delivered"


async def test_feishu_fallback_text_failure_is_reported(admin_client, db_session):
    from coreman.core.bus import outbox
    from coreman.core.db.models import FeishuDelivery

    bot, task_id = await _feishu_turn(db_session)
    db_session.add(FeishuDelivery(task_id=task_id, failures=6, fallback=True, last_error="x"))
    item = await outbox.add(
        db_session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key="final",
        target={"chat_id": "oc1"},
        payload={"markdown": "answer", "_typing_task_id": task_id},
    )
    await db_session.commit()
    await outbox.fail(db_session, item.id, "Feishu 21001: API request failed")
    await db_session.commit()
    step = (await _status(admin_client))["steps"]["first_message"]
    assert not step["done"] and step["last"]["delivery"]["state"] == "failed"
    assert "21001" in step["last"]["delivery"]["error"]
