"""写操作已经发给业务系统、平台自己却在记结果时出错：如实说不确定，不能当成没做。"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import OutboxItem
from coreman.core.systems_catalog import confirm, proxy
from tests.api import test_systems_catalog_member as member
from tests.api import test_systems_catalog_member_tower as approvals
from tests.api.test_systems_write_confirm import (
    batch,
    draft,
    posts,
    press,
    release,
    resumed,
    run_click,
    stage,
    turn,
)
from tests.fakes.business_system import FakeBusinessSystem, install

fresh_caches = member.fresh_caches
towered = approvals.towered


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeBusinessSystem:
    system = FakeBusinessSystem(permissions=["stock:doc:read", "stock:doc:write"])
    install(monkeypatch, system)
    return system


@pytest.fixture
def record_breaks(monkeypatch: pytest.MonkeyPatch) -> Any:
    """调用后面的请求照常发出、业务系统照常处理，记调用结果那一步数据库报错。"""

    async def broken(ctx: Any, *args: Any, **kwargs: Any) -> None:
        await ctx.session.execute(text("SELECT 1/0"))

    return lambda: monkeypatch.setattr(proxy, "record", broken)


async def _last_card(db_session: AsyncSession) -> dict[str, Any]:
    item = await db_session.scalar(
        select(OutboxItem)
        .where(OutboxItem.kind == "card_update")
        .order_by(OutboxItem.id.desc())
        .limit(1)
    )
    assert item is not None
    return dict(item.payload["card"])


async def test_a_sent_write_the_platform_lost_track_of_is_unknown_and_stops_the_batch(
    client, app, db_session, db_engine, fake, record_breaks
) -> None:
    bot, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"), draft("SKU-2"))
    await release(app, task)
    state = await batch(db_session)
    pressed = await press(db_session, bot, task, state.id)
    record_breaks()
    assert await run_click(db_session, db_engine, pressed) == "systems_write_failed"
    # 第一项业务系统已经收到；第二项没再发。
    assert posts(fake) == ["/api/stock/documents"]
    assert {d.get("sku") for d in fake.documents.values()} & {"SKU-1", "SKU-2"} == {"SKU-1"}

    card = await _last_card(db_session)
    assert card["header"]["title"]["content"] == "没有全部完成"
    first, second, tail = card["body"]["elements"][0]["text"]["content"].split("\n")
    assert "结果未知，可能已经生效" in first and "没有执行" in second
    assert "请先到业务系统核对" in tail
    (follow,) = await resumed(db_session)
    told = follow.payload[confirm.RESULT_KEY]
    assert "不确定请求有没有发出" in told and "不要直接重做" in told
    # 已经交代完：之后不会再按「被打断」报第二遍，也不能重发。
    run = (await batch(db_session)).state[confirm.RUN]
    assert run == {"progress": ["unknown", "pending"], "finished": True}
    again = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, again) == "expired"
    assert posts(fake) == ["/api/stock/documents"]


async def test_a_members_own_write_the_platform_lost_track_of_is_unknown(
    app, db_session, fake, record_breaks
) -> None:
    bot, _, _, access = await member.setup(db_session)
    write = {
        "system": "stock",
        "operation_id": "createDraft",
        "body": {"sku": "SKU-9", "quantity": 3},
    }
    async with member.agent(app, access) as mine:
        confirmation = (await member.call(mine, "systems_call", write))["confirmation_id"]
        record_breaks()
        assert (
            await member.click(app, db_session, bot, confirmation, "confirm")
            == "member_write_unknown"
        )
        assert posts(fake) == ["/api/stock/documents"]
        card = await _last_card(db_session)
        assert card["header"]["title"]["content"] == "结果未知"
        assert "可能已经生效，请先到业务系统核对" in json.dumps(card, ensure_ascii=False)
        done = await member.call(mine, "systems_call_result", {"confirmation_id": confirmation})
        assert done["status"] == "unknown" and "不要直接重做" in done["message"]
        assert "不确定请求有没有发出" in done["response"]
        assert await member.click(app, db_session, bot, confirmation, "confirm") == "ignored"
        assert posts(fake) == ["/api/stock/documents"]


async def test_a_write_approved_elsewhere_and_lost_track_of_is_unknown(
    app, db_session, db_engine, fake, towered, record_breaks
) -> None:
    """在审批系统里批准的同一种写操作：没有卡片可改，也要记不确定、如实报给审批系统。"""
    _, _, _, access = await member.setup(db_session)
    async with member.agent(app, access) as mine:
        staged = await member.call(mine, "systems_call", approvals.WRITE)
        assert staged["via"] == "tower"
        confirmation = staged["confirmation_id"]
        assert (await approvals.decide(db_session, confirmation, "approved")).resumed
        record_breaks()
        done = await approvals.execute(db_session, db_engine)
        assert done.result == {"member_write": "member_write_unknown"}
        assert posts(fake) == ["/api/stock/documents"]
        result = await member.call(mine, "systems_call_result", {"confirmation_id": confirmation})
        assert result["status"] == "unknown" and "不要直接重做" in result["message"]
    ((_, status, error),) = towered.reported
    assert (status, error) == ("failed", "unknown")
