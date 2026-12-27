"""挑托管会话时的搜索词：去掉首尾空格，去完是空的就列最近活跃的会话，超过 64 字拒绝。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.feishu_personal import service as personal
from tests.api.conftest import login_existing
from tests.api.my_assistant_helpers import URL
from tests.integration import watch_helpers

pytestmark = pytest.mark.usefixtures("assistant_master")
CHATS = f"{URL}/settings/chats"


async def test_the_search_text_is_trimmed_and_limited(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = watch_helpers.install(monkeypatch)
    api.chats = [{"chat_id": "oc_team", "name": "报价群", "chat_mode": "group"}]
    searched: list[str] = []

    async def http(method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        if url == f"{personal.BASE}/im/v1/chats/search":
            searched.append(kwargs["params"]["query"])
            return {"code": 0, "data": {"items": []}}
        return await api.http(method, url, **kwargs)

    monkeypatch.setattr(personal, "_http", http)
    who = await watch_helpers.assistant(db_session)
    await login_existing(client, db_session, who.owner)
    recent = await client.get(CHATS, params={"query": "   "})
    assert [item["chat_id"] for item in recent.json()["data"]["items"]] == ["oc_team"]
    assert searched == []
    assert (await client.get(CHATS, params={"query": "  报价 "})).status_code == 200
    assert (await client.get(CHATS, params={"query": "报" * 64})).status_code == 200
    assert searched == ["报价", "报" * 64]
    assert (await client.get(CHATS, params={"query": "报" * 65})).status_code == 422
    assert (await client.get(CHATS)).status_code == 200
