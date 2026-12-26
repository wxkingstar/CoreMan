"""业务系统、授权、调用方与群承接的管理接口：谁能改、旧页面不能覆盖新内容、登记前的核对。"""

from __future__ import annotations

import base64
import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import select, text

from coreman.api.errors import VERSION_CONFLICT
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    ApiClient,
    ApiClientGroupRoute,
    AuditLog,
    Bot,
    BotSkill,
    BotSystemGrant,
    BusinessSystem,
    User,
)
from tests.api.conftest import MASTER_KEY, login_as, login_existing
from tests.api.test_bots import _bot_body
from tests.api.test_system_mcp_admin import MCP_URL, skill_of
from tests.fakes.business_system import BASE_URL, SPEC_URL, FakeBusinessSystem, install
from tests.integration.assistant_helpers import into_assistant
from tests.integration.worker_helpers import seed_bot

SECRET = "client-secret-in-use"
CLIENTS = "/api/admin/api-clients"
SYSTEMS = "/api/admin/systems"
# 管理台保存系统时整份提交的内容（不含名单）。
STOCK_PAGE = {
    "name": "库存",
    "base_url": BASE_URL,
    "openapi_url": SPEC_URL,
    "token_delivery": "proxy",
}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeBusinessSystem:
    system = FakeBusinessSystem()
    install(monkeypatch, system)
    return system


@dataclass
class Registered:
    """登记好的一套：走平台代理的系统、能驱动一位飞书员工的调用方、它的一条群承接。"""

    bot: Bot
    service_user: User
    route: ApiClientGroupRoute


async def register(session: Any) -> Registered:
    bot, _, cipher = await seed_bot(session)
    bot.platform = "feishu"
    svc = User(login_name="svc-ops", display_name="服务账号", source="service")
    session.add_all(
        [
            svc,
            BusinessSystem(key="stock", allowed_bot_ids=None, **STOCK_PAGE),
            ApiClient(
                app_key="intake",
                name="资料录入",
                scopes=["tasks"],
                bot_ids=[bot.id],
                silent_writes=["stock.createDraft"],
                secret_enc=cipher.encrypt(SECRET, "api_clients.secret_enc"),
            ),
        ]
    )
    await session.flush()
    route = ApiClientGroupRoute(
        id=uuid.uuid4(),
        client_key="intake",
        bot_id=bot.id,
        chat_id="oc_ops",
        service_user_id=svc.id,
    )
    session.add(route)
    await session.commit()
    return Registered(bot, svc, route)


async def stored(session: Any) -> dict[str, list[Any]]:
    """这些接口能改到的每张表的全部内容。"""
    tables = (
        "systems",
        "system_catalogs",
        "business_token_issues",
        "bot_system_grants",
        "api_clients",
        "api_client_group_routes",
        "audit_logs",
    )
    out = {}
    for table in tables:
        rows = await session.scalars(text(f"SELECT to_jsonb(t) FROM {table} t ORDER BY 1"))
        out[table] = list(rows)
    await session.rollback()
    return out


async def secret_of(session: Any, key: str = "intake") -> str:
    row = await session.get(ApiClient, key, populate_existing=True)
    return Cipher(base64.b64decode(MASTER_KEY)).decrypt(row.secret_enc, "api_clients.secret_enc")


# 谁能改 ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["member", "team_lead", "ai_committee"])
async def test_someone_who_does_not_manage_the_employee_cannot_change_its_systems(
    client, db_session, role
) -> None:
    owner = await login_as(client, db_session, role="team_lead")
    bot = (await client.post("/api/admin/bots", json=_bot_body())).json()["data"]
    # 系统对所有员工开放：拦下来的只能是「不管理这个员工」。
    db_session.add(BusinessSystem(key="stock", name="库存", allowed_bot_ids=None))
    await db_session.commit()
    path = f"/api/admin/bots/{bot['id']}/system-grants"
    body = {"system_keys": ["stock"], "write_keys": ["stock"]}
    headers = {"If-Match": str(bot["version"])}
    await login_as(client, db_session, role=role)
    refused = await client.put(path, json=body, headers=headers)
    assert refused.status_code == 403, refused.text
    assert await db_session.scalar(select(BotSystemGrant)) is None
    # 版本号没动，创建者拿着原来的页面照样能保存。
    await login_existing(client, db_session, owner)
    saved = await client.put(path, json=body, headers=headers)
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["write_keys"] == ["stock"]


WRITES: dict[str, tuple[str, str, Any]] = {
    "create-system": ("POST", SYSTEMS, {"key": "extra", "name": "Extra"}),
    "update-system": ("PUT", f"{SYSTEMS}/stock", {**STOCK_PAGE, "allowed_bot_ids": []}),
    "delete-system": ("DELETE", f"{SYSTEMS}/stock", None),
    "refresh-catalog": ("POST", f"{SYSTEMS}/stock/catalog/refresh", None),
    "create-client": ("POST", CLIENTS, {"app_key": "extra", "name": "Extra", "scopes": ["tasks"]}),
    "update-client": ("PUT", f"{CLIENTS}/intake", {"name": "改名", "scopes": ["tasks", "push"]}),
    "rotate-secret": ("POST", f"{CLIENTS}/intake/rotate-secret", None),
    "create-route": (
        "POST",
        f"{CLIENTS}/intake/group-routes",
        {"bot_id": "{bot}", "chat_id": "oc_new", "service_user_id": "{user}"},
    ),
    "delete-route": ("DELETE", f"{CLIENTS}/intake/group-routes/{{route}}", None),
}


@pytest.mark.parametrize("name", WRITES)
async def test_only_managers_can_change_systems_clients_and_group_routes(
    client, db_session, fake, name
) -> None:
    made = await register(db_session)
    names = {
        "{bot}": str(made.bot.id),
        "{user}": str(made.service_user.id),
        "{route}": str(made.route.id),
    }
    method, path, body = WRITES[name]
    path = path.replace("{route}", names["{route}"])
    if body is not None:
        body = {k: names.get(v, v) if isinstance(v, str) else v for k, v in body.items()}

    async def send() -> Any:
        return await client.request(method, path, json=body, headers={"If-Match": "1"})

    before = await stored(db_session)
    for role in ("member", "team_lead"):
        await login_as(client, db_session, role=role)
        refused = await send()
        assert refused.status_code == 403, (role, refused.text)
        assert refused.json().get("data") is None
    assert await stored(db_session) == before
    assert fake.requests == [] and await secret_of(db_session) == SECRET
    # 同一个请求换成 AI 委员会就能做：上面被拒只因为角色不够。
    await login_as(client, db_session, role="ai_committee")
    allowed = await send()
    assert allowed.status_code in (200, 201), allowed.text
    assert await stored(db_session) != before


# 旧页面不能覆盖新内容 ----------------------------------------------------------------------------


async def test_a_stale_page_cannot_undo_a_narrowed_system(client, db_session) -> None:
    made = await register(db_session)
    await login_as(client, db_session, role="ai_committee")
    path = f"{SYSTEMS}/stock"
    page = {**STOCK_PAGE, "allowed_bot_ids": [str(made.bot.id)]}
    first = await client.put(path, json={**page, "allowed_bot_ids": []}, headers={"If-Match": "1"})
    assert first.status_code == 200, first.text
    stale = await client.put(path, json=page, headers={"If-Match": "1"})
    assert stale.status_code == 409 and stale.json()["code"] == VERSION_CONFLICT
    assert (await client.put(path, json=page)).status_code == 428
    row = await db_session.get(BusinessSystem, "stock", populate_existing=True)
    assert row.allowed_bot_ids == [] and row.version == first.json()["data"]["version"]


async def test_a_stale_page_cannot_bring_back_a_clients_silent_writes(client, db_session) -> None:
    made = await register(db_session)
    await login_as(client, db_session, role="ai_committee")
    path = f"{CLIENTS}/intake"
    page = {
        "name": "资料录入",
        "scopes": ["tasks"],
        "bot_ids": [str(made.bot.id)],
        "silent_writes": ["stock.createDraft"],
    }
    first = await client.put(
        path, json={**page, "bot_ids": [], "silent_writes": []}, headers={"If-Match": "1"}
    )
    assert first.status_code == 200, first.text
    stale = await client.put(path, json=page, headers={"If-Match": "1"})
    assert stale.status_code == 409 and stale.json()["code"] == VERSION_CONFLICT
    assert (await client.put(path, json=page)).status_code == 428
    row = await db_session.get(ApiClient, "intake", populate_existing=True)
    assert row.silent_writes == [] and row.bot_ids == []


async def test_a_stale_page_cannot_rotate_the_secret_again(client, db_session) -> None:
    await register(db_session)
    await login_as(client, db_session, role="ai_committee")
    path = f"{CLIENTS}/intake/rotate-secret"
    first = await client.post(path, headers={"If-Match": "1"})
    assert first.status_code == 200, first.text
    secret = first.json()["data"]["secret"]
    stale = await client.post(path, headers={"If-Match": "1"})
    assert stale.status_code == 409 and stale.json()["code"] == VERSION_CONFLICT
    assert (await client.post(path)).status_code == 428
    # 刚交给业务系统的那一把还在用。
    assert secret != SECRET and await secret_of(db_session) == secret


# 静默写清单 --------------------------------------------------------------------------------------


async def test_silent_writes_are_offered_and_checked_against_the_catalog(
    client, db_session, fake
) -> None:
    await login_as(client, db_session, role="ai_committee")
    for key, delivery in (("stock", "proxy"), ("direct", "env")):
        created = await client.post(
            SYSTEMS,
            json={
                "key": key,
                "name": "库存",
                "base_url": BASE_URL,
                "openapi_url": SPEC_URL,
                "token_delivery": delivery,
                "allowed_bot_ids": [],
            },
        )
        assert created.status_code == 201, created.text
        assert created.json()["data"]["catalog"]["status"] == "ok"

    options = (await client.get(f"{CLIENTS}/silent-write-options")).json()["data"]
    by_ref = {item["ref"]: item for item in options}
    # 写、删除、资金类都能登记；读操作（哪怕是 POST）和不经平台代理的系统不在里面。
    assert {ref: item["risk"] for ref, item in by_ref.items()} == {
        "stock.createDraft": "write",
        "stock.cancelDocument": "destructive",
        "stock.refundSupplier": "financial",
    }
    assert by_ref["stock.createDraft"] == {
        "ref": "stock.createDraft",
        "system": "stock",
        "system_name": "库存",
        "operation_id": "createDraft",
        "summary": "创建一张出入库单据草稿",
        "method": "POST",
        "path": "/api/stock/documents",
        "risk": "write",
    }

    body = {"app_key": "intake", "name": "资料录入", "scopes": ["tasks"]}
    created = await client.post(CLIENTS, json={**body, "silent_writes": ["stock.createDraft"]})
    assert created.status_code == 201, created.text
    version = str(created.json()["data"]["version"])
    for ref, hint in (
        ("stock.createDrafts", "目录里没有这个操作"),
        ("stock.listDocuments", "是读操作"),
        ("stock.dailyReport", "是读操作"),
    ):
        # 清单里有一项不对，整份都不存。清单存前会排序，合格的那项排在前面，后面的也要查到。
        writes = ["stock.cancelDocument", ref]
        refused = await client.put(
            f"{CLIENTS}/intake",
            json={"name": "资料录入", "scopes": ["tasks"], "silent_writes": writes},
            headers={"If-Match": version},
        )
        assert refused.status_code == 422, (ref, refused.text)
        assert f"「{ref}」" in refused.json()["message"] and hint in refused.json()["message"]
        another = {**body, "app_key": "another", "silent_writes": writes}
        assert (await client.post(CLIENTS, json=another)).status_code == 422
    rows = list(await db_session.scalars(select(ApiClient)))
    assert [(row.app_key, row.silent_writes) for row in rows] == [("intake", ["stock.createDraft"])]


# 删除系统 ----------------------------------------------------------------------------------------


async def test_deleting_a_system_leaves_its_companion_skill_as_the_employees_own(
    client, db_session
) -> None:
    bot, _, _ = await seed_bot(db_session)
    guide = await skill_of(db_session)
    other = await skill_of(db_session, "other-guide")
    db_session.add_all(
        [
            BusinessSystem(
                key=key,
                name=key,
                token_delivery="mcp",
                mcp_url=MCP_URL,
                companion_skill_id=skill.id,
                allowed_bot_ids=[bot.id],
            )
            for key, skill in (("lookup", guide), ("other", other))
        ]
    )
    await db_session.commit()
    owner = await db_session.get(User, bot.created_by)
    manager = await login_as(client, db_session, role="ai_committee")
    grants = f"/api/admin/bots/{bot.id}/system-grants"

    async def grant(*keys: str) -> None:
        await login_existing(client, db_session, owner)
        version = (await client.get(grants)).json()["data"]["version"]
        r = await client.put(
            grants, json={"system_keys": list(keys)}, headers={"If-Match": str(version)}
        )
        assert r.status_code == 200, r.text

    async def skills() -> dict[str, tuple[str, str | None]]:
        items = (await client.get(f"/api/admin/bots/{bot.id}/skills")).json()["data"]["items"]
        return {i["name"]: (i["status"], i["installed_by_system"]) for i in items}

    await grant("lookup", "other")
    for row in await db_session.scalars(select(BotSkill).where(BotSkill.bot_id == bot.id)):
        row.status = "installed"
    # 另一位员工的还在等审批：没装完的也一样改成自己的。
    waiting = Bot(
        bot_key="waiting_bot",
        platform="wecom",
        name="等审批",
        created_by=owner.id,
        model="m",
        working_dir="/data/waiting",
        credentials_enc="",
    )
    db_session.add(waiting)
    await db_session.flush()
    db_session.add(
        BotSkill(
            bot_id=waiting.id,
            skill_id=guide.id,
            status="pending_approval",
            installed_by_system="lookup",
        )
    )
    await db_session.commit()
    assert await skills() == {
        "lookup-guide": ("installed", "lookup"),
        "other-guide": ("installed", "other"),
    }

    await login_existing(client, db_session, manager)
    deleted = await client.delete(f"{SYSTEMS}/lookup", headers={"If-Match": "1"})
    assert deleted.status_code == 200, deleted.text
    await login_existing(client, db_session, owner)
    # 只有被删的这个系统带来的技能改成员工自己的，别的系统带来的照旧。
    assert await skills() == {
        "lookup-guide": ("installed", None),
        "other-guide": ("installed", "other"),
    }
    pending = await db_session.get(BotSkill, (waiting.id, guide.id), populate_existing=True)
    assert (pending.status, pending.installed_by_system) == ("pending_approval", None)

    # 以后用同一个标识重新登记、授权再撤销，不会把员工自己留着的技能卸掉。
    db_session.add(
        BusinessSystem(
            key="lookup",
            name="lookup",
            token_delivery="mcp",
            mcp_url=MCP_URL,
            companion_skill_id=guide.id,
            allowed_bot_ids=[bot.id],
        )
    )
    await db_session.commit()
    await grant("lookup", "other")
    await grant("other")
    assert (await skills())["lookup-guide"] == ("installed", None)


# 调用方与群承接 ----------------------------------------------------------------------------------


async def test_changing_which_employees_a_client_drives_is_audited(client, db_session) -> None:
    made = await register(db_session)
    await login_as(client, db_session, role="ai_committee")
    created = await client.post("/api/admin/bots", json=_bot_body(bot_key="second_bot"))
    assert created.status_code == 201, created.text
    second = created.json()["data"]["id"]
    page = {"name": "资料录入", "scopes": ["tasks"]}
    widened = await client.put(
        f"{CLIENTS}/intake",
        json={**page, "bot_ids": [str(made.bot.id), second]},
        headers={"If-Match": "1"},
    )
    assert widened.status_code == 200, widened.text
    renamed = await client.put(
        f"{CLIENTS}/intake",
        json={**page, "name": "改名"},
        headers={"If-Match": str(widened.json()["data"]["version"])},
    )
    assert renamed.status_code == 200, renamed.text
    logs = await db_session.scalars(
        select(AuditLog).where(AuditLog.action == "api_client.update").order_by(AuditLog.id)
    )
    # 名单没变的那次不记，免得真正的变动淹没在里面。
    assert [(log.target_id, log.diff) for log in logs] == [
        (
            "intake",
            {"bot_ids": {"before": [str(made.bot.id)], "after": [str(made.bot.id), second]}},
        ),
        ("intake", None),
    ]


async def test_group_routes_only_take_feishu_employees_that_are_not_assistants(
    client, db_session
) -> None:
    made = await register(db_session)
    manager = await login_as(client, db_session, role="ai_committee")
    wecom, helper = (
        Bot(
            bot_key=key,
            platform=platform,
            name=key,
            created_by=manager.id,
            model="m",
            working_dir="/data/demo",
            credentials_enc="",
        )
        for key, platform in (("wecom_bot", "wecom"), ("helper_bot", "feishu"))
    )
    db_session.add_all([wecom, helper])
    await db_session.flush()
    await into_assistant(db_session, helper, manager)
    row = await db_session.get(ApiClient, "intake")
    # 都在「可驱动的 AI 员工」里：拦下来的只能是员工类型。
    row.bot_ids = [made.bot.id, helper.id, wecom.id]
    await db_session.commit()
    for bot_id, hint in (
        (wecom.id, "只支持飞书 AI 员工"),
        (helper.id, "只支持飞书 AI 员工"),
        (uuid.uuid4(), "AI 员工不存在"),
    ):
        refused = await client.post(
            f"{CLIENTS}/intake/group-routes",
            json={
                "bot_id": str(bot_id),
                "chat_id": "oc_new",
                "service_user_id": str(made.service_user.id),
            },
        )
        assert refused.status_code == 422, (hint, refused.text)
        assert hint in refused.json()["message"]
    assert list(await db_session.scalars(select(ApiClientGroupRoute.id))) == [made.route.id]


async def test_a_group_route_is_only_removed_through_its_own_client(client, db_session) -> None:
    made = await register(db_session)
    await login_as(client, db_session, role="ai_committee")
    created = await client.post(
        CLIENTS, json={"app_key": "monitor", "name": "监控", "scopes": ["tasks"]}
    )
    assert created.status_code == 201, created.text
    for path in (f"monitor/group-routes/{made.route.id}", f"intake/group-routes/{uuid.uuid4()}"):
        missing = await client.delete(f"{CLIENTS}/{path}")
        assert missing.status_code == 404, (path, missing.text)
    assert list(await db_session.scalars(select(ApiClientGroupRoute.id))) == [made.route.id]
    removed = await client.delete(f"{CLIENTS}/intake/group-routes/{made.route.id}")
    assert removed.status_code == 200
    assert list(await db_session.scalars(select(ApiClientGroupRoute.id))) == []


@pytest.mark.parametrize(
    ("path", "body", "message"),
    [
        (SYSTEMS, {"key": "stock", "name": "另一个"}, "系统标识已存在"),
        (
            CLIENTS,
            {"app_key": "intake", "name": "另一个", "scopes": ["tasks"]},
            "调用方标识已存在",
        ),
    ],
    ids=["system", "client"],
)
async def test_a_key_in_use_is_named_as_the_problem_and_nothing_changes(
    client, db_session, path, body, message
) -> None:
    await register(db_session)
    await login_as(client, db_session, role="ai_committee")
    before = await stored(db_session)
    r = await client.post(path, json=body)
    assert r.status_code == 409 and r.json()["message"] == message, r.text
    assert await stored(db_session) == before
