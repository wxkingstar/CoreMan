"""求助只归提出它的调用方：别的调用方同样开了求助权限，也看不到、动不了。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.crypto import Cipher
from coreman.core.db.models import ApiClient
from tests.api.test_escalation_guardrails import all_sent, ask, state
from tests.api.test_escalations import Signed, callback_body, setup

OWNER, OTHER = Signed("esc", "client-secret"), Signed("other", "other-secret")


async def add_other_caller(session: AsyncSession, cipher: Cipher) -> None:
    secret = cipher.encrypt("other-secret", "api_clients.secret_enc")
    session.add(ApiClient(app_key="other", name="Other", scopes=["escalations"], secret_enc=secret))
    await session.commit()


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/infra/escalations/{}", None),
        ("GET", "/api/escalation/{}/poll", None),
        ("POST", "/api/infra/escalations/{}/resolve", {"resolution": "agent"}),
        ("POST", "/api/escalation/{}/resolve", {"resolution": "agent"}),
        ("POST", "/api/infra/escalations/{}/followup", {"question": "补充一下"}),
        ("POST", "/api/escalation/{}/followup", {"question": "补充一下"}),
        ("POST", "/api/infra/escalations/{}/cancel", None),
        ("POST", "/api/escalation/{}/cancel", None),
    ],
)
async def test_another_caller_cannot_see_or_act_on_an_escalation(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    bot, _, app, cipher = await setup(client, db_session)
    await add_other_caller(db_session, cipher)
    data = await ask(client, bot.bot_key)
    await all_sent(db_session)
    # 先有人回复：这时每种操作本身都做得成，被拒只能是因为不是自己提的。
    query, raw = callback_body(app)
    replied = await client.post(f"/api/callbacks/wecom/{app.id}", params=query, content=raw)
    assert replied.status_code == 200, replied.text
    before = await state(db_session)

    client.auth = OTHER
    # 整组编号和单条编号都能用来找求助，两种都要拦。
    for identity in (data["group_id"], data["escalation_id"]):
        refused = await client.request(method, path.format(identity), json=body)
        assert refused.status_code == 404, refused.text
        assert "求助不存在或不属于此调用方" in refused.text
    assert await state(db_session) == before

    client.auth = OWNER
    done = await client.request(method, path.format(data["group_id"]), json=body)
    assert done.status_code == 200, done.text
    assert await state(db_session) != before


@pytest.mark.parametrize("path", ["/api/infra/escalations", "/api/escalation/create"])
async def test_callers_reusing_the_same_request_id_get_their_own_escalation(
    client: httpx.AsyncClient, db_session: AsyncSession, path: str
) -> None:
    bot, _, _, cipher = await setup(client, db_session)
    await add_other_caller(db_session, cipher)
    # 重试编号由各调用方自己取，碰巧相同、内容也相同时不能拿到别人那条。
    mine = await ask(client, bot.bot_key, request_id="retry-1")
    body = {
        "bot_key": bot.bot_key,
        "to_user_id": "recipient",
        "question": mine["question"],
        "request_id": "retry-1",
    }

    client.auth = OTHER
    created = await client.post(path, json=body)
    assert created.status_code == 200, created.text
    theirs = created.json()["data"]
    assert theirs["escalation_id"] != mine["escalation_id"]
    assert theirs["group_id"] != mine["group_id"]
    seen = await client.get(f"/api/infra/escalations/{theirs['group_id']}")
    assert seen.status_code == 200, seen.text

    client.auth = OWNER
    refused = await client.get(f"/api/infra/escalations/{theirs['group_id']}")
    assert refused.status_code == 404, refused.text
    again = await client.post(path, json=body)
    assert again.json()["data"]["escalation_id"] == mine["escalation_id"]
