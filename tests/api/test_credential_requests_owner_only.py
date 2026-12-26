"""凭证表单与确认卡始终只有本人能打开、能操作：处理完了、只用一次的也一样，管理员也不例外。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import CredentialRequest, User
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_existing
from tests.integration.credential_helpers import FIELDS, VALUES, owner

# 三种请求：保存类表单、只用一次的表单、浏览器取到密钥后的确认卡。
KINDS: dict[str, dict[str, Any]] = {
    "saved": {"save": True},
    "one_time": {"save": False},
    "browser": {"save": False, "deliver": {"source": {"browser_secret": "bsec_demo"}}},
}


@pytest.mark.parametrize("status", ["open", "submitted", "cancelled"])
@pytest.mark.parametrize("kind", KINDS)
async def test_only_the_owner_reaches_a_request_whatever_its_state(
    client: httpx.AsyncClient, db_session: AsyncSession, kind: str, status: str
) -> None:
    bot, user, task, _ = await owner(db_session)
    admin = User(
        login_name="another_admin", display_name="管理员", role="platform_admin", source="sync"
    )
    row = CredentialRequest(
        bot_id=bot.id,
        user_id=user.id,
        origin_kind="chat",
        origin_task_id=task.id,
        origin_chat_id="oc_private",
        origin_chat_type="single",
        fields=FIELDS,
        purpose="查询订单",
        status=status,
        expires_at=utcnow() + timedelta(hours=1),
        **KINDS[kind],
    )
    db_session.add_all([admin, row])
    await db_session.commit()
    url = f"/api/me/credential-requests/{row.id}"

    await login_existing(client, db_session, admin)
    actions: dict[str, Any] = (
        {"confirm": {"nonce": "synthetic"}, "cancel": None}
        if kind == "browser"
        else {"submit": {"values": VALUES}}
    )
    # 被拒的那句话也要对：不能先告诉别人这张表单处理到哪一步了。
    got = await client.get(url)
    assert got.status_code == 403 and "查询订单" not in got.text
    for action, body in actions.items():
        refused = await client.post(f"{url}/{action}", json=body)
        assert refused.status_code == 403 and "本人" in refused.text, (action, refused.text)
    await db_session.refresh(row)
    assert (row.status, row.submitted_at, row.handoff_enc) == (status, None, None)

    # 同一张换本人就打得开。
    await login_existing(client, db_session, user)
    mine = await client.get(url)
    assert mine.status_code == 200 and mine.json()["data"]["status"] == status
