"""点了提交或允许之后情况有变：对外的动作做没做、做到哪一步，要照实告诉用户，也不重做第二遍。"""

from __future__ import annotations

import copy
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import sealed
from coreman.core.auth.token_providers import IssuedToken, TokenProviderError
from coreman.core.bus import tasks
from coreman.core.db.models import (
    BusinessSystem,
    ChatSession,
    InboundEvent,
    InteractionState,
    OutboxItem,
    Task,
)
from coreman.core.feishu_personal import browser_files
from coreman.core.personal_credentials import service
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.card_actions import CardActionHandler
from coreman.runtime.worker.credential_deliver import CredentialDeliverHandler
from coreman.runtime.worker.credential_resume import CredentialResumeHandler
from tests.api.test_credential_deliver import (
    SECRET,
    delivered_request,
    everything,
    fake,  # noqa: F401
    notice_of,
    run_delivery,
)
from tests.api.test_feishu_personal import URL, headers, rpc, setup, value
from tests.fakes.business_system import FakeBusinessSystem
from tests.fakes.fake_relay import FakeRelay
from tests.integration.worker_helpers import build_ctx

# ---- 密钥直接投递 ------------------------------------------------------------------


@pytest.mark.parametrize("change", ["bot_disabled", "member_disabled", "no_identity"])
async def test_a_secret_is_not_sent_once_the_member_or_bot_is_gone(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: FakeBusinessSystem,  # noqa: F811
    change: str,
) -> None:
    """提交表单和真正投递之间，管理员停用了员工或本人，或者本人在业务系统里没了身份。"""
    bot, user, _, row = await delivered_request(client, app, db_session, session=False)
    if change == "bot_disabled":
        bot.enabled = False
    elif change == "member_disabled":
        user.status = "disabled"
    else:
        user.email = None
    await db_session.commit()

    done = await run_delivery(db_session, db_engine, row)
    assert fake.received == []  # type: ignore[attr-defined]
    assert done.result == {"delivered": "member_unavailable"}
    await db_session.refresh(row)
    outcome = row.deliver["outcome"]
    assert (outcome["error"], outcome["maybe_sent"]) == ("member_unavailable", False)
    # 没用上的值当场擦掉，不留在库里。
    assert row.handoff_enc is None and SECRET not in await everything(db_session)
    said = await notice_of(db_session, row)
    assert said.startswith("没有提交") and "账号不可用" in said


async def test_a_platform_error_after_sending_says_it_may_have_taken_effect(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: FakeBusinessSystem,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, _, _, row = await delivered_request(client, app, db_session, session=False)

    def broken(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        fake.received.append(body)  # type: ignore[attr-defined]
        raise RuntimeError(f"boom while handling {body['secret']}")

    fake.routes[("PUT", "/api/stock/secrets/42")] = broken
    job = await run_delivery(db_session, db_engine, row)
    assert len(fake.received) == 1  # type: ignore[attr-defined]
    await db_session.refresh(row)
    outcome = row.deliver["outcome"]
    assert (outcome["error"], outcome["maybe_sent"]) == ("platform_error", True)
    assert "不确定请求有没有发出" in outcome["brief"]
    said = await notice_of(db_session, row)
    assert "可能已经生效" in said and "先到业务系统里核对" in said and "没有提交" not in said
    # 出错的原话里带着值：库里、日志里都不能有。
    assert SECRET not in await everything(db_session)
    assert "credential_deliver_failed" in caplog.text and "778899" not in caplog.text

    # 任务被放回来再跑一遍：不会再提交一次。
    job.status = "running"
    await db_session.commit()
    await CredentialDeliverHandler().run(build_ctx(db_engine, job))
    assert len(fake.received) == 1  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("change", "tail"),
    [
        ("bot_disabled", "没能继续之前的任务，需要时请重新发起。"),
        ("session_reset", "对话已重置，请重新发起刚才的请求。"),
    ],
)
async def test_a_sent_secret_is_reported_first_when_the_task_cannot_go_on(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: FakeBusinessSystem,  # noqa: F811
    change: str,
    tail: str,
) -> None:
    bot, _, task, row = await delivered_request(client, app, db_session)
    await run_delivery(db_session, db_engine, row)
    resume = await db_session.scalar(select(Task).where(Task.kind == service.RESUME_KIND))
    assert resume is not None
    resume.status = "running"
    if change == "bot_disabled":
        bot.enabled = False
    else:
        chat = await db_session.get(ChatSession, (bot.id, task.session_key))
        assert chat is not None
        chat.relay_session_id = uuid.uuid4()
    await db_session.commit()

    relay = FakeRelay("normal")
    ctx = build_ctx(db_engine, resume, relay_client_factory=lambda _: relay.client())
    await CredentialResumeHandler().run(ctx)
    assert relay.requests == []
    notice = await db_session.scalar(
        select(OutboxItem).where(
            OutboxItem.dedupe_key == f"credential-request:{row.id}:resume-skipped"
        )
    )
    assert notice is not None and notice.target == {"chat_id": row.delivery_chat_id}
    # 先说值已经交出去了，再说为什么没接着做；不能说成「已保存」让他再填一次。
    said = notice.payload["markdown"]
    assert said == f"已提交给「库存」的「设置 Demo 密码」，成功（HTTP 200）。{tail}"


# ---- 个人文件授权 ------------------------------------------------------------------


async def _consent_card(
    client: Any,
    app: Any,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    after_click: Callable[[], Awaitable[dict[str, Any]]],
    *,
    sign_ins: int = 99,
) -> tuple[Task, list[dict[str, Any]], list[str]]:
    """员工要读本人电脑上的文件，授权卡已经发出。

    `after_click` 决定点按钮之后远端怎么回；`sign_ins` 是签发方还能给几次令牌。
    返回发起的任务、「允许」与「拒绝」两个按钮的内容、远端收到的调用。
    """
    monkeypatch.setenv("PRIVATE_MCP_FILES_V2", "true")
    monkeypatch.setenv("PRIVATE_MCP_SYSTEM_KEY", "files")
    monkeypatch.setenv("PRIVATE_MCP_TURN_KEY", "k" * 32)
    bot, user, task = await setup(session, app)
    user.email = "ana@example.org"
    session.add(
        BusinessSystem(
            key="files",
            name="BrowserFiles",
            environment="test",
            token_delivery="mcp",
            token_provider="sso",
            token_audience="mcp",
            mcp_url="https://example.org/mcp",
            default_for_all_bots=True,
        )
    )
    event = await session.get(InboundEvent, task.inbound_event_id)
    assert event is not None
    payload = copy.deepcopy(event.payload)
    payload["raw"]["header"]["event_type"] = "im.message.receive_v1"
    event.payload = payload
    await session.commit()
    calls: list[str] = []
    issued: list[int] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[1]
        calls.append(name)
        if len(calls) > 1:
            data = await after_click()
        else:
            data = {
                "state": "personal_consent_required",
                "kind": "consent",
                "request_id": "req1",
                "expires_at_utc": (utcnow() + timedelta(minutes=5)).isoformat(),
                "device": "Mac",
                "file_name": "salary.csv",
                "purpose": "预览",
            }
        return httpx.Response(200, json=data if "code" in data else {"code": 0, "data": data})

    async def issue(*_: Any, **__: Any) -> IssuedToken:
        issued.append(1)
        if len(issued) > sign_ins:
            raise TokenProviderError("provider_unavailable")
        return IssuedToken("test.payload.signature", 300, int(time.time()) + 300, "bearer")

    monkeypatch.setattr(browser_files.service, "issue_short_token", issue)
    monkeypatch.setattr(
        browser_files.mcp_client,
        "make_http",
        lambda *_, **__: httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    params = {"tool": "personal_file_list", "arguments": {}}
    asked = value(
        await client.post(
            URL, headers=await headers(app, task, user), json=rpc(browser_files.TOOL, params)
        )
    )
    assert asked["state"] in browser_files.CHALLENGES
    task.status = "succeeded"
    card = (await session.scalars(select(OutboxItem))).one()
    await sealed.open_row(session, card)
    card.status = "sent"
    card.payload = {**card.payload, "_feishu_message_id": "om_card"}
    await session.commit()
    buttons = [e for e in card.payload["card"]["body"]["elements"] if e["tag"] == "button"]
    return task, [button["behaviors"][0]["value"] for button in buttons[:2]], calls


async def _click(
    app: Any, engine: AsyncEngine, session: AsyncSession, task: Task, action: dict[str, Any]
) -> str:
    """本人在授权卡上点一个按钮；返回这次点击记下的结果。"""
    where = {"open_chat_id": task.session_key, "open_message_id": "om_card"}
    event = InboundEvent(
        bot_id=task.bot_id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="single",
        chat_id=task.session_key,
        sender_platform_user_id="human",
        sender_open_id="ou_human",
        reply_context={"chat_id": task.session_key, "message_id": "om_card"},
        payload={
            "raw": {
                "header": {
                    "event_type": "card.action.trigger",
                    "app_id": "cli_test",
                    "tenant_key": "tenant-test",
                },
                "event": {
                    "operator": {"user_id": "human", "open_id": "ou_human"},
                    "context": where,
                    "action": {"value": action},
                },
            }
        },
    )
    session.add(event)
    await session.flush()
    click = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=task.bot_id,
            kind="card_action",
            lane="fast",
            payload={"card_action": action, "platform_user_id": "human"},
            session_key=task.session_key,
            inbound_event_id=event.id,
        ),
    )
    assert click is not None
    click.status = "running"
    await session.commit()
    ctx = build_ctx(engine, click)
    ctx.cipher = app.state.cipher
    await CardActionHandler().run(ctx)
    done = await session.get(Task, click.id, populate_existing=True)
    assert done is not None and done.status == "succeeded" and done.result is not None
    return str(done.result["card"])


@pytest.mark.parametrize(
    "trouble",
    ["not_sent", "decision_lost", "device_offline", "access_revoked", "sign_in_lost"],
)
async def test_a_file_permission_that_breaks_halfway_is_shown_as_unconfirmed(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    trouble: str,
) -> None:
    async def after_click() -> dict[str, Any]:
        if trouble == "decision_lost":
            raise httpx.ReadError("connection reset while opening salary.csv")
        if trouble == "device_offline":
            return {"code": 1, "error": "device_offline", "message": "offline: salary.csv"}
        if trouble == "access_revoked":
            # 本人点允许的同时，管理员停用了这个系统。
            async with app.state.session_factory() as session:
                system = await session.get(BusinessSystem, "files")
                system.enabled = False
                await session.commit()
        return {"state": "allowed", "kind": "consent"}

    # 签发方在点允许时、或在之后真正去读文件时已经不可用。
    sign_ins = {"not_sent": 1, "sign_in_lost": 2}.get(trouble, 99)
    task, (allow, _), calls = await _consent_card(
        client, app, db_session, monkeypatch, after_click, sign_ins=sign_ins
    )
    assert await _click(app, db_engine, db_session, task, allow) == "unknown"

    # 卡片不再停在等待，也不能说成「已允许，继续处理」：后面什么都不会发生。
    shown = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    assert shown is not None
    text = json.dumps(shown.payload["card"], ensure_ascii=False)
    assert "授权结果未确认" in text and "已允许" not in text
    queued = select(Task).where(Task.kind == "chat", Task.id != task.id)
    assert (await db_session.scalars(queued)).all() == []
    assert "salary.csv" not in caplog.text

    # 这张卡已经用掉：再点一次不会把同一个动作再做一遍。
    state = (await db_session.scalars(select(InteractionState))).one()
    assert state.status == "submitted" and "enc" not in state.state
    assert await _click(app, db_engine, db_session, task, allow) == "ignored"
    decided = [] if trouble == "not_sent" else ["personal_file_decide"]
    assert calls == ["personal_file_list", *decided]


async def test_a_refusal_the_other_side_took_as_allowed_is_shown_as_unconfirmed(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本人点了拒绝，那边却说已经允许（在别处先点过）：两边对不上，让他去核对。"""

    async def after_click() -> dict[str, Any]:
        return {"state": "allowed", "kind": "consent"}

    task, (_, deny), calls = await _consent_card(client, app, db_session, monkeypatch, after_click)
    assert await _click(app, db_engine, db_session, task, deny) == "unknown"
    shown = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    assert shown is not None
    text = json.dumps(shown.payload["card"], ensure_ascii=False)
    assert "授权结果未确认" in text and "已允许" not in text and "已拒绝" not in text
    # 拒绝过的文件不去读，也不接着做。
    assert calls == ["personal_file_list", "personal_file_decide"]
    queued = select(Task).where(Task.kind == "chat", Task.id != task.id)
    assert (await db_session.scalars(queued)).all() == []
