"""飞书、统一登录的回调把关：state 过期、别家企业的账号、归并冲突都不建会话；登录成功记审计。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AdminSession, AuditLog, AuthNonce, User, UserIdentity
from coreman.core.platforms.feishu import FeishuClient
from tests.api import test_auth_feishu as feishu
from tests.api import test_auth_oidc as idp
from tests.api.test_auth_oidc import configured  # noqa: F401  夹具


async def _age_state(db_session: AsyncSession, kind: str, minutes: int) -> None:
    """把刚领的 state 往前拨：时间用数据库里的列控制，不等真实时间。"""
    done = await db_session.execute(
        update(AuthNonce)
        .where(AuthNonce.kind == kind)
        .values(created_at=datetime.now(UTC) - timedelta(minutes=minutes))
    )
    assert done.rowcount == 1  # type: ignore[attr-defined]
    await db_session.commit()


async def _logged_in(db_session: AsyncSession) -> list[Any]:
    return list(await db_session.scalars(select(AdminSession.user_id)))


def _identity(monkeypatch: pytest.MonkeyPatch, info: dict[str, str]) -> list[str]:
    """飞书换身份接口的替身，返回收到的 code。"""
    codes: list[str] = []

    async def user_info(self: FeishuClient, code: str) -> dict[str, str]:
        codes.append(code)
        return info

    monkeypatch.setattr(FeishuClient, "user_info_by_code", user_info)
    return codes


async def _feishu_callback(client: httpx.AsyncClient, state: str) -> str:
    response = await client.get("/api/auth/feishu/callback", params={"code": "c1", "state": state})
    assert response.status_code == 302
    return response.headers["location"]


@pytest.mark.parametrize(("minutes", "accepted"), [(9, True), (11, False)])
async def test_feishu_state_lives_ten_minutes(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    minutes: int,
    accepted: bool,
) -> None:
    _, user = await feishu.seed(db_session)
    codes = _identity(monkeypatch, {"user_id": "employee1"})
    state = await feishu.start(client)
    await _age_state(db_session, "feishu_state", minutes)
    location = await _feishu_callback(client, state)
    assert location == ("/bots" if accepted else "/login?error=invalid_state")
    assert codes == (["c1"] if accepted else [])
    assert await _logged_in(db_session) == ([user.id] if accepted else [])


@pytest.mark.parametrize(("minutes", "accepted"), [(9, True), (11, False)])
@pytest.mark.usefixtures("configured")
async def test_oidc_state_lives_ten_minutes(
    client: httpx.AsyncClient, db_session: AsyncSession, minutes: int, accepted: bool
) -> None:
    user = await idp.member(db_session)
    with respx.mock(assert_all_called=False) as router:
        provider = idp.FakeIdP(router)
        params = await idp.start(client)
        provider.token = {"id_token": idp.id_token(params["nonce"])}
        await _age_state(db_session, "oidc_state", minutes)
        response = await client.get(
            "/api/auth/oidc/callback", params={"code": "c1", "state": params["state"]}
        )
    assert response.headers["location"] == ("/bots" if accepted else "/login?error=invalid_state")
    assert len(provider.requests) == (1 if accepted else 0)
    assert await _logged_in(db_session) == ([user.id] if accepted else [])


@pytest.mark.usefixtures("configured")
async def test_oidc_login_is_audited(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    user = await idp.member(db_session)
    with respx.mock(assert_all_called=False) as router:
        provider = idp.FakeIdP(router)
        params = await idp.start(client)
        provider.token = {"id_token": idp.id_token(params["nonce"])}
        await client.get("/api/auth/oidc/callback", params={"code": "c1", "state": params["state"]})
    (audit,) = await db_session.scalars(select(AuditLog))
    assert (audit.action, audit.actor_id, audit.actor_login) == (
        "auth.oidc_login",
        user.id,
        "zhangsan",
    )
    assert (audit.target_type, audit.target_id) == ("user", str(user.id))
    assert str(audit.ip) == "127.0.0.1"


@pytest.mark.parametrize(
    ("corp_id", "tenant", "location"),
    [
        ("tenant-a", {"tenant_key": "tenant-a"}, "/bots"),
        ("tenant-a", {"tenant_key": "tenant-b"}, "/login?error=not_member"),
        ("tenant-a", {}, "/login?error=not_member"),
        # 企业标识是选填的：没填的部署照常登录，飞书每次都会带上 tenant_key。
        (None, {"tenant_key": "tenant-a"}, "/bots"),
    ],
    ids=["own company", "another company", "not told", "not configured"],
)
async def test_feishu_account_of_another_company_cannot_log_in(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    corp_id: str | None,
    tenant: dict[str, str],
    location: str,
) -> None:
    """成员 ID 只在各自企业内唯一：别家企业里同 ID 的人不能登录成本企业这位成员。"""
    app, user = await feishu.seed(db_session)
    app.corp_id = corp_id
    await db_session.commit()
    _identity(monkeypatch, {"user_id": "employee1", **tenant})
    assert await _feishu_callback(client, await feishu.start(client)) == location
    assert await _logged_in(db_session) == ([user.id] if location == "/bots" else [])


async def test_feishu_member_matching_two_accounts_is_not_logged_in(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """扫码的人还没同步进来，目录里他的邮箱和手机号又分别对上两位已有成员：不猜是谁。"""
    app, _ = await feishu.seed(db_session)
    app.capabilities = ["login", "contact_sync"]
    db_session.add_all(
        [
            User(login_name="by-email", display_name="甲", email="newbie@example.com"),
            User(login_name="by-mobile", display_name="乙", mobile="13100000000"),
        ]
    )
    await db_session.commit()
    row = feishu.directory_row(mobile="13100000000")
    response, _, logs = await feishu.scan_as(
        client, monkeypatch, "newbie", lambda path: {"data": {"user": row}}
    )
    assert response.status_code == 302
    assert response.headers["location"] == "/login?error=user_not_found"
    assert await _logged_in(db_session) == []
    # 没有新建账号，也没有把飞书身份挂到其中任何一位上。
    names = await db_session.scalars(select(User.login_name).order_by(User.login_name))
    assert list(names) == ["by-email", "by-mobile", "employee1"]
    linked = await db_session.scalars(select(UserIdentity.platform_user_id))
    assert list(linked) == ["employee1"]
    # 管理员排查「为什么登不进来」靠这一行日志。
    (aborted,) = [e for e in logs if e["event"] == "feishu_login_sync_aborted"]
    assert aborted["user_id"] == "newbie" and "不同账号" in aborted["reason"]
