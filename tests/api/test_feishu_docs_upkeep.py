"""群文档的后台收尾：替大家查授权结果时各算各的，放行记录按期清理。"""

import json
import uuid
from datetime import timedelta

import httpx
import pytest
import respx
from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.db.models import (
    FeishuAuthWait,
    FeishuDocConsent,
    FeishuPersonalGrant,
    Task,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_docs import resume
from coreman.core.feishu_personal import service
from coreman.core.timeutils import utcnow
from coreman.runtime.scheduler import reaper
from tests.api.test_feishu_group_docs import DOC, OPEN, READ_SCOPES, group
from tests.api.test_feishu_personal import grant, setup
from tests.integration.test_chat_handler import chat_task


async def waiting(db_session, app, bot, user, task, *, who, asked_at):
    """who 已经收到授权链接、还没查到结果；他的那一轮结束了，等授权完成后续接。"""
    row = await grant(db_session, app, bot, user, platform_user_id=who, open_id=f"ou_{who}")
    row.status, row.token_enc = "pending", None
    row.authorization_level = "all"
    row.requested_scopes = READ_SCOPES
    row.pending_expires_at = utcnow() + timedelta(minutes=10)
    row.next_poll_at = None
    await db_session.flush()
    row.pending_enc = app.state.cipher.encrypt(
        json.dumps({"device_code": f"device-{who}", "url": "https://accounts.feishu.cn/verify"}),
        service._aad(row, "pending_enc"),
    )
    wait = FeishuAuthWait(
        bot_id=bot.id,
        user_id=user.id,
        chat_id="oc_group",
        origin_task_id=task.id,
        need="general",
        status="waiting",
        expires_at=utcnow() + resume.AWAIT_TTL,
        created_at=asked_at,
    )
    db_session.add(wait)
    await tasks.finish(db_session, task.id, status="succeeded")
    await db_session.commit()
    return wait


@pytest.mark.parametrize("trouble", ["declined", "someone_else", "feishu_down"])
async def test_one_persons_failed_authorization_does_not_hold_up_the_others(
    app, db_session, trouble
):
    bot, first, first_task = await group(db_session, app)
    second = User(login_name="second-reader", display_name="Second", source="sync")
    db_session.add(second)
    await db_session.flush()
    db_session.add(
        UserIdentity(
            user_id=second.id, platform="feishu", platform_user_id="second", open_id="ou_second"
        )
    )
    second_task = await chat_task(
        db_session, bot, f"看 {DOC}", sender="second", chat_type="group", chat_id="oc_group"
    )
    now = utcnow()
    # 出问题的人排在前面：要是没兜住，后面的人这一轮就轮不到。
    stuck = await waiting(
        db_session, app, bot, first, first_task, who="human", asked_at=now - timedelta(minutes=2)
    )
    done = await waiting(
        db_session, app, bot, second, second_task, who="second", asked_at=now - timedelta(minutes=1)
    )

    def token(request):
        who = "human" if b"device-human" in request.content else "second"
        if who == "human" and trouble == "declined":
            return httpx.Response(400, json={"error": "access_denied"})
        if who == "human" and trouble == "feishu_down":
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(
            200,
            json={
                "access_token": f"token-{who}",
                "refresh_token": "refresh",
                "expires_in": 7200,
                "scope": " ".join(READ_SCOPES),
            },
        )

    def identity(request):
        who = request.headers["authorization"].removeprefix("Bearer token-")
        # 链接被转给别人点了：授权下来的不是本人。
        who = "stranger" if who == "human" else who
        info = {"user_id": who, "open_id": f"ou_{who}", "tenant_key": "tenant-test"}
        return httpx.Response(200, json={"code": 0, "data": info})

    with respx.mock as mock:
        mock.post(service.TOKEN_URL).mock(side_effect=token)
        mock.get(f"{OPEN}/authen/v1/user_info").mock(side_effect=identity)
        async with app.state.session_factory() as session:
            assert await resume.tick(session, utcnow(), app.state.cipher) == 1
            await session.commit()

    await db_session.refresh(done)
    await db_session.refresh(stuck)
    assert (stuck.status, done.status) == ("waiting", "resumed")
    [again] = await db_session.scalars(select(Task).where(Task.payload.has_key(resume.PAYLOAD_KEY)))
    assert again.inbound_event_id == second_task.inbound_event_id
    grants = {
        row.platform_user_id: row
        for row in await db_session.scalars(
            select(FeishuPersonalGrant).execution_options(populate_existing=True)
        )
    }
    assert grants["second"].status == "connected"
    failed = grants["human"]
    # 拒绝、换了人的授权就此作废，不会每一轮再查一遍；飞书一时不通的留着，到点再查。
    after = {"declined": "expired", "someone_else": "revoked", "feishu_down": "pending"}
    assert failed.status == after[trouble]
    assert failed.token_enc is None and (failed.pending_enc is None) is (trouble != "feishu_down")
    if trouble == "feishu_down":
        assert failed.next_poll_at > now


async def test_share_card_records_are_kept_for_a_month(app, db_session, db_engine):
    bot, user, task = await setup(db_session, app, chat_type="group")
    now = utcnow()
    kept = {}
    for age, status in ((31, "expired"), (40, "approved"), (29, "declined"), (0, "pending")):
        row = FeishuDocConsent(
            id=uuid.uuid4(),
            bot_id=bot.id,
            user_id=user.id,
            chat_id="oc_group",
            tokens=["DocToken1234"],
            urls=[DOC],
            status=status,
            origin_task_id=task.id,
            expires_at=now + timedelta(minutes=30 - age * 24 * 60),
            created_at=now - timedelta(days=age),
        )
        db_session.add(row)
        if age < 30:
            kept[row.id] = status
    await db_session.commit()
    # 一批一条：没删完要接着删下一批。
    counts = await reaper.run_retention(make_session_factory(db_engine), now, batch=1)
    assert counts["old_doc_consents"] == 2
    rows = (await db_session.execute(select(FeishuDocConsent.id, FeishuDocConsent.status))).tuples()
    assert dict(rows.all()) == kept
