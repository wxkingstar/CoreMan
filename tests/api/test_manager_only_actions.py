"""只给管理角色的操作：被拒的人不能留下任何痕迹，有权的人用同样的请求能做成。

「哪条接口给哪些角色」逐条登记在 test_admin_route_roles.py；这里挑坏了后果大的几件事，以及在
处理函数里才判断角色的接口，用真实可执行的请求核对：没有改库、没有往外发请求。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.routers import infra_system_test, relay_agent
from coreman.core.db.models import (
    BotAlertSource,
    BotLease,
    BotSkill,
    BusinessSystem,
    ModelCatalog,
    ModelPrice,
    ProcessInstance,
    Setting,
    Skill,
    SkillApproval,
    SkillSource,
    Task,
    User,
)
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as, login_existing
from tests.api.test_bot_skills import prepare as prepare_skill
from tests.api.test_runtime import _seed as seed_runtime
from tests.fakes.runtime_node import add_node_relay
from tests.integration.worker_helpers import seed_bot

BELOW_MANAGER = pytest.mark.parametrize("role", ["member", "team_lead"])
BELOW_ADMIN = pytest.mark.parametrize("role", ["member", "team_lead", "ai_committee"])


@pytest.mark.parametrize("who", ["member", "team_lead", "creator"])
async def test_alert_sources_are_changed_only_by_managers(
    client: httpx.AsyncClient, db_session: AsyncSession, who: str
) -> None:
    # 告警来源让员工以服务账号的身份干活：连员工的创建者也不能自己加。
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    service = User(login_name="svc-demo", display_name="服务账号", email="svc-demo@example.test")
    other = User(login_name="svc-other", display_name="另一个", email="svc-other@example.test")
    db_session.add_all([service, other])
    await db_session.flush()
    source = BotAlertSource(
        bot_id=bot.id, chat_id="oc_alert", sender_union_id="on_x", service_user_id=service.id
    )
    db_session.add(source)
    await db_session.commit()
    url = f"/api/admin/bots/{bot.id}/alert-sources"
    new = {"chat_id": "oc_new", "sender_union_id": "on_x", "service_user_id": str(service.id)}
    change = {"service_user_id": str(other.id)}
    if who == "creator":
        await login_existing(client, db_session, await db_session.get_one(User, bot.created_by))
    else:
        await login_as(client, db_session, role=who)
    assert (await client.post(url, json=new)).status_code == 403
    assert (await client.patch(f"{url}/{source.id}", json=change)).status_code == 403
    assert (await client.delete(f"{url}/{source.id}")).status_code == 403
    rows = await db_session.execute(select(BotAlertSource.chat_id, BotAlertSource.service_user_id))
    assert [tuple(row) for row in rows] == [("oc_alert", service.id)]

    await login_as(client, db_session, role="ai_committee")
    assert (await client.post(url, json=new)).status_code == 200
    assert (await client.patch(f"{url}/{source.id}", json=change)).status_code == 200
    query = select(BotAlertSource.chat_id, BotAlertSource.service_user_id)
    saved = {tuple(row) for row in await db_session.execute(query)}
    assert saved == {("oc_alert", other.id), ("oc_new", service.id)}
    assert (await client.delete(f"{url}/{source.id}")).status_code == 200
    assert list(await db_session.scalars(select(BotAlertSource.chat_id))) == ["oc_new"]


@BELOW_MANAGER
async def test_draining_a_process_or_a_bot_needs_a_manager(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    await seed_runtime(db_session)
    targets = ({"instance_id": "worker-a:h:2:1"}, {"bot_key": "bb"})

    async def marks() -> list[Any]:
        return [
            await db_session.scalar(
                select(func.count()).where(ProcessInstance.drain_requested_at.is_not(None))
            ),
            await db_session.scalar(select(BotLease.drain_requested_by)),
        ]

    await login_as(client, db_session, role=role)
    for body in targets:
        assert (await client.post("/api/admin/runtime/drain", json=body)).status_code == 403
    assert await marks() == [0, None]
    await login_as(client, db_session, role="ai_committee", login_name="ops")
    for body in targets:
        assert (await client.post("/api/admin/runtime/drain", json=body)).status_code == 200
    assert await marks() == [1, "ops"]


@BELOW_MANAGER
async def test_probing_a_runtime_needs_a_manager(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
) -> None:
    sent: list[str] = []

    async def node(relay: Any, cipher: Any, operation: str) -> dict[str, Any]:
        sent.append(operation)
        return {"success": True}

    monkeypatch.setattr(relay_agent, "call_agent", node)
    relay = await add_node_relay(db_session)
    await db_session.commit()
    url = f"/api/admin/relay-servers/{relay.id}/agent-probe"
    await login_as(client, db_session, role=role)
    for operation in ("health-check", "probe-rate-limits"):
        assert (await client.post(url, json={"operation": operation})).status_code == 403
    assert sent == []
    await login_as(client, db_session, role="ai_committee")
    assert (await client.post(url, json={"operation": "health-check"})).status_code == 200
    assert sent == ["health-check"]


@BELOW_MANAGER
async def test_model_catalog_is_changed_only_by_managers(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    db_session.add_all(
        [
            ModelCatalog(provider="demo", model="demo/first", is_default=True, sort_order=20),
            ModelCatalog(provider="demo", model="demo/second", is_default=False, sort_order=10),
        ]
    )
    await db_session.commit()

    async def catalog() -> list[tuple[Any, ...]]:
        columns = (ModelCatalog.model, ModelCatalog.is_default, ModelCatalog.retired)
        query = select(*columns).where(ModelCatalog.provider == "demo").order_by(ModelCatalog.model)
        return [tuple(row) for row in await db_session.execute(query)]

    before = await catalog()
    second = "/api/admin/model-catalog/demo/demo/second"
    await login_as(client, db_session, role=role)
    assert (await client.patch(second, json={"is_default": True})).status_code == 403
    assert (await client.delete(second)).status_code == 403
    assert await catalog() == before
    await login_as(client, db_session, role="ai_committee")
    assert (await client.patch(second, json={"is_default": True})).status_code == 200
    assert await catalog() == [("demo/first", False, False), ("demo/second", True, False)]
    assert (await client.delete(second)).status_code == 200
    assert await catalog() == [("demo/first", True, False)]


@BELOW_ADMIN
async def test_mail_server_and_onboarding_mark_need_the_platform_admin(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    path = "/api/admin/notification-settings"
    body = {
        "enabled": True,
        "host": "smtp.example.com",
        "port": 465,
        "security": "tls",
        "username": "bot@example.com",
        "sender": "bot@example.com",
        "password": "synthetic-only-secret",
    }
    await login_as(client, db_session, role="platform_admin")
    assert (await client.put(path, json=body, headers={"If-Match": '"0"'})).status_code == 200
    moved = {**body, "host": "smtp.other.example", "password": "another-synthetic"}

    async def host() -> Any:
        row = await db_session.get_one(Setting, "notification_smtp", populate_existing=True)
        return row.value["host"]

    async def onboarded() -> Any:
        return await db_session.scalar(
            select(Setting.value).where(Setting.key == "onboarding_completed_at")
        )

    await login_as(client, db_session, role=role)
    assert (await client.get(path)).status_code == 403
    assert (await client.put(path, json=moved, headers={"If-Match": '"1"'})).status_code == 403
    assert (await client.get("/api/admin/onboarding")).status_code == 403
    assert (await client.post("/api/admin/onboarding/complete")).status_code == 403
    assert await host() == "smtp.example.com" and await onboarded() is None
    await login_as(client, db_session, role="platform_admin")
    assert (await client.put(path, json=moved, headers={"If-Match": '"1"'})).status_code == 200
    assert (await client.post("/api/admin/onboarding/complete")).status_code == 200
    assert await host() == "smtp.other.example" and await onboarded()


@BELOW_MANAGER
async def test_testing_access_to_a_system_needs_a_manager(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
) -> None:
    db_session.add(BusinessSystem(key="demo", name="Demo", base_url="https://example.test/"))
    await db_session.commit()
    seen: list[httpx.Request] = []

    def target(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"Location": "/login"})

    monkeypatch.setattr(
        infra_system_test,
        "make_http",
        lambda url: httpx.AsyncClient(transport=httpx.MockTransport(target)),
    )
    url, body = "/api/admin/systems/test-access", {"system_key": "demo"}
    await login_as(client, db_session, role=role)
    assert (await client.post(url, json=body)).status_code == 403
    assert seen == []
    await login_as(client, db_session, role="ai_committee")
    assert (await client.post(url, json=body)).status_code == 200
    assert len(seen) == 2  # 不带令牌、带令牌各一次


@BELOW_MANAGER
async def test_skill_catalog_and_presets_are_changed_only_by_managers(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    _, skill, _ = await prepare_skill(client, db_session)
    source = {
        "key": "more",
        "label": "More",
        "git_url": "https://github.com/example/more.git",
    }
    stop: dict[str, Any] = {"json": {"enabled": False}, "headers": {"If-Match": "1"}}
    await login_as(client, db_session, role=role)
    refused = {
        "建来源": await client.post("/api/admin/skill-sources", json=source),
        "停用技能": await client.patch(f"/api/admin/skills/{skill.id}", **stop),
        "看环境预设": await client.get("/api/admin/env-presets"),
    }
    assert {name: r.status_code for name, r in refused.items()} == dict.fromkeys(refused, 403)
    assert list(await db_session.scalars(select(SkillSource.key))) == ["tools"]
    assert await db_session.scalar(select(Skill.enabled)) is True
    await login_as(client, db_session, role="ai_committee")
    assert (await client.post("/api/admin/skill-sources", json=source)).status_code == 200
    stopped = await client.patch(f"/api/admin/skills/{skill.id}", **stop)
    assert stopped.status_code == 200, stopped.text
    assert set(await db_session.scalars(select(SkillSource.key))) == {"tools", "more"}
    assert await db_session.scalar(select(Skill.enabled)) is False
    assert (await client.get("/api/admin/env-presets")).status_code == 200


@BELOW_MANAGER
async def test_skill_requests_are_seen_and_decided_only_by_managers(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    bot, skill, _ = await prepare_skill(client, db_session, internal=True)
    asked = await client.post(
        f"/api/admin/bots/{bot.id}/skills/{skill.id}/install",
        json={"selected_env_groups": ["erp"], "user_env_vars": {"API_KEY": "synthetic"}},
    )
    review = f"/api/admin/skill-approvals/{asked.json()['data']['approval']['id']}/review"
    decision = {"json": {"decision": "approve", "approved_databases": ["erp"]}}
    await login_as(client, db_session, role=role)
    assert (await client.get("/api/admin/skill-approvals")).status_code == 403
    assert (await client.post(review, **decision, headers={"If-Match": "1"})).status_code == 403
    assert await db_session.scalar(select(SkillApproval.status)) == "pending"
    assert await db_session.scalar(select(Task.id)) is None
    await login_as(client, db_session, role="ai_committee")
    listed = (await client.get("/api/admin/skill-approvals")).json()["data"]["items"]
    assert [row["skill_name"] for row in listed] == ["query"]
    assert (await client.post(review, **decision, headers={"If-Match": "1"})).status_code == 200
    assert await db_session.scalar(select(Task.kind)) == "skill_install"


@BELOW_MANAGER
async def test_upgrading_a_skill_for_everyone_needs_a_manager(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    bot, skill, _ = await prepare_skill(client, db_session)
    skill.user_env_vars = {}
    db_session.add(
        BotSkill(bot_id=bot.id, skill_id=skill.id, status="installed", installed_at=utcnow())
    )
    await db_session.commit()
    url = f"/api/admin/skills/{skill.id}/upgrade"
    await login_as(client, db_session, role=role)
    assert (await client.post(url)).status_code == 403
    assert await db_session.scalar(select(Task.id)) is None
    await login_as(client, db_session, role="ai_committee")
    done = await client.post(url)
    assert done.status_code == 200 and len(done.json()["data"]["queued"]) == 1, done.text
    assert await db_session.scalar(select(Task.kind)) == "skill_install"


@BELOW_MANAGER
async def test_model_prices_are_set_only_by_managers(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    body = {
        "provider": "claude",
        "model": "vllm/example",
        "effective_from": date(2026, 9, 1).isoformat(),
        "input_usd": "1",
        "output_usd": "2",
        "cache_read_usd": "0.1",
        "cache_write_usd": "2.5",
    }
    await login_as(client, db_session, role=role)
    refused = await client.put("/api/admin/model-prices", json=body, headers={"If-Match": "0"})
    assert refused.status_code == 403
    assert await db_session.scalar(select(ModelPrice.model)) is None
    await login_as(client, db_session, role="ai_committee")
    saved = await client.put("/api/admin/model-prices", json=body, headers={"If-Match": "0"})
    assert saved.status_code == 200, saved.text
    assert await db_session.scalar(select(ModelPrice.model)) == "vllm/example"
