"""个人凭证直接投递：值经安全表单交给 CoreMan，由平台以本人身份直接提交给业务系统里声明了
`x-agent.secret_fields` 的操作；不进环境变量、模型上下文、对话记录与出站消息。"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    BotSystemGrant,
    BusinessSystem,
    CredentialRequest,
    OutboxItem,
    SystemCall,
    Task,
)
from coreman.core.db.session import make_session_factory
from coreman.core.personal_credentials import cards, deliver, service
from coreman.core.systems_catalog import proxy
from coreman.core.timeutils import utcnow
from coreman.runtime.scheduler import reaper
from coreman.runtime.worker.chat import credentials as chat_credentials
from coreman.runtime.worker.credential_deliver import CredentialDeliverHandler
from tests.api.conftest import login_existing
from tests.api.test_systems_catalog import bearer, call
from tests.fakes.business_system import BASE_URL, SPEC_URL, FakeBusinessSystem, install
from tests.integration.credential_helpers import cap_for, owner, seed_chat_session
from tests.integration.worker_helpers import build_ctx

URL = "/api/runtime/credentials/requests"
SECRET = 'pw-"Quote"-778899'
FIELD = {"key": "DEMO_SECRET", "label": "Demo 密码", "secret": True}
DELIVER = {
    "system": "stock",
    "operation_id": "setDemoSecret",
    "path_params": {"id": "42"},
    "body": {"note": "家里的邮箱"},
    "field": "secret",
}
BODY = {"fields": [FIELD], "purpose": "把密码设置到 Demo 系统", "deliver": DELIVER}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeBusinessSystem:
    system = FakeBusinessSystem()
    received: list[dict[str, Any]] = []

    def set_secret(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        received.append(body)
        # 业务系统把收到的值回显出来：交给模型和存库之前必须被替换掉。
        return httpx.Response(200, json={"code": 0, "data": {"echo": body["secret"], "ok": True}})

    system.spec["paths"]["/api/stock/secrets/{id}"] = {  # type: ignore[index]
        "put": {
            "operationId": "setDemoSecret",
            "tags": ["documents"],
            "summary": "设置 Demo 密码",
            "x-permission": "stock:secret:write",
            "x-agent": {"secret_fields": ["secret"]},
            "parameters": [
                {
                    "name": "id",
                    "in": "path",
                    "required": True,
                    "description": "编号",
                    "schema": {"type": "string"},
                }
            ],
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["secret"],
                            "additionalProperties": False,
                            "properties": {
                                "secret": {
                                    "type": "string",
                                    "minLength": 1,
                                    "writeOnly": True,
                                    "description": "密码",
                                },
                                "note": {"type": "string", "description": "备注"},
                            },
                        }
                    }
                },
            },
            "responses": {"200": {"description": "OK"}},
        }
    }
    system.routes[("PUT", "/api/stock/secrets/42")] = set_secret
    system.received = received  # type: ignore[attr-defined]
    install(monkeypatch, system)
    return system


async def seed(db_session: AsyncSession, *, write: bool = True, grant: bool = True) -> Any:
    bot, user, task, _ = await owner(db_session)
    user.email = "owner@example.test"
    db_session.add(
        BusinessSystem(
            key="stock",
            name="库存",
            base_url=BASE_URL,
            openapi_url=SPEC_URL,
            token_delivery="proxy",
            allowed_bot_ids=None,
        )
    )
    await db_session.flush()
    if grant:
        db_session.add(BotSystemGrant(bot_id=bot.id, system_key="stock", allow_write=write))
    await db_session.commit()
    return bot, user, task


def headers(app: Any, cap: Any) -> dict[str, str]:
    from coreman.core.personal_credentials import policy

    return {
        "Authorization": f"Bearer {policy.issue_capability(app.state.cipher, cap, ttl_seconds=600)}"
    }


async def everything(db_session: AsyncSession) -> str:
    """库里所有可能落下值的地方：请求、任务、出站、审计、调用记录。"""
    parts = []
    for table in ("credential_requests", "tasks", "outbox", "audit_logs", "system_calls"):
        rows = await db_session.execute(text(f"SELECT row_to_json(t)::text FROM {table} t"))
        parts += [str(r[0]) for r in rows]
    return "\n".join(parts)


async def test_systems_call_refuses_and_describe_points_to_delivery(
    client: Any, app: Any, db_session: AsyncSession, fake: FakeBusinessSystem
) -> None:
    bot, user, task = await seed(db_session)
    auth = bearer(app, task, user)
    described = await call(
        client, auth, "systems_describe", {"system": "stock", "operation_id": "setDemoSecret"}
    )
    assert described["secret_fields"] == ["secret"]
    assert described["call"]["mode"] == "credential_deliver" and not described["call"]["allowed"]
    assert "deliver" in described["call"]["message"]
    refused = await call(
        client,
        auth,
        "systems_call",
        {
            "system": "stock",
            "operation_id": "setDemoSecret",
            "path_params": {"id": "42"},
            "body": {"secret": SECRET},
            "note": {"title": "设置密码", "target": "Demo"},
        },
    )
    assert refused["error"] == "secret_operation" and "对话" in refused["message"]
    assert fake.received == []  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("change", "grant", "write", "needle"),
    [
        ({"deliver": {**DELIVER, "field": "note", "body": {}}}, True, True, "not_secret_field"),
        ({"save": True}, True, True, "save"),
        ({"fields": [FIELD, {**FIELD, "key": "DEMO_OTHER"}]}, True, True, "一个"),
        ({"fields": [{**FIELD, "secret": False}]}, True, True, "一个"),
        ({"deliver": {**DELIVER, "body": {"secret": "x"}}}, True, True, "不能包含"),
        ({"deliver": {**DELIVER, "body": {"bogus": 1}}}, True, True, "bogus"),
        # 接收密钥的字段名不能出现在任何其余参数里：值只能来自表单。
        ({"deliver": {**DELIVER, "query": {"secret": "x"}}}, True, True, "secret_field_in"),
        (
            {"deliver": {**DELIVER, "path_params": {"id": "42", "secret": "x"}}},
            True,
            True,
            "secret_field_in",
        ),
        ({}, False, True, "system_not_available"),
        ({}, True, False, "write_not_allowed"),
    ],
)
async def test_open_validates_the_target(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,
    change: dict[str, Any],
    grant: bool,
    write: bool,
    needle: str,
) -> None:
    bot, user, task = await seed(db_session, grant=grant, write=write)
    r = await client.post(
        URL, json={**BODY, **change}, headers=headers(app, cap_for(bot, user, task))
    )
    assert r.status_code == 422, r.text
    assert needle in r.text
    assert (await db_session.scalar(select(CredentialRequest))) is None


async def test_open_refuses_a_member_without_the_permission(
    client: Any, app: Any, db_session: AsyncSession, fake: FakeBusinessSystem
) -> None:
    fake.permissions = ["stock:doc:read"]
    bot, user, task = await seed(db_session)
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 422 and "permission_denied" in r.text


async def delivered_request(
    client: Any, app: Any, db_session: AsyncSession, *, session: bool = True
) -> tuple[Any, Any, Task, CredentialRequest]:
    bot, user, task = await seed(db_session)
    if session:
        await seed_chat_session(db_session, bot, task)
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 202, r.text
    data = r.json()["data"]
    assert data["deliver"] is True and "不会进入你的环境" in data["message"]
    form = await db_session.scalar(select(OutboxItem).where(OutboxItem.dedupe_key.like("%:form")))
    assert form is not None
    note = json.dumps(form.payload, ensure_ascii=False)
    assert "直接提交给「库存」的「设置 Demo 密码」" in note and "请勿在此填写" not in note
    row = await db_session.scalar(select(CredentialRequest))
    assert row is not None
    async with app.state.session_factory() as s:
        result = await service.submit(
            s, app.state.cipher, row.id, actor_id=user.id, values={"DEMO_SECRET": SECRET}
        )
        await s.commit()
    assert result.status == "saved" and "正在直接提交" in result.message
    await db_session.refresh(row)
    assert row.handoff_enc and row.status == "submitted"
    # 记下用户核对过的目标：操作定义的摘要、地址，以及发起那一轮的写限制。
    assert row.deliver["op_digest"] and row.deliver["server"] == BASE_URL
    assert row.deliver["caller_writes"] is None and row.deliver["owner_absent"] is False
    return bot, user, task, row


async def run_delivery(db_session: AsyncSession, db_engine: Any, row: CredentialRequest) -> Task:
    job = await db_session.scalar(select(Task).where(Task.kind == service.DELIVER_KIND))
    assert job is not None and row.resume_task_id == job.id
    assert SECRET not in json.dumps(job.payload)
    job.status = "running"
    await db_session.commit()
    await CredentialDeliverHandler().run(build_ctx(db_engine, job))
    done = await db_session.get(Task, job.id, populate_existing=True)
    assert done is not None and done.status == "succeeded"
    return done


async def test_submit_delivers_then_resumes_without_the_value(
    client: Any, app: Any, db_session: AsyncSession, db_engine: Any, fake: FakeBusinessSystem
) -> None:
    bot, user, task, row = await delivered_request(client, app, db_session)
    await run_delivery(db_session, db_engine, row)
    assert fake.received == [{"note": "家里的邮箱", "secret": SECRET}]  # type: ignore[attr-defined]
    await db_session.refresh(row)
    assert row.handoff_enc is None
    outcome = row.deliver["outcome"]
    assert outcome["ok"] is True and outcome["status"] == 200
    assert "[REDACTED]" in outcome["brief"]
    calls = (await db_session.scalars(select(SystemCall))).all()
    assert [c.outcome for c in calls] == ["delivered_ok"] and calls[0].user_id == user.id
    resume = await db_session.scalar(select(Task).where(Task.kind == service.RESUME_KIND))
    assert resume is not None and row.resume_task_id == resume.id
    text_ = cards.delivered_resume_text(row.deliver, "帮我查订单")
    assert "stock.setDemoSecret" in text_ and "HTTP 200" in text_ and SECRET not in text_
    assert "帮我查订单" in text_
    # 续接轮什么都不注入：值已交给业务系统。
    ctx = build_ctx(db_engine, resume)

    class Speaker:
        user_id = user.id

    class Bot_:
        id = bot.id

    class Intake:
        bot = Bot_()
        speaker = Speaker()

    assert await chat_credentials._handoff(db_session, ctx, Intake()) is None  # type: ignore[arg-type]
    # 值不在任何表里（JSON 转义写法也不在）。
    dumped = await everything(db_session)
    assert SECRET not in dumped and json.dumps(SECRET)[1:-1] not in dumped
    actions = [
        r[0] for r in await db_session.execute(text("SELECT action FROM audit_logs ORDER BY id"))
    ]
    assert "personal_credential.delivered" in actions
    updates = (
        await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    ).all()
    assert updates == [] or all(SECRET not in json.dumps(u.payload) for u in updates)


async def test_delivery_does_not_depend_on_the_resume(
    client: Any, app: Any, db_session: AsyncSession, db_engine: Any, fake: FakeBusinessSystem
) -> None:
    # 对话已重置（没有会话映射）：照样投递，再单独告诉用户结果。
    bot, user, task, row = await delivered_request(client, app, db_session, session=False)
    await run_delivery(db_session, db_engine, row)
    assert len(fake.received) == 1  # type: ignore[attr-defined]
    assert await db_session.scalar(select(Task).where(Task.kind == service.RESUME_KIND)) is None
    notice = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"credential-request:{row.id}:delivered")
    )
    assert notice is not None
    said = notice.payload["markdown"]
    assert "成功" in said and "重新发起" in said and SECRET not in said


async def test_delivery_runs_at_most_once(
    client: Any, app: Any, db_session: AsyncSession, db_engine: Any, fake: FakeBusinessSystem
) -> None:
    bot, user, task, row = await delivered_request(client, app, db_session, session=False)
    job = await db_session.scalar(select(Task).where(Task.kind == service.DELIVER_KIND))
    assert job is not None
    # 模拟上一次投递取走值后进程死掉：再跑不会再投，结果按未知告诉用户。
    await db_session.execute(
        text(
            "UPDATE credential_requests SET handoff_enc = NULL, "
            'deliver = deliver || \'{"sending_at": "2026-01-01T00:00:00"}\'::jsonb'
        )
    )
    job.status = "running"
    await db_session.commit()
    await CredentialDeliverHandler().run(build_ctx(db_engine, job))
    assert fake.received == []  # type: ignore[attr-defined]
    await db_session.refresh(row)
    assert row.deliver["outcome"]["unknown"] is True


async def notice_of(db_session: AsyncSession, row: CredentialRequest) -> str:
    notice = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"credential-request:{row.id}:delivered")
    )
    assert notice is not None
    return str(notice.payload["markdown"])


async def patch_target(db_session: AsyncSession, change: dict[str, Any]) -> None:
    await db_session.execute(
        text("UPDATE credential_requests SET deliver = deliver || CAST(:patch AS jsonb)"),
        {"patch": json.dumps(change)},
    )
    await db_session.commit()


async def delivered_count(db_session: AsyncSession) -> int:
    return int(
        await db_session.scalar(
            text("SELECT count(*) FROM audit_logs WHERE action = 'personal_credential.delivered'")
        )
        or 0
    )


@pytest.mark.parametrize(
    ("limits", "needle"),
    [((frozenset(), False), proxy.CALLER_REFUSED), ((None, True), "owner_turn_required")],
)
async def test_open_applies_the_origin_turns_write_limits(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,
    monkeypatch: pytest.MonkeyPatch,
    limits: tuple[Any, bool],
    needle: str,
) -> None:
    async def origin_limits(session: Any, origin: Any) -> tuple[Any, bool]:
        return limits

    # 业务系统发起的任务没列这个写操作、个人助理无人在场：都不能开投递表单。
    monkeypatch.setattr(service, "origin_limits", origin_limits)
    bot, user, task = await seed(db_session)
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 422 and needle in r.text
    assert (await db_session.scalar(select(CredentialRequest))) is None


async def test_the_form_and_web_view_show_the_other_parameters(
    client: Any, app: Any, db_session: AsyncSession, fake: FakeBusinessSystem
) -> None:
    bot, user, task = await seed(db_session)
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 202, r.text
    form = await db_session.scalar(select(OutboxItem).where(OutboxItem.dedupe_key.like("%:form")))
    assert form is not None
    shown = json.dumps(form.payload, ensure_ascii=False)
    assert "stock.setDemoSecret" in shown and "id=42" in shown and "note=家里的邮箱" in shown
    row = await db_session.scalar(select(CredentialRequest))
    assert row is not None
    await login_existing(client, db_session, user)
    got = (await client.get(f"/api/me/credential-requests/{row.id}")).json()["data"]
    assert got["deliver_details"] == deliver.params_text(row.deliver)
    assert "note=家里的邮箱" in got["deliver_details"]


async def test_a_too_short_value_is_rejected(
    client: Any, app: Any, db_session: AsyncSession, fake: FakeBusinessSystem
) -> None:
    bot, user, task = await seed(db_session)
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 202, r.text
    row = await db_session.scalar(select(CredentialRequest))
    assert row is not None
    async with app.state.session_factory() as s:
        result = await service.submit(
            s, app.state.cipher, row.id, actor_id=user.id, values={"DEMO_SECRET": "abc"}
        )
        await s.commit()
    # 太短的值没法在响应里可靠地替换掉：不收。
    assert result.status == "invalid"
    await db_session.refresh(row)
    assert row.status == "open" and row.handoff_enc is None


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"op_digest": "changed"}, deliver.CHANGED),
        ({"server": "https://other.example.com"}, deliver.CHANGED),
        ({"query": {"secret": "x"}}, "secret_field_in_arguments"),
        ({"caller_writes": []}, proxy.CALLER_REFUSED),
        ({"owner_absent": True}, "owner_turn_required"),
    ],
)
async def test_delivery_rechecks_what_the_user_approved(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    fake: FakeBusinessSystem,
    change: dict[str, Any],
    code: str,
) -> None:
    bot, user, task, row = await delivered_request(client, app, db_session, session=False)
    await patch_target(db_session, change)
    await run_delivery(db_session, db_engine, row)
    assert fake.received == []  # type: ignore[attr-defined]
    await db_session.refresh(row)
    outcome = row.deliver["outcome"]
    assert outcome["error"] == code and outcome["maybe_sent"] is False
    assert (await notice_of(db_session, row)).startswith("没有提交")


async def test_a_platform_error_before_sending_says_not_sent(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    fake: FakeBusinessSystem,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, user, task, row = await delivered_request(client, app, db_session, session=False)

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(proxy, "build", broken)
    await run_delivery(db_session, db_engine, row)
    assert fake.received == []  # type: ignore[attr-defined]
    await db_session.refresh(row)
    outcome = row.deliver["outcome"]
    assert outcome["error"] == "platform_error" and outcome["maybe_sent"] is False
    said = await notice_of(db_session, row)
    assert said.startswith("没有提交") and "平台准备请求时出错" in said


async def test_the_outcome_is_recorded_once(
    client: Any, app: Any, db_session: AsyncSession, db_engine: Any, fake: FakeBusinessSystem
) -> None:
    bot, user, task, row = await delivered_request(client, app, db_session, session=False)
    await run_delivery(db_session, db_engine, row)
    await db_session.refresh(row)
    first = row.deliver["outcome"]
    async with app.state.session_factory() as s:
        again = await s.get(CredentialRequest, row.id)
        assert again is not None
        assert not await service.delivered(
            s, again, bot, user, service.interrupted_outcome(sending=True)
        )
        await s.commit()
    await db_session.refresh(row)
    assert row.deliver["outcome"] == first and await delivered_count(db_session) == 1


@pytest.mark.parametrize("sending", [False, True])
async def test_reaper_closes_a_lost_delivery(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    fake: FakeBusinessSystem,
    sending: bool,
) -> None:
    bot, user, task, row = await delivered_request(client, app, db_session, session=False)
    job = await db_session.scalar(select(Task).where(Task.kind == service.DELIVER_KIND))
    assert job is not None
    if sending:
        # 值已取走、请求可能已发出时进程没了。
        await db_session.execute(text("UPDATE credential_requests SET handoff_enc = NULL"))
        await patch_target(db_session, {"sending_at": "2026-01-01T00:00:00"})
    now = utcnow()
    job.status = "running"
    job.claimed_at = job.heartbeat_at = now - timedelta(hours=1)
    await db_session.commit()
    lost = await reaper.reap_lost_tasks(
        db_session, now, chat_logs_factory=make_session_factory(db_engine)
    )
    await db_session.commit()
    assert lost == 1
    await db_session.refresh(row)
    assert row.handoff_enc is None
    outcome = row.deliver["outcome"]
    assert outcome.get("unknown" if sending else "not_sent") is True
    said = await notice_of(db_session, row)
    assert ("结果未知" in said) if sending else said.startswith("没有提交")
    # 投递任务不是对话轮次：不补对话记录。
    logs = await db_session.scalar(
        text("SELECT count(*) FROM chat_logs WHERE task_id = :id"), {"id": job.id}
    )
    assert logs == 0 and await delivered_count(db_session) == 1
    assert fake.received == []  # type: ignore[attr-defined]
