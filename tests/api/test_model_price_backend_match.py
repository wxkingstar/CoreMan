"""录价格时模型要和后端对得上：漏了路由前缀的价格谁也匹配不到，当场拒绝。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import ModelPrice
from coreman.core.pricing import estimate
from tests.api.conftest import login_as


def _price(provider: str, model: str) -> dict[str, Any]:
    return {
        "provider": provider,
        "model": model,
        "effective_from": "2026-01-01",
        "input_usd": "2",
        "output_usd": "10",
        "cache_read_usd": "0.2",
        "cache_write_usd": "2.5",
    }


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("codex", "gpt-example"),
        ("codex", "vllm/example"),
        ("opencode", "example"),
        ("claude", "codex/gpt-example"),
    ],
)
async def test_price_for_a_model_of_another_backend_is_refused(
    client: httpx.AsyncClient, db_session: AsyncSession, provider: str, model: str
) -> None:
    await login_as(client, db_session, role="ai_committee")
    refused = await client.put(
        "/api/admin/model-prices", json=_price(provider, model), headers={"If-Match": "0"}
    )
    assert refused.status_code == 422, refused.text
    assert "模型与后端不一致" in refused.text
    assert await db_session.scalar(select(ModelPrice.model)) is None


async def test_price_with_the_route_prefix_is_saved_and_used(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="ai_committee")
    saved = await client.put(
        "/api/admin/model-prices",
        json=_price("codex", "codex/gpt-example"),
        headers={"If-Match": "0"},
    )
    assert saved.status_code == 200, saved.text
    assert await estimate(
        db_session,
        model="codex/gpt-example",
        at=datetime(2026, 9, 2, tzinfo=UTC),
        input_tokens=1_000_000,
        output_tokens=0,
        cache_read_tokens=0,
        cache_creation_tokens=0,
    ) == Decimal("2.000000")
