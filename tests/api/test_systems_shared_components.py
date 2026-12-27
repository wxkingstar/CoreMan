"""写操作的请求体引用公共组件时，组件内容变了，已发出的确认和跑到一半的批次照样作废。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import update

from coreman.core.db.models import SystemCatalog
from coreman.core.systems_catalog import batch as systems_batch
from coreman.core.systems_catalog import confirm
from coreman.core.timeutils import utcnow
from tests.api import test_systems_batch_writes as batches
from tests.api import test_systems_write_confirm as singles
from tests.api.test_systems_write_confirm import turn

fake, batch_fake, storage = singles.fake, batches.fake, batches.storage

REF = "#/components/schemas/"
MODE = {"type": "string", "enum": ["add", "overwrite"]}


def share(fake: Any) -> dict[str, Any]:
    """请求体改成引用公共组件（中间再隔一层），返回最里面那个组件。"""
    media = fake.spec["paths"]["/api/stock/documents"]["post"]["requestBody"]["content"]
    draft = media["application/json"]["schema"]
    draft["properties"]["extra"] = {"$ref": REF + "Extra"}
    extra: dict[str, Any] = {"type": "object", "properties": {"memo": {"type": "string"}}}
    schemas = fake.spec.setdefault("components", {}).setdefault("schemas", {})
    schemas.update(Draft=draft, Extra=extra, Unrelated={"type": "object", "properties": {}})
    media["application/json"]["schema"] = {"$ref": REF + "Draft"}
    # 别的操作用的组件：它变了不影响这个操作。
    parameters = fake.spec["paths"]["/api/stock/documents"]["get"]["parameters"]
    parameters.append({"name": "f", "in": "query", "schema": {"$ref": REF + "Unrelated"}})
    return extra


async def recheck_due(db_session: Any) -> None:
    await db_session.execute(
        update(SystemCatalog).values(checked_at=utcnow() - timedelta(hours=1), etag=None)
    )
    await db_session.commit()


@pytest.mark.parametrize("changed", [True, False])
async def test_a_changed_shared_component_voids_the_card(
    client, app, db_session, db_engine, fake, changed: bool
) -> None:
    extra = share(fake)
    bot, user, task = await turn(db_session, app)
    (out,) = await singles.stage(client, app, task, user, singles.draft("SKU-1"))
    assert out["status"] == "pending_confirmation"
    await singles.release(app, task)
    state = await singles.batch(db_session)
    other = fake.spec["components"]["schemas"]["Unrelated"]
    (extra if changed else other)["properties"]["mode"] = MODE
    await recheck_due(db_session)
    pressed = await singles.press(db_session, bot, task, state.id)
    result = await singles.run_click(db_session, db_engine, pressed)
    assert result == ("systems_write_refused" if changed else "systems_write_done")
    assert singles.posts(fake) == ([] if changed else ["/api/stock/documents"])


async def test_a_changed_shared_component_voids_the_batch(
    client, app, db_session, db_engine, batch_fake
) -> None:
    extra = share(batch_fake)
    bot, user, task = await turn(db_session, app)
    await batches.submit(client, app, task, user, batches.lines(batches.row("A"), batches.row("B")))
    await batches.release(app, task)
    state = await batches.state_of(db_session)
    extra["properties"]["mode"] = MODE
    await recheck_due(db_session)
    clicked = await batches.click(db_session, db_engine, bot, task, state.id, "confirm")
    assert clicked == "systems_batch_refused" and batch_fake.sent == []


async def test_a_component_changed_midway_halts_the_rest(
    client, app, db_session, db_engine, batch_fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(systems_batch, "CHUNK_ITEMS", 1)
    extra = share(batch_fake)
    bot, user, task = await turn(db_session, app)
    await batches.submit(client, app, task, user, batches.lines(batches.row("A"), batches.row("B")))
    await batches.release(app, task)
    state = await batches.state_of(db_session)
    await batches.click(db_session, db_engine, bot, task, state.id, "confirm")
    assert await batches.run_next(db_session, db_engine)
    extra["properties"]["mode"] = MODE
    await recheck_due(db_session)
    await batches.run_all(db_session, db_engine)
    assert await batches.statuses(db_session) == ["ok", "skipped"]


def test_components_that_refer_to_each_other_are_counted_once() -> None:
    op = {"method": "POST", "validate": {"body": {"schema": {"$ref": "#/a"}}}}
    defs = {"#/a": {"items": {"$ref": "#/b"}}, "#/b": {"items": {"$ref": "#/a"}}}
    first = confirm.op_digest(op, defs)
    assert first == confirm.op_digest(op, {**defs, "#/c": {"type": "string"}})
    assert first != confirm.op_digest(op, {**defs, "#/b": {"type": "string"}})
