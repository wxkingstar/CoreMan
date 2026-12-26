"""整批删除从提交到执行：确认卡按这个接口真实的风险等级写明删了找不回来，点了才逐项删。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.db.models import OutboxItem
from tests.api.test_systems_batch_writes import (
    click,
    lines,
    release,
    run_all,
    state_of,
    statuses,
    storage,  # noqa: F401 上传和明细写到临时目录
    submit,
)
from tests.api.test_systems_write_confirm import turn
from tests.fakes.business_system import FakeBusinessSystem, extended_spec, install


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeBusinessSystem:
    """能删草稿的业务系统。"""
    spec = extended_spec()
    spec["paths"]["/api/stock/drafts/{id}"] = {
        "delete": {
            "operationId": "deleteDraft",
            "tags": ["documents"],
            "summary": "删除一张草稿",
            "x-permission": "stock:doc:write",
            "x-agent": {"risk": "destructive"},
            "parameters": [
                {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}
            ],
            "responses": {"200": {"description": "OK"}},
        }
    }
    system = FakeBusinessSystem(spec)
    for draft in ("D1", "D2"):
        system.routes[("DELETE", f"/api/stock/drafts/{draft}")] = lambda _request: httpx.Response(
            200, json={"code": 0}
        )
    install(monkeypatch, system)
    return system


def deleted(fake: FakeBusinessSystem) -> list[str]:
    return [request.url.path for request in fake.requests if request.method == "DELETE"]


async def test_a_batch_of_deletions_warns_before_anything_is_deleted(
    client: Any, app: Any, db_session: Any, db_engine: Any, fake: FakeBusinessSystem
) -> None:
    bot, user, task = await turn(db_session, app)
    data = lines(
        {"path_params": {"id": "D1"}, "target": "草稿 D1"},
        {"path_params": {"id": "D2"}, "target": "草稿 D2"},
    )
    out = await submit(
        client, app, task, user, data, operation_id="deleteDraft", note={"title": "清理草稿"}
    )
    assert out.get("status") == "pending_confirmation", out
    assert await release(app, task)

    sent = (await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))).one()
    card = sent.payload["card"]
    assert card["header"]["template"] == "red"
    assert "⚠️ 删除后无法恢复。" in card["body"]["elements"][0]["text"]["content"].splitlines()
    assert deleted(fake) == []

    state = await state_of(db_session)
    pressed = await click(db_session, db_engine, bot, task, state.id, "confirm")
    assert pressed == "systems_batch_started"
    await run_all(db_session, db_engine)
    assert deleted(fake) == ["/api/stock/drafts/D1", "/api/stock/drafts/D2"]
    assert await statuses(db_session) == ["ok", "ok"]
