import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select

from coreman.core.bus import tasks
from coreman.core.chat import bot_collaboration as service
from coreman.core.chat import sessions
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    BotCollaboration,
    BotCollaborationRoute,
    InboundEvent,
    OutboxItem,
    Task,
    User,
    UserIdentity,
)
from coreman.core.personal_credentials.service import RESUME_KIND
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from tests.integration.credential_helpers import resume_task
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import seed_bot, user_input


async def setup(session):
    a, relay, cipher = await seed_bot(session)
    a.platform = "feishu"
    actor = User(login_name="human", display_name="真实人类")
    session.add(actor)
    await session.flush()
    session.add(UserIdentity(user_id=actor.id, platform="feishu", platform_user_id="human-id"))
    b = Bot(
        bot_key="helper",
        platform="feishu",
        name="B",
        created_by=a.created_by,
        relay_server_id=relay.id,
        model=a.model,
        working_dir="/helper",
        credentials_enc=a.credentials_enc,
        env_vars_enc=a.env_vars_enc,
    )
    session.add(b)
    await session.flush()
    route = BotCollaborationRoute(
        source_bot_id=a.id,
        target_bot_id=b.id,
        chat_id="group",
        tenant_key="tenant",
        source_open_id="oa",
        target_open_id="ob",
        source_union_id="ua",
        target_union_id="ub",
        enabled=True,
        timeout_seconds=300,
    )
    session.add(route)
    await session.commit()
    task = await chat_task(
        session, a, "需要B数据", sender="human-id", chat_type="group", chat_id="group"
    )
    info = await sessions.get_or_create(
        session,
        bot_id=a.id,
        session_key="group",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=actor.id,
    )
    await session.commit()
    # Seed an already verified transport/ledger; request-time checks are tested separately.
    row = BotCollaboration(
        route_id=route.id,
        source_task_id=task.id,
        origin_user_id=actor.id,
        origin_platform_user_id="human-id",
        source_session_key="group",
        source_relay_session_id=info.relay_session_id,
        source_relay_id=relay.id,
        question="库存多少?",
        status="requested",
        expires_at=datetime.now(UTC) + timedelta(seconds=300),
    )
    session.add(row)
    await session.commit()
    return a, b, actor, route, task, row


async def receipt(session, bot, *, mid, union, parent=None, message_type="text"):
    raw = {
        "header": {"tenant_key": "tenant"},
        "event": {
            "sender": {"sender_type": "bot", "sender_id": {"union_id": union}},
            "message": {
                "message_id": mid,
                "chat_id": "group",
                "chat_type": "group",
                "message_type": message_type,
                "parent_id": parent,
            },
        },
    }
    msg = InboundMessage(
        platform="feishu",
        bot_id=bot.id,
        kind="message",
        chat_type="group",
        chat_id="group",
        sender={"platform_user_id": "", "sender_type": "bot"},
        message_id=mid,
        mentions_bot=True,
        parts=[{"type": "text", "text": "反馈"}],
        raw=raw,
        reply_context={"chat_id": "group", "message_id": mid},
    )
    task = await enqueue_inbound(
        session,
        SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None),
        msg,
        lease_generation=1,
    )
    assert task is None
    await session.flush()


@pytest.mark.parametrize("message_type", ["text", "post"])
async def test_real_receipts_required_and_replay_is_idempotent(db_session, message_type):
    a, b, actor, route, task, row = await setup(db_session)
    # Request is idempotent, but cannot change destination/content mid-task.
    assert (
        await service.request_help(
            db_session,
            task_id=task.id,
            actor=str(actor.id),
            target_key="helper",
            question="库存多少?",
        )
    ).id == row.id
    with pytest.raises(ValueError):
        await service.request_help(
            db_session,
            task_id=task.id,
            actor=str(actor.id),
            target_key="helper",
            question="different",
        )
    await service.send_message(db_session, row, route)
    item = await db_session.get(OutboxItem, row.request_outbox_id)
    assert item.payload["_mention_open_id"] == "ob"
    assert item.payload["markdown"] == "库存多少?"
    # Receipt can arrive before the outbound acknowledgement commits.
    await receipt(db_session, b, mid="request", union="ua", message_type=message_type)
    assert await service.tick(db_session, datetime.now(UTC)) == 0
    item.payload = {**item.payload, "_feishu_message_id": "request"}
    item.status = "sent"
    await db_session.flush()
    assert await service.tick(db_session, datetime.now(UTC)) == 1
    assert row.status == "helper_running"
    helper = await db_session.get(Task, row.helper_task_id)
    assert helper.user_id == actor.id and helper.payload["collaboration_phase"] == "helper"
    assert await service.tick(db_session, datetime.now(UTC)) == 0
    with pytest.raises(ValueError):
        await service.request_help(
            db_session,
            task_id=helper.id,
            actor=str(actor.id),
            target_key=a.bot_key,
            question="loop",
        )
    row.response = "库存73，预留11，可用62"
    await service.send_message(db_session, row, route, response=True)
    response = await db_session.get(OutboxItem, row.response_outbox_id)
    assert response.target["message_id"] == "request"
    assert response.payload["_mention_open_id"] == "oa"
    response.payload = {**response.payload, "_feishu_message_id": "reply"}
    response.status = "sent"
    await db_session.flush()
    assert await service.tick(db_session, datetime.now(UTC)) == 0
    await receipt(db_session, a, mid="reply", union="ub", parent="request")
    assert await service.tick(db_session, datetime.now(UTC)) == 1
    resume = await db_session.get(Task, row.resume_task_id)
    assert resume.session_key == row.source_session_key
    assert resume.user_id == actor.id
    await receipt(db_session, a, mid="reply", union="ub", parent="request")
    assert await service.tick(db_session, datetime.now(UTC)) == 0
    assert await db_session.scalar(select(func.count()).select_from(Task)) == 3


async def _help_from(session, task, actor):
    with (
        patch("coreman.core.chat.collaboration_setup.check_current_group", new_callable=AsyncMock),
        patch("coreman.core.chat.collaboration_setup.available", new=AsyncMock(return_value=True)),
        patch("coreman.core.chat.collaboration_setup.begin_runtime", new_callable=AsyncMock),
    ):
        return await service.request_help(
            session,
            task_id=task.id,
            actor=str(actor.id),
            target_key="helper",
            question="库存多少?",
            cipher=Cipher(b"t" * 32),
        )


async def test_credential_resume_turn_in_a_group_can_ask_a_partner(db_session):
    a, b, actor, route, task, row = await setup(db_session)
    row.status = "completed"
    await tasks.finish(db_session, task.id, status="succeeded")
    resume = await resume_task(db_session, task, actor)
    asked = await _help_from(db_session, resume, actor)
    await db_session.commit()
    assert asked.id != row.id and asked.source_task_id == resume.id
    assert asked.origin_user_id == actor.id and asked.source_session_key == "group"
    assert asked.status in ("requested", "waiting_identity")
    # 求助消息回复的是提问人的原始群消息（续接任务沿用它的入站事件）。
    await service.send_message(db_session, asked, route)
    item = await db_session.get(OutboxItem, asked.request_outbox_id)
    origin = await db_session.get(InboundEvent, task.inbound_event_id)
    assert item.target == {"chat_id": "group", "message_id": origin.platform_msg_id}


async def test_credential_resume_keeps_the_collaboration_exclusions(db_session):
    a, b, actor, route, task, row = await setup(db_session)
    row.status = "completed"
    await tasks.finish(db_session, task.id, status="succeeded")
    private = await chat_task(
        db_session, a, "私聊里提问", sender="human-id", chat_type="single", chat_id="p2p"
    )
    from_private = await resume_task(db_session, private, actor)
    with pytest.raises(ValueError, match="human group task required"):
        await _help_from(db_session, from_private, actor)
    nested = await resume_task(db_session, task, actor)
    nested.payload = {**nested.payload, "collaboration_id": str(row.id)}
    await db_session.commit()
    with pytest.raises(ValueError, match="cannot delegate"):
        await _help_from(db_session, nested, actor)
    stopped = await resume_task(db_session, task, actor)
    stopped.status = "succeeded"
    await db_session.commit()
    with pytest.raises(ValueError, match="cannot delegate"):
        await _help_from(db_session, stopped, actor)


@pytest.mark.parametrize(
    "failure", ["timeout", "disabled", "identity", "whitelist", "wrong_peer", "wrong_parent"]
)
async def test_fail_closed(db_session, failure):
    a, b, actor, route, task, row = await setup(db_session)
    await service.send_message(db_session, row, route)
    item = await db_session.get(OutboxItem, row.request_outbox_id)
    item.payload = {**item.payload, "_feishu_message_id": "request"}
    item.status = "sent"
    if failure == "timeout":
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    elif failure == "disabled":
        b.enabled = False
    elif failure == "identity":
        actor.status = "disabled"
    elif failure == "whitelist":
        db_session.add(BotAllowedUser(bot_id=b.id, user_id=b.created_by))
    elif failure == "wrong_peer":
        await receipt(db_session, b, mid="request", union="unrelated")
    else:
        await receipt(db_session, b, mid="request", union="ua", message_type="post")
        await db_session.flush()
        await service.tick(db_session, datetime.now(UTC))
        row.response = "feedback"
        await service.send_message(db_session, row, route, response=True)
        reply = await db_session.get(OutboxItem, row.response_outbox_id)
        reply.payload = {**reply.payload, "_feishu_message_id": "reply"}
        reply.status = "sent"
        await receipt(db_session, a, mid="reply", union="ub", parent="unrelated")
    await db_session.flush()
    await service.tick(db_session, datetime.now(UTC))
    assert row.status in ("cancelled", "timed_out", "failed")
    assert row.resume_task_id is None
    await service.tick(db_session, datetime.now(UTC))
    notices = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key == f"collaboration:{row.id}:closed")
        )
    )
    assert len(notices) == 1


@pytest.mark.parametrize("private", [False, True])
async def test_help_rounds_are_as_private_as_the_asking_one(db_engine, db_session, private):
    from coreman.core.chat import solo_group
    from coreman.runtime.worker.chat.collaboration import resolve
    from coreman.runtime.worker.chat.records import log_entry
    from tests.integration.worker_helpers import build_ctx

    a, b, actor, route, task, row = await setup(db_session)
    if private:
        task.payload = {**task.payload, solo_group.PAYLOAD_KEY: True}
    await service.send_message(db_session, row, route)
    item = await db_session.get(OutboxItem, row.request_outbox_id)
    item.payload = {**item.payload, "_feishu_message_id": "request"}
    item.status = "sent"
    await receipt(db_session, b, mid="request", union="ua")
    await db_session.flush()
    await service.tick(db_session, datetime.now(UTC))
    helper = await db_session.get(Task, row.helper_task_id)
    ctx = build_ctx(db_engine, helper)
    intake, _, _ = await resolve(db_session, ctx)
    assert log_entry(ctx, intake, status="success").private is private
    # 记在任务上：这一轮再往下续的也跟着；但它不算私聊，个人工具照样不挂。
    stored = await db_session.get(Task, helper.id, populate_existing=True)
    assert solo_group.kept_private(stored) is private
    assert not solo_group.marked(stored) and not intake.private


@pytest.mark.parametrize("feedback_status", ["completed", "blocked"])
async def test_worker_uses_origin_human_and_resumes_original_session(
    db_engine, db_session, feedback_status
):
    import json

    from coreman.runtime.worker.chat.collaboration import configure, final_transition, resolve
    from coreman.runtime.worker.chat.models import Verdict
    from coreman.runtime.worker.chat.opening import OpenStage
    from tests.integration.worker_helpers import build_ctx

    a, b, actor, route, task, row = await setup(db_session)
    await service.send_message(db_session, row, route)
    item = await db_session.get(OutboxItem, row.request_outbox_id)
    item.payload = {**item.payload, "_feishu_message_id": "request"}
    item.status = "sent"
    await receipt(db_session, b, mid="request", union="ua", message_type="post")
    await db_session.flush()
    await service.tick(db_session, datetime.now(UTC))
    helper = await db_session.get(Task, row.helper_task_id)
    ctx = build_ctx(db_engine, helper)
    intake, relay, parts = await resolve(db_session, ctx)
    assert intake.speaker.user_id == actor.id
    assert intake.inbound.sender_platform_user_id is None
    assert intake.bot.id == b.id
    assert json.loads(intake.text) == {"collaboration_request": "库存多少?"}
    assert "不能再" not in intake.text
    # No delegation capability for B; original task did have one.
    info = sessions.SessionInfo(uuid.uuid4(), True, False)
    prompt, env = await configure(db_session, ctx, intake, info, "system", {})
    assert "COREMAN_BOT_HELP_TOKEN" not in env and prompt == "system"
    # 阶段说明只管这一轮，写进本轮块；协议本身仍由 system prompt 承载。
    phase = "\n".join(ctx.turn_notes)
    assert "有限等待" in phase and "不得调用协作工具" in phase
    # helper 的回答由平台按纯 JSON 解析：要求 Markdown 或卡片的段落都不能挂进来。
    intake.bot.rich_cards = True
    intake.bot.verbosity_level = 2
    full = await OpenStage()._system_prompt(ctx, intake, "codex", "a1b2c3d4", "", phase)
    assert "纯 JSON" in full
    assert "# Rich Card Output" not in full
    assert "# Response format" not in full and "# Response Length" not in full
    answer = (
        "缺少仓库权限，未能核实库存" if feedback_status == "blocked" else "库存73，预留11，可用62"
    )
    helper.status = "running"
    pre = SimpleNamespace(
        writer=SimpleNamespace(
            pending_text=json.dumps({"status": feedback_status, "answer": answer}), boundaries=[]
        )
    )
    verdict = Verdict("success", "succeeded", None, None, "库存73，预留11，可用62")
    verdict, silent = await final_transition(db_session, ctx, pre, verdict)
    assert silent and row.status == "waiting_source"
    item = await db_session.get(OutboxItem, row.response_outbox_id)
    item.payload = {**item.payload, "_feishu_message_id": "reply"}
    item.status = "sent"
    await receipt(db_session, a, mid="reply", union="ub", parent="request")
    await db_session.flush()
    await service.tick(db_session, datetime.now(UTC))
    resumed = await db_session.get(Task, row.resume_task_id)
    resumed_ctx = build_ctx(db_engine, resumed)
    intake, relay, parts = await resolve(db_session, resumed_ctx)
    data = json.loads(intake.text)
    assert data["partner_status"] == feedback_status and answer in data["peer_feedback"]
    resume_prompt, resume_env = await configure(db_session, resumed_ctx, intake, info, "system", {})
    assert resume_prompt == "system" and "不能再次" not in intake.text
    assert "partner_status=blocked" in "\n".join(resumed_ctx.turn_notes)
    assert not resume_env

    assert intake.speaker.user_id == actor.id and intake.bot.id == a.id
    assert intake.inbound.id == task.inbound_event_id
    assert answer in intake.text
    info = await OpenStage()._session_info(db_session, resumed_ctx, intake, "claude")
    assert info.relay_session_id == row.source_relay_session_id
    resumed.status = "running"
    final, _ = await final_transition(db_session, resumed_ctx, pre, verdict)
    assert row.status == ("failed" if feedback_status == "blocked" else "completed")


@pytest.mark.parametrize(
    ("reply_context", "expected"), [({"message_id": "om_card"}, "om_card"), ({}, None)]
)
async def test_a_request_started_by_a_card_click_replies_under_the_card(
    db_session, reply_context, expected
):
    """点卡片按钮引出的那一轮求助：入站事件的 id 是合成的，不能当回复目标。"""
    from coreman.core.db.models import InboundEvent

    _, _, _, route, task, row = await setup(db_session)
    origin = await db_session.get(InboundEvent, task.inbound_event_id)
    origin.platform_msg_id = "action:evt-1"
    origin.reply_context = reply_context
    await db_session.flush()
    await service.send_message(db_session, row, route)
    item = await db_session.get(OutboxItem, row.request_outbox_id)
    assert item.target == {"chat_id": "group", "message_id": expected}


@pytest.mark.parametrize("phase", ["helper", "resume"])
async def test_only_the_summarising_turn_may_end_with_a_question(db_engine, db_session, phase):
    """求助方拿到反馈后汇总时可以接着问人；协作伙伴那一轮问人不算完成。"""
    import json

    from coreman.runtime.worker.chat.collaboration import final_transition
    from coreman.runtime.worker.chat.models import Verdict
    from tests.integration.worker_helpers import build_ctx

    a, b, actor, route, task, row = await setup(db_session)
    await service.send_message(db_session, row, route)
    item = await db_session.get(OutboxItem, row.request_outbox_id)
    item.payload = {**item.payload, "_feishu_message_id": "request"}
    item.status = "sent"
    await receipt(db_session, b, mid="request", union="ua", message_type="post")
    await db_session.flush()
    await service.tick(db_session, datetime.now(UTC))
    helper = await db_session.get(Task, row.helper_task_id)
    helper.status = "running"
    pre = SimpleNamespace(
        writer=SimpleNamespace(
            pending_text=json.dumps({"status": "completed", "answer": "库存 73"}), boundaries=[]
        )
    )
    question = Verdict("ask_user", "succeeded", None, None, "退货单作废还是放宽校验？")
    if phase == "helper":
        final, _ = await final_transition(db_session, build_ctx(db_engine, helper), pre, question)
        assert row.status == "failed" and final.log_status == "error"
        assert "协作任务未正常完成" in final.final_text
        return
    done = Verdict("success", "succeeded", None, None, "库存 73")
    await final_transition(db_session, build_ctx(db_engine, helper), pre, done)
    item = await db_session.get(OutboxItem, row.response_outbox_id)
    item.payload = {**item.payload, "_feishu_message_id": "reply"}
    item.status = "sent"
    await receipt(db_session, a, mid="reply", union="ub", parent="request")
    await db_session.flush()
    await service.tick(db_session, datetime.now(UTC))
    resumed = await db_session.get(Task, row.resume_task_id)
    resumed.status = "running"
    final, silent = await final_transition(db_session, build_ctx(db_engine, resumed), pre, question)
    assert row.status == "completed" and not silent
    assert final.log_status == "ask_user" and final.final_text == question.final_text


async def test_stop_cancels_waiting_and_late_receipt_cannot_resume(db_engine, db_session):
    from coreman.runtime.worker.commands import do_stop
    from tests.integration.worker_helpers import build_ctx

    a, b, actor, route, task, row = await setup(db_session)
    await service.send_message(db_session, row, route)
    item = await db_session.get(OutboxItem, row.request_outbox_id)
    item.payload = {**item.payload, "_feishu_message_id": "request"}
    item.status = "sent"
    await do_stop(db_session, build_ctx(db_engine, task), a.id, "group", "human-id")
    assert row.status == "cancelled"
    await receipt(db_session, b, mid="request", union="ua", message_type="post")
    assert await service.tick(db_session, datetime.now(UTC)) == 0
    assert row.helper_task_id is None


async def test_help_endpoint_auth_binding_and_no_identity_override(db_session):
    import json

    import httpx
    from fastapi import FastAPI

    from coreman.api.deps import get_session
    from coreman.api.errors import install_error_handlers
    from coreman.api.routers.bot_collaboration import router
    from coreman.core.crypto import Cipher

    a, b, actor, route, task, row = await setup(db_session)
    app = FastAPI()
    app.include_router(router)
    # use the application's normal error mapping
    install_error_handlers(app)
    app.state.cipher = Cipher(b"x" * 32)

    async def session_override():
        yield db_session

    app.dependency_overrides[get_session] = session_override
    token = service.issue_capability(app.state.cipher, task_id=task.id, user_id=str(actor.id))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        url = "/api/runtime/collaboration/mcp"
        arguments = {"collaborator_id": "helper", "question": "库存多少?"}

        def call(**extra):
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "request_collaboration", "arguments": {**arguments, **extra}},
            }

        assert (await client.post(url, json=call())).status_code == 401
        headers = {"Authorization": f"Bearer {token}"}
        ok = (await client.post(url, json=call(), headers=headers)).json()["result"]
        assert not ok["isError"]
        assert json.loads(ok["content"][0]["text"])["collaboration_id"] == str(row.id)
        forged = await client.post(url, json=call(actor=str(b.created_by)), headers=headers)
        assert forged.json()["result"]["isError"] is True
        task.status = "succeeded"
        await db_session.flush()
        assert (await client.post(url, json=call(), headers=headers)).status_code == 403


async def test_direct_human_requests_share_original_group_session(db_session):
    a, b, actor, route, task, row = await setup(db_session)
    queued = []
    for mid in ("human-one", "human-two"):
        msg = InboundMessage(
            platform="feishu",
            bot_id=a.id,
            kind="message",
            chat_type="group",
            chat_id="group",
            sender={"platform_user_id": "human-id"},
            message_id=mid,
            mentions_bot=True,
            parts=[{"type": "text", "text": "check stock"}],
            reply_context={"chat_id": "group", "message_id": mid},
        )
        queued.append(
            await enqueue_inbound(
                db_session,
                SimpleNamespace(id=a.id, bot_key=a.bot_key, welcome_message=None),
                msg,
                lease_generation=1,
            )
        )
    assert queued[0].session_key == queued[1].session_key == "group"
    assert row.status == "cancelled"
    assert queued[0].inbound_event_id != queued[1].inbound_event_id


@pytest.mark.parametrize("action", ["reset", "timeout"])
async def test_close_cancels_source_while_help_is_only_registered(db_engine, db_session, action):
    from coreman.runtime.worker.commands import do_reset
    from tests.integration.worker_helpers import build_ctx

    a, b, actor, route, task, row = await setup(db_session)
    assert row.status == "requested" and task.status == "claimed"
    if action == "reset":
        await do_reset(db_session, build_ctx(db_engine, task), a.id, "group", "human-id")
    else:
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db_session.flush()
        await service.tick(db_session, datetime.now(UTC))
    await db_session.refresh(task)
    assert task.cancel_requested_at is not None
    assert row.status in ("cancelled", "timed_out")


async def test_resume_follows_a_runtime_switch_only_with_the_source_session(db_engine, db_session):
    from dataclasses import replace

    from coreman.runtime.worker.chat.collaboration import resolve
    from coreman.runtime.worker.chat.opening import OpenStage
    from tests.integration.worker_helpers import build_ctx

    a, b, actor, route, task, row = await setup(db_session)
    row.status = "resuming"
    resume = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=a.id,
            kind="chat",
            inbound_event_id=task.inbound_event_id,
            session_key=task.session_key,
            payload={"collaboration_id": str(row.id), "collaboration_phase": "resume"},
        ),
    )
    row.resume_task_id = resume.id
    row.response = "feedback"
    await db_session.flush()
    ctx = build_ctx(db_engine, resume)
    intake, relay, parts = await resolve(db_session, ctx)
    # Simulates _open's fresh locked bot/relay snapshot after an administrator switched it.
    # The session files moved with it (mapping kept): resume continues on the new runtime.
    switched = SimpleNamespace(id=uuid.uuid4())
    intake = replace(intake, relay=switched)
    info = await OpenStage()._session_info(db_session, ctx, intake, "claude")
    assert info.relay_session_id == row.source_relay_session_id
    # They could not move (switch started a new session): the old conversation is gone.
    await sessions.carry_over(db_session, a.id, backend="claude", keep=set())
    with pytest.raises(ValueError, match="source session changed"):
        await OpenStage()._session_info(db_session, ctx, intake, "claude")


async def test_model_markup_cannot_add_notification_recipients(db_session):
    _, _, _, route, _, row = await setup(db_session)
    row.question = '**核实** <at user_id="all">所有人</at> **77**'
    await service.send_message(db_session, row, route)
    item = await db_session.get(OutboxItem, row.request_outbox_id)
    assert item.payload["_mention_open_id"] == "ob"
    assert "<at" not in item.payload["markdown"]
    assert "**核实**" in item.payload["markdown"]


async def test_origin_human_can_stop_at_helper_and_cancel_alias_routes_fast(db_session, db_engine):
    a, b, _, _, task, row = await setup(db_session)
    from coreman.runtime.worker.commands import do_stop
    from tests.integration.test_chat_handler import build_ctx

    await do_stop(db_session, build_ctx(db_engine, task), b.id, "group", "other")
    assert row.status == "requested"
    msg = InboundMessage(
        platform="feishu",
        bot_id=b.id,
        kind="message",
        chat_type="group",
        chat_id="group",
        sender={"platform_user_id": "human-id"},
        message_id="cancel-alias",
        mentions_bot=True,
        parts=[{"type": "text", "text": "取消"}],
        reply_context={"chat_id": "group"},
    )
    command = await enqueue_inbound(
        db_session,
        SimpleNamespace(id=b.id, bot_key=b.bot_key, welcome_message=None),
        msg,
        lease_generation=1,
    )
    assert command.kind == "command" and command.payload["command"] == "stop"
    await do_stop(db_session, build_ctx(db_engine, task), b.id, "group", "human-id")
    assert row.status == "cancelled"


@pytest.mark.parametrize("replacement", [False, True])
async def test_changed_source_mapping_cannot_dispatch_old_help(db_session, replacement):
    a, b, actor, route, task, row = await setup(db_session)
    await service.send_message(db_session, row, route)
    item = await db_session.get(OutboxItem, row.request_outbox_id)
    item.payload = {**item.payload, "_feishu_message_id": "stale-request"}
    await sessions.clear(db_session, a.id, "group")
    if replacement:
        fresh = await sessions.get_or_create(
            db_session,
            bot_id=a.id,
            session_key="group",
            backend="claude",
            ttl_hours=72,
            speaker_user_id=actor.id,
        )
        assert fresh.relay_session_id != row.source_relay_session_id
    await receipt(db_session, b, mid="stale-request", union="ua")
    await db_session.flush()
    assert await service.tick(db_session, datetime.now(UTC)) == 0
    assert row.status == "cancelled"
    assert row.helper_task_id is None


async def test_serial_claim_waits_for_cancelled_runtime_and_preserves_fifo(db_session):
    a, _, _, _, old, _ = await setup(db_session)
    await tasks.request_cancel(db_session, old.id, "superseded")
    first = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=a.id, kind="chat", session_key="group", payload={"serialize_session": True}
        ),
    )
    second = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=a.id, kind="chat", session_key="group", payload={"serialize_session": True}
        ),
    )
    assert await tasks.claim(db_session, lane="normal", instance_id="worker-test") is None
    await tasks.finish(db_session, old.id, status="cancelled")
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    assert claimed.id == first.id
    assert await tasks.claim(db_session, lane="normal", instance_id="worker-test") is None
    await tasks.finish(db_session, first.id, status="succeeded")
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    assert claimed.id == second.id


async def test_denied_human_cannot_cancel_shared_collaboration(db_session):
    a, _, actor, _, source, row = await setup(db_session)
    db_session.add(BotAllowedUser(bot_id=a.id, user_id=actor.id))
    await db_session.flush()
    assert not await service.admit_human(db_session, a.id, "group", "outsider")
    assert row.status == "requested"
    await db_session.refresh(source)
    assert source.cancel_requested_at is None


async def test_second_human_replaces_shared_task_without_changing_origin(db_session):
    a, _, actor, _, source, row = await setup(db_session)
    second = User(login_name="second", display_name="第二位人类")
    db_session.add(second)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=second.id, platform="feishu", platform_user_id="second-id"))
    await db_session.flush()
    assert await service.admit_human(db_session, a.id, "group", "second-id")
    assert row.status == "cancelled"
    assert row.origin_user_id == actor.id
    assert row.origin_platform_user_id == "human-id"
    with pytest.raises(ValueError, match="cannot delegate"):
        await service.request_help(
            db_session,
            task_id=source.id,
            actor=str(actor.id),
            target_key="helper",
            question="late registration",
        )


async def test_group_admission_also_cancels_a_queued_credential_resume(db_session):
    a, _, actor, _, source, _ = await setup(db_session)
    await tasks.finish(db_session, source.id, status="succeeded")
    queued = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=a.id,
            kind=RESUME_KIND,
            user_id=actor.id,
            session_key="group",
            inbound_event_id=source.inbound_event_id,
            payload={"credential_request_id": str(uuid.uuid4()), "serialize_session": True},
        ),
    )
    assert queued is not None
    admission = await service.admit_human(db_session, a.id, "group", "human-id", command="stop")
    assert admission is not None and admission.interrupted
    await db_session.refresh(queued)
    assert queued.cancel_requested_at is not None and queued.cancel_reason == "user_stop"


@pytest.mark.parametrize("mutation", ["clear", "replace", "expire"])
async def test_resume_checks_session_after_resolve(db_engine, db_session, mutation):
    from coreman.core.db.models import ChatSession
    from coreman.runtime.worker.chat.collaboration import resolve
    from coreman.runtime.worker.chat.opening import OpenStage
    from tests.integration.worker_helpers import build_ctx

    a, _, actor, _, source, row = await setup(db_session)
    row.status = "resuming"
    resume = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=a.id,
            kind="chat",
            inbound_event_id=source.inbound_event_id,
            session_key="group",
            payload={"collaboration_id": str(row.id), "collaboration_phase": "resume"},
        ),
    )
    row.resume_task_id = resume.id
    row.response = "feedback"
    await db_session.flush()
    ctx = build_ctx(db_engine, resume)
    intake, _, _ = await resolve(db_session, ctx)
    mapping = await db_session.get(ChatSession, (a.id, "group"))
    if mutation == "clear":
        await sessions.clear(db_session, a.id, "group")
    elif mutation == "replace":
        mapping.relay_session_id = uuid.uuid4()
    else:
        mapping.last_active_at = datetime.now(UTC) - timedelta(hours=100)
    await db_session.flush()
    with pytest.raises(ValueError, match="session changed or expired"):
        await OpenStage()._session_info(db_session, ctx, intake, "claude")


async def test_two_help_sessions_do_not_reuse_b_daily_session(db_engine, db_session):
    from coreman.runtime.worker.chat.collaboration import resolve
    from coreman.runtime.worker.chat.opening import OpenStage
    from tests.integration.worker_helpers import build_ctx

    a, b, actor, route, source, row = await setup(db_session)
    daily = await sessions.get_or_create(
        db_session,
        bot_id=b.id,
        session_key="group",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=actor.id,
    )
    helper_ids = []
    for number in range(2):
        if number:
            source = await chat_task(
                db_session, a, "再次求助", sender="human-id", chat_type="group", chat_id="group"
            )
            with (
                patch(
                    "coreman.core.chat.collaboration_setup.check_current_group",
                    new_callable=AsyncMock,
                ),
                patch(
                    "coreman.core.chat.collaboration_setup.available",
                    new=AsyncMock(return_value=True),
                ),
                patch(
                    "coreman.core.chat.collaboration_setup.begin_runtime", new_callable=AsyncMock
                ),
            ):
                row = await service.request_help(
                    db_session,
                    task_id=source.id,
                    actor=str(actor.id),
                    target_key="helper",
                    question="只提供本次背景",
                    cipher=Cipher(b"t" * 32),
                )
        await service.send_message(db_session, row, route)
        item = await db_session.get(OutboxItem, row.request_outbox_id)
        mid = f"help-{number}"
        item.payload = {**item.payload, "_feishu_message_id": mid}
        await receipt(db_session, b, mid=mid, union="ua")
        await db_session.flush()
        await service.tick(db_session, datetime.now(UTC))
        helper = await db_session.get(Task, row.helper_task_id)
        ctx = build_ctx(db_engine, helper)
        intake, _, _ = await resolve(db_session, ctx)
        info = await OpenStage()._session_info(db_session, ctx, intake, "claude")
        helper_ids.append(info.relay_session_id)
        assert helper.session_key == f"collaboration:{row.id}"
        assert info.relay_session_id != daily.relay_session_id
        await tasks.finish(db_session, source.id, status="succeeded")
        await tasks.finish(db_session, helper.id, status="succeeded")
        row.status = "completed"
        await db_session.commit()
    assert helper_ids[0] != helper_ids[1]
    after = await sessions.get_or_create(
        db_session,
        bot_id=b.id,
        session_key="group",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=actor.id,
    )
    assert after.relay_session_id == daily.relay_session_id


async def test_cancel_between_resolve_and_open_does_not_create_session(db_engine, db_session):
    from coreman.runtime.worker.chat_handler import ChatTaskHandler
    from tests.integration.worker_helpers import build_ctx

    a, _, _, _, source, _ = await setup(db_session)
    handler = ChatTaskHandler()
    ctx = build_ctx(db_engine, source)
    intake, relay, _ = await handler._resolve(db_session, ctx)
    await tasks.request_cancel(db_session, source.id, "superseded")
    await db_session.flush()
    with pytest.raises(ValueError, match="cancelled before dispatch"):
        await handler._open(db_session, ctx, intake, relay, ctx.clock())


@pytest.mark.parametrize("command", ["reset", "stop"])
async def test_denied_fast_command_cannot_mutate_shared_session(db_engine, db_session, command):
    from coreman.core.db.models import ChatSession
    from coreman.runtime.worker.commands import CommandHandler
    from tests.integration.worker_helpers import build_ctx

    a, _, actor, _, source, row = await setup(db_session)
    db_session.add(BotAllowedUser(bot_id=a.id, user_id=actor.id))
    cmd = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=a.id,
            kind="command",
            lane="fast",
            session_key="group",
            inbound_event_id=source.inbound_event_id,
            payload={"command": command, "platform_user_id": "outsider"},
        ),
    )
    await db_session.commit()
    await CommandHandler().run(build_ctx(db_engine, cmd))
    await db_session.refresh(row)
    assert row.status == "requested"
    mapping = await db_session.get(ChatSession, (a.id, "group"))
    assert mapping.relay_session_id == row.source_relay_session_id
    await db_session.refresh(cmd)
    assert cmd.result == {"denied": True}


@pytest.mark.parametrize("route_enabled", [True, False])
async def test_configured_peer_does_not_change_ordinary_group_rounds(
    db_engine, db_session, route_enabled
):
    from tests.fakes.fake_relay import FakeRelay
    from tests.integration.test_chat_handler import run

    a, b, actor, route, initial, row = await setup(db_session)
    row.status = "completed"
    # 唯一的另一个飞书 AI 员工关掉求助时，不挂协作入口。
    b.accept_bot_help = route_enabled
    await tasks.finish(db_session, initial.id, status="succeeded")
    await db_session.commit()
    fake = FakeRelay("normal")
    for number in range(2):
        message = InboundMessage(
            platform="feishu",
            bot_id=a.id,
            kind="message",
            chat_type="group",
            chat_id="group",
            sender={"platform_user_id": "human-id"},
            message_id=f"direct-{number}",
            mentions_bot=True,
            parts=[{"type": "text", "text": f"direct turn {number}"}],
            reply_context={"chat_id": "group", "message_id": f"direct-{number}"},
        )
        task = await enqueue_inbound(db_session, a, message, lease_generation=1)
        await db_session.commit()
        claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
        await db_session.commit()
        assert claimed.id == task.id and task.session_key == "group"
        await run(db_engine, claimed, fake)
    assert len(fake.requests) == 2
    assert fake.requests[0]["session_id"] == fake.requests[1]["session_id"]
    assert fake.requests[0]["session_id"] == str(row.source_relay_session_id)
    for number, request in enumerate(fake.requests):
        user_text = user_input(request)
        assert user_text == f"direct turn {number}"
        assert "COREMAN_BOT_HELP_URL" not in str(request["messages"])
        if route_enabled:
            assert "# 协作" in request["messages"][0]["content"]
            assert "COREMAN_COLLABORATION_URL" in request["env_vars"]
            assert request["env_vars"]["COREMAN_COLLABORATION_TOKEN"] not in str(
                request["messages"]
            )
        else:
            assert "COREMAN_COLLABORATION_URL" not in request["env_vars"]


async def test_real_stop_ingress_reports_the_work_it_already_cancelled(db_engine, db_session):
    from coreman.core.db.models import TaskStream
    from coreman.core.i18n.messages import msg
    from coreman.runtime.worker.commands import CommandHandler
    from tests.integration.worker_helpers import build_ctx

    a, _, _, _, _, row = await setup(db_session)
    incoming = InboundMessage(
        platform="feishu",
        bot_id=a.id,
        kind="message",
        chat_type="group",
        chat_id="group",
        sender={"platform_user_id": "human-id"},
        message_id="real-stop",
        mentions_bot=True,
        parts=[{"type": "text", "text": "stop"}],
        reply_context={"chat_id": "group", "message_id": "real-stop"},
    )
    command = await enqueue_inbound(db_session, a, incoming, lease_generation=1)
    await db_session.commit()
    assert row.status == "cancelled"
    await tasks.finish(db_session, row.source_task_id, status="cancelled")
    await db_session.commit()
    await CommandHandler().run(build_ctx(db_engine, command))
    stream = await db_session.get(TaskStream, command.id)
    assert stream.final_text == msg("stopped")
    assert "新要求" not in row.error


async def test_resume_after_a_rebind_first_brings_the_source_session_over(db_engine, db_session):
    """只改绑定之后协作的续接：原会话的原生记录还在上一个实例上时先接过来；接不过来就和换
    运行时没带走它一样，协作续不上，不会在一个新会话里续。"""
    from dataclasses import replace

    from coreman.runtime.worker.chat.collaboration import resolve
    from coreman.runtime.worker.chat.opening import OpenStage, ReboundPending
    from tests.integration.worker_helpers import build_ctx

    a, b, actor, route, task, row = await setup(db_session)
    row.status = "resuming"
    resume = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=a.id,
            kind="chat",
            inbound_event_id=task.inbound_event_id,
            session_key=task.session_key,
            payload={"collaboration_id": str(row.id), "collaboration_phase": "resume"},
        ),
    )
    row.resume_task_id = resume.id
    row.response = "feedback"
    await db_session.flush()
    ctx = build_ctx(db_engine, resume)
    intake, relay, parts = await resolve(db_session, ctx)
    source, previous, here = row.source_relay_session_id, uuid.uuid4(), uuid.uuid4()
    intake = replace(intake, relay=SimpleNamespace(id=here))

    async def left_behind() -> None:
        await sessions.mark_rebound(
            db_session, a.id, relay_sessions={source}, relay_id=previous, directory="/data/old"
        )

    await left_behind()
    # 第一次开流：要先让出锁去接，带着接什么、从哪接、接到哪。
    with pytest.raises(ReboundPending) as pending:
        await OpenStage()._session_info(db_session, ctx, intake, "claude")
    asked = pending.value
    assert (asked.relay_session_id, asked.origin.relay_id, asked.relay_id) == (
        source,
        previous,
        here,
    )
    assert asked.origin.directory == "/data/old"
    # 接到了：照常续原会话，记号去掉。
    ctx.rebound_tried, ctx.rebound_result = True, (source, previous, here, True)
    info = await OpenStage()._session_info(db_session, ctx, intake, "claude")
    assert info.relay_session_id == source and info.rebound_from is None
    assert await sessions.rebound_for(db_session, a.id, row.source_session_key, source) is None
    # 没接到：原会话续不上。
    await left_behind()
    ctx.rebound_result = (source, previous, here, False)
    with pytest.raises(ValueError, match="source session changed"):
        await OpenStage()._session_info(db_session, ctx, intake, "claude")
