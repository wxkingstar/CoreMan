"""用量排行与合计：四类 Token 都算进去，按合计倒序；成本按记录相加。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from coreman.core.db.models import ChatLog
from tests.api.conftest import login_as


async def test_rankings_add_up_all_four_kinds_of_tokens(client, db_session):
    await login_as(client, db_session)

    def log(who: tuple[uuid.UUID, uuid.UUID, str], cost: str | None, *tokens: int | None):  # type: ignore[no-untyped-def]
        bot_id, user_id, name = who
        return ChatLog(
            bot_id=bot_id,
            bot_key=name,
            platform="feishu",
            user_id=user_id,
            user_name=name,
            chat_type="single",
            message_type="text",
            status="success",
            request_at=datetime(2026, 9, 1, 12, tzinfo=UTC),
            input_tokens=tokens[0],
            output_tokens=tokens[1],
            cache_read_tokens=tokens[2],
            cache_creation_tokens=tokens[3],
            cost_usd=cost,
        )

    # 甲条数多、输入多、没有缓存计量；乙输入少，大头是读缓存。每类的数都不同，漏掉哪一类都对不上。
    heavy_input = (uuid.uuid4(), uuid.uuid4(), "甲")
    heavy_cache = (uuid.uuid4(), uuid.uuid4(), "乙")
    db_session.add_all(
        [
            log(heavy_input, None, 5000, 300, None, None),
            log(heavy_input, None, 600, 0, None, None),
            log(heavy_input, None, 400, 0, None, None),
            log(heavy_cache, "0.25", 10, 200, 70000, 4000),
            log(heavy_cache, "1.5", 1, 20, 300, 5000),
        ]
    )
    await db_session.commit()
    result = await client.get(
        "/api/admin/statistics",
        params={"start": "2026-09-01", "end": "2026-09-01", "timezone": "UTC"},
    )
    assert result.status_code == 200, result.text
    data = result.json()["data"]
    for ranking, index in (("by_bot", 0), ("by_user", 1)):
        assert [(row["id"], row["tokens"], row["cost_usd"]) for row in data[ranking]] == [
            (str(heavy_cache[index]), 79531, 1.75),
            (str(heavy_input[index]), 6300, None),
        ], ranking
    total = data["total"]
    assert (total["cost_usd"], total["cost_usd_measured"]) == (1.75, 2)
    assert [total[key] for key in ("input_tokens", "output_tokens")] == [6011, 520]
    assert [total[key] for key in ("cache_read_tokens", "cache_creation_tokens")] == [70300, 9000]
