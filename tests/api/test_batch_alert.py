"""Large batch alert: its settings, and the one webhook a batch over the threshold sends."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from coreman.core.db.models import AuditLog, OutboxItem, Setting
from coreman.core.systems_catalog import batch, batch_alert
from coreman.runtime.scheduler.notifications import deliver_one
from tests.api import test_systems_batch_writes as writes
from tests.api.conftest import login_as

fake, storage, small_trial = writes.fake, writes.storage, writes.small_trial
confirmed, run_all = writes.confirmed, writes.run_all

URL = "/api/admin/batch-alert"
HOOK = "https://hooks.example.com/send?key=synthetic-url-secret"
SECRET = "synthetic-header-secret"
TEMPLATE = json.dumps(
    {"to": ["demo"], "level": 1, "content": "{{system_name}} {{ count }}\n{{user_name}} {{url}}"}
)


def body(**changes: Any) -> dict[str, Any]:
    return {
        "enabled": True,
        "threshold": 2,
        "url": HOOK,
        "headers": [{"name": "X-API-Key", "value": SECRET}],
        "template": TEMPLATE,
        **changes,
    }


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"requests": [], "answer": httpx.Response(202, json={"code": 0})}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["requests"].append(request)
        answer = seen["answer"]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(
        batch_alert, "RegisteredTransport", lambda *a, **kw: httpx.MockTransport(handler)
    )
    return seen


async def save(client: Any, version: int = 0, **changes: Any) -> httpx.Response:
    return await client.put(URL, json=body(**changes), headers={"If-Match": f'"{version}"'})


async def alerts(db_session: Any) -> list[OutboxItem]:
    rows = await db_session.scalars(
        select(OutboxItem)
        .where(OutboxItem.dedupe_key.like("batch-alert:%"))
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def test_secrets_are_sealed_and_kept_when_left_out(client, app, db_session) -> None:
    await login_as(client, db_session, role="ai_committee")
    assert (await client.get(URL)).status_code == 403
    assert (await save(client)).status_code == 403
    assert (await client.post(f"{URL}/test", json=body())).status_code == 403
    await login_as(client, db_session, role="platform_admin")
    first = (await client.get(URL)).json()["data"]
    assert (first["version"], first["enabled"], first["threshold"]) == (0, False, 1000)
    # The template an administrator starts from can be saved as it is.
    assert batch_alert.validate_template(first["template"])

    saved = await save(client)
    assert saved.status_code == 200, saved.text
    data = saved.json()["data"]
    assert (data["url_host"], data["header_names"]) == ("hooks.example.com", ["X-API-Key"])
    row = await db_session.get(Setting, batch_alert.SETTING)
    audit = await db_session.scalar(
        select(AuditLog).where(AuditLog.action == "batch_alert.configure")
    )
    for shown in (saved.text, str(row.value), str(audit.diff)):
        assert "synthetic" not in shown

    kept = [{"name": "X-API-Key"}]
    assert (await save(client, 0, url=None, headers=kept)).status_code == 409
    assert (await save(client, 1, url=None, headers=kept, threshold=5)).status_code == 200
    await db_session.refresh(row)
    assert batch_alert.unseal(app.state.cipher, row.value) == (HOOK, {"X-API-Key": SECRET})
    # The saved header never travels to another host.
    moved = await save(client, 2, url="https://other.example.com/", headers=kept)
    assert moved.status_code == 422
    assert (await save(client, 2, url=None, headers=[{"name": "X-New"}])).status_code == 422


@pytest.mark.parametrize(
    "changes",
    [
        {"url": None},
        {"url": "http://hooks.example.com/"},
        {"url": "https://localhost/"},
        {"url": "https://169.254.169.254/"},
        {"url": "https://user:pass@hooks.example.com/"},
        {"headers": [{"name": "Host", "value": "x"}]},
        {"headers": [{"name": "X-Key", "value": "a\r\nb"}]},
        {"headers": [{"name": "X-Key", "value": "a"}, {"name": "x-key", "value": "b"}]},
        {"template": "{"},
        {"template": "[]"},
        {"template": '{"text": "{{nope}}"}'},
        {"threshold": 0},
        {"timezone": "Nowhere/City"},
    ],
)
async def test_unusable_settings_are_refused(client, db_session, changes) -> None:
    await login_as(client, db_session, role="platform_admin")
    assert (await save(client, **changes)).status_code == 422
    assert await db_session.get(Setting, batch_alert.SETTING) is None


async def test_a_test_message_uses_the_form_and_shows_the_answer(client, db_session, hook) -> None:
    await login_as(client, db_session, role="platform_admin")
    hook["answer"] = httpx.Response(202, json={"skipped": ["demo"]})
    out = (await client.post(f"{URL}/test", json=body())).json()["data"]
    assert out["ok"] is True and "skipped" in out["response"]
    (sent,) = hook["requests"]
    assert str(sent.url) == HOOK and sent.headers["x-api-key"] == SECRET
    assert json.loads(sent.content)["content"].startswith("示例系统（测试） 3\n")
    assert await db_session.get(Setting, batch_alert.SETTING) is None

    hook["answer"] = httpx.Response(200, json={"errcode": 93000, "errmsg": "invalid"})
    out = (await client.post(f"{URL}/test", json=body())).json()["data"]
    assert (out["ok"], out["reason"]) == (False, "错误码 93000")
    hook["answer"] = httpx.ConnectError(f"cannot reach {HOOK}")
    refused = await client.post(f"{URL}/test", json=body())
    assert refused.json()["data"]["ok"] is False and "synthetic" not in refused.text


async def test_a_batch_over_the_threshold_alerts_once_when_it_starts(
    client, app, db_session, db_engine, fake, small_trial, hook
) -> None:
    await login_as(client, db_session, role="platform_admin")
    assert (await save(client)).status_code == 200
    skus = [f"SKU-SECRET-{i}" for i in range(12)]
    _, _, state = await confirmed(client, app, db_session, db_engine, *skus)
    (item,) = await alerts(db_session)
    assert item.payload["values"]["count"] == "12"
    # Metadata only: nothing that is written, no address, no key.
    stored = f"{item.target} {item.payload}"
    assert "SKU-SECRET" not in stored and "synthetic" not in stored

    # It pauses after the trial and is carried on: still the one alert.
    await run_all(db_session, db_engine)
    locked = await db_session.get(type(state), state.id, populate_existing=True)
    assert batch.phase(locked) == "paused"
    assert len(await alerts(db_session)) == 1

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    while (await alerts(db_session))[0].status == "pending":
        assert await deliver_one(factory, app.state.cipher)
        await db_session.rollback()
    (item,) = await alerts(db_session)
    assert item.status == "sent"
    (sent,) = hook["requests"]
    message = json.loads(sent.content)
    assert message["to"] == ["demo"] and message["level"] == 1
    assert " 12\n" in message["content"] and message["content"].endswith("/batches")


@pytest.mark.parametrize("changes", [{"threshold": 3}, {"enabled": False}])
async def test_no_alert_at_the_threshold_or_when_off(
    client, app, db_session, db_engine, fake, changes
) -> None:
    await login_as(client, db_session, role="platform_admin")
    assert (await save(client, **changes)).status_code == 200
    await confirmed(client, app, db_session, db_engine, "A", "B", "C")
    assert await alerts(db_session) == []


async def test_a_refused_alert_is_retried_and_one_switched_off_is_dropped(
    client, app, db_session, db_engine, fake, hook
) -> None:
    await login_as(client, db_session, role="platform_admin")
    assert (await save(client)).status_code == 200
    await confirmed(client, app, db_session, db_engine, "A", "B", "C")
    hook["answer"] = httpx.Response(500, text=SECRET)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    while not hook["requests"]:
        assert await deliver_one(factory, app.state.cipher)
    await db_session.rollback()
    (item,) = await alerts(db_session)
    assert item.status == "pending" and item.last_error == "大批量提醒没有被接收（HTTP 500）"

    assert (await save(client, 1, enabled=False)).status_code == 200
    item.not_before = item.created_at
    await db_session.commit()
    while (await alerts(db_session))[0].status == "pending":
        assert await deliver_one(factory, app.state.cipher)
        await db_session.rollback()
    assert (await alerts(db_session))[0].status == "skipped"
    assert len(hook["requests"]) == 1


def test_values_cannot_break_the_message() -> None:
    values = {"user_name": 'A"}\n{{count}}', "count": "9"}
    assert batch_alert.render('{"a": ["{{user_name}}", 1, null]}', values) == {
        "a": ['A"}\n{{count}}', 1, None]
    }
