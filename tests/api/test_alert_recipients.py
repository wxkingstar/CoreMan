"""告警收件人：谁能改、哪些人和应用选不进来、告警还在响时换人后新收件人收得到。"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import OutboxItem, PlatformApp, Setting, User, UserIdentity
from coreman.core.observability.alerts import observe
from tests.api.conftest import login_as

URL = "/api/admin/alert-settings"


async def add_app(session: AsyncSession) -> PlatformApp:
    app = PlatformApp(
        platform="wecom",
        name="notify",
        capabilities=["notify"],
        corp_id="ww_test",
        app_id="1",
        secret_enc="unused",
    )
    session.add(app)
    await session.flush()
    return app


async def add_recipient(session: AsyncSession, name: str) -> User:
    """一个合格的收件人：同步来的、在职的管理员，绑了应用所在的平台。"""
    user = User(login_name=name, display_name=name, role="platform_admin", source="sync")
    session.add(user)
    await session.flush()
    session.add(UserIdentity(user_id=user.id, platform="wecom", platform_user_id=name))
    await session.flush()
    return user


def channel(app: PlatformApp, user: User) -> dict[str, str]:
    return {"platform_app_id": str(app.id), "user_id": str(user.id)}


async def save(
    client: httpx.AsyncClient, version: int, *channels: dict[str, str]
) -> httpx.Response:
    return await client.put(
        URL, json={"channels": list(channels)}, headers={"If-Match": f'"{version}"'}
    )


@pytest.mark.parametrize("role", ["member", "team_lead"])
async def test_only_managers_read_or_change_recipients(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    app = await add_app(db_session)
    recipient = await add_recipient(db_session, "on-call")
    await login_as(client, db_session, role="ai_committee")
    assert (await save(client, 0, channel(app, recipient))).status_code == 200

    await login_as(client, db_session, role=role)
    assert (await client.get(URL)).status_code == 403
    assert (await save(client, 1)).status_code == 403

    # 名单原样还在：没有被清空，版本也没动。
    await login_as(client, db_session, role="platform_admin")
    kept = (await client.get(URL)).json()["data"]
    assert kept == {"version": 1, "channels": [channel(app, recipient)]}


async def test_new_recipient_hears_about_an_alert_that_is_still_firing(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    app = await add_app(db_session)
    first = await add_recipient(db_session, "first")
    second = await add_recipient(db_session, "second")
    await login_as(client, db_session, role="platform_admin")
    moment = datetime(2026, 3, 10, 8, 0, tzinfo=UTC)

    async def still_failing(minutes: int) -> list[tuple[str, int]]:
        """故障一直没恢复，调度进程又评估了一次；返回至今发出的（收件人，第几代）。"""
        db_session.expire_all()
        await observe(
            db_session, "outbox", True, "alert_outbox", moment + timedelta(minutes=minutes)
        )
        await db_session.commit()
        items = await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id))
        return [(i.target["user_id"], i.target["alert_generation"]) for i in items]

    first_id, second_id = str(first.id), str(second.id)
    to_first, to_second = channel(app, first), channel(app, second)
    assert (await save(client, 0, to_first)).status_code == 200
    assert await still_failing(0) == [(first_id, 1)]
    assert await still_failing(1) == [(first_id, 1)]

    assert (await save(client, 1, to_second)).status_code == 200
    assert await still_failing(2) == [(first_id, 1), (second_id, 2)]

    # 原样再存一次不算换人，正在响的告警不重发。
    assert (await save(client, 2, to_second)).status_code == 200
    assert await still_failing(3) == [(first_id, 1), (second_id, 2)]


def _set(target: str, **values: Any) -> Callable[[PlatformApp, User], None]:
    def change(app: PlatformApp, user: User) -> None:
        for key, value in values.items():
            setattr(app if target == "app" else user, key, value)

    return change


APP_MESSAGE = "请选择启用的通知应用"
USER_MESSAGE = "告警接收人须为已同步且启用的管理员或 AI 委员会成员"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        pytest.param(_set("app", enabled=False), APP_MESSAGE, id="app-disabled"),
        pytest.param(_set("app", capabilities=["login"]), APP_MESSAGE, id="app-cannot-notify"),
        pytest.param(_set("user", status="disabled"), USER_MESSAGE, id="user-left"),
        pytest.param(_set("user", source="bootstrap"), USER_MESSAGE, id="bootstrap-account"),
        pytest.param(_set("user", role="member"), USER_MESSAGE, id="ordinary-member"),
        pytest.param(_set("user", role="team_lead"), USER_MESSAGE, id="team-lead"),
    ],
)
async def test_recipients_who_would_never_be_notified_are_refused(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    change: Callable[[PlatformApp, User], None],
    message: str,
) -> None:
    app = await add_app(db_session)
    recipient = await add_recipient(db_session, "on-call")
    change(app, recipient)
    await login_as(client, db_session, role="platform_admin")

    refused = await save(client, 0, channel(app, recipient))
    assert refused.status_code == 422 and refused.json()["message"] == message
    assert await db_session.get(Setting, "alert_channels") is None


async def test_duplicate_or_unknown_recipients_are_refused(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    app = await add_app(db_session)
    recipient = await add_recipient(db_session, "on-call")
    await login_as(client, db_session, role="platform_admin")
    good = channel(app, recipient)

    twice = await save(client, 0, good, good)
    assert twice.status_code == 422 and twice.json()["message"] == "告警接收渠道不能重复"
    no_app = await save(client, 0, good | {"platform_app_id": str(uuid.uuid4())})
    assert no_app.status_code == 422 and no_app.json()["message"] == APP_MESSAGE
    no_user = await save(client, 0, good | {"user_id": str(uuid.uuid4())})
    assert no_user.status_code == 422 and no_user.json()["message"] == USER_MESSAGE

    assert await db_session.get(Setting, "alert_channels") is None
    # 换成合格的一份就能存：上面被拒不是因为版本号或登录。
    assert (await save(client, 0, good)).status_code == 200


async def test_every_recipient_in_the_list_is_checked(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    app = await add_app(db_session)
    admin = await add_recipient(db_session, "on-call")
    committee = await add_recipient(db_session, "committee")
    committee.role = "ai_committee"
    left = await add_recipient(db_session, "left")
    left.status = "disabled"
    await login_as(client, db_session, role="platform_admin")

    # 第一个合格不代表后面的也合格。
    refused = await save(client, 0, channel(app, admin), channel(app, left))
    assert refused.status_code == 422 and refused.json()["message"] == USER_MESSAGE
    assert await db_session.get(Setting, "alert_channels") is None

    both = [channel(app, admin), channel(app, committee)]
    assert (await save(client, 0, *both)).status_code == 200
    assert (await client.get(URL)).json()["data"] == {"version": 1, "channels": both}
