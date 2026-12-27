"""Batch files that must be refused whole, and batches that stop when what was confirmed no longer
holds: the operation changed or is gone, its arguments no longer pass, no token can be issued."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
import respx
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.auth.provider_config import HTTPTokenProviderConfig
from coreman.core.db.models import (
    BusinessSystem,
    InteractionState,
    StoredObject,
    SystemBatchItem,
    SystemCatalog,
    Task,
    User,
)
from coreman.core.systems_catalog import batch, confirm
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.systems_batch_cards import SystemsBatchRunHandler
from tests.api import test_systems_batch_writes as batches
from tests.api.test_systems_batch_writes import (
    click,
    confirmed,
    lines,
    release,
    resumed,
    row,
    run_all,
    run_next,
    state_of,
    statuses,
    submit,
    text_of,
    updates,
)
from tests.api.test_systems_catalog import bearer, call
from tests.api.test_systems_proxy_upload import upload
from tests.api.test_systems_write_confirm import turn
from tests.fakes.business_system import FakeBusinessSystem
from tests.integration.worker_helpers import build_ctx

fake = batches.fake
storage = batches.storage


async def nothing_staged(db_session: AsyncSession) -> bool:
    states = await db_session.scalar(select(func.count()).select_from(InteractionState))
    items = await db_session.scalar(select(func.count()).select_from(SystemBatchItem))
    return states == 0 and items == 0


async def submit_upload(
    client: Any, app: Any, task: Task, user: Any, upload_id: str
) -> dict[str, Any]:
    args = {
        "system": "stock",
        "operation_id": "createDraft",
        "batch": {"upload_id": upload_id},
        "note": {"title": "批量建草稿单"},
    }
    return await call(client, bearer(app, task, user), "systems_call", args)


async def uploaded(client: Any, app: Any, task: Task, user: Any, data: bytes) -> str:
    sent = await upload(
        client, bearer(app, task, user), data, "items.jsonl", "application/x-ndjson"
    )
    assert sent.status_code == 200, sent.text
    return str(sent.json()["upload_id"])


# ---- 文件内容不合格 ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "problem"),
    [
        # 空行也占行号：报的是文件里的第几行。
        (
            lines(row("SKU-1"), "", {"body": {"sku": "SKU-2", "quantity": 1}, "data": {"a": 1}}),
            "第 3 行：data",
        ),
        (lines(row("SKU-1"), '[{"sku": "SKU-2"}]'), "第 2 行：每行应是一个 JSON 对象"),
        (b"\n  \n\n", "没有任何一行数据"),
        ('{"body": {"sku": "库存", "quantity": 1}}'.encode("gbk"), "不是 UTF-8"),
    ],
    ids=["misnamed-field", "not-an-object", "blank-file", "wrong-encoding"],
)
async def test_a_malformed_file_is_refused_whole_and_says_where(
    client, app, db_session, fake, data: bytes, problem: str
) -> None:
    _, user, task = await turn(db_session, app)
    out = await submit(client, app, task, user, data)
    assert out["error"] == "invalid_batch", out
    assert out["problem_count"] == 1 and problem in out["problems"][0]
    assert await nothing_staged(db_session)


async def test_a_byte_order_mark_does_not_spoil_the_first_line(
    client, app, db_session, fake
) -> None:
    _, user, task = await turn(db_session, app)
    out = await submit(client, app, task, user, b"\xef\xbb\xbf" + lines(row("SKU-1")))
    assert out.get("count") == 1, out


# ---- 上传的文件不能用 ----------------------------------------------------------------------


async def test_an_expired_upload_is_refused(client, app, db_session, fake) -> None:
    _, user, task = await turn(db_session, app)
    upload_id = await uploaded(client, app, task, user, lines(row("SKU-1")))
    await db_session.execute(
        update(StoredObject).values(expires_at=utcnow() - timedelta(seconds=1))
    )
    await db_session.commit()
    out = await submit_upload(client, app, task, user, upload_id)
    assert out["error"] == "upload_not_found" and "重新上传" in out["message"]
    assert await nothing_staged(db_session)


async def test_only_this_turns_own_upload_counts(client, app, db_session, fake) -> None:
    bot, user, task = await turn(db_session, app)
    other_turn = Task(bot_id=bot.id, kind="chat", payload={}, status="running", user_id=user.id)
    colleague = User(login_name="lisi", display_name="李四", email="lisi@example.test")
    db_session.add_all([other_turn, colleague])
    await db_session.commit()
    earlier = await uploaded(client, app, other_turn, user, lines(row("SKU-1")))
    theirs = await uploaded(client, app, task, colleague, lines(row("SKU-1")))
    for upload_id in (earlier, theirs, "not-an-upload"):
        out = await submit_upload(client, app, task, user, upload_id)
        assert out["error"] == "upload_not_found", upload_id
    assert await nothing_staged(db_session)
    # 本人这一轮自己传的照常能用。
    mine = await uploaded(client, app, task, user, lines(row("SKU-1")))
    assert (await submit_upload(client, app, task, user, mine))["count"] == 1


async def test_a_file_over_the_size_limit_is_refused(
    client, app, db_session, fake, monkeypatch
) -> None:
    _, user, task = await turn(db_session, app)
    data = lines(row("SKU-1"))
    upload_id = await uploaded(client, app, task, user, data)
    monkeypatch.setattr(batch, "MAX_FILE_BYTES", len(data) - 1)
    out = await submit_upload(client, app, task, user, upload_id)
    assert out["error"] == "batch_too_large" and "分成几批" in out["message"]
    assert await nothing_staged(db_session)
    # 正好等于上限的收下。
    monkeypatch.setattr(batch, "MAX_FILE_BYTES", len(data))
    assert (await submit_upload(client, app, task, user, upload_id))["count"] == 1


# ---- 操作和确认时不一样了 ------------------------------------------------------------------


def draft_op(fake: FakeBusinessSystem) -> dict[str, Any]:
    assert isinstance(fake.spec, dict)
    op: dict[str, Any] = fake.spec["paths"]["/api/stock/documents"]["post"]
    return op


def draft_schema(fake: FakeBusinessSystem) -> dict[str, Any]:
    found: dict[str, Any] = draft_op(fake)["requestBody"]["content"]["application/json"]["schema"]
    return found


async def recheck_due(db_session: AsyncSession) -> None:
    """The catalog was last checked long enough ago for the next use to fetch it again."""
    await db_session.execute(
        update(SystemCatalog).values(checked_at=utcnow() - timedelta(minutes=11))
    )
    await db_session.commit()


def new_meaning(fake: FakeBusinessSystem) -> None:
    draft_schema(fake)["properties"]["mode"] = {"type": "string", "enum": ["add", "overwrite"]}


def riskier(fake: FakeBusinessSystem) -> None:
    draft_op(fake)["x-agent"] = {"risk": "destructive"}


def gone(fake: FakeBusinessSystem) -> None:
    assert isinstance(fake.spec, dict)
    del fake.spec["paths"]["/api/stock/documents"]["post"]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (new_meaning, "操作定义已经变化"),
        (riskier, "操作定义已经变化"),
        (gone, "目录中没有这个操作"),
    ],
    ids=["new-meaning", "riskier", "gone"],
)
async def test_an_operation_changed_midway_stops_the_rest(
    client, app, db_session, db_engine, fake, monkeypatch, change: Any, reason: str
) -> None:
    monkeypatch.setattr(batch, "CHUNK_ITEMS", 1)
    await confirmed(client, app, db_session, db_engine, "A", "B", "C")
    assert await run_next(db_session, db_engine)
    change(fake)
    await recheck_due(db_session)
    await run_all(db_session, db_engine)
    assert await statuses(db_session) == ["ok", "skipped", "skipped"]
    assert [s["sku"] for s in fake.sent] == ["A"]
    shown = text_of((await updates(db_session))[-1])
    assert "中途停下" in shown and reason in shown
    (follow,) = await resumed(db_session)
    assert reason in follow.payload[confirm.RESULT_KEY]


async def test_an_operation_changed_before_the_click_runs_nothing(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task = await turn(db_session, app)
    await submit(client, app, task, user, lines(row("A"), row("B")))
    await release(app, task)
    new_meaning(fake)
    await recheck_due(db_session)
    state = await state_of(db_session)
    clicked = await click(db_session, db_engine, bot, task, state.id, "confirm")
    assert clicked == "systems_batch_refused"
    assert await run_all(db_session, db_engine) == 0 and fake.sent == []
    assert "操作定义已经变化" in text_of((await updates(db_session))[-1])
    (follow,) = await resumed(db_session)
    assert "整批都没有执行" in follow.payload[confirm.RESULT_KEY]


async def test_an_item_that_no_longer_fits_the_operation_is_not_sent(
    client, app, db_session, db_engine, fake, monkeypatch
) -> None:
    """The body is described by a shared component, which is tightened while the batch runs."""
    assert isinstance(fake.spec, dict)
    shared = draft_schema(fake)
    fake.spec.setdefault("components", {}).setdefault("schemas", {})["Draft"] = shared
    media = draft_op(fake)["requestBody"]["content"]["application/json"]
    media["schema"] = {"$ref": "#/components/schemas/Draft"}
    monkeypatch.setattr(batch, "CHUNK_ITEMS", 1)
    bot, user, task = await turn(db_session, app)
    await submit(client, app, task, user, lines(row("A"), row("B", 50), row("C")))
    await release(app, task)
    state = await state_of(db_session)
    await click(db_session, db_engine, bot, task, state.id, "confirm")
    assert await run_next(db_session, db_engine)
    shared["properties"]["quantity"]["maximum"] = 10
    await recheck_due(db_session)
    await run_all(db_session, db_engine)
    assert await statuses(db_session) == ["ok", "skipped", "skipped"]
    assert [s["sku"] for s in fake.sent] == ["A"]
    assert "中途停下" in text_of((await updates(db_session))[-1])


# ---- 令牌签不出来 --------------------------------------------------------------------------

ISSUER = "https://identity.example.com/token"
TOKEN = {"access_token": "opaque-member-token", "token_type": "Bearer", "expires_in": 600}
PROVIDERS = {
    "company": HTTPTokenProviderConfig(
        token_url=ISSUER, client_id="agent", client_secret="test-service-secret"
    )
}


@pytest.fixture
def issuer() -> Iterator[respx.Route]:
    """The company's own token issuer, as the worker reaches it."""
    with respx.mock(assert_all_called=False) as router:
        yield router.post(ISSUER).respond(200, json=TOKEN)


async def run_next_with_issuer(db_session: AsyncSession, db_engine: Any) -> bool:
    task = await db_session.scalar(
        select(Task)
        .where(Task.kind == batch.RUN_KIND, Task.status == "queued")
        .order_by(Task.id)
        .execution_options(populate_existing=True)
    )
    if task is None:
        return False
    task.status = "running"
    await db_session.commit()
    ctx = build_ctx(db_engine, task)
    ctx.business_token_providers = PROVIDERS
    await SystemsBatchRunHandler().run(ctx)
    return True


async def test_no_token_midway_leaves_the_rest_unsent_and_it_can_carry_on(
    client, app, db_session, db_engine, fake, monkeypatch, issuer: respx.Route
) -> None:
    monkeypatch.setattr(batch, "CHUNK_ITEMS", 1)
    bot, task, state = await confirmed(client, app, db_session, db_engine, "A", "B", "C")
    await db_session.execute(
        update(BusinessSystem).where(BusinessSystem.key == "stock").values(token_provider="company")
    )
    await db_session.commit()
    assert await run_next_with_issuer(db_session, db_engine)
    assert [s["sku"] for s in fake.sent] == ["A"]

    issuer.respond(503, json={"error": "temporarily_unavailable"})
    while await run_next_with_issuer(db_session, db_engine):
        pass
    # 请求没有发出：不是业务系统报错，也不是结果未知。
    assert await statuses(db_session) == ["ok", "skipped", "skipped"]
    assert [s["sku"] for s in fake.sent] == ["A"]
    shown = text_of((await updates(db_session))[-1])
    assert "令牌" in shown and "成功 1，失败 0，未执行 2" in shown
    (follow,) = await resumed(db_session)
    assert "令牌" in follow.payload[confirm.RESULT_KEY]

    issuer.respond(200, json=TOKEN)
    assert await click(db_session, db_engine, bot, task, state.id, batch.CONTINUE) == (
        "systems_batch_resumed"
    )
    while await run_next_with_issuer(db_session, db_engine):
        pass
    assert await statuses(db_session) == ["ok", "ok", "ok"]
    assert [s["sku"] for s in fake.sent] == ["A", "B", "C"]
    assert (await updates(db_session))[-1]["header"]["title"]["content"] == "已完成"
