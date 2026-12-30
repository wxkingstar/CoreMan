"""业务系统把任务直接交给 AI 员工：名单、群、马上开工、幂等，以及查到上线要用的字段。"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import func, select

from coreman.core.db.models import (
    ApiClient,
    ApiClientGroupRoute,
    BotAllowedUser,
    InboundEvent,
    OutboxItem,
    Task,
    User,
    UserIdentity,
    UserReached,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.work_tasks import client_tasks, service
from tests.api.test_escalations import Signed
from tests.integration.worker_helpers import seed_bot

URL = "/api/infra/work-tasks"
GROUP = "oc_ops"
BODY = {
    "request_id": "finding-1",
    "creator": "alice",
    "assignee_type": "bot",
    "assignee": "sales_bot",
    "title": "支付回调连续失败",
    "brief": "内部证据：不要带出去",
}


@pytest.fixture
def members(monkeypatch: pytest.MonkeyPatch) -> set[tuple[str, str]]:
    """（群, 飞书 user_id）：谁在群里。"""
    inside = {(GROUP, "ou_alice")}

    async def in_group(bot, chat_id, pid, cipher):  # type: ignore[no-untyped-def]
        return (chat_id, pid) in inside

    monkeypatch.setattr("coreman.core.chat.human_collaboration.in_group", in_group)
    return inside


async def _setup(client, session, *, dispatcher=True):  # type: ignore[no-untyped-def]
    bot, _, cipher = await seed_bot(session)
    bot.platform, bot.api_access = "feishu", True
    bot.group_role = "dispatcher" if dispatcher else "member"
    alice = User(login_name="u-alice", display_name="爱丽丝", email="alice@example.test")
    svc = User(login_name="svc-ops", display_name="服务账号", source="service")
    session.add_all([alice, svc])
    await session.flush()
    session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_alice"))
    session.add(UserReached(bot_id=bot.id, user_id=alice.id, platform_chat_id="p2p-alice"))
    for key in ("watch", "other"):
        session.add(
            ApiClient(
                app_key=key,
                name="监控系统",
                scopes=["work_tasks"],
                bot_ids=[bot.id],
                task_creator_ids=[alice.id],
                secret_enc=cipher.encrypt("client-secret", "api_clients.secret_enc"),
            )
        )
    await session.flush()
    session.add(
        ApiClientGroupRoute(
            client_key="watch", bot_id=bot.id, chat_id=GROUP, service_user_id=svc.id
        )
    )
    await session.commit()
    client.auth = Signed("watch", "client-secret")
    return bot, alice


async def _count(session, model) -> int:  # type: ignore[no-untyped-def]
    return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def test_a_task_for_an_ai_employee_waits_until_someone_starts_it(client, db_session):
    bot, alice = await _setup(client, db_session)
    created = await client.post(URL, json=BODY)
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    assert data["status"] == "todo" and data["start_error"] is None
    assert data["assignee"] == {"type": "bot", "login": None, "name": "销售"}
    row = await db_session.scalar(select(WorkTask))
    assert row.assignee_bot_id == bot.id and row.source == "system"
    assert row.principal_user_id == alice.id and row.requester_user_id == alice.id
    assert row.chat_id is None and row.claimed_at is None
    assert await _count(db_session, Task) == 0


async def test_starts_at_once_as_the_creator_and_only_once(client, db_session):
    bot, alice = await _setup(client, db_session)
    created = await client.post(URL, json={**BODY, "start": True})
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    assert data["start_error"] is None and data["status"] != "todo"
    turn = await db_session.scalar(select(Task))
    assert turn.bot_id == bot.id and turn.user_id == alice.id
    # 没带群：和人派给它的一样，走创建人的私聊。
    event = await db_session.scalar(select(InboundEvent))
    assert (event.chat_type, event.chat_id) == ("single", "p2p-alice")

    again = await client.post(URL, json={**BODY, "start": True})
    assert again.status_code == 200 and again.json()["data"] == data
    assert await _count(db_session, Task) == 1 and await _count(db_session, WorkTask) == 1


async def test_with_a_group_the_dispatcher_leads_there(client, db_session, members):
    bot, _ = await _setup(client, db_session)
    created = await client.post(URL, json={**BODY, "chat_id": GROUP, "start": True})
    assert created.status_code == 201, created.text
    row = await db_session.scalar(select(WorkTask))
    assert (row.platform, row.chat_id, row.dispatcher_bot_id) == ("feishu", GROUP, bot.id)
    event = await db_session.scalar(select(InboundEvent))
    assert (event.chat_type, event.chat_id) == ("group", GROUP)
    turn = await db_session.scalar(select(Task))
    assert turn.payload["work_silent"] is False
    # 私聊里连「开工了」也不说。
    assert await _count(db_session, OutboxItem) == 0


async def test_a_group_task_started_later_still_goes_to_the_group(client, db_session, members):
    _, alice = await _setup(client, db_session)
    await client.post(URL, json={**BODY, "chat_id": GROUP})
    row = await db_session.scalar(select(WorkTask))
    assert row.status == "todo" and row.chat_id == GROUP
    from coreman.core.work_tasks import execute

    assert await execute.start_now(db_session, row, alice) == ""
    event = await db_session.scalar(select(InboundEvent))
    assert event.chat_id == GROUP


async def test_groups_outside_the_clients_reach_are_refused(client, db_session, members):
    bot, _ = await _setup(client, db_session)
    # 没给这个调用方配过的群，创建人在里面也不行。
    members.add(("oc_secret", "ou_alice"))
    unknown = await client.post(URL, json={**BODY, "chat_id": "oc_secret"})
    assert unknown.status_code == 404, unknown.text
    # 别的调用方配过的群不能借用。
    client.auth = Signed("other", "client-secret")
    assert (await client.post(URL, json={**BODY, "chat_id": GROUP})).status_code == 404
    client.auth = Signed("watch", "client-secret")
    members.clear()
    outside = await client.post(URL, json={**BODY, "chat_id": GROUP})
    assert outside.status_code == 403 and "创建人" in outside.json()["message"]
    members.add((GROUP, "ou_alice"))
    bot.group_role = "member"
    await db_session.commit()
    worker = await client.post(URL, json={**BODY, "chat_id": GROUP})
    assert worker.status_code == 422 and "调度员" in worker.json()["message"]
    assert await _count(db_session, WorkTask) == 0 and await _count(db_session, OutboxItem) == 0


async def test_only_ai_employees_the_client_and_the_creator_may_use(client, db_session):
    bot, _ = await _setup(client, db_session)
    watch = await db_session.get(ApiClient, "watch")

    async def refused(status: int, **extra: Any) -> str:
        answer = await client.post(URL, json={**BODY, **extra})
        assert answer.status_code == status, answer.text
        return str(answer.json()["message"])

    assert "名义" in await refused(403, creator="creator")
    await refused(404, assignee="nobody")
    watch.bot_ids = []
    await db_session.commit()
    assert "授权" in await refused(403)
    watch.bot_ids = [bot.id]
    bot.api_access = False
    await db_session.commit()
    assert "API" in await refused(403)
    bot.api_access = True
    db_session.add(BotAllowedUser(bot_id=bot.id, user_id=bot.created_by))
    await db_session.commit()
    assert "可用名单" in await refused(403)
    # 群和开工只用于 AI 员工。
    for extra in ({"start": True}, {"chat_id": GROUP}):
        await refused(422, assignee_type="human", assignee="alice", **extra)
    assert await _count(db_session, WorkTask) == 0


async def test_a_failed_start_keeps_the_task_and_says_why(client, db_session):
    _, alice = await _setup(client, db_session)
    identity = await db_session.scalar(select(UserIdentity))
    await db_session.delete(identity)
    await db_session.commit()
    created = await client.post(URL, json={**BODY, "start": True})
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    assert data["status"] == "todo" and "没有飞书身份" in data["start_error"]
    # 后来能开工了：重复请求也不替他开工，照样看得到原因。
    db_session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_alice"))
    await db_session.commit()
    again = await client.post(URL, json={**BODY, "start": True})
    assert again.status_code == 200 and again.json()["data"] == data
    assert await _count(db_session, Task) == 0
    failed = select(func.count()).where(WorkTaskEvent.kind == "start_failed")
    assert await db_session.scalar(failed) == 1
    # 开工之后就没有这句了。
    from coreman.core.work_tasks import execute

    row = await db_session.scalar(select(WorkTask))
    assert await execute.start_now(db_session, row, alice) == ""
    await db_session.commit()
    assert (await client.get(f"{URL}/{row.code}")).json()["data"]["start_error"] is None


async def test_reports_subtasks_and_delivery_without_internal_text(client, db_session, monkeypatch):
    bot, alice = await _setup(client, db_session)
    code = (await client.post(URL, json=BODY)).json()["data"]["code"]
    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == code))
    row.report, row.digest = "内部汇报", "内部记要"
    pr = "https://github.com/acme/shop/pull/7"
    row.delivery = {
        "stage": "released",
        "pr_url": pr,
        "release_url": "https://github.com/acme/shop/actions/runs/1",
        "version": "v1.2.3",
        "accepted_by": str(alice.id),
        "github_wake": "内部动静",
        "history": [
            {"stage": "developing", "note": "内部备注"},
            {"stage": "pr_open", "url": "https://github.com/acme/web/pull/3"},
            {"stage": "pr_open", "url": pr, "approver": "内部拍板人"},
            {"stage": "merged", "url": pr},
            {"stage": "released", "url": "https://github.com/acme/shop/actions/runs/1"},
        ],
    }

    async def below(title: str, parent: WorkTask, status: str, **extra: Any) -> WorkTask:
        child = await service.create(db_session, alice, title=title, brief="内部要求")
        child.parent_id, child.root_id, child.status = parent.id, row.id, status
        for key, value in extra.items():
            setattr(child, key, value)
        await db_session.flush()
        return child

    first = await below("修回调", row, "in_progress", assignee_bot_id=bot.id, report="内部汇报")
    await below(
        "问负责人",
        row,
        "waiting",
        assignee_user_id=alice.id,
        waiting_on={"kind": "human", "human_text": "等爱丽丝回答", "user_id": str(alice.id)},
        ask={"id": "a", "context": "内部背景"},
    )
    await below("旁听的", row, "shadow")
    await below("孙任务", first, "todo")
    await below("别的事", await service.create(db_session, alice, title="别的"), "todo")
    await db_session.commit()

    got = await client.get(f"{URL}/{code}")
    data = got.json()["data"]
    assert data["delivery"] == {
        "stage": "released",
        "pr_urls": ["https://github.com/acme/web/pull/3", pr],
        "release_url": "https://github.com/acme/shop/actions/runs/1",
        "version": "v1.2.3",
    }
    assert data["subtasks_total"] == 2
    assert [(s["title"], s["status"], s["waiting_on"]) for s in data["subtasks"]] == [
        ("修回调", "in_progress", None),
        ("问负责人", "waiting", "等爱丽丝回答"),
    ]
    assert data["subtasks"][0]["assignee"] == {"type": "bot", "login": None, "name": "销售"}
    assert data["subtasks"][1]["assignee"]["login"] == "alice"
    assert set(data["subtasks"][0]) == {"code", "title", "status", "assignee", "waiting_on"}
    assert "内部" not in json.dumps(got.json(), ensure_ascii=False)

    # 太多时只列最近建的，总数照实写。
    monkeypatch.setattr(client_tasks, "SUBTASKS_MAX", 1)
    data = (await client.get(f"{URL}/{code}")).json()["data"]
    assert [s["title"] for s in data["subtasks"]] == ["问负责人"] and data["subtasks_total"] == 2

    # 子任务、人自己建的、别的调用方建的都查不到。
    by_hand = await service.create(db_session, alice, title="人建的")
    await db_session.commit()
    for other in (first.code, by_hand.code):
        assert (await client.get(f"{URL}/{other}")).status_code == 404
    client.auth = Signed("other", "client-secret")
    assert (await client.get(f"{URL}/{code}")).status_code == 404
