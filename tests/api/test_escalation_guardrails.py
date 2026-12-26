"""求助接口的边界：没有求助权限的调用方、问不到的接收人，以及附件中断后请对方重发。"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.db.models import ApiClient, Escalation, OutboxItem, Task, User, UserIdentity
from coreman.core.db.session import make_session_factory
from coreman.core.escalations.media_recovery import recover
from coreman.core.platforms.wecom import WeComClient
from coreman.runtime.scheduler.notifications import deliver_one
from tests.api.test_escalations import callback_body, setup
from tests.unit.test_callback_crypto import encrypted_message

INFRA = "/api/infra/escalations"
RESEND = "媒体处理未完成，请重新发送或用文字回复"


async def ask(client: httpx.AsyncClient, bot_key: str, **extra: Any) -> dict[str, Any]:
    body = {"bot_key": bot_key, "to_user_id": "recipient", "question": "请给附件", **extra}
    r = await client.post(INFRA, json=body)
    assert r.status_code == 200, r.text
    data: dict[str, Any] = r.json()["data"]
    return data


async def all_sent(session: AsyncSession) -> None:
    """求助通知都已送达：之后对方才回复得了。"""
    await session.execute(update(OutboxItem).values(status="sent"))
    await session.commit()


async def state(session: AsyncSession) -> list[tuple[Any, ...]]:
    """求助和待发通知的全部内容：调用前后一致才算没有任何效果。"""
    rows = await session.execute(
        select(
            Escalation.escalation_id,
            Escalation.status,
            Escalation.rounds,
            Escalation.replies,
            Escalation.followup_questions,
            Escalation.resolution,
            Escalation.last_polled_at,
        ).order_by(Escalation.id)
    )
    sent = await session.execute(select(OutboxItem.dedupe_key).order_by(OutboxItem.id))
    found = [tuple(r) for r in rows] + [tuple(r) for r in sent]
    await session.commit()
    return found


# 调用方权限 -------------------------------------------------------------------------------------


async def test_a_signed_caller_without_the_escalation_scope_is_refused_everywhere(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, _, app, _ = await setup(client, db_session)
    data = await ask(client, bot.bot_key)
    await all_sent(db_session)
    query, raw = callback_body(app)
    assert (
        await client.post(f"/api/callbacks/wecom/{app.id}", params=query, content=raw)
    ).status_code == 200
    caller = await db_session.get_one(ApiClient, "esc")
    caller.scopes = ["notify"]
    await db_session.commit()
    before = await state(db_session)

    question = {"bot_key": bot.bot_key, "to_user_id": "recipient", "question": "另一个问题"}
    old, new = f"/api/escalation/{data['group_id']}", f"{INFRA}/{data['group_id']}"
    calls: list[tuple[str, str, dict[str, Any] | None]] = [
        ("POST", INFRA, question),
        ("POST", "/api/escalation/create", question),
        ("GET", new, None),
        ("GET", f"{old}/poll", None),
        ("POST", f"{new}/followup", {"question": "补充一下"}),
        ("POST", f"{old}/followup", {"question": "补充一下"}),
        ("POST", f"{new}/resolve", {"resolution": "agent"}),
        ("POST", f"{old}/resolve", {"resolution": "agent"}),
        ("POST", f"{new}/cancel", None),
        ("POST", f"{old}/cancel", None),
    ]
    for method, path, body in calls:
        r = await client.request(method, path, json=body)
        assert r.status_code == 403 and "没有求助权限" in r.text, (path, r.text)
    assert await state(db_session) == before

    # 只差这一项权限：加回来之后同一套签名照常可用。
    caller = await db_session.get_one(ApiClient, "esc", populate_existing=True)
    caller.scopes = ["notify", "escalations"]
    await db_session.commit()
    polled = await client.get(new)
    assert polled.status_code == 200 and polled.json()["data"]["status"] == "replied"


# 接收人 -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("selector", ["targets", "target_user_ids"])
@pytest.mark.parametrize("problem", ["missing", "disabled", "other_platform", "bootstrap"])
async def test_one_unreachable_recipient_rejects_the_whole_request(
    client: httpx.AsyncClient, db_session: AsyncSession, problem: str, selector: str
) -> None:
    """有一位问不到就整单拒绝：少问了人还报成功，调用方会一直等一个没被问到的人。"""
    bot, recipient, _, _ = await setup(client, db_session)
    other_id = uuid.uuid4()
    if problem != "missing":
        other = User(
            id=other_id,
            login_name="colleague",
            display_name="同事",
            status="disabled" if problem == "disabled" else "active",
            source="bootstrap" if problem == "bootstrap" else "sync",
        )
        db_session.add(other)
        await db_session.flush()
        platform = "feishu" if problem == "other_platform" else "wecom"
        db_session.add(
            UserIdentity(user_id=other_id, platform=platform, platform_user_id="colleague")
        )
        await db_session.commit()
    chosen: dict[str, Any] = (
        {"targets": [{"to_user_id": "recipient"}, {"to_user_id": "colleague"}]}
        if selector == "targets"
        else {"target_user_ids": [str(recipient.id), str(other_id)]}
    )
    r = await client.post(INFRA, json={"bot_key": bot.bot_key, "question": "谁知道？", **chosen})
    assert r.status_code == 422, r.text
    assert "部分接收人不存在、停用或未绑定" in r.json()["message"]
    assert await state(db_session) == []


@pytest.mark.parametrize("selector", ["targets", "target_user_ids"])
async def test_naming_the_same_recipient_twice_asks_once(
    client: httpx.AsyncClient, db_session: AsyncSession, selector: str
) -> None:
    """重复指定同一个人不算少问了人。"""
    bot, recipient, _, _ = await setup(client, db_session)
    one: Any = {"to_user_id": "recipient"} if selector == "targets" else str(recipient.id)
    body = {"bot_key": bot.bot_key, "question": "谁知道？", selector: [one, one]}
    r = await client.post(INFRA, json=body)
    assert r.status_code == 200, r.text
    assert [e["to_user_id"] for e in r.json()["data"]["escalations"]] == ["recipient"]


# 附件处理中断 -----------------------------------------------------------------------------------


async def reply_with_a_file(
    client: httpx.AsyncClient, app: Any, *, message: str = "file-1"
) -> None:
    now = str(int(datetime.now(UTC).timestamp()))
    plain = (
        f"<xml><ToUserName>ww-test</ToUserName><AgentID>{app.app_id}</AgentID>"
        "<FromUserName>recipient</FromUserName><MsgType>file</MsgType><MediaId>media-1</MediaId>"
        f"<MsgId>{message}</MsgId><CreateTime>{now}</CreateTime></xml>"
    )
    encrypted, _ = encrypted_message(plain.encode())
    parts = sorted(("token", now, "nonce", encrypted))
    r = await client.post(
        f"/api/callbacks/wecom/{app.id}",
        params={
            "msg_signature": hashlib.sha1("".join(parts).encode()).hexdigest(),
            "timestamp": now,
            "nonce": "nonce",
        },
        content=f"<xml><Encrypt>{encrypted}</Encrypt></xml>",
    )
    assert r.status_code == 200, r.text


async def interrupted(session: AsyncSession, *, status: str) -> None:
    """下载附件的那个任务没做完就结束了。"""
    unfinished = select(Task).where(Task.kind == "escalation_media", Task.status.in_(tasks.OPEN))
    job = (await session.scalars(unfinished)).one()
    await tasks.finish(session, job.id, status=status, error_code="worker_lost")
    await session.commit()


async def resend_requests(session: AsyncSession) -> list[OutboxItem]:
    items = await session.scalars(select(OutboxItem).order_by(OutboxItem.id))
    return [item for item in items if RESEND in str(item.payload.get("content"))]


async def test_the_sender_is_asked_once_to_resend_an_interrupted_attachment(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, _, app, cipher = await setup(client, db_session)
    data = await ask(client, bot.bot_key)
    await all_sent(db_session)
    await reply_with_a_file(client, app)
    await interrupted(db_session, status="failed")
    for handled in (1, 0):
        assert await recover(db_session, datetime.now(UTC)) == handled
        await db_session.commit()

    delivered: list[tuple[str, str]] = []

    async def send_message(self: WeComClient, *, user_id: str, content: str, **_: Any) -> None:
        delivered.append((user_id, content))

    monkeypatch.setattr(WeComClient, "send_message", send_message)
    factory = make_session_factory(db_engine)
    while await deliver_one(factory, cipher):
        pass
    assert [(user, RESEND in content) for user, content in delivered] == [("recipient", True)]
    polled = (await client.get(f"{INFRA}/{data['group_id']}")).json()["data"]
    assert polled["replies"][0]["media"]["status"] == "failed"


async def test_each_interrupted_attachment_is_asked_for_again_even_after_a_followup(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """追问之后求助又回到等回复；之前没收到的附件、重发后又断的附件，都要各说一次。"""
    bot, _, app, _ = await setup(client, db_session)
    data = await ask(client, bot.bot_key)
    await all_sent(db_session)
    await reply_with_a_file(client, app)
    r = await client.post(f"{INFRA}/{data['group_id']}/followup", json={"question": "哪一版？"})
    assert r.status_code == 200 and r.json()["data"]["status"] == "pending", r.text
    await all_sent(db_session)
    await interrupted(db_session, status="failed")
    assert await recover(db_session, datetime.now(UTC)) == 1
    await db_session.commit()
    assert len(await resend_requests(db_session)) == 1

    await all_sent(db_session)
    await reply_with_a_file(client, app, message="file-2")
    await interrupted(db_session, status="failed")
    assert await recover(db_session, datetime.now(UTC)) == 1
    await db_session.commit()
    assert len(await resend_requests(db_session)) == 2


@pytest.mark.parametrize("ended", ["download_cancelled", "escalation_cancelled"])
async def test_nobody_is_asked_to_resend_once_it_was_called_off(
    client: httpx.AsyncClient, db_session: AsyncSession, ended: str
) -> None:
    bot, _, app, _ = await setup(client, db_session)
    data = await ask(client, bot.bot_key)
    await all_sent(db_session)
    await reply_with_a_file(client, app)
    if ended == "escalation_cancelled":
        assert (await client.post(f"{INFRA}/{data['group_id']}/cancel")).status_code == 200
    await interrupted(db_session, status="cancelled" if ended == "download_cancelled" else "failed")
    assert await recover(db_session, datetime.now(UTC)) == 1
    await db_session.commit()
    assert await resend_requests(db_session) == []
