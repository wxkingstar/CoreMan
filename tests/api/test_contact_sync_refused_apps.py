"""拿不能做通讯录同步的平台应用点「同步」：拒绝，且什么都不留下。

登录、通知用的应用往往只授权了少数人，用它同步会把授权范围外的人当成离职。
"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.contacts import runner
from coreman.core.contacts.types import Directory, DirectoryUser
from coreman.core.db.models import AuditLog, ContactSyncRun
from tests.api.test_platform_apps import BODY


@pytest.mark.parametrize(
    "changes",
    [{"enabled": False}, {"capabilities": ["login", "notify"]}],
    ids=["disabled", "without-contact-sync"],
)
async def test_sync_is_refused_for_apps_that_cannot_sync(
    admin_client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, object],
) -> None:
    async def small_scope(client: object) -> Directory:
        person = DirectoryUser("a", "A", [], None, None, None, None, None, True, {})
        return Directory("wecom", [], [person])

    monkeypatch.setattr(runner, "fetch_wecom_directory", small_scope)
    created = await admin_client.post("/api/admin/platform-apps", json={**BODY, **changes})
    app_id = created.json()["data"]["id"]

    refused = await admin_client.post(f"/api/admin/platform-apps/{app_id}/sync")
    assert refused.status_code == 400
    assert refused.json()["message"] == "该应用未启用或不具备通讯录同步能力"
    assert await db_session.scalar(select(func.count()).select_from(ContactSyncRun)) == 0
    audits = select(func.count()).where(AuditLog.action == "platform_app.sync")
    assert await db_session.scalar(audits) == 0
