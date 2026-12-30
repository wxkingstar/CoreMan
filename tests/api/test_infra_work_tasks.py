"""业务系统用调用方签名给人建任务：身份限制、幂等、只查得到自己建的。"""

from __future__ import annotations

from sqlalchemy import func, select

from coreman.core.db.models import (
    ApiClient,
    AuditLog,
    OutboxItem,
    Setting,
    User,
    UserIdentity,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.work_tasks import cards, service
from tests.api.conftest import login_as
from tests.api.test_escalations import Signed
from tests.integration.worker_helpers import seed_bot

URL = "/api/infra/work-tasks"
BODY = {
    "request_id": "finding-1",
    "creator": "alice",
    "assignee": "bob",
    "title": "支付回调连续失败",
    "summary": "近 1 小时失败 37 次",
    "brief": "证据：https://example.com/f/1",
    "priority": "high",
    "due_at": "2099-01-05T18:00:00+08:00",
}


async def _setup(client, session, scopes=("work_tasks",)):  # type: ignore[no-untyped-def]
    bot, _, cipher = await seed_bot(session)
    bot.platform = "feishu"
    alice = User(login_name="u-alice", display_name="爱丽丝", email="alice@example.test")
    bob = User(login_name="u-bob", display_name="鲍勃", email="bob@example.test")
    session.add_all([alice, bob])
    await session.flush()
    for user, pid in ((alice, "ou_alice"), (bob, "ou_bob")):
        session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=pid))
    session.add(Setting(key=cards.NOTIFIER_SETTING, value=str(bot.id)))
    for key, name in (("watch", "监控系统"), ("other", "别的系统")):
        session.add(
            ApiClient(
                app_key=key,
                name=name,
                scopes=list(scopes),
                task_creator_ids=[alice.id],
                secret_enc=cipher.encrypt("client-secret", "api_clients.secret_enc"),
            )
        )
    await session.commit()
    client.auth = Signed("watch", "client-secret")
    return alice, bob


async def _count(session, model) -> int:  # type: ignore[no-untyped-def]
    return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def test_creates_a_task_for_a_person_once_and_reports_its_status(client, db_session):
    alice, bob = await _setup(client, db_session)
    created = await client.post(URL, json=BODY)
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    assert data["status"] == "todo" and data["request_id"] == "finding-1"
    assert data["creator"] == "alice" and data["priority"] == "high"
    assert data["assignee"] == {"type": "human", "login": "bob", "name": "鲍勃"}
    assert data["url"].endswith(f"/work-tasks/{data['code']}")
    assert data["subtasks"] == [] and data["delivery"] is None and data["start_error"] is None

    row = await db_session.scalar(select(WorkTask))
    assert row.source == "system" and row.client_key == "watch"
    assert row.requester_user_id == alice.id and row.assignee_user_id == bob.id
    # 看得出是哪个系统建的，卡片发给执行人。
    first = await db_session.scalar(select(WorkTaskEvent).order_by(WorkTaskEvent.id).limit(1))
    assert first.human_text == "监控系统以爱丽丝的名义建了任务"
    assert row.ask["question"].startswith("监控系统（爱丽丝）请你做「支付回调连续失败」")
    assert service.options_of(row, row.ask)[0]["label"] == "已完成"
    sent = list(await db_session.scalars(select(OutboxItem)))
    assert [item.target for item in sent] == [{"user_id": "ou_bob"}]
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "work_task.create"))
    assert audit.target_id == row.code and audit.diff["api_client"] == "watch"

    # 重试（哪怕内容变了）还是那一件，不再发卡片。
    again = await client.post(URL, json={**BODY, "title": "支付回调又失败了"})
    assert again.status_code == 200 and again.json()["data"] == data
    assert await _count(db_session, WorkTask) == 1 and await _count(db_session, OutboxItem) == 1

    await service.complete(db_session, row, bob, "已修复回调地址")
    await db_session.commit()
    done = (await client.get(f"{URL}/{data['code']}")).json()["data"]
    assert done["status"] == "done" and done["summary"] == "已修复回调地址" and done["closed_at"]


async def test_the_creator_is_still_asked_when_the_task_is_for_them(client, db_session):
    await _setup(client, db_session)
    created = await client.post(URL, json={**BODY, "assignee": "alice"})
    assert created.status_code == 201, created.text
    assert created.json()["data"]["status"] == "todo"
    item = await db_session.scalar(select(OutboxItem))
    assert item.target == {"user_id": "ou_alice"}


async def test_only_registered_creators_and_only_people(client, db_session):
    await _setup(client, db_session)
    denied = await client.post(URL, json={**BODY, "creator": "bob"})
    assert denied.status_code == 403 and "名义" in denied.json()["message"]
    unknown = await client.post(URL, json={**BODY, "assignee": "nobody"})
    assert unknown.status_code == 403
    for bad in (
        {"assignee_type": "team"},
        {"title": "长" * 31},
        {"title": "  "},
        {"due_at": "2099-01-05T18:00:00"},
        {"status": "done"},
    ):
        refused = await client.post(URL, json={**BODY, **bad})
        assert refused.status_code == 422, (bad, refused.text)
    missing = {k: v for k, v in BODY.items() if k != "request_id"}
    assert (await client.post(URL, json=missing)).status_code == 422
    assert await _count(db_session, WorkTask) == 0


async def test_a_client_sees_only_its_own_tasks(client, db_session):
    await _setup(client, db_session)
    code = (await client.post(URL, json=BODY)).json()["data"]["code"]
    client.auth = Signed("other", "client-secret")
    assert (await client.get(f"{URL}/{code}")).status_code == 404
    # 别的调用方用同一个编号是另一件事。
    mine = await client.post(URL, json=BODY)
    assert mine.status_code == 201 and mine.json()["data"]["code"] != code


async def test_requires_scope_and_signature(client, db_session):
    await _setup(client, db_session, scopes=("tasks",))
    assert (await client.post(URL, json=BODY)).status_code == 403
    assert (await client.get(f"{URL}/T-1")).status_code == 403
    client.auth = Signed("watch", "wrong-secret")
    assert (await client.post(URL, json=BODY)).status_code == 401


async def test_admin_registers_creators(client, db_session):
    alice, bob = await _setup(client, db_session)
    client.auth = None
    await login_as(client, db_session, role="platform_admin")
    body = {"name": "监控", "scopes": ["work_tasks"]}
    listed = (await client.get("/api/admin/api-clients")).json()["data"]["items"]
    row = next(item for item in listed if item["app_key"] == "watch")
    assert row["task_creator_ids"] == [str(alice.id)]
    # 不带名单的更新保留原名单；带了就整体替换，并记进审计。
    kept = await client.put(
        "/api/admin/api-clients/watch", json=body, headers={"If-Match": str(row["version"])}
    )
    assert kept.json()["data"]["task_creator_ids"] == [str(alice.id)]
    changed = await client.put(
        "/api/admin/api-clients/watch",
        json={**body, "task_creator_ids": [str(bob.id)]},
        headers={"If-Match": str(kept.json()["data"]["version"])},
    )
    assert changed.json()["data"]["task_creator_ids"] == [str(bob.id)]
    audit = await db_session.scalar(
        select(AuditLog).where(AuditLog.action == "api_client.update").order_by(AuditLog.id.desc())
    )
    assert audit.diff["task_creator_ids"] == {"before": [str(alice.id)], "after": [str(bob.id)]}
    bob.status = "disabled"
    await db_session.commit()
    bad = await client.post(
        "/api/admin/api-clients",
        json={**body, "app_key": "x1", "task_creator_ids": [str(bob.id)]},
    )
    assert bad.status_code == 422
