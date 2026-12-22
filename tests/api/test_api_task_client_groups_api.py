"""群承接模式的 HTTP 层：管理台配置（只能选服务账号）、发起与查询不带员工、排队满时的错误。"""

from __future__ import annotations

import hashlib
import time
import uuid

from sqlalchemy import select

from coreman.core.api_tasks import groups
from coreman.core.auth.signatures import sign_request
from coreman.core.chat import collaboration_setup
from coreman.core.db.models import (
    ApiClient,
    ApiClientGroupRoute,
    ApiTaskUpload,
    AuditLog,
    BotAlertSource,
    User,
)
from tests.api.conftest import login_as
from tests.api.test_escalations import Signed
from tests.integration.worker_helpers import seed_bot


async def _setup(client, session):  # type: ignore[no-untyped-def]
    bot, _, cipher = await seed_bot(session)
    bot.platform, bot.api_access = "feishu", True
    svc = User(login_name="svc-ops", display_name="运维服务账号", email="svc-ops@example.test")
    svc.source = "service"
    person = User(login_name="u-alice", display_name="爱丽丝", email="alice@example.test")
    session.add_all([svc, person])
    session.add(
        ApiClient(
            app_key="monitor",
            name="监控系统",
            scopes=["tasks"],
            bot_ids=[bot.id],
            secret_enc=cipher.encrypt("client-secret", "api_clients.secret_enc"),
        )
    )
    await session.flush()
    session.add(
        BotAlertSource(
            bot_id=bot.id, chat_id="oc_alerts", sender_union_id="on_x", service_user_id=svc.id
        )
    )
    await session.commit()
    return bot, svc, person


async def test_admin_configures_group_routes_with_service_accounts_only(
    client, db_session, monkeypatch
):
    bot, svc, person = await _setup(client, db_session)
    await login_as(client, db_session, role="platform_admin")

    async def fake_bot_groups(target, cipher):  # type: ignore[no-untyped-def]
        assert target.id == bot.id
        return [{"chat_id": "oc_ops", "name": "运维群"}]

    monkeypatch.setattr(collaboration_setup, "bot_groups", fake_bot_groups)
    options = await client.get(
        "/api/admin/api-clients/group-route-options", params={"bot_id": str(bot.id)}
    )
    assert options.status_code == 200, options.text
    data = options.json()["data"]
    assert data["bot_chats"] == [{"chat_id": "oc_ops", "name": "运维群"}]
    assert data["alert_sources"] == [{"chat_id": "oc_alerts", "service_user_id": str(svc.id)}]
    assert [u["id"] for u in data["service_users"]] == [str(svc.id)]

    url = "/api/admin/api-clients/monitor/group-routes"
    person_route = await client.post(
        url, json={"bot_id": str(bot.id), "chat_id": "oc_alerts", "service_user_id": str(person.id)}
    )
    assert person_route.status_code == 422 and "服务账号" in person_route.json()["message"]
    created = await client.post(
        url, json={"bot_id": str(bot.id), "chat_id": "oc_alerts", "service_user_id": str(svc.id)}
    )
    assert created.status_code == 201, created.text
    route = created.json()["data"]
    assert route["chat_id"] == "oc_alerts" and route["service_user"] == "运维服务账号"
    again = await client.post(
        url, json={"bot_id": str(bot.id), "chat_id": "oc_alerts", "service_user_id": str(svc.id)}
    )
    assert again.status_code == 409
    listed = await client.get(url)
    assert [r["id"] for r in listed.json()["data"]] == [route["id"]]
    assert listed.json()["data"][0]["chat_name"] is None  # 机器人群列表里没有 oc_alerts

    async def groups_with_alerts(target, cipher):  # type: ignore[no-untyped-def]
        return [{"chat_id": "oc_alerts", "name": "告警群"}]

    monkeypatch.setattr(collaboration_setup, "bot_groups", groups_with_alerts)
    named = await client.get(url)
    assert named.json()["data"][0]["chat_name"] == "告警群"
    clients = await client.get("/api/admin/api-clients")
    assert clients.json()["data"]["items"][0]["group_routes"] == 1

    async def broken_bot_groups(target, cipher):  # type: ignore[no-untyped-def]
        raise ValueError("飞书群列表返回异常，请检查应用权限后重试")

    monkeypatch.setattr(collaboration_setup, "bot_groups", broken_bot_groups)
    fallback = await client.get(
        "/api/admin/api-clients/group-route-options", params={"bot_id": str(bot.id)}
    )
    assert fallback.status_code == 200 and fallback.json()["data"]["bot_chats"] == []
    removed = await client.delete(f"{url}/{route['id']}")
    assert removed.status_code == 200
    assert await db_session.scalar(select(ApiClientGroupRoute)) is None
    actions = set(await db_session.scalars(select(AuditLog.action)))
    assert {"api_client.group_route.create", "api_client.group_route.delete"} <= actions


async def test_bot_must_be_drivable_by_the_client(client, db_session):
    bot, svc, _ = await _setup(client, db_session)
    monitor = await db_session.get(ApiClient, "monitor")
    monitor.bot_ids = []
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    refused = await client.post(
        "/api/admin/api-clients/monitor/group-routes",
        json={"bot_id": str(bot.id), "chat_id": "oc_alerts", "service_user_id": str(svc.id)},
    )
    assert refused.status_code == 422


async def test_only_platform_admins_manage_group_routes(client, db_session):
    await _setup(client, db_session)
    await login_as(client, db_session, role="member")
    denied = await client.get("/api/admin/api-clients/monitor/group-routes")
    assert denied.status_code == 403


async def test_signed_client_runs_queries_and_cancels_without_a_member(client, db_session):
    bot, svc, _ = await _setup(client, db_session)
    db_session.add(
        ApiClientGroupRoute(
            client_key="monitor", bot_id=bot.id, chat_id="oc_alerts", service_user_id=svc.id
        )
    )
    await db_session.commit()
    client.auth = Signed("monitor", "client-secret")
    with_user = await client.post(
        "/api/infra/tasks/run", json={"user": "alice", "bot_key": "sales_bot", "prompt": "查一下"}
    )
    assert with_user.status_code == 422
    body = {"bot_key": "sales_bot", "prompt": "查一下", "request_id": "alert-9"}
    created = await client.post("/api/infra/tasks/run", json=body)
    assert created.status_code == 202, created.text
    task = created.json()["data"]
    assert task["conversation"] == {
        "target": "chat",
        "chat_id": "oc_alerts",
        "new_session": False,
    }
    replay = await client.post("/api/infra/tasks/run", json=body)
    assert replay.status_code == 200 and replay.json()["data"]["id"] == task["id"]
    got = await client.get(f"/api/infra/tasks/run/{task['id']}")
    assert got.status_code == 200 and got.json()["data"]["id"] == task["id"]
    as_user = await client.get(f"/api/infra/tasks/run/{task['id']}", params={"user": "alice"})
    assert as_user.status_code == 422
    cancelled = await client.post(f"/api/infra/tasks/run/{task['id']}/cancel", json={})
    assert cancelled.status_code == 200 and cancelled.json()["data"]["status"] == "cancelled"
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "api_task.create"))
    assert audit.actor_login == "svc-ops" and audit.diff["chat_id"] == "oc_alerts"


async def test_full_queue_answers_429_queue_full(client, db_session, monkeypatch):
    bot, svc, _ = await _setup(client, db_session)
    db_session.add(
        ApiClientGroupRoute(
            client_key="monitor", bot_id=bot.id, chat_id="oc_alerts", service_user_id=svc.id
        )
    )
    await db_session.commit()
    monkeypatch.setattr(groups, "QUEUE_MAX", 1)
    client.auth = Signed("monitor", "client-secret")
    first = await client.post("/api/infra/tasks/run", json={"bot_key": "sales_bot", "prompt": "1"})
    assert first.status_code == 202
    full = await client.post("/api/infra/tasks/run", json={"bot_key": "sales_bot", "prompt": "2"})
    assert full.status_code == 429
    assert full.json()["errors"] == [{"type": "queue_full"}]


async def test_group_mode_uploads_belong_to_the_service_account(client, db_session):

    bot, svc, _ = await _setup(client, db_session)
    db_session.add(
        ApiClientGroupRoute(
            client_key="monitor", bot_id=bot.id, chat_id="oc_alerts", service_user_id=svc.id
        )
    )
    await db_session.commit()
    path = "/api/infra/tasks/uploads"
    data = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

    async def upload(fields):  # type: ignore[no-untyped-def]
        ts = str(int(time.time()))
        headers = {
            "X-App-Key": "monitor",
            "X-Timestamp": ts,
            "X-Signature": sign_request("POST", path, fields, ts, "monitor", "client-secret"),
        }
        return await client.post(
            path, data=fields, files={"file": ("a.png", data, "image/png")}, headers=headers
        )

    sha = hashlib.sha256(data).hexdigest()
    with_user = await upload({"user": "alice", "bot_key": "sales_bot", "sha256": sha})
    assert with_user.status_code == 422
    done = await upload({"bot_key": "sales_bot", "sha256": sha})
    assert done.status_code == 201, done.text
    upload_id = done.json()["data"]["upload_id"]
    row = await db_session.get(ApiTaskUpload, uuid.UUID(upload_id))
    assert row.user_id == svc.id and row.client_key == "monitor"
    client.auth = Signed("monitor", "client-secret")
    created = await client.post(
        "/api/infra/tasks/run",
        json={"bot_key": "sales_bot", "prompt": "看看这张图", "images": [upload_id]},
    )
    assert created.status_code == 202, created.text


async def _routed(client, db_session):  # type: ignore[no-untyped-def]
    bot, svc, _ = await _setup(client, db_session)
    db_session.add(
        ApiClientGroupRoute(
            client_key="monitor", bot_id=bot.id, chat_id="oc_alerts", service_user_id=svc.id
        )
    )
    await db_session.commit()
    client.auth = Signed("monitor", "client-secret")
    return bot


async def _start(client, prompt):  # type: ignore[no-untyped-def]
    created = await client.post(
        "/api/infra/tasks/run", json={"bot_key": "sales_bot", "prompt": prompt}
    )
    assert created.status_code == 202, created.text
    return created.json()["data"]["id"]


async def test_client_lists_its_open_tasks_and_how_busy_the_group_is(client, db_session):
    from coreman.core.db.models import ApiTask, Task

    await _routed(client, db_session)
    first = await _start(client, "告警 1")
    second = await _start(client, "告警 2")
    # 第一条已经开跑。
    row = await db_session.get(ApiTask, uuid.UUID(first))
    task = await db_session.get(Task, row.task_id)
    task.status = "running"
    await db_session.commit()
    listed = await client.get("/api/infra/tasks/run")
    assert listed.status_code == 200, listed.text
    data = listed.json()["data"]
    assert [(t["id"], t["status"]) for t in data["items"]] == [
        (first, "running"),
        (second, "queued"),
    ]
    assert data["groups"] == [
        {
            "bot_key": "sales_bot",
            "chat_id": "oc_alerts",
            "busy": True,
            "running_mine": True,
            "queued": 1,
            "queue_max": 5,
        }
    ]
    queued = await client.get("/api/infra/tasks/run", params={"state": "queued"})
    assert [t["id"] for t in queued.json()["data"]["items"]] == [second]


async def test_client_cancels_queued_and_running_tasks_in_bulk(client, db_session):
    from coreman.core.db.models import ApiTask, OutboxItem, Task

    await _routed(client, db_session)
    first = await _start(client, "告警 1")
    second = await _start(client, "告警 2")
    third = await _start(client, "告警 3")
    row = await db_session.get(ApiTask, uuid.UUID(first))
    running_id = row.task_id
    task = await db_session.get(Task, running_id)
    task.status = "running"
    await db_session.commit()
    # 先只撤排队的：执行中的那条不动。
    queued = await client.post("/api/infra/tasks/run/cancel", json={"state": "queued"})
    assert queued.status_code == 200, queued.text
    assert sorted(queued.json()["data"]["cancelled"]) == sorted([second, third])
    # 再按 id 停掉执行中的那条；已经取消的再给一次不算。
    running = await client.post("/api/infra/tasks/run/cancel", json={"ids": [first, second]})
    assert running.json()["data"]["cancelled"] == [first]
    db_session.expire_all()
    stopped = await db_session.get(Task, running_id)
    assert stopped.cancel_requested_at is not None and stopped.cancel_reason == "api_cancel"
    notices = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like("api-task:%:cancelled"))
        )
    )
    assert len(notices) == 3 and all(n.target == {"chat_id": "oc_alerts"} for n in notices)
    assert "「监控系统」取消了这条任务" in notices[0].payload["markdown"]
    left = await client.get("/api/infra/tasks/run")
    assert left.json()["data"]["items"] == []
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "api_task.cancel"))
    assert audit is not None and audit.actor_login == "monitor"


async def test_a_client_cannot_see_or_cancel_another_clients_tasks(client, db_session):
    from coreman.core.db.models import Task

    bot = await _routed(client, db_session)
    mine = await _start(client, "告警 1")
    db_session.add(
        ApiClient(
            app_key="other",
            name="别的系统",
            scopes=["tasks"],
            bot_ids=[bot.id],
            secret_enc=(await db_session.get(ApiClient, "monitor")).secret_enc,
        )
    )
    await db_session.commit()
    client.auth = Signed("other", "client-secret")
    assert (await client.get("/api/infra/tasks/run")).json()["data"] == {
        "items": [],
        "groups": [],
    }
    refused = await client.post("/api/infra/tasks/run/cancel", json={"ids": [mine]})
    assert refused.json()["data"]["cancelled"] == []
    db_session.expire_all()
    still = await db_session.scalar(select(Task).where(Task.cancel_requested_at.is_not(None)))
    assert still is None


async def _silent_routed(client, db_session):  # type: ignore[no-untyped-def]
    bot = await _routed(client, db_session)
    monitor = await db_session.get(ApiClient, "monitor")
    monitor.silent_writes = ["ops.restart"]
    await db_session.commit()
    return bot


async def test_group_mode_runs_silently_in_the_main_session(client, db_session):
    from coreman.core.api_tasks.service import SILENT_KEY
    from coreman.core.db.models import ApiTask, OutboxItem, Task

    await _silent_routed(client, db_session)
    body = {"bot_key": "sales_bot", "prompt": "查一下", "allowed_writes": ["ops.restart"]}
    created = await client.post("/api/infra/tasks/run", json={**body, "silent": True})
    assert created.status_code == 202, created.text
    data = created.json()["data"]
    assert data["silent"] is True and data["silent_fallback"] is None
    assert data["conversation"] == {"target": "chat", "chat_id": "oc_alerts", "new_session": False}
    row = await db_session.get(ApiTask, uuid.UUID(data["id"]))
    task = await db_session.get(Task, row.task_id)
    assert task.session_key == "oc_alerts"
    assert task.payload[SILENT_KEY] is True and task.payload["serialize_session"] is True
    # 群里连「在某系统里发起」也不发。
    assert await db_session.scalar(select(OutboxItem)) is None
    # 静默不往群里发，引用群消息没有意义。
    quoted = await client.post(
        "/api/infra/tasks/run",
        json={**body, "prompt": "再查一下", "silent": True, "reply_to_message_id": "om_alert"},
    )
    assert quoted.status_code == 422 and "reply_to_message_id" in quoted.json()["message"]


async def test_group_mode_silent_falls_back_when_writes_are_not_registered(client, db_session):
    from coreman.core.db.models import OutboxItem

    await _silent_routed(client, db_session)
    body = {"bot_key": "sales_bot", "prompt": "查一下", "allowed_writes": ["ops.scale"]}
    missing = await client.post(
        "/api/infra/tasks/run", json={"bot_key": "sales_bot", "prompt": "x", "silent": True}
    )
    assert missing.status_code == 422 and "allowed_writes" in missing.json()["message"]
    fallback = await client.post("/api/infra/tasks/run", json={**body, "silent": True})
    assert fallback.status_code == 202, fallback.text
    data = fallback.json()["data"]
    assert data["silent"] is False
    assert data["silent_fallback"] == {"reason": "not_registered", "unregistered": ["ops.scale"]}
    trigger = await db_session.scalar(select(OutboxItem))
    assert trigger is not None and trigger.target["chat_id"] == "oc_alerts"


async def test_group_mode_new_session_leaves_the_main_session_alone(client, db_session):
    from coreman.core.api_tasks import writes
    from coreman.core.db.models import ApiTask, OutboxItem, Task

    await _silent_routed(client, db_session)
    body = {
        "bot_key": "sales_bot",
        "prompt": "查一下",
        "allowed_writes": ["ops.restart"],
        "silent": True,
        "new_session": True,
    }
    created = await client.post("/api/infra/tasks/run", json=body)
    assert created.status_code == 202, created.text
    data = created.json()["data"]
    assert data["silent"] is True and data["conversation"]["new_session"] is True
    row = await db_session.get(ApiTask, uuid.UUID(data["id"]))
    task = await db_session.get(Task, row.task_id)
    assert task.session_key == f"api:{row.id}" == writes.session_key_of(row)
    assert task.payload[groups.NEW_SESSION_KEY] is True
    # 不排在群主会话后面。
    assert "serialize_session" not in task.payload
    assert await db_session.scalar(select(OutboxItem)) is None
    # 同一个 request_id 换了会话要求算不同的任务。
    again = {**body, "prompt": "再查一下", "request_id": "r-1"}
    first = await client.post("/api/infra/tasks/run", json=again)
    assert first.status_code == 202, first.text
    changed = await client.post("/api/infra/tasks/run", json={**again, "new_session": False})
    assert changed.status_code == 409


async def test_new_session_also_works_without_silent(client, db_session):
    from coreman.core.db.models import ApiTask, OutboxItem, Task

    await _routed(client, db_session)
    created = await client.post(
        "/api/infra/tasks/run",
        json={"bot_key": "sales_bot", "prompt": "查一下", "new_session": True},
    )
    assert created.status_code == 202, created.text
    row = await db_session.get(ApiTask, uuid.UUID(created.json()["data"]["id"]))
    task = await db_session.get(Task, row.task_id)
    assert task.session_key == f"api:{row.id}"
    trigger = await db_session.scalar(select(OutboxItem))
    assert trigger is not None and trigger.target["chat_id"] == "oc_alerts"


async def test_private_chat_allows_new_session_and_rejects_false_with_model(client, db_session):
    await _setup(client, db_session)
    client.auth = Signed("monitor", "client-secret")
    # 私聊模式默认独立会话：传 new_session=true 不再报 422（此处因 alice 未私聊过员工返回 409）。
    ok_param = await client.post(
        "/api/infra/tasks/run",
        json={"bot_key": "sales_bot", "prompt": "查一下", "user": "alice", "new_session": True},
    )
    assert ok_param.status_code == 409
    # 指定 model 时显式传 new_session=false 必须返回 422。
    refused = await client.post(
        "/api/infra/tasks/run",
        json={
            "bot_key": "sales_bot",
            "prompt": "查一下",
            "user": "alice",
            "model": "claude-sonnet-4-6",
            "new_session": False,
        },
    )
    assert refused.status_code == 422 and "new_session" in refused.json()["message"]


async def test_cancelling_a_silent_group_task_says_nothing_in_the_group(client, db_session):
    from coreman.core.db.models import OutboxItem

    await _silent_routed(client, db_session)
    created = await client.post(
        "/api/infra/tasks/run",
        json={
            "bot_key": "sales_bot",
            "prompt": "查一下",
            "allowed_writes": ["ops.restart"],
            "silent": True,
        },
    )
    task_id = created.json()["data"]["id"]
    cancelled = await client.post("/api/infra/tasks/run/cancel", json={"ids": [task_id]})
    assert cancelled.json()["data"]["cancelled"] == [task_id]
    assert await db_session.scalar(select(OutboxItem)) is None


async def test_reply_to_message_id_is_checked_and_reported(client, db_session, monkeypatch):
    from coreman.core.db.models import AuditLog

    await _routed(client, db_session)

    async def message_chat(bot, cipher, message_id):  # type: ignore[no-untyped-def]
        assert cipher is not None
        return "oc_alerts" if message_id == "om_alert" else None

    monkeypatch.setattr(groups, "message_chat", message_chat)
    base = {"bot_key": "sales_bot", "prompt": "订单服务 5xx 升高"}
    for bad in ("not-a-message", "om_a/../b", ""):
        refused = await client.post(
            "/api/infra/tasks/run", json={**base, "reply_to_message_id": bad}
        )
        assert refused.status_code == 422, bad
    elsewhere = await client.post(
        "/api/infra/tasks/run", json={**base, "reply_to_message_id": "om_missing"}
    )
    assert elsewhere.status_code == 422
    assert elsewhere.json()["errors"] == [{"type": groups.REPLY_TARGET_INVALID}]
    created = await client.post(
        "/api/infra/tasks/run", json={**base, "reply_to_message_id": "om_alert"}
    )
    assert created.status_code == 202, created.text
    assert created.json()["data"]["conversation"] == {
        "target": "chat",
        "chat_id": "oc_alerts",
        "new_session": False,
        "reply_to_message_id": "om_alert",
    }
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "api_task.create"))
    assert audit.diff["reply_to_message_id"] == "om_alert"


async def test_silent_only_route_needs_no_group(client, db_session):
    bot, svc, _ = await _setup(client, db_session)
    monitor = await db_session.get(ApiClient, "monitor")
    monitor.silent_writes = ["growth.saveResult"]
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    url = "/api/admin/api-clients/monitor/group-routes"
    body = {"bot_id": str(bot.id), "service_user_id": str(svc.id)}
    created = await client.post(url, json=body)
    assert created.status_code == 201, created.text
    assert created.json()["data"]["chat_id"] is None
    assert (await client.post(url, json=body)).status_code == 409
    listed = (await client.get(url)).json()["data"]
    assert [(r["chat_id"], r["chat_name"]) for r in listed] == [(None, None)]

    client.auth = Signed("monitor", "client-secret")
    data = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    path, ts = "/api/infra/tasks/uploads", str(int(time.time()))
    fields = {"bot_key": "sales_bot", "sha256": hashlib.sha256(data).hexdigest()}
    headers = {
        "X-App-Key": "monitor",
        "X-Timestamp": ts,
        "X-Signature": sign_request("POST", path, fields, ts, "monitor", "client-secret"),
    }
    uploaded = await client.post(
        path, data=fields, files={"file": ("a.png", data, "image/png")}, headers=headers, auth=None
    )
    assert uploaded.status_code == 201, uploaded.text
    run = await client.post(
        "/api/infra/tasks/run",
        json={
            "bot_key": "sales_bot",
            "prompt": "评分并写回",
            "silent": True,
            "allowed_writes": ["growth.saveResult"],
            "images": [uploaded.json()["data"]["upload_id"]],
        },
    )
    assert run.status_code == 202, run.text
    task = run.json()["data"]
    assert task["conversation"] == {"target": "none", "new_session": True}
    got = await client.get(f"/api/infra/tasks/run/{task['id']}")
    assert got.status_code == 200
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "api_task.create"))
    assert audit.actor_login == "svc-ops" and "chat_id" not in audit.diff
    cancelled = await client.post(f"/api/infra/tasks/run/{task['id']}/cancel", json={})
    assert cancelled.json()["data"]["status"] == "cancelled"


async def test_signed_silent_read_only_group_task(client, db_session):
    from coreman.core.api_tasks.service import SILENT_KEY
    from coreman.core.db.models import ApiTask, OutboxItem, Task

    await _silent_routed(client, db_session)
    endpoint = "/api/infra/tasks/run"
    body = {
        "bot_key": "sales_bot",
        "prompt": "核查恢复",
        "request_id": "check-round-1",
        "chat_id": "oc_alerts",
        "silent": True,
        "read_only": True,
        "new_session": True,
    }
    for conflict in (
        {"silent": False},
        {"allowed_writes": []},
        {"allowed_writes": ["ops.restart"]},
        {"allowed_writes": ["ops.scale"]},
        {"reply_to_message_id": "om_alert"},
        {"read_only": False},
    ):
        rejected = await client.post(endpoint, json={**body, **conflict})
        assert rejected.status_code == 422, rejected.text
    assert await db_session.scalar(select(ApiTask)) is None
    created = await client.post(endpoint, json=body)
    assert created.status_code == 202, created.text
    data = created.json()["data"]
    assert data["silent"] is True and data["silent_fallback"] is None
    row = await db_session.get(ApiTask, uuid.UUID(data["id"]))
    assert row.allowed_writes == [] and row.silent and row.new_session
    task = await db_session.get(Task, row.task_id)
    assert task.payload[SILENT_KEY] is True and task.session_key != "oc_alerts"
    replay = await client.post(endpoint, json=body)
    assert replay.json()["data"]["id"] == data["id"]
    changed = {**body, "read_only": False, "allowed_writes": ["ops.restart"]}
    assert (await client.post(endpoint, json=changed)).status_code == 409
    assert await db_session.scalar(select(OutboxItem)) is None
