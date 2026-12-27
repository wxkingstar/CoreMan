"""写进对接文档的原因代码：对接系统按字面值判断该怎么做，接口返回的必须就是文档里那个字。

断言一律写字面值，不引用源码里的常量：常量改名改值时，这里要先红。
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select

from coreman.core.api_tasks import groups
from coreman.core.db.models import ApiClient, ApiTask, UserIdentity
from tests.api.test_api_task_client_groups_api import _routed
from tests.api.test_api_task_clients_api import _setup
from tests.api.test_escalations import setup as escalation_setup
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_api_task_model_override import _seed_catalog
from tests.integration.test_api_tasks import _claim, _run, _trigger_sent

ROOT = Path(__file__).resolve().parents[2]


async def _public_page(client) -> str:  # type: ignore[no-untyped-def]
    """发给对接方的那份文档，按他们拿到的样子读。"""
    page = await client.get("/docs/business-system-tasks.md")
    assert page.status_code == 200
    return str(page.text)


async def _started(client, db_session, body):  # type: ignore[no-untyped-def]
    created = await client.post(
        "/api/infra/tasks/run", json={"user": "alice", "bot_key": "sales_bot", **body}
    )
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["id"]
    row = await db_session.scalar(select(ApiTask))
    assert str(row.id) == task_id
    return row


async def _queried(client, row):  # type: ignore[no-untyped-def]
    got = await client.get(f"/api/infra/tasks/run/{row.id}", params={"user": "alice"})
    assert got.status_code == 200, got.text
    return got.json()["data"]


async def test_a_silent_task_that_needs_an_answer_ends_with_user_input_required(
    client, db_session, db_engine
):
    await _setup(client, db_session)
    (await db_session.get(ApiClient, "intake")).silent_writes = ["profile_admin.saveDraft"]
    await db_session.commit()
    row = await _started(
        client,
        db_session,
        {"prompt": "初评受众", "silent": True, "allowed_writes": ["profile_admin.saveDraft"]},
    )
    await _run(db_engine, await _claim(db_session), FakeRelay("ask_user"))
    data = await _queried(client, row)
    assert data["status"] == "failed" and data["error_code"] == "user_input_required"
    # 对接方要把 AI 员工想问的内容拿给用户补全。
    assert "用哪个" in data["reply"]
    assert "`user_input_required`" in await _public_page(client)


async def test_a_model_the_runtime_lacks_is_reported_as_unsupported_by_relay(
    client, db_session, db_engine
):
    bot = await _setup(client, db_session)
    await _seed_catalog(db_session)
    bot.model = "claude-sonnet-4-6"
    await db_session.commit()
    row = await _started(client, db_session, {"prompt": "识别截图", "model": "gpt-5.4"})
    await _trigger_sent(db_session, row)
    fake = await _run(db_engine, await _claim(db_session))
    assert fake.requests[0]["model"] == "claude-sonnet-4-6"
    data = await _queried(client, row)
    assert data["status"] == "succeeded" and data["effective_model"] == "claude-sonnet-4-6"
    assert data["model_fallback"] is True
    assert data["model_fallback_reason"] == "unsupported_by_relay"
    assert "`unsupported_by_relay`" in await _public_page(client)


async def test_an_unreadable_reply_target_is_refused_with_reply_target_invalid(
    client, db_session, monkeypatch
):
    await _routed(client, db_session)

    async def unreadable(bot, cipher, message_id):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr(groups, "message_chat", unreadable)
    refused = await client.post(
        "/api/infra/tasks/run",
        json={"bot_key": "sales_bot", "prompt": "查一下", "reply_to_message_id": "om_gone"},
    )
    assert refused.status_code == 422
    assert refused.json()["errors"] == [{"type": "reply_target_invalid"}]
    guide = (ROOT / "docs/features/api-tasks.md").read_text(encoding="utf-8")
    assert '[{"type": "reply_target_invalid"}]' in guide


async def test_an_escalation_nobody_can_be_told_about_ends_with_notification_unavailable(
    client, db_session
):
    bot, recipient, _, _ = await escalation_setup(client, db_session)
    base = "/api/infra/escalations"
    body = {"bot_key": bot.bot_key, "to_user_id": "recipient"}
    first = (await client.post(base, json={**body, "question": "Q1"})).json()["data"]
    waiting = (await client.post(base, json={**body, "question": "Q2"})).json()["data"]
    assert waiting["status"] == "queued"
    # 排队期间接收人换了平台账号：轮到这条时通知发不出去。
    identity = await db_session.scalar(
        select(UserIdentity).where(UserIdentity.user_id == recipient.id)
    )
    identity.platform_user_id = "recipient-rebound"
    await db_session.commit()
    assert (await client.post(f"{base}/{first['escalation_id']}/cancel")).status_code == 200
    data = (await client.get(f"{base}/{waiting['escalation_id']}")).json()["data"]
    assert data["status"] == "cancelled" and data["delivery_failed"] is True
    assert data["failure_reason"] == "notification_unavailable"
    guide = (ROOT / "docs/escalations.md").read_text(encoding="utf-8")
    assert "`notification_unavailable`" in guide
