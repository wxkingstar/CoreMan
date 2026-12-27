"""同一个请求同时到两次（连点提交、客户端等不及自动重试）：只生效一次，另一次说明已经处理过。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import AuditLog, CredentialRequest, Task, User, WorkTask
from coreman.core.personal_credentials import service, store
from tests.api import test_browser_secret_deliver as browser
from tests.api import test_systems_catalog_member as member
from tests.api.conftest import login_existing
from tests.api.test_browser_secret_deliver import bridge, business, fake
from tests.api.test_personal_credentials_api import _requested
from tests.api.test_systems_catalog_member import fake as member_system
from tests.api.test_systems_catalog_member import fresh_caches
from tests.integration.credential_helpers import VALUES, login_app
from tests.integration.lockstep import at_once

# 沿用这几个文件的夹具。
__all__ = ["bridge", "business", "fake", "fresh_caches", "member_system"]


def form(request_id: Any) -> Select[Any]:
    return select(CredentialRequest.id).where(CredentialRequest.id == request_id)


async def audits(db_session: AsyncSession) -> list[str]:
    rows = await db_session.scalars(
        select(AuditLog.action).where(AuditLog.action.like("personal_credential.%"))
    )
    return list(rows)


async def test_a_credential_form_submitted_twice_at_once_keeps_the_first(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    await login_app(db_session, "wecom")
    bot, user, _, rid = await _requested(client, app, db_session, platform="wecom")
    await login_existing(client, db_session, user)
    url = f"/api/me/credential-requests/{rid}/submit"
    filled = [VALUES, {"DEMO_USERNAME": "bob", "DEMO_PIN": "pin-000111"}]

    replies = await at_once(
        db_engine, form(rid), *(client.post(url, json={"values": v}) for v in filled)
    )

    assert [r.status_code for r in replies] == [200, 409]
    assert "已经提交过了" in replies[1].json()["message"]
    assert await audits(db_session) == ["personal_credential.saved"]
    # 留下的是先提交成功的那份，不会被晚到的悄悄盖掉。
    found = await store.injected(db_session, app.state.cipher, bot_id=bot.id, user_id=user.id)
    await db_session.commit()
    assert found.env == filled[0]


@pytest.mark.usefixtures("business", "bridge")
@pytest.mark.parametrize(
    ("presses", "late_code"),
    [
        (("confirm", "confirm"), 409),
        (("confirm", "cancel"), 409),
        # 取消之后才到的确认：卡片已经失效。
        (("cancel", "confirm"), 410),
    ],
    ids=["confirm-confirm", "confirm-cancel", "cancel-confirm"],
)
async def test_a_browser_secret_is_answered_once_when_pressed_twice_at_once(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    presses: tuple[str, str],
    late_code: int,
) -> None:
    _, user, _, row, _ = await browser.open_card(client, app, db_session, platform="wecom")
    nonce = browser.link_nonce((await browser.session_form(db_session)).payload["markdown"])
    await login_existing(client, db_session, user)
    url = f"/api/me/credential-requests/{row.id}"

    replies = await at_once(
        db_engine,
        form(row.id),
        *(
            client.post(f"{url}/{press}", json={"nonce": nonce} if press == "confirm" else None)
            for press in presses
        ),
    )

    assert [r.status_code for r in replies] == [200, late_code]
    confirmed = presses[0] == "confirm"
    decision = "confirmed" if confirmed else "declined"
    assert await audits(db_session) == [f"personal_credential.{decision}"]
    # 投递和作废只会排上一样：不会一边提交一边把密钥作废。
    queued = await db_session.scalars(select(Task).where(Task.kind == service.DELIVER_KIND))
    assert [bool(t.payload.get("discard")) for t in queued] == [not confirmed]


@pytest.mark.usefixtures("fresh_caches", "member_system")
async def test_a_task_handed_over_twice_at_once_is_one_task(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, user, _, access = await member.setup(db_session)
    args = {
        "title": "修好价格筛选",
        "brief": "目标：修好筛选",
        "assignee": bot.bot_key,
        "code_state": "none",
    }
    async with member.agent(app, access) as mine:
        made = await at_once(
            db_engine,
            select(User.id).where(User.id == user.id),
            *(member.call(mine, "task_create", args) for _ in range(2)),
        )

    # 两次都拿到同一件，客户端照着哪个回复往下做都对。
    row = (await db_session.scalars(select(WorkTask))).one()
    assert [m["code"] for m in made] == [row.code, row.code], made
    assert sorted(m.get("existing", False) for m in made) == [False, True]
    runs = await db_session.scalars(select(Task).where(Task.session_key == f"work:{row.code}"))
    assert len(runs.all()) == 1
