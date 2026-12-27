"""平台代理的边界：读写各等多久、响应太大时提前断开、令牌签不出来、文件存在对象存储里。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from coreman.core.auth.provider_config import HTTPTokenProviderConfig
from coreman.core.db.models import BusinessSystem, StoredObject, SystemCall, Task
from coreman.core.s3_store import S3ObjectStore
from coreman.core.systems_catalog import batch as systems_batch
from coreman.core.systems_catalog import proxy
from tests.api import test_systems_proxy_upload as uploading
from tests.api import test_systems_write_confirm as single
from tests.api.test_s3_store import FakeS3
from tests.api.test_s3_store import config as s3_config
from tests.api.test_systems_batch_writes import click, lines, run_all, state_of, submit
from tests.api.test_systems_batch_writes import release as release_batch
from tests.api.test_systems_catalog import bearer, call
from tests.api.test_systems_proxy import proxied_turn
from tests.api.test_systems_proxy_spill import add_get
from tests.fakes.business_system import FakeBusinessSystem

fake = single.fake
READ = {"system": "stock", "operation_id": "listDocuments", "query": {"status": "confirmed"}}
ISSUER = "https://identity.example.com/oauth/token"


# ---- 等多久 ------------------------------------------------------------------------------


async def test_reads_wait_longer_than_writes(client, app, db_session, db_engine, fake) -> None:
    """慢查询给 60 秒，用 POST 传条件的查询也一样；写只等 30 秒，免得长时间不知道结果。"""
    preview = uploading.form_op("previewImport", uploading.FORM, "read")
    preview["requestBody"] = {"content": {"application/json": {"schema": {"type": "object"}}}}
    fake.spec["paths"]["/api/stock/preview"] = {"post": preview}  # type: ignore[index]
    fake.routes[("POST", "/api/stock/preview")] = lambda request: httpx.Response(200, json={})
    bot, user, task = await single.turn(db_session, app)
    read, staged = await single.stage(client, app, task, user, READ, single.draft("SKU-1"))
    assert read["ok"] is True and staged["status"] == "pending_confirmation"
    await single.release(app, task)
    query = {"system": "stock", "operation_id": "previewImport", "body": {"sku": "SKU-1"}}
    assert (await call(client, bearer(app, task, user), "systems_call", query))["ok"] is True
    state = await single.batch(db_session)
    pressed = await single.press(db_session, bot, task, state.id)
    assert await single.run_click(db_session, db_engine, pressed) == "systems_write_done"

    waits = {
        (r.method, r.url.path): set(r.extensions["timeout"].values())
        for r in fake.requests
        if r.url.path in ("/api/stock/documents", "/api/stock/preview")
    }
    assert waits == {
        ("GET", "/api/stock/documents"): {60},
        ("POST", "/api/stock/preview"): {60},
        ("POST", "/api/stock/documents"): {30},
    }


# ---- 响应太大 ----------------------------------------------------------------------------


async def test_a_response_over_the_storage_limit_is_cut_short_and_not_kept(
    client, app, db_session, fake, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.state.settings = app.state.settings.model_copy(
        update={"object_storage_root": str(tmp_path)}
    )
    monkeypatch.setattr(proxy, "STORE_MAX", 1024 * 1024)
    part, total = b"x" * 65_536, 160
    sent = 0

    async def endless() -> AsyncIterator[bytes]:
        nonlocal sent
        for _ in range(total):
            sent += 1
            yield part

    add_get(
        fake,
        "exportAll",
        "/api/stock/export-all",
        lambda request: httpx.Response(
            200, content=endless(), headers={"content-type": "text/plain"}
        ),
    )
    _, member, task = await proxied_turn(db_session)
    result = await call(
        client,
        bearer(app, task, member),
        "systems_call",
        {"system": "stock", "operation_id": "exportAll"},
    )
    # 到上限就断开，剩下的不再收：上限 1 MB 是 16 块，多读一块才知道超了。
    assert sent == 17
    assert result["ok"] is True and result["truncated"] is True
    assert "超过 1 MB，没有保存" in result["hint"] and "缩小结果" in result["hint"]
    # 半截内容不能当成完整结果存下来给人下载。
    assert "stored" not in result and "download" not in result
    assert await db_session.scalar(select(StoredObject.id)) is None
    (row,) = (await db_session.scalars(select(SystemCall))).all()
    assert (row.operation_id, row.outcome, row.object_id) == ("exportAll", "ok", None)


# ---- 令牌签不出来 ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "reason"), [(403, "access_denied"), (503, "issuer_unavailable")]
)
async def test_without_a_token_the_call_is_not_sent_and_the_ai_is_told_who_to_ask(
    client, app, db_session, fake, status: int, reason: str
) -> None:
    app.state.settings = app.state.settings.model_copy(
        update={
            "business_token_providers": {
                "company": HTTPTokenProviderConfig(
                    token_url=ISSUER, client_id="coreman", client_secret="synthetic-secret"
                )
            }
        }
    )
    _, member, task = await proxied_turn(db_session)
    system = await db_session.get(BusinessSystem, "stock")
    assert system is not None
    system.token_provider = "company"
    later = Task(bot_id=task.bot_id, kind="chat", payload={}, status="running")
    db_session.add(later)
    await db_session.commit()

    def listed() -> int:
        return sum(r.url.path == "/api/stock/documents" for r in fake.requests)

    with respx.mock:
        issuer = respx.post(ISSUER).respond(
            200,
            json={
                "access_token": "opaque-member-token",
                "token_type": "Bearer",
                "expires_in": 60,
            },
        )
        first = await call(client, bearer(app, task, member), "systems_call", READ)
        assert first["ok"] is True and listed() == 1
        # 目录已经拉过；下一轮要新令牌时签发方不给了。
        issuer.respond(status, json={"error_description": "private upstream detail"})
        refused = await call(client, bearer(app, later, member), "systems_call", READ)
    assert refused["error"] == "token_unavailable" and refused["reason"] == reason
    assert "联系管理员" in refused["message"]
    assert "private upstream detail" not in json.dumps(refused, ensure_ascii=False)
    assert listed() == 1


# ---- 对象存储 ----------------------------------------------------------------------------


@pytest.fixture
def s3(app: Any, monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    store = FakeS3()
    monkeypatch.setattr(S3ObjectStore, "client", lambda self: store)
    app.state.settings = s3_config(app.state.settings).model_copy(update={"object_storage": "s3"})
    # 点确认卡、跑批量在 worker 里，读的是部署配置。
    monkeypatch.setattr(proxy, "get_settings", lambda: app.state.settings)
    monkeypatch.setattr(systems_batch, "get_settings", lambda: app.state.settings)
    return store


# 上传的文件按 64 KB 一块读回：内容各处不同，少一块、乱一块都对不上。
LARGE = b"".join(b"%07d\n" % n for n in range(25_000))


async def test_a_file_kept_in_object_storage_is_sent_whole(
    client, app, db_session, fake: FakeBusinessSystem, s3: FakeS3
) -> None:
    received: list[dict[str, Any]] = []

    def accept(request: httpx.Request) -> httpx.Response:
        received.append(uploading.parts(request))
        return httpx.Response(200, json={"code": 0, "data": {"rows": 2}})

    fake.spec["paths"]["/api/stock/imports/preview"] = {  # type: ignore[index]
        "post": uploading.form_op("previewImport", uploading.FORM, "read")
    }
    fake.routes[("POST", "/api/stock/imports/preview")] = accept
    _, member, task = await proxied_turn(db_session)
    auth = bearer(app, task, member)
    stored = await uploading.upload(client, auth, LARGE)
    assert stored.status_code == 200, stored.text
    assert [f["body"] for f in s3.files.values()] == [LARGE] and len(LARGE) > 3 * 65_536
    result = await call(
        client,
        auth,
        "systems_call",
        {
            "system": "stock",
            "operation_id": "previewImport",
            "body": {"file": {"upload_id": stored.json()["upload_id"]}, "mode": "check"},
        },
    )
    assert result["ok"] is True
    (form,) = received
    assert form["file"] == ("stock.csv", LARGE, "text/csv")


async def test_a_file_uploaded_before_the_storage_switch_is_still_sent(
    client, app, db_session, fake: FakeBusinessSystem, s3: FakeS3, tmp_path
) -> None:
    """部署改用对象存储时，刚传到本地磁盘的文件还没用掉：照它当时存的地方读。"""
    received: list[dict[str, Any]] = []

    def accept(request: httpx.Request) -> httpx.Response:
        received.append(uploading.parts(request))
        return httpx.Response(200, json={"code": 0})

    fake.spec["paths"]["/api/stock/imports/preview"] = {  # type: ignore[index]
        "post": uploading.form_op("previewImport", uploading.FORM, "read")
    }
    fake.routes[("POST", "/api/stock/imports/preview")] = accept
    remote = app.state.settings.model_copy(update={"object_storage_root": str(tmp_path)})
    app.state.settings = remote.model_copy(update={"object_storage": "local"})
    _, member, task = await proxied_turn(db_session)
    auth = bearer(app, task, member)
    stored = (await uploading.upload(client, auth, b"sku,quantity\n")).json()
    app.state.settings = remote
    body = {"file": {"upload_id": stored["upload_id"]}, "mode": "check"}
    args = {"system": "stock", "operation_id": "previewImport", "body": body}
    assert (await call(client, auth, "systems_call", args))["ok"] is True
    (form,) = received
    assert form["file"] == ("stock.csv", b"sku,quantity\n", "text/csv") and s3.files == {}


async def test_a_batch_file_kept_in_object_storage_runs_every_item(
    client, app, db_session, db_engine, fake: FakeBusinessSystem, s3: FakeS3
) -> None:
    created: list[str] = []

    def create(request: httpx.Request) -> httpx.Response:
        created.append(json.loads(request.content)["sku"])
        return httpx.Response(200, json={"code": 0})

    fake.routes[("POST", "/api/stock/documents")] = create
    bot, user, task = await single.turn(db_session, app)
    skus = [f"SKU-{n}-" + str(n) * 40_000 for n in range(4)]
    data = lines(*({"body": {"sku": sku, "quantity": 1}} for sku in skus))
    out = await submit(client, app, task, user, data)
    assert out["status"] == "pending_confirmation" and out["count"] == 4
    assert await release_batch(app, task)
    state = await state_of(db_session)
    started = await click(db_session, db_engine, bot, task, state.id, "confirm")
    assert started == "systems_batch_started"
    await run_all(db_session, db_engine)
    assert created == skus
