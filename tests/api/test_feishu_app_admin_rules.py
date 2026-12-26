"""飞书应用管理接口的规则：谁能用、用谁的凭证去连飞书、哪些输入不送出去、改了什么要留记录。"""

from __future__ import annotations

import base64
import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.crypto import Cipher
from coreman.core.db.models import AuditLog, Bot, Department, PlatformApp, Team, User
from coreman.core.feishu_apps import management, manifest
from tests.api.conftest import MASTER_KEY, login_as, login_existing
from tests.api.test_feishu_app_management import Feishu, _setup

CIPHER = Cipher(base64.b64decode(MASTER_KEY))
PNG = b"\x89PNG\r\n\x1a\n"
ICON = "https://img.example.com/new.png"


def _allow_everything(feishu: Feishu) -> None:
    """让每个管理接口在飞书侧都能成功：可用范围权限已开通，新建指令、上传图标有正常返回。"""
    app: dict[str, Any] = feishu.routes[("GET", management.V6_APP)][1]["data"]["app"]  # type: ignore[index]
    app["scopes"] += [
        {"scope": scope, "token_types": ["tenant"]} for scope in manifest.VISIBILITY_SCOPES
    ]
    feishu.routes[("GET", management.VISIBILITY_GET)] = (
        200,
        {"code": 0, "data": {"is_visible_to_all": 0, "users": [], "has_more_users": 0}},
    )
    feishu.routes[("POST", management.SLASH)] = (200, {"code": 0, "data": {"command_id": "9"}})
    feishu.routes[("POST", management.AVATAR_UPLOAD)] = (200, {"code": 0, "data": {"url": ICON}})


async def _audits(db_session: AsyncSession, bot: Bot) -> list[AuditLog]:
    rows = await db_session.scalars(
        select(AuditLog).where(AuditLog.target_id == str(bot.id)).order_by(AuditLog.id)
    )
    return list(rows)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        pytest.param("GET", "observe-permission", {}, id="observe-permission"),
        pytest.param(
            "PATCH", "base", {"json": {"name": "新名字", "description": "新说明"}}, id="base"
        ),
        pytest.param(
            "POST", "avatar", {"files": {"avatar": ("a.png", PNG, "image/png")}}, id="avatar"
        ),
        pytest.param("PATCH", "bot", {"json": {"get_started_desc": "直接提问"}}, id="menu"),
        pytest.param("GET", "visibility", {}, id="visibility-read"),
        pytest.param(
            "PATCH", "visibility", {"json": {"visible_to_all": True}}, id="visibility-change"
        ),
        pytest.param("POST", "scopes/apply", {}, id="scopes-apply"),
        pytest.param("POST", "slash-commands/defaults", {}, id="command-defaults"),
        pytest.param(
            "POST",
            "slash-commands",
            {"json": {"command": "report", "description": "生成日报"}},
            id="command-create",
        ),
        pytest.param(
            "PATCH", "slash-commands/9", {"json": {"description": "新说明"}}, id="command-update"
        ),
        pytest.param("DELETE", "slash-commands/9", {}, id="command-delete"),
    ],
)
async def test_every_endpoint_is_for_bot_admins_only(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: dict[str, Any],
) -> None:
    feishu, owner, bot = await _setup(client, db_session, monkeypatch)
    _allow_everything(feishu)
    url = f"/api/admin/bots/{bot.id}/feishu-app/{path}"

    # 同团队的普通成员看得到这个 AI 员工，但不能动它的飞书应用：飞书一次都不能连。
    await login_as(client, db_session, role="member", team_id=owner.team_id, login_name="peer")
    r = await client.request(method, url, **body)
    assert r.status_code == 403, r.text
    assert feishu.used == [] and feishu.calls == []
    assert await _audits(db_session, bot) == []

    # 同一个请求换成机器人管理员就能成功，说明上面拒绝的是人，不是请求内容。
    await login_existing(client, db_session, owner)
    r = await client.request(method, url, **body)
    assert r.status_code in (200, 201), r.text
    assert feishu.calls != []


async def test_avatar_rejects_empty_and_oversized_files_before_calling_feishu(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu, _, bot = await _setup(client, db_session, monkeypatch)
    _allow_everything(feishu)
    path = f"/api/admin/bots/{bot.id}/feishu-app/avatar"
    limit = 2 * 1024 * 1024
    for content in (b"", PNG.ljust(limit + 1, b"\0")):
        r = await client.post(path, files={"avatar": ("a.png", content, "image/png")})
        assert r.status_code == 422, r.text
        assert "2 MB" in r.json()["message"]
    assert feishu.calls == []

    # 正好 2 MB 还能用，而且整张图都送到飞书。
    r = await client.post(path, files={"avatar": ("a.png", PNG.ljust(limit, b"\0"), "image/png")})
    assert r.status_code == 200, r.text
    (upload,) = [c for c in feishu.calls if c.url.path == management.AVATAR_UPLOAD]
    assert len(upload.content) > limit


async def test_visibility_refuses_departments_outside_the_feishu_directory(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu, _, bot = await _setup(client, db_session, monkeypatch)
    _allow_everything(feishu)
    sales = Department(platform="feishu", platform_dept_id="D100", name="销售部", path="/D100")
    wecom = Department(platform="wecom", platform_dept_id="7", name="销售部", path="/7")
    db_session.add_all([sales, wecom])
    await db_session.commit()
    path = f"/api/admin/bots/{bot.id}/feishu-app/visibility"

    # 混进一个别的平台的部门，或一个已经被同步删掉的部门：整次拒绝，不能悄悄少改一个。
    for stray in (wecom.id, uuid.uuid4()):
        for field in ("add_department_ids", "remove_department_ids"):
            r = await client.patch(path, json={field: [str(sales.id), str(stray)]})
            assert r.status_code == 422, r.text
            assert "不是飞书通讯录部门" in r.json()["message"]
    assert [c for c in feishu.calls if c.method == "PATCH"] == []
    assert await _audits(db_session, bot) == []

    # 同一个部门选了两次不算混进了别的，照常只加一次。
    r = await client.patch(path, json={"add_department_ids": [str(sales.id), str(sales.id)]})
    assert r.status_code == 200, r.text
    (sent,) = [c for c in feishu.calls if c.method == "PATCH"]
    assert json.loads(sent.content) == {"add_visible_list": {"department_ids": ["D100"]}}


async def test_profile_icon_and_menu_changes_are_audited(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu, owner, bot = await _setup(client, db_session, monkeypatch)
    _allow_everything(feishu)
    base = f"/api/admin/bots/{bot.id}/feishu-app"
    menus = [
        {"menu_id": "a", "name": "文档", "kind": "link", "pc_url": "https://docs.example.com"},
        {"menu_id": "b", "name": "日报", "kind": "event", "event_key": "report"},
    ]
    for r in (
        await client.patch(f"{base}/base", json={"name": "新名字", "description": "新说明"}),
        await client.post(f"{base}/avatar", files={"avatar": ("a.png", PNG, "image/png")}),
        await client.patch(f"{base}/bot", json={"menu_enabled": True, "menus": menus}),
    ):
        assert r.status_code == 200, r.text

    rows = {row.action: row for row in await _audits(db_session, bot)}
    assert {action: row.diff for action, row in rows.items()} == {
        "bot.feishu_app_base": {"name": [None, "新名字"]},
        "bot.feishu_app_avatar": {"avatar_url": [None, ICON]},
        "bot.feishu_app_bot": {"menu_enabled": [None, True], "menus": [None, 2]},
    }
    assert {(row.actor_id, row.actor_login, row.target_type) for row in rows.values()} == {
        (owner.id, "owner", "bot")
    }
    assert {str(row.ip).split("/")[0] for row in rows.values()} == {"127.0.0.1"}


# ---- 不替换客户端工厂，只在网络这一层假装飞书 -------------------------------------


class FeishuNetwork:
    """记下每次换取应用令牌时报的凭证，其余接口一律正常返回。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.logins: list[dict[str, str]] = []
        self.requests: list[httpx.Request] = []
        self.replies: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
        mock = httpx.MockTransport(self._reply)

        async def handle(_: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
            return await mock.handle_async_request(request)

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)

    def _reply(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "open.feishu.cn"
        self.requests.append(request)
        if request.url.path.endswith("/tenant_access_token/internal"):
            sent = json.loads(request.content)
            self.logins.append(sent)
            token = f"token-of-{sent['app_id']}"
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": token, "expire": 7200}
            )
        bearer = request.headers["Authorization"].removeprefix("Bearer token-of-")
        status, body = self.replies.get((bearer, request.url.path), (200, {"code": 0, "data": {}}))
        return httpx.Response(status, json=body)


async def _owned_bot(
    client: httpx.AsyncClient, db_session: AsyncSession, credentials: dict[str, str]
) -> tuple[User, Bot]:
    team = Team(slug=f"t{uuid.uuid4().hex[:6]}", name_zh="团队")
    db_session.add(team)
    await db_session.commit()
    owner = await login_as(client, db_session, role="member", team_id=team.id)
    bot = Bot(
        bot_key=f"fs{uuid.uuid4().hex[:6]}",
        platform="feishu",
        name="销售助手",
        created_by=owner.id,
        team_id=team.id,
        model="m",
        working_dir="/w",
        credentials_enc=encrypt_json(CIPHER, credentials, CREDENTIALS_AAD),
    )
    db_session.add(bot)
    await db_session.commit()
    return owner, bot


async def test_the_bots_own_credentials_are_used_to_reach_feishu(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    network = FeishuNetwork(monkeypatch)
    _, bot = await _owned_bot(client, db_session, {"app_id": "cli_own", "app_secret": "own-secret"})
    r = await client.get(f"/api/admin/bots/{bot.id}/feishu-app/observe-permission")
    assert r.status_code == 200 and r.json()["data"] == {"status": "missing"}, r.text
    assert network.logins == [{"app_id": "cli_own", "app_secret": "own-secret"}]


async def test_visibility_signs_in_as_the_login_app_then_as_the_bot(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    network = FeishuNetwork(monkeypatch)
    _, bot = await _owned_bot(client, db_session, {"app_id": "cli_own", "app_secret": "own-secret"})
    db_session.add(
        PlatformApp(
            platform="feishu",
            name="飞书登录",
            capabilities=["login"],
            app_id="cli_login",
            secret_enc=CIPHER.encrypt("login-secret", "platform_apps.secret_enc"),
        )
    )
    await db_session.commit()
    path = f"/api/admin/bots/{bot.id}/feishu-app/visibility"

    # 登录应用有权限：用它自己的凭证去读这个机器人的名单。
    network.replies[("cli_login", management.VISIBILITY_GET)] = (
        200,
        {"code": 0, "data": {"is_visible_to_all": 1, "has_more_users": 0}},
    )
    r = await client.get(path)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["via"] == "platform" and r.json()["data"]["visible_to_all"] is True
    assert network.logins == [{"app_id": "cli_login", "app_secret": "login-secret"}]
    assert network.requests[-1].url.params["app_id"] == "cli_own"

    # 登录应用没权限：换成机器人自己的凭证再查。
    network.logins.clear()
    network.replies[("cli_login", management.VISIBILITY_GET)] = (
        400,
        {"code": 99991672, "msg": "app scope missing"},
    )
    r = await client.get(path)
    assert r.status_code == 200 and r.json()["data"]["permission"] == "missing", r.text
    assert network.logins == [
        {"app_id": "cli_login", "app_secret": "login-secret"},
        {"app_id": "cli_own", "app_secret": "own-secret"},
    ]


@pytest.mark.parametrize(
    "credentials",
    [
        pytest.param({}, id="nothing"),
        pytest.param({"app_id": "cli_own"}, id="no-secret"),
        pytest.param({"app_id": "cli_own", "app_secret": ""}, id="empty-secret"),
        pytest.param({"app_id": "", "app_secret": "own-secret"}, id="empty-app-id"),
    ],
)
async def test_incomplete_credentials_are_explained_without_calling_feishu(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    credentials: dict[str, str],
) -> None:
    network = FeishuNetwork(monkeypatch)
    _, bot = await _owned_bot(client, db_session, credentials)
    r = await client.get(f"/api/admin/bots/{bot.id}/feishu-app/observe-permission")
    assert r.status_code == 422 and "没有关联飞书应用" in r.json()["message"], r.text
    assert network.requests == []
