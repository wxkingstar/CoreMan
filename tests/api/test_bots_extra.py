import base64
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.crypto import Cipher
from coreman.core.db.models import AuditLog, Bot, ModelCatalog, PlatformApp, RelayServer, User
from tests.api.conftest import MASTER_KEY, login_as, login_existing
from tests.api.test_bots import _bot_body, _team
from tests.fakes.runtime_node import attach_node


@pytest.fixture(autouse=True)
def _skip_memory_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
    """这些用例只看切换规则；记忆迁移另有 test_memory_transfer 覆盖，这里不连节点。"""
    from coreman.core.bots import switch_relay

    async def not_configured(*args: object, **kwargs: object) -> tuple[str, bool, set]:
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)


async def _setup(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> tuple[dict[str, object], dict[str, str], User]:
    team = await _team(db_session)
    relays = [
        RelayServer(name="claude01", model_provider="claude"),
        RelayServer(name="codex01", model_provider="codex"),
        RelayServer(
            name="teamb", model_provider="claude", team_id=(await _team(db_session, "b")).id
        ),
    ]
    db_session.add_all(relays)
    for relay in relays:
        await attach_node(db_session, relay)
    await db_session.commit()
    ids = {r.name: str(r.id) for r in (await db_session.execute(select(RelayServer))).scalars()}
    creator = await login_as(
        client, db_session, role="member", team_id=team.id, login_name="creator"
    )
    created = (
        await client.post("/api/admin/bots", json=_bot_body(relay_server_id=ids["claude01"]))
    ).json()["data"]
    return created, ids, creator


@pytest.mark.parametrize(
    "cap",
    [
        {},
        {"installed": False},
        {"installed": True, "login": "required"},
        {"installed": True, "login": "unknown"},
    ],
)
async def test_switch_relay_rejects_backend_without_ready_login(client, db_session, cap):
    from coreman.core.db.models import RuntimeNode

    bot, ids, _ = await _setup(client, db_session)
    target = await db_session.get(RelayServer, uuid.UUID(ids["codex01"]))
    node = await db_session.get(RuntimeNode, target.runtime_node_id)
    node.capabilities = {"codex": cap}
    await db_session.commit()
    response = await client.post(
        f"/api/admin/bots/{bot['id']}/switch-relay",
        json={"relay_server_id": ids["codex01"]},
        headers={"If-Match": f'"{bot["version"]}"'},
    )
    assert response.status_code == 422, response.text
    await db_session.refresh(node)
    stored = await db_session.get(Bot, uuid.UUID(bot["id"]))
    assert str(stored.relay_server_id) == ids["claude01"]


async def test_switch_relay_resolves_model(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, ids, _ = await _setup(client, db_session)
    r = await client.post(
        f"/api/admin/bots/{bot['id']}/switch-relay",
        json={"relay_server_id": ids["codex01"]},
        headers={"If-Match": f'"{bot["version"]}"'},
    )
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert (
        d["old_model"] == "claude-sonnet-5-5"
        and d["new_model"] == "codex/gpt-6.1-sol"
        and d["bot"]["backend"] == "codex"
    )
    v = d["bot"]["version"]
    assert (
        await client.post(
            f"/api/admin/bots/{bot['id']}/switch-relay",
            json={"relay_server_id": ids["teamb"]},
            headers={"If-Match": f'"{v}"'},
        )
    ).status_code == 422
    r = await client.post(
        f"/api/admin/bots/{bot['id']}/switch-relay",
        json={"relay_server_id": ids["claude01"], "model": "claude-opus-5-5"},
        headers={"If-Match": f'"{v}"'},
    )
    assert r.status_code == 200 and r.json()["data"]["new_model"] == "claude-opus-5-5"
    audit = (
        (
            await db_session.execute(
                select(AuditLog).where(AuditLog.action == "bot.switch_relay").order_by(AuditLog.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(audit) == 2 and audit[0].diff["model"] == ["claude-sonnet-5-5", "codex/gpt-6.1-sol"]


async def test_switch_relay_permissions_and_effort_downgrade(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, ids, _ = await _setup(client, db_session)
    # codex 实例的默认模型改成只支持到 xhigh，自动换过去时 max 降到 xhigh。
    row = (
        await db_session.execute(
            select(ModelCatalog).where(ModelCatalog.model == "codex/gpt-6.1-sol")
        )
    ).scalar_one()
    row.supports_max = False
    await db_session.commit()
    v = bot["version"]
    r = await client.patch(
        f"/api/admin/bots/{bot['id']}",
        json={"effort_level": "max"},
        headers={"If-Match": f'"{v}"'},
    )
    assert r.status_code == 200
    v = r.json()["data"]["version"]
    await login_as(client, db_session, role="member", team_id=None)
    assert (
        await client.post(
            f"/api/admin/bots/{bot['id']}/switch-relay",
            json={"relay_server_id": ids["codex01"]},
            headers={"If-Match": f'"{v}"'},
        )
    ).status_code == 403
    await login_as(client, db_session, role="ai_committee")
    r = await client.post(
        f"/api/admin/bots/{bot['id']}/switch-relay",
        json={"relay_server_id": ids["teamb"]},
        headers={"If-Match": f'"{v}"'},
    )
    # 同模型仍支持
    assert r.status_code == 200 and r.json()["data"]["bot"]["effort_level"] == "max"
    v = r.json()["data"]["bot"]["version"]
    r = await client.post(
        f"/api/admin/bots/{bot['id']}/switch-relay",
        json={"relay_server_id": ids["codex01"]},
        headers={"If-Match": f'"{v}"'},
    )
    # 换模型后降到新模型支持的最高档
    assert r.status_code == 200 and r.json()["data"]["bot"]["effort_level"] == "xhigh"
    last = (
        (
            await db_session.execute(
                select(AuditLog).where(AuditLog.action == "bot.switch_relay").order_by(AuditLog.id)
            )
        )
        .scalars()
        .all()
    )[-1]
    assert last.diff["effort_level"] == ["max", "xhigh"]


async def test_switch_relay_checks_permission_before_if_match(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """权限先于乐观锁：无权的人漏带 If-Match 时是 403，不是「版本号没写对」的 428。"""
    bot, ids, creator = await _setup(client, db_session)
    await login_as(client, db_session, role="member", team_id=None)
    assert (
        await client.post(
            f"/api/admin/bots/{bot['id']}/switch-relay", json={"relay_server_id": ids["codex01"]}
        )
    ).status_code == 403
    # 有权的人漏带 If-Match 仍然是 428：这一步只调换顺序，没有放宽乐观锁。
    await login_existing(client, db_session, creator)
    assert (
        await client.post(
            f"/api/admin/bots/{bot['id']}/switch-relay", json={"relay_server_id": ids["codex01"]}
        )
    ).status_code == 428


async def test_same_relay_model_switch_skips_relay_visibility(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """visibility='admins' 的 relay 上，机器人管理员（member）在同一台上换模型走的也是这个
    入口：不该再要求 relay 可见（PATCH model 同样不看）；换到另一台隐藏 relay 仍要拦。"""
    team = await _team(db_session, "vis")
    hidden = RelayServer(name="hidden", model_provider="claude", visibility="admins")
    hidden2 = RelayServer(name="hidden2", model_provider="claude", visibility="admins")
    db_session.add_all([hidden, hidden2])
    await attach_node(db_session, hidden)
    await attach_node(db_session, hidden2)
    owner = await login_as(client, db_session, role="member", team_id=team.id, login_name="owner")
    bot = Bot(
        bot_key="hidden_bot",
        platform="wecom",
        name="隐藏机",
        created_by=owner.id,
        team_id=team.id,
        relay_server_id=hidden.id,
        model="claude-sonnet-5-5",
        working_dir="/d",
        # 创建者读详情会解密凭证，得是真密文
        credentials_enc=encrypt_json(
            Cipher(base64.b64decode(MASTER_KEY)), {"bot_id": "x", "secret": "y"}, CREDENTIALS_AAD
        ),
    )
    db_session.add(bot)
    await db_session.commit()
    await db_session.refresh(bot)
    r = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(hidden.id), "model": "claude-opus-5-5"},
        headers={"If-Match": f'"{bot.version}"'},
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["new_model"] == "claude-opus-5-5"
    moved = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(hidden2.id)},
        headers={"If-Match": f'"{r.json()["data"]["bot"]["version"]}"'},
    )
    assert moved.status_code == 422


async def test_switch_relay_explicit_model_without_xhigh_is_422(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """显式带 model 时没有自动降档这回事：模型不支持 xhigh 就 422（页面对话框总是显式带模型）。"""
    bot, ids, _ = await _setup(client, db_session)
    row = (
        await db_session.execute(
            select(ModelCatalog).where(ModelCatalog.model == "claude-opus-5-5")
        )
    ).scalar_one()
    row.supports_xhigh = False
    await db_session.commit()
    r = await client.patch(
        f"/api/admin/bots/{bot['id']}",
        json={"effort_level": "xhigh"},
        headers={"If-Match": f'"{bot["version"]}"'},
    )
    assert r.status_code == 200, r.text
    bad = await client.post(
        f"/api/admin/bots/{bot['id']}/switch-relay",
        json={"relay_server_id": ids["claude01"], "model": "claude-opus-5-5"},
        headers={"If-Match": f'"{r.json()["data"]["version"]}"'},
    )
    assert bad.status_code == 422 and bad.json()["message"] == "该模型不支持 xhigh"


async def test_toggle_permissions(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    bot, _, creator = await _setup(client, db_session)
    r = await client.post(f"/api/admin/bots/{bot['id']}/toggle")
    assert r.status_code == 200 and r.json()["data"]["enabled"] is False
    await login_as(client, db_session, role="team_lead", team_id=creator.team_id)
    assert (await client.post(f"/api/admin/bots/{bot['id']}/toggle")).json()["data"][
        "enabled"
    ] is True
    await login_as(client, db_session, role="member", team_id=creator.team_id)
    assert (await client.post(f"/api/admin/bots/{bot['id']}/toggle")).status_code == 403


async def test_members_and_allowed_users(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, _, creator = await _setup(client, db_session)
    colleague = User(login_name="lisi", display_name="李四")
    disabled = User(login_name="off", display_name="停用", status="disabled")
    db_session.add_all([colleague, disabled])
    await db_session.commit()
    r = await client.post(
        f"/api/admin/bots/{bot['id']}/members", json={"user_id": str(colleague.id)}
    )
    assert r.status_code == 201, r.text
    assert (
        await client.post(
            f"/api/admin/bots/{bot['id']}/members", json={"user_id": str(colleague.id)}
        )
    ).status_code == 409
    assert (
        await client.post(f"/api/admin/bots/{bot['id']}/members", json={"user_id": str(creator.id)})
    ).status_code == 409
    assert (
        await client.post(
            f"/api/admin/bots/{bot['id']}/members", json={"user_id": str(disabled.id)}
        )
    ).status_code == 422
    members = (await client.get(f"/api/admin/bots/{bot['id']}/members")).json()["data"]
    assert [m["login_name"] for m in members] == ["lisi"]
    assert (
        await client.put(
            f"/api/admin/bots/{bot['id']}/allowed-users", json={"user_ids": [str(disabled.id)]}
        )
    ).status_code == 422
    r = await client.put(
        f"/api/admin/bots/{bot['id']}/allowed-users",
        json={"user_ids": [str(colleague.id), str(creator.id)]},
    )
    assert r.status_code == 200 and len(r.json()["data"]) == 2
    listed = await client.get(f"/api/admin/bots/{bot['id']}/allowed-users")
    assert listed.status_code == 200 and listed.json()["data"] == r.json()["data"]
    # 协作者可改白名单但不能增删协作者
    lisi = (await db_session.execute(select(User).where(User.login_name == "lisi"))).scalar_one()
    await login_existing(client, db_session, lisi)
    assert (
        await client.put(f"/api/admin/bots/{bot['id']}/allowed-users", json={"user_ids": []})
    ).status_code == 200
    assert (
        await client.delete(f"/api/admin/bots/{bot['id']}/members/{colleague.id}")
    ).status_code == 403
    await login_as(client, db_session, role="platform_admin")
    assert (
        await client.delete(f"/api/admin/bots/{bot['id']}/members/{colleague.id}")
    ).status_code == 200
    assert (await client.get(f"/api/admin/bots/{bot['id']}/members")).json()["data"] == []
    actions = {a.action for a in (await db_session.execute(select(AuditLog))).scalars()}
    assert {"bot.member_add", "bot.member_remove", "bot.allowed_users"} <= actions


async def test_approvers_replace_permission_and_audit(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, _, creator = await _setup(client, db_session)
    ok = User(login_name="zhangsan", display_name="张三")
    disabled = User(login_name="off", display_name="停用", status="disabled")
    boot = User(login_name="boot", display_name="引导", source="bootstrap")
    nologin = User(login_name=None, display_name="无登录名")
    db_session.add_all([ok, disabled, boot, nologin])
    await db_session.commit()
    url = f"/api/admin/bots/{bot['id']}/approvers"
    assert (await client.get(url)).json()["data"] == []
    for bad in (disabled, boot, nologin):
        assert (await client.put(url, json={"user_ids": [str(bad.id)]})).status_code == 422
    r = await client.put(url, json={"user_ids": [str(ok.id), str(ok.id), str(creator.id)]})
    assert r.status_code == 200, r.text
    assert {u["login_name"] for u in r.json()["data"]} == {"zhangsan", creator.login_name}
    assert (await client.get(url)).json()["data"] == r.json()["data"]
    r = await client.put(url, json={"user_ids": [str(ok.id)]})
    assert [u["login_name"] for u in r.json()["data"]] == ["zhangsan"]
    # 无权限的普通成员不能改
    await login_as(client, db_session, role="member", team_id=creator.team_id)
    assert (await client.put(url, json={"user_ids": []})).status_code == 403
    await login_existing(client, db_session, creator)
    r = await client.put(url, json={"user_ids": []})
    assert r.status_code == 200, r.text
    assert r.json()["data"] == []
    audits = [
        a
        for a in (await db_session.execute(select(AuditLog))).scalars()
        if a.action == "bot.approvers"
    ]
    assert len(audits) == 3


async def test_group_observe_switch_rules(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from coreman.api.routers import bots as bots_router
    from coreman.api.routers import feishu_apps as feishu_app_routes

    bot, _, _ = await _setup(client, db_session)

    async def patch(body: dict[str, object]) -> httpx.Response:
        current = (await client.get(f"/api/admin/bots/{bot['id']}")).json()["data"]
        return await client.patch(
            f"/api/admin/bots/{bot['id']}",
            json=body,
            headers={"If-Match": f'"{current["version"]}"'},
        )

    assert (await patch({"group_observe": "on"})).status_code == 422  # 只支持飞书
    row = await db_session.get(Bot, uuid.UUID(str(bot["id"])))
    assert row is not None
    row.platform = "feishu"
    await db_session.commit()
    assert (await patch({"group_observe": "on"})).status_code == 422  # 职责说明和简介都空
    assert (await patch({"group_observe": "shadow"})).status_code == 422  # 试运行已去掉
    body = {"group_observe": "on", "group_observe_scope": "负责订单数据"}
    unready = SimpleNamespace(decision_ready=False)
    monkeypatch.setattr(bots_router, "get_settings", lambda: unready)
    assert (await patch(body)).status_code == 409  # 部署没配判断服务
    ready = SimpleNamespace(decision_ready=True)
    monkeypatch.setattr(bots_router, "get_settings", lambda: ready)
    permission = {"status": "missing"}

    async def observe_permission(cipher: object, bot: object) -> str:
        return permission["status"]

    monkeypatch.setattr(feishu_app_routes, "observe_permission", observe_permission)
    r = await patch(body)
    assert r.status_code == 409 and "扫码补齐" in r.json()["message"]  # 飞书应用没开通权限
    permission["status"] = "pending"
    r = await patch(body)
    assert r.status_code == 409 and "管理员审核" in r.json()["message"]
    permission["status"] = "granted"
    r = await patch(body)
    assert r.status_code == 200
    assert r.json()["data"]["group_observe"] == "on" and r.json()["data"]["group_observe_ready"]
    listed = await client.get(f"/api/admin/bots/{bot['id']}/group-observe/decisions")
    assert listed.status_code == 200 and listed.json()["data"] == {"items": [], "chats": []}
    assert (await patch({"group_observe": "off"})).status_code == 200
    r = await patch({"group_role": "dispatcher", "group_observe": "on"})
    assert r.status_code == 200 and r.json()["data"]["group_role"] == "dispatcher"
    assert (await patch({"group_observe": "off", "group_observe_scope": ""})).status_code == 200
    # 不写职责说明时用员工简介。
    assert (await patch({"description": "订单数据助手"})).status_code == 200
    assert (await patch({"group_observe": "on"})).status_code == 200


async def test_unprompted_system_tokens_switch_is_off_by_default_and_audited(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, _, _ = await _setup(client, db_session)
    url = f"/api/admin/bots/{bot['id']}"
    assert bot["unprompted_system_tokens"] is False

    async def patch(value: object) -> httpx.Response:
        current = (await client.get(url)).json()["data"]
        return await client.patch(
            url,
            json={"unprompted_system_tokens": value},
            headers={"If-Match": f'"{current["version"]}"'},
        )

    assert (await patch(None)).status_code == 422
    r = await patch(True)
    assert r.status_code == 200 and r.json()["data"]["unprompted_system_tokens"] is True
    row = await db_session.get(Bot, uuid.UUID(str(bot["id"])), populate_existing=True)
    assert row is not None and row.unprompted_system_tokens is True
    diffs = [
        a.diff
        for a in (await db_session.execute(select(AuditLog))).scalars()
        if a.action == "bot.update"
    ]
    assert diffs == [{"unprompted_system_tokens": [False, True]}]


async def test_auto_switch_setting_defaults_to_on_and_is_audited(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, _, _ = await _setup(client, db_session)
    url = f"/api/admin/bots/{bot['id']}"
    assert bot["auto_switch"] == "on"

    async def patch(value: object) -> httpx.Response:
        current = (await client.get(url)).json()["data"]
        return await client.patch(
            url, json={"auto_switch": value}, headers={"If-Match": f'"{current["version"]}"'}
        )

    assert (await patch(None)).status_code == 422
    assert (await patch("sometimes")).status_code == 422
    r = await patch("seat_only")
    assert r.status_code == 200 and r.json()["data"]["auto_switch"] == "seat_only"
    row = await db_session.get(Bot, uuid.UUID(str(bot["id"])), populate_existing=True)
    assert row is not None and row.auto_switch == "seat_only"
    assert (await patch("same_model")).json()["data"]["auto_switch"] == "same_model"
    assert (await patch("off")).json()["data"]["auto_switch"] == "off"
    diffs = [
        a.diff
        for a in (await db_session.execute(select(AuditLog).order_by(AuditLog.id))).scalars()
        if a.action == "bot.update"
    ]
    assert diffs == [
        {"auto_switch": ["on", "seat_only"]},
        {"auto_switch": ["seat_only", "same_model"]},
        {"auto_switch": ["same_model", "off"]},
    ]


async def test_routes_hide_someone_elses_assistant_from_managers(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """切换、预览、启停、成员与名单：个人助理只有所有者看得到，管理员得到「机器人不存在」。"""
    from tests.integration.assistant_helpers import into_assistant
    from tests.integration.worker_helpers import seed_bot

    bot, relay, _ = await seed_bot(db_session)
    owner = await db_session.get(User, bot.created_by)
    bot.platform = "feishu"
    await into_assistant(db_session, bot, owner)
    await db_session.refresh(bot)
    base = f"/api/admin/bots/{bot.id}"
    for role in ("platform_admin", "ai_committee"):
        await login_as(client, db_session, role=role)
        headers = {"If-Match": str(bot.version)}
        for response in (
            await client.post(
                base + "/switch-relay", json={"relay_server_id": str(relay.id)}, headers=headers
            ),
            await client.post(
                base + "/workspace/switch-preview", json={"relay_server_id": str(relay.id)}
            ),
            await client.post(base + "/toggle"),
            await client.get(base + "/members"),
            await client.post(base + "/members", json={"user_id": str(owner.id)}),
            await client.delete(base + f"/members/{owner.id}"),
            await client.get(base + "/allowed-users"),
            await client.get(base + "/approvers"),
        ):
            assert response.status_code == 404, response.text
    await db_session.refresh(bot)
    assert bot.enabled is True
    await login_existing(client, db_session, owner)
    assert (await client.get(base + "/members")).status_code == 200


async def test_assistant_view_shows_effective_auto_switch_and_locks_it(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, _, creator = await _setup(client, db_session)
    url = f"/api/admin/bots/{bot['id']}"
    normal = (await client.get(url)).json()["data"]
    assert normal["auto_switch"] == "on" and normal["auto_switch_locked"] is False
    row = await db_session.get(Bot, uuid.UUID(str(bot["id"])))
    assert row is not None
    app = PlatformApp(
        platform="feishu",
        name="个人助理",
        capabilities=["assistant"],
        app_id="cli_example",
        secret_enc="x",
    )
    db_session.add(app)
    await db_session.flush()
    row.kind, row.platform, row.owner_id, row.platform_app_id = (
        "assistant",
        "feishu",
        creator.id,
        app.id,
    )
    await db_session.commit()
    view = (await client.get(url)).json()["data"]
    assert view["auto_switch"] == "seat_only" and view["auto_switch_locked"] is True
    await db_session.refresh(row)
    assert row.auto_switch == "on"


async def test_switching_in_the_request_wakes_messages_parked_for_quota(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    from tests.integration.evacuate_helpers import due, parked

    created, ids, _ = await _setup(client, db_session)
    bot = await db_session.get(Bot, uuid.UUID(str(created["id"])))
    assert bot is not None
    waiting = await parked(db_session, bot)
    # 只换模型：账号没变，不提前。
    r = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": ids["claude01"], "model": "claude-opus-5-5"},
        headers={"If-Match": f'"{created["version"]}"'},
    )
    assert r.status_code == 200, r.text
    assert not await due(db_session, waiting)

    r = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": ids["codex01"]},
        headers={"If-Match": f'"{r.json()["data"]["bot"]["version"]}"'},
    )
    assert r.status_code == 200, r.text
    assert await due(db_session, waiting)
