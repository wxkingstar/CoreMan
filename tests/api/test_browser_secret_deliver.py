"""浏览器取到的密钥直接投递：agent 交来票据，平台核对后在私聊里发确认卡（没有输入框），本人点确认
才以本人身份兑换并投递；取消、过期、核对不通过都作废票据。值不进模型、数据库、日志与续接消息。"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    BotSystemGrant,
    BusinessSystem,
    CredentialRequest,
    OutboxItem,
    SystemCall,
    Task,
)
from coreman.core.personal_credentials import browser_secret, cards, policy, service
from coreman.core.personal_credentials.policy import CredentialError
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.credential_deliver import CredentialDeliverHandler
from tests.api.conftest import login_existing
from tests.api.test_credential_deliver import (  # noqa: F401 pytest 夹具
    DELIVER,
    URL,
    everything,
    fake,
    headers,
)
from tests.fakes import browser_bridge
from tests.fakes.browser_bridge import FakeBridge
from tests.fakes.business_system import BASE_URL, SPEC_URL, FakeBusinessSystem
from tests.integration.credential_helpers import cap_for, login_app, owner, seed_chat_session
from tests.integration.worker_helpers import build_ctx

SECRET = "app-code-778899xyz"
TICKET = "bsec_demo00000001"
BODY = {
    "source": {"browser_secret": TICKET},
    "purpose": "把邮箱授权码设置到 Demo 系统",
    "deliver": DELIVER,
}


@pytest.fixture
def business(fake: FakeBusinessSystem) -> FakeBusinessSystem:  # noqa: F811 沿用直接投递的假业务系统
    return fake


@pytest.fixture
def bridge(monkeypatch: pytest.MonkeyPatch) -> FakeBridge:
    found = FakeBridge()
    found.add(TICKET, SECRET)
    browser_bridge.install(monkeypatch, found)
    return found


async def seed(
    db_session: AsyncSession,
    app: Any,
    *,
    key: bool = True,
    grant_bridge: bool = True,
    reached: bool = True,
    platform: str = "feishu",
) -> Any:
    bot, user, task, _ = await owner(db_session, reached=reached, platform=platform)
    if platform == "wecom":
        await login_app(db_session, "wecom")
    db_session.add_all(
        [
            BusinessSystem(
                key="stock",
                name="库存",
                base_url=BASE_URL,
                openapi_url=SPEC_URL,
                token_delivery="proxy",
                allowed_bot_ids=None,
            ),
            BusinessSystem(
                key="bridge",
                name="浏览器",
                token_delivery="mcp",
                mcp_url=browser_bridge.MCP_URL,
                browser_secrets_url=browser_bridge.BASE_URL,
                browser_secrets_key_enc=(
                    app.state.cipher.encrypt(
                        browser_bridge.KEY, browser_secret.secrets_key_aad("bridge")
                    )
                    if key
                    else None
                ),
                allowed_bot_ids=None,
            ),
        ]
    )
    await db_session.flush()
    db_session.add(BotSystemGrant(bot_id=bot.id, system_key="stock", allow_write=True))
    if grant_bridge:
        db_session.add(BotSystemGrant(bot_id=bot.id, system_key="bridge"))
    await db_session.commit()
    return bot, user, task


async def open_card(client: Any, app: Any, db_session: AsyncSession, **kw: Any) -> Any:
    bot, user, task = await seed(db_session, app, **kw)
    await seed_chat_session(db_session, bot, task)
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 202, r.text
    row = await db_session.scalar(select(CredentialRequest))
    assert row is not None
    return bot, user, task, row, r.json()["data"]


def elements(card: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if "tag" in node:
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(card)
    return found


async def test_open_sends_a_confirm_card_without_inputs(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    bot, user, task, row, data = await open_card(client, app, db_session)
    assert data["deliver"] is True and data["message"] == service.AGENT_NOTE_BROWSER
    form = await session_form(db_session)
    card = form.payload["card"]
    tags = {e["tag"] for e in elements(card)}
    assert "input" not in tags and "form" not in tags
    decisions = [
        b["behaviors"][0]["value"]["decision"] for b in elements(card) if b["tag"] == "button"
    ]
    assert decisions == [cards.CONFIRM_ACTION, cards.DECLINE_ACTION]
    shown = json.dumps(card, ensure_ascii=False)
    assert "标签由 AI 员工填写" in shown and "Demo 授权码" in shown
    assert "读取自页面：https://mail.example.com/settings" in shown
    assert "agent:demo" in shown and "浏览器会话 123" in shown
    assert "stock.setDemoSecret" in shown and "id=42" in shown and "note=家里的邮箱" in shown
    assert cards.EXPOSED_WARNING not in shown and "安全" not in shown.replace("安全取", "")
    # 卡片发到本人私聊，带上收件人复核。
    assert form.target["chat_id"] == "oc_private" and form.target["recipient_user_id"]
    # 只查看了元数据：带着服务密钥与本人令牌，没有兑换。
    assert bridge.calls("GET") == [browser_bridge.PREFIX + TICKET] and not bridge.calls("POST")
    sent = bridge.requests[0][2]
    assert sent["x-redeem-key"] == browser_bridge.KEY
    assert sent["authorization"].startswith("Bearer ")
    # 请求随票据一起过期；来源信息记在请求行上（不含值）。
    source = row.deliver["source"]
    assert source["browser_secret"] == TICKET and source["system"] == "bridge"
    assert row.expires_at <= utcnow() + timedelta(minutes=10, seconds=5)
    assert row.save is False and row.fields[0]["key"] == policy.BROWSER_SECRET_KEY
    # 同一张票据再发起：复用已发出的确认卡。
    again = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert again.status_code == 200 and again.json()["data"]["status"] == "already_pending"


async def session_form(db_session: AsyncSession) -> OutboxItem:
    form = await db_session.scalar(select(OutboxItem).where(OutboxItem.dedupe_key.like("%:form")))
    assert form is not None
    return form


async def test_the_card_warns_only_when_possibly_exposed(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    bridge.tickets[TICKET]["possibly_exposed"] = True
    await open_card(client, app, db_session)
    shown = json.dumps((await session_form(db_session)).payload, ensure_ascii=False)
    assert cards.EXPOSED_WARNING in shown


@pytest.mark.parametrize(
    ("setup", "status", "needle"),
    [
        ({"owner": "someone"}, 422, "browser_secret_gone"),
        ({"gone": True}, 422, "secret.capture"),
        ({"status": 403}, 409, "browser_secret_config"),
        ({"status": 503, "again": 503}, 503, "browser_secret_unavailable"),
        ({"key": False}, 409, "管理员"),
        ({"grant_bridge": False}, 409, "授权"),
        ({"reached": False}, 409, "私聊"),
        ({"body": {"fields": [{"key": "X_SECRET", "label": "x"}]}}, 422, "不能同时使用"),
        ({"body": {"source": {"browser_secret": "nope"}}}, 422, "source"),
    ],
)
async def test_open_refuses(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
    setup: dict[str, Any],
    status: int,
    needle: str,
) -> None:
    if "owner" in setup:
        bridge.tickets[TICKET]["owner"] = setup["owner"]
    if setup.get("gone"):
        bridge.tickets.clear()
    if "status" in setup:
        bridge.statuses = [setup["status"]] + ([setup["again"]] if "again" in setup else [])
    kw = {k: setup[k] for k in ("key", "grant_bridge", "reached") if k in setup}
    bot, user, task = await seed(db_session, app, **kw)
    r = await client.post(
        URL, json={**BODY, **setup.get("body", {})}, headers=headers(app, cap_for(bot, user, task))
    )
    assert r.status_code == status, r.text
    assert needle in r.text
    assert (await db_session.scalar(select(CredentialRequest))) is None


async def test_open_reissues_on_401_and_retries_503_once(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    bridge.statuses = [401, 503]
    await open_card(client, app, db_session)
    assert len(bridge.calls("GET")) == 3


async def run_job(db_session: AsyncSession, db_engine: Any, job: Task) -> Task:
    assert SECRET not in json.dumps(job.payload)
    job.status = "running"
    await db_session.commit()
    await CredentialDeliverHandler().run(build_ctx(db_engine, job))
    done = await db_session.get(Task, job.id, populate_existing=True)
    assert done is not None and done.status == "succeeded"
    return done


async def jobs(db_session: AsyncSession, *, discard: bool) -> list[Task]:
    found = (
        await db_session.scalars(
            select(Task).where(Task.kind == service.DELIVER_KIND).order_by(Task.id)
        )
    ).all()
    return [t for t in found if bool(t.payload.get("discard")) == discard]


def link_nonce(markdown: str) -> str:
    found = re.search(r"#confirm=([A-Za-z0-9_-]+)\)", markdown)
    assert found is not None, markdown
    return found.group(1)


async def confirm_on_web(client: Any, db_session: AsyncSession, user: Any, row: Any) -> Any:
    """企业微信请求在网页上确认：要带私聊链接里的一次性口令，只凭登录态和请求 ID 不行。"""
    await login_existing(client, db_session, user)
    got = (await client.get(f"/api/me/credential-requests/{row.id}")).json()["data"]
    assert got["browser_secret"]["confirm_on_web"] is True
    assert got["browser_secret"]["label"] == "Demo 授权码"
    assert any("标签由 AI 员工填写" in line for line in got["browser_secret"]["lines"])
    assert (
        got["browser_secret"]["warning"] is None and "stock.setDemoSecret" in got["deliver_details"]
    )
    # 浏览器取到的密钥没有表单可交。
    refused = await client.post(
        f"/api/me/credential-requests/{row.id}/submit", json={"values": {"BROWSER_SECRET": "x"}}
    )
    assert refused.status_code == 422
    nonce = link_nonce((await session_form(db_session)).payload["markdown"])
    url = f"/api/me/credential-requests/{row.id}/confirm"
    for bad in ({}, {"nonce": ""}, {"nonce": nonce[:-1] + ("A" if nonce[-1] != "A" else "B")}):
        denied = await client.post(url, json=bad)
        assert denied.status_code == 403, bad
    # 口令只存摘要，不进页面数据。
    assert nonce not in json.dumps(row.deliver) and nonce not in json.dumps(got)
    return await client.post(url, json={"nonce": nonce})


async def test_confirm_redeems_and_delivers_without_keeping_the_value(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    bot, user, task, row, _ = await open_card(client, app, db_session, platform="wecom")
    r = await confirm_on_web(client, db_session, user, row)
    assert r.status_code == 200 and "正在直接提交" in r.json()["data"]["message"]
    again = await client.post(f"/api/me/credential-requests/{row.id}/confirm", json={})
    assert again.status_code == 409
    await db_session.refresh(row)
    assert "confirm_nonce" not in row.deliver  # 用过即失效
    [job] = await jobs(db_session, discard=False)
    await run_job(db_session, db_engine, job)
    assert business.received == [{"note": "家里的邮箱", "secret": SECRET}]  # type: ignore[attr-defined]
    assert bridge.calls("POST") == [browser_bridge.PREFIX + TICKET + "/redeem"]
    await db_session.refresh(row)
    outcome = row.deliver["outcome"]
    assert outcome["ok"] is True and "[REDACTED]" in outcome["brief"]
    assert "redeeming_at" in row.deliver and "sending_at" in row.deliver
    calls = (await db_session.scalars(select(SystemCall))).all()
    assert [c.outcome for c in calls] == ["delivered_ok"]
    resume = await db_session.scalar(select(Task).where(Task.kind == service.RESUME_KIND))
    assert resume is not None and row.resume_task_id == resume.id
    said = cards.delivered_resume_text(row.deliver, "帮我设置")
    assert "确认卡" in said and "HTTP 200" in said and SECRET not in said
    # 用上了的票据不再作废；值不在任何表里。
    assert await jobs(db_session, discard=True) == []
    dumped = await everything(db_session)
    assert SECRET not in dumped
    actions = [r[0] for r in await db_session.execute(text("SELECT action FROM audit_logs"))]
    assert "personal_credential.confirmed" in actions
    assert "personal_credential.delivered" in actions


async def test_a_gone_ticket_is_not_sent_and_asks_to_capture_again(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    bot, user, task, row, _ = await open_card(client, app, db_session)
    async with app.state.session_factory() as s:
        assert (await service.confirm(s, row.id, actor_id=user.id, via_card=True)).status == "saved"
        await s.commit()
    bridge.tickets.clear()  # 已过期（超过 10 分钟）
    [job] = await jobs(db_session, discard=False)
    await run_job(db_session, db_engine, job)
    assert business.received == []  # type: ignore[attr-defined]
    await db_session.refresh(row)
    outcome = row.deliver["outcome"]
    assert outcome["error"] == "browser_secret_gone" and outcome["maybe_sent"] is False
    said = cards.delivered_resume_text(row.deliver, "帮我设置")
    assert "secret.capture" in said
    assert "没有提交" in cards.result_line(":", outcome)


async def test_a_config_error_is_reported_without_capture_hint(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    bot, user, task, row, _ = await open_card(client, app, db_session)
    async with app.state.session_factory() as s:
        await service.confirm(s, row.id, actor_id=user.id, via_card=True)
        await s.commit()
    bridge.statuses = [403]
    [job] = await jobs(db_session, discard=False)
    await run_job(db_session, db_engine, job)
    await db_session.refresh(row)
    outcome = row.deliver["outcome"]
    assert outcome["error"] == "browser_secret_config" and business.received == []  # type: ignore[attr-defined]
    said = cards.delivered_resume_text(row.deliver)
    assert "管理员" in said and "secret.capture" not in said
    # 没走到投递：收尾时排上作废。
    [discard] = await jobs(db_session, discard=True)
    await run_job(db_session, db_engine, discard)
    assert bridge.calls("DELETE") == [browser_bridge.PREFIX + TICKET]


async def test_a_failed_recheck_discards_without_redeeming(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    bot, user, task, row, _ = await open_card(client, app, db_session)
    async with app.state.session_factory() as s:
        await service.confirm(s, row.id, actor_id=user.id, via_card=True)
        await s.commit()
    await db_session.execute(
        text(
            "UPDATE credential_requests SET deliver = deliver || "
            """'{"op_digest": "changed"}'::jsonb"""
        )
    )
    await db_session.commit()
    [job] = await jobs(db_session, discard=False)
    await run_job(db_session, db_engine, job)
    assert not bridge.calls("POST")
    await db_session.refresh(row)
    assert row.deliver["outcome"]["error"] == "operation_changed"
    [discard] = await jobs(db_session, discard=True)
    await run_job(db_session, db_engine, discard)
    assert bridge.calls("DELETE") and TICKET not in bridge.tickets


async def test_cancel_discards_the_ticket(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    bot, user, task, row, _ = await open_card(client, app, db_session)
    await login_existing(client, db_session, user)
    r = await client.post(f"/api/me/credential-requests/{row.id}/cancel", json={})
    assert r.status_code == 200 and r.json()["data"]["status"] == "declined"
    await db_session.refresh(row)
    assert row.status == "cancelled"
    assert await jobs(db_session, discard=False) == []
    [discard] = await jobs(db_session, discard=True)
    await run_job(db_session, db_engine, discard)
    assert bridge.calls("DELETE") == [browser_bridge.PREFIX + TICKET]
    assert not bridge.calls("POST") and business.received == []  # type: ignore[attr-defined]
    late = await client.post(f"/api/me/credential-requests/{row.id}/confirm", json={})
    assert late.status_code == 410


async def test_expiry_discards_the_ticket(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    bot, user, task, row, _ = await open_card(client, app, db_session)
    assert await service.expire_due(db_session, row.expires_at + timedelta(seconds=1)) == 1
    await db_session.commit()
    [discard] = await jobs(db_session, discard=True)
    await run_job(db_session, db_engine, discard)
    assert bridge.calls("DELETE") == [browser_bridge.PREFIX + TICKET]


async def test_only_the_owner_can_confirm(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    import uuid

    bot, user, task, row, _ = await open_card(client, app, db_session)
    async with app.state.session_factory() as s:
        with pytest.raises(CredentialError) as err:
            await service.confirm(s, row.id, actor_id=uuid.uuid4())
    assert err.value.code == "forbidden"


async def click(db_session: AsyncSession, app: Any, bot: Any, row: Any, decision: str) -> Task:
    import uuid

    from coreman.core.bus import tasks
    from coreman.core.bus.tasks import NewTask
    from coreman.core.db.models import InboundEvent

    action = {
        "task_id": policy.card_task_id(row.id),
        "card_type": "credential",
        "sealed": app.state.cipher.encrypt("{}", policy.sealed_aad(row.id)),
        "decision": decision,
    }
    ev = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="group",
        chat_id="oc_private",
        sender_platform_user_id="owner_pid",
        sender_open_id="ou_owner",
        reply_context={"chat_id": "oc_private", "message_id": "om_form"},
        payload={"card_action": action, "raw": {"event": {"action": {"form_value": {}}}}},
    )
    db_session.add(ev)
    await db_session.flush()
    job = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind="card_action",
            lane="fast",
            payload={"card_action": action, "platform_user_id": "owner_pid"},
            session_key="oc_private",
            inbound_event_id=ev.id,
            dedupe_key=f"click:{ev.id}",
        ),
    )
    assert job is not None
    job.status = "running"
    await db_session.commit()
    return job


@pytest.mark.parametrize("decision", ["confirm", "decline"])
async def test_feishu_card_buttons_confirm_or_decline(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
    decision: str,
) -> None:
    from coreman.runtime.worker.card_actions import CardActionHandler

    bot, user, task, row, _ = await open_card(client, app, db_session)
    form = await session_form(db_session)
    form.status = "sent"
    form.payload = {**form.payload, "_feishu_message_id": "om_form"}
    await db_session.commit()
    job = await click(db_session, app, bot, row, decision)
    await CardActionHandler().run(build_ctx(db_engine, job))
    done = await db_session.get(Task, job.id, populate_existing=True)
    assert done is not None
    await db_session.refresh(row)
    if decision == "confirm":
        assert done.result == {"card": "saved"} and row.status == "submitted"
        assert len(await jobs(db_session, discard=False)) == 1
    else:
        assert done.result == {"card": "declined"} and row.status == "cancelled"
        assert len(await jobs(db_session, discard=True)) == 1
    updated = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id.desc())
    )
    assert updated is not None and SECRET not in json.dumps(updated.payload)


async def test_feishu_requests_cannot_be_confirmed_on_the_web(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    # agent 操控着本人的浏览器，可能带着本人的网页登录态：飞书请求只认卡片按钮。
    bot, user, task, row, _ = await open_card(client, app, db_session)
    assert "confirm_nonce" not in row.deliver
    await login_existing(client, db_session, user)
    got = (await client.get(f"/api/me/credential-requests/{row.id}")).json()["data"]
    assert got["browser_secret"]["confirm_on_web"] is False
    for body in ({}, {"nonce": "anything"}):
        r = await client.post(f"/api/me/credential-requests/{row.id}/confirm", json=body)
        assert r.status_code == 403 and "确认卡" in r.text
    await db_session.refresh(row)
    assert row.status == "open" and await jobs(db_session, discard=False) == []


async def test_wecom_link_shows_the_origin_and_carries_a_nonce(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    await open_card(client, app, db_session, platform="wecom")
    markdown = (await session_form(db_session)).payload["markdown"]
    assert "读取自页面：`https://mail.example.com/settings`" in markdown
    assert link_nonce(markdown)


@pytest.mark.parametrize("agent", [None, "", "someone"])
async def test_open_refuses_tickets_not_captured_by_an_agent(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
    agent: str | None,
) -> None:
    if agent is None:
        del bridge.tickets[TICKET]["agent"]
    else:
        bridge.tickets[TICKET]["agent"] = agent
    bot, user, task = await seed(db_session, app)
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 422 and "不是 AI 员工取到的" in r.text
    assert (await db_session.scalar(select(CredentialRequest))) is None


async def test_a_pending_ticket_is_not_reused_by_another_conversation_or_target(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    import uuid

    bot, user, task, row, _ = await open_card(client, app, db_session)
    other = cap_for(bot, user, task, relay_session_id=uuid.uuid4())
    r = await client.post(URL, json=BODY, headers=headers(app, other))
    assert r.status_code == 409 and "browser_secret_in_use" in r.text
    moved = {**BODY, "deliver": {**DELIVER, "body": {"note": "另一个邮箱"}}}
    r = await client.post(URL, json=moved, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 409 and "browser_secret_in_use" in r.text
    assert len((await db_session.scalars(select(CredentialRequest))).all()) == 1


async def test_open_finds_the_ticket_on_whichever_bridge_has_it(
    monkeypatch: pytest.MonkeyPatch,
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: FakeBusinessSystem,
) -> None:
    first, second = FakeBridge(), FakeBridge()
    second.add(TICKET, SECRET)
    browser_bridge.install(monkeypatch, first, {"second-bridge.demo.svc": second})
    bot, user, task = await seed(db_session, app)
    db_session.add(
        BusinessSystem(
            key="bridge2",
            name="第二个浏览器",
            token_delivery="mcp",
            mcp_url="https://bridge2.example.com/mcp",
            browser_secrets_url="http://second-bridge.demo.svc",
            browser_secrets_key_enc=app.state.cipher.encrypt(
                browser_bridge.KEY, browser_secret.secrets_key_aad("bridge2")
            ),
            allowed_bot_ids=None,
        )
    )
    await db_session.flush()
    db_session.add(BotSystemGrant(bot_id=bot.id, system_key="bridge2"))
    await db_session.commit()
    await seed_chat_session(db_session, bot, task)
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 202, r.text
    row = await db_session.scalar(select(CredentialRequest))
    assert row is not None and row.deliver["source"]["system"] == "bridge2"
    assert first.calls("GET") and second.calls("GET")


async def test_confirm_that_cannot_be_queued_fails_and_discards(
    monkeypatch: pytest.MonkeyPatch,
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    from coreman.core.bus import tasks

    bot, user, task, row, _ = await open_card(client, app, db_session)
    real = tasks.enqueue

    async def no_deliver(session: Any, new: Any) -> Any:
        if new.kind == service.DELIVER_KIND and not new.payload.get("discard"):
            return None
        return await real(session, new)

    monkeypatch.setattr(tasks, "enqueue", no_deliver)
    async with app.state.session_factory() as s:
        result = await service.confirm(s, row.id, actor_id=user.id, via_card=True)
        await s.commit()
    assert result.status == "failed"
    await db_session.refresh(row)
    assert row.status == "cancelled"
    assert len(await jobs(db_session, discard=True)) == 1
    said = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("%:confirm-failed"))
    )
    assert said is not None and "没有提交" in said.payload["markdown"]


async def test_a_request_settled_during_redeem_is_not_sent(
    monkeypatch: pytest.MonkeyPatch,
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    business: FakeBusinessSystem,
    bridge: FakeBridge,
) -> None:
    # 兑换期间巡检已记了结果：锁住重读后发现不是自己的，不投递、不再记第二次结果。
    bot, user, task, row, _ = await open_card(client, app, db_session)
    async with app.state.session_factory() as s:
        await service.confirm(s, row.id, actor_id=user.id, via_card=True)
        await s.commit()
    real = browser_secret.redeem

    async def redeem_then_settle(*args: Any, **kwargs: Any) -> Any:
        found = await real(*args, **kwargs)
        async with app.state.session_factory() as other:
            await other.execute(
                text(
                    "UPDATE credential_requests SET deliver = deliver || "
                    """'{"outcome": {"ok": false, "error": "lost_delivery"}}'::jsonb"""
                )
            )
            await other.commit()
        return found

    monkeypatch.setattr(browser_secret, "redeem", redeem_then_settle)
    [job] = await jobs(db_session, discard=False)
    await run_job(db_session, db_engine, job)
    assert business.received == []  # type: ignore[attr-defined]
    await db_session.refresh(row)
    assert row.deliver["outcome"]["error"] == "lost_delivery"
    assert "sending_at" not in row.deliver
    actions = [r[0] for r in await db_session.execute(text("SELECT action FROM audit_logs"))]
    assert "personal_credential.delivered" not in actions
