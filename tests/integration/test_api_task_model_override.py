"""业务系统 API 任务单轮指定模型：校验矩阵、开轮决策、续接隔离、召回拦截与故障隔离。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from coreman.core.api_tasks import recall, service
from coreman.core.api_tasks.tokens import TokenError
from coreman.core.chat import human_collaboration
from coreman.core.db.models import (
    ApiClient,
    ApiClientGroupRoute,
    BotHumanPartner,
    ChatLog,
    HumanCollaboration,
    InboundEvent,
    ModelCatalog,
    OutboxItem,
    RelayServer,
    RuntimeAccount,
    RuntimeNode,
    Task,
    User,
    UserIdentity,
    UserReached,
)
from coreman.core.relay.accounts import note_limit_hit
from coreman.runtime.worker.chat import api as api_chat
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_api_tasks import _claim, _run, _trigger_sent
from tests.integration.worker_helpers import seed_bot


async def _seed_catalog(session) -> None:  # type: ignore[no-untyped-def]
    rows = [
        ModelCatalog(
            provider="claude",
            model="claude-sonnet-4-6",
            supports_xhigh=False,
            supports_max=True,
            is_default=True,
            retired=False,
        ),
        ModelCatalog(
            provider="claude",
            model="claude-haiku-4-5",
            supports_xhigh=False,
            supports_max=False,
            is_default=False,
            retired=False,
        ),
        ModelCatalog(
            provider="codex",
            model="gpt-5.4",
            supports_xhigh=True,
            supports_max=False,
            is_default=True,
            retired=False,
        ),
        ModelCatalog(
            provider="claude",
            model="claude-retired-1",
            supports_xhigh=False,
            supports_max=False,
            is_default=False,
            retired=True,
        ),
    ]
    for row in rows:
        existing = await session.scalar(
            select(ModelCatalog).where(
                ModelCatalog.provider == row.provider, ModelCatalog.model == row.model
            )
        )
        if existing is None:
            session.add(row)
    await session.flush()


async def _setup(session, *, group_route: bool = False):  # type: ignore[no-untyped-def]
    bot, relay, cipher = await seed_bot(session)
    await _seed_catalog(session)
    bot.platform, bot.api_access = "feishu", True
    bot.model = "claude-sonnet-4-6"
    bot.effort_level = "max"
    relay.model_provider = "claude"
    relay.supported_models_mode = "inherit"
    member = User(login_name="u-alice", display_name="爱丽丝", email="alice@example.test")
    session.add(member)
    await session.flush()
    session.add(UserIdentity(user_id=member.id, platform="feishu", platform_user_id="ou_alice"))
    session.add(UserReached(bot_id=bot.id, user_id=member.id, platform_chat_id="p2p-alice"))
    client = ApiClient(
        app_key="intake",
        name="资料录入",
        scopes=["tasks"],
        bot_ids=[bot.id],
        secret_enc=cipher.encrypt("client-secret", "api_clients.secret_enc"),
    )
    session.add(client)
    if group_route:
        svc = User(
            login_name="svc-ops",
            display_name="运维服务",
            email="svc-ops@example.test",
            source="service",
        )
        session.add(svc)
        await session.flush()
        session.add(
            ApiClientGroupRoute(
                client_key=client.app_key,
                bot_id=bot.id,
                chat_id="oc_ops",
                service_user_id=svc.id,
            )
        )
    await session.commit()
    return bot, relay, member, client, cipher


async def test_new_session_and_model_matrix_plus_replay_after_retirement(db_session):
    bot, _, _, client, _ = await _setup(db_session)

    # 私聊：指定 model 时显式 new_session=False → 422
    with pytest.raises(TokenError) as exc:
        await service.create_for_client(
            db_session,
            client=client,
            subject="alice",
            bot_key="sales_bot",
            prompt="分析一下",
            request_id="req-bad",
            model="claude-haiku-4-5",
            new_session=False,
        )
    assert exc.value.status == 422

    # 私聊：未知模型 / 已退役模型 → 422
    for bad_model in ("  ", "nonexistent-model", "claude-retired-1"):
        with pytest.raises(TokenError) as exc:
            await service.create_for_client(
                db_session,
                client=client,
                subject="alice",
                bot_key="sales_bot",
                prompt="分析一下",
                request_id=None,
                model=bad_model,
            )
        assert exc.value.status == 422

    # 私聊：省略 new_session 与传 new_session=True 指纹一致，幂等重放不报 409
    first, created = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="分析一下",
        request_id="req-m1",
        model="claude-haiku-4-5",
    )
    await db_session.commit()
    assert created and first.requested_model == "claude-haiku-4-5"

    again, created2 = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="分析一下",
        request_id="req-m1",
        model="claude-haiku-4-5",
        new_session=True,
    )
    assert not created2 and again.id == first.id

    # 同 request_id 换 model → 409
    with pytest.raises(TokenError) as conflict:
        await service.create_for_client(
            db_session,
            client=client,
            subject="alice",
            bot_key="sales_bot",
            prompt="分析一下",
            request_id="req-m1",
            model="claude-sonnet-4-6",
        )
    assert conflict.value.status == 409

    # 模型退役后，原 request_id 仍可幂等重放
    cat = await db_session.scalar(
        select(ModelCatalog).where(ModelCatalog.model == "claude-haiku-4-5")
    )
    assert cat is not None
    cat.retired = True
    await db_session.commit()
    replayed, created3 = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="分析一下",
        request_id="req-m1",
        model="claude-haiku-4-5",
    )
    assert not created3 and replayed.id == first.id

    # 若模型恰等于当前 bot.model，即使已退役仍放行（兼容 restricted 白名单退役模型）
    bot.model = "claude-retired-1"
    await db_session.commit()
    same_bot_model, created4 = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="用默认退役模型",
        request_id="req-retired-default",
        model="claude-retired-1",
    )
    assert created4 and same_bot_model.requested_model == "claude-retired-1"


async def test_group_mode_requires_new_session_when_model_specified(db_session):
    _, _, _, client, _ = await _setup(db_session, group_route=True)

    # 群承接：即使 model == bot.model，未传或传 false 均报 422
    for ns in (None, False):
        with pytest.raises(TokenError) as exc:
            await service.create_for_client(
                db_session,
                client=client,
                subject=None,
                bot_key="sales_bot",
                prompt="群里跑一下",
                request_id=None,
                model="claude-sonnet-4-6",
                new_session=ns,
            )
        assert exc.value.status == 422

    # 群承接：传 new_session=True 放行，且落在独立会话
    row, created = await service.create_for_client(
        db_session,
        client=client,
        subject=None,
        bot_key="sales_bot",
        prompt="群里跑一下",
        request_id="grp-m1",
        model="claude-haiku-4-5",
        new_session=True,
    )
    await db_session.commit()
    assert created and row.new_session is True and row.requested_model == "claude-haiku-4-5"
    bus_task = await db_session.get(Task, row.task_id)
    assert bus_task is not None and bus_task.session_key == f"api:{row.id}"


async def test_override_execution_effort_fit_and_continuation_without_api_task_id(
    db_engine, db_session
):
    bot, relay, _, client, _ = await _setup(db_session)
    row, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="用 haiku 总结一下",
        request_id="run-haiku",
        model="claude-haiku-4-5",
    )
    await db_session.commit()

    # 开轮前查询：requested_model 已记，effective_model 为 null
    before = await service.view(db_session, row)
    assert before["requested_model"] == "claude-haiku-4-5"
    assert before["effective_model"] is None
    assert before["model_overridden"] is False
    assert before["model_fallback"] is False

    await _trigger_sent(db_session, row)
    task = await _claim(db_session)
    fake = await _run(db_engine, task)

    # ChatRequest 使用覆盖模型，effort 从 max 自动降级为 high（haiku 不支持 max）
    assert fake.requests[0]["model"] == "claude-haiku-4-5"
    assert fake.requests[0]["effort"] == "high"
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None and log.model == "claude-haiku-4-5"

    # Bot 本身未被篡改
    await db_session.refresh(bot)
    assert bot.model == "claude-sonnet-4-6" and bot.effort_level == "max"

    await db_session.refresh(row)
    after = await service.view(db_session, row)
    assert after["effective_model"] == "claude-haiku-4-5"
    assert after["model_overridden"] is True
    assert after["model_fallback"] is False
    assert after["model_fallback_reason"] is None

    # 模拟不带 api_task_id 的续接轮（如 choice_submit / 凭证续接）：仅凭 session_key 仍沿用指定模型
    target_relay, chosen, effort = await api_chat.resolve_turn_model(
        db_session, f"api:{row.id}", bot, relay
    )
    assert target_relay.id == relay.id and chosen == "claude-haiku-4-5" and effort == "high"


async def test_unspecified_model_follows_bot_model_on_continuation(db_session):
    bot, relay, _, client, _ = await _setup(db_session)
    row, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="未指定模型的老任务",
        request_id="req-old",
    )
    await db_session.commit()

    # 管理员修改默认模型后，未指定 model 的任务续接轮仍走最新 bot.model，不标 model_overridden
    bot.model = "claude-haiku-4-5"
    await db_session.commit()
    target_relay, override, effort = await api_chat.resolve_turn_model(
        db_session, f"api:{row.id}", bot, relay
    )
    await db_session.commit()
    await db_session.refresh(row)
    assert target_relay.id == relay.id and override is None and effort == "max"
    assert row.effective_model is None and row.model_overridden is False


async def test_fallback_is_sticky_and_model_overridden_is_cumulative(db_session):
    bot, relay, member, client, _ = await _setup(db_session)
    # 场景 A：首轮指定 codex 模型，当前 claude Runtime 不支持 → 回退 bot.model
    row_fb, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="跨 provider 模型测试",
        request_id="req-fb",
        model="gpt-5.4",
    )
    await db_session.commit()
    _, chosen1, _ = await api_chat.resolve_turn_model(db_session, f"api:{row_fb.id}", bot, relay)
    await db_session.commit()
    await db_session.refresh(row_fb)
    assert chosen1 == "claude-sonnet-4-6"
    assert row_fb.model_fallback is True
    assert row_fb.model_fallback_reason == service.MODEL_FALLBACK_UNSUPPORTED
    assert row_fb.model_overridden is False

    # 即使之后换成 codex Runtime，已回退的任务不再切回 requested_model
    relay.model_provider = "codex"
    bot.model = "gpt-5.4"
    await db_session.commit()
    # 先验证：就算 bot.model 还是另一个模型，已回退也坚持用 bot.model
    bot.model = "claude-sonnet-4-6"
    _, chosen2, _ = await api_chat.resolve_turn_model(db_session, f"api:{row_fb.id}", bot, relay)
    assert chosen2 == "claude-sonnet-4-6"

    # 场景 B：首轮跑 haiku（model_overridden=True），换机后二轮回退 bot.model，
    # model_overridden 仍保持 True
    relay.model_provider = "claude"
    bot.model = "claude-sonnet-4-6"
    await db_session.commit()
    row_cum, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="多轮累计测试",
        request_id="req-cum",
        model="claude-haiku-4-5",
    )
    await db_session.commit()
    await api_chat.resolve_turn_model(db_session, f"api:{row_cum.id}", bot, relay)
    await db_session.commit()
    await db_session.refresh(row_cum)
    assert row_cum.model_overridden is True and row_cum.model_fallback is False

    # 限制 relay 只支持 sonnet，模拟二轮回退
    relay.supported_models_mode = "restricted"
    relay.supported_models = ["claude-sonnet-4-6"]
    await db_session.commit()
    _, chosen_turn2, _ = await api_chat.resolve_turn_model(
        db_session, f"api:{row_cum.id}", bot, relay
    )
    await db_session.commit()
    await db_session.refresh(row_cum)
    assert chosen_turn2 == "claude-sonnet-4-6"
    assert row_cum.model_fallback is True
    assert row_cum.model_overridden is True

    # 验证 recall.py：model_overridden=True 时禁止完整召回
    trigger_cum = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"api-task:{row_cum.id}:trigger")
    )
    assert trigger_cum is not None
    trigger_cum.payload = {**trigger_cum.payload, "_feishu_message_id": "om_cum_reply"}
    await db_session.commit()
    recalled = await recall.recall(
        db_session,
        bot_id=bot.id,
        chat_id="p2p-alice",
        user_id=member.id,
        parent_id="om_cum_reply",
        session_key="p2p-alice",
        relay_session_id=uuid.uuid4(),
        cipher=None,
        base_url="https://example.com",
        now=datetime.now(UTC),
    )
    assert recalled is None


async def test_recall_blocks_open_pending_model_task_but_allows_cancelled(db_session):
    bot, _, member, client, _ = await _setup(db_session)
    row, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="排队中还没开轮的任务",
        request_id="req-pending",
        model="claude-haiku-4-5",
    )
    await db_session.commit()
    trigger_pending = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"api-task:{row.id}:trigger")
    )
    assert trigger_pending is not None
    trigger_pending.payload = {**trigger_pending.payload, "_feishu_message_id": "om_pending"}
    await db_session.commit()

    # 尚在 OPEN 且 effective_model 未定型：暂时拦截完整召回
    blocked = await recall.recall(
        db_session,
        bot_id=bot.id,
        chat_id="p2p-alice",
        user_id=member.id,
        parent_id="om_pending",
        session_key="p2p-alice",
        relay_session_id=uuid.uuid4(),
        cipher=None,
        base_url="https://example.com",
        now=datetime.now(UTC),
    )
    assert blocked is None

    # 任务在开轮前取消：不再永久拦截，允许员工引用重做
    bus_task = await db_session.get(Task, row.task_id)
    assert bus_task is not None
    bus_task.status = "cancelled"
    await db_session.commit()
    allowed = await recall.recall(
        db_session,
        bot_id=bot.id,
        chat_id="p2p-alice",
        user_id=member.id,
        parent_id="om_pending",
        session_key="p2p-alice",
        relay_session_id=uuid.uuid4(),
        cipher=None,
        base_url="https://example.com",
        now=datetime.now(UTC),
    )
    assert allowed is not None and "排队中还没开轮的任务" in allowed.text


async def test_human_collaboration_resume_keeps_api_session_key(db_session):
    bot, _, member, client, _ = await _setup(db_session)
    row, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="需要找同事确认的任务",
        request_id="req-collab",
        model="claude-haiku-4-5",
    )
    await db_session.commit()
    source_task = await db_session.get(Task, row.task_id)
    assert source_task is not None and source_task.session_key == f"api:{row.id}"

    helper = User(login_name="u-bob", display_name="鲍勃", email="bob@example.test")
    db_session.add(helper)
    await db_session.flush()
    partner = BotHumanPartner(source_bot_id=bot.id, user_id=helper.id, responsibility="审核")
    db_session.add(partner)
    await db_session.flush()
    reply_ev = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id="om_helper_reply",
        chat_id="p2p-bob",
        chat_type="single",
        sender_platform_user_id="ou_bob",
        kind="message",
        payload={"text": "同意"},
        reply_context={},
    )
    db_session.add(reply_ev)
    await db_session.flush()
    collab = HumanCollaboration(
        partner_id=partner.id,
        bot_id=bot.id,
        helper_user_id=helper.id,
        helper_platform_user_id="ou_bob",
        source_task_id=source_task.id,
        origin_kind="chat",
        origin_user_id=member.id,
        origin_platform_user_id="ou_alice",
        origin_chat_id="p2p-alice",
        origin_chat_type="single",
        origin_event_id=source_task.inbound_event_id,
        channel="direct",
        question="能通过吗？",
        status="answered",
        reply_event_id=reply_ev.id,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    db_session.add(collab)
    await db_session.flush()

    await human_collaboration.start_resume(db_session, collab)
    await db_session.commit()
    assert collab.resume_task_id is not None
    resumed = await db_session.get(Task, collab.resume_task_id)
    assert resumed is not None and resumed.session_key == f"api:{row.id}"


async def test_overridden_model_failure_does_not_taint_account_or_relay_health(
    db_engine, db_session
):
    bot, relay, _, client, _ = await _setup(db_session)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    node.capabilities = {
        "claude": {
            "seats": [{"id": "seat00000001", "active": True, "account": "acct@example.test"}]
        }
    }
    account = RuntimeAccount(
        provider="claude",
        account="acct@example.test",
        five_hour_used_pct=Decimal("25.00"),
        seven_day_used_pct=Decimal("40.00"),
    )
    db_session.add(account)
    relay.health_status = "healthy"
    await db_session.commit()

    # 1. note_limit_hit(require_high_usage=True) 在 92% 或已过重置时刻时，不把共享账号标耗尽
    account.five_hour_used_pct = Decimal("92.00")
    account.five_hour_resets_at = datetime.now(UTC) + timedelta(hours=1)
    await db_session.commit()
    await note_limit_hit(db_session, relay.id, "seat00000001", require_high_usage=True)
    await db_session.commit()
    await db_session.refresh(account)
    assert account.exhausted_until is None

    # 100% 但重置时间已过期（陈数据）：仍不标记耗尽
    account.five_hour_used_pct = Decimal("100.00")
    account.five_hour_resets_at = datetime.now(UTC) - timedelta(minutes=5)
    await db_session.commit()
    await note_limit_hit(db_session, relay.id, "seat00000001", require_high_usage=True)
    await db_session.commit()
    await db_session.refresh(account)
    assert account.exhausted_until is None

    # 未过期且达到 100%：明确账号级耗尽，正常标记
    account.five_hour_resets_at = datetime.now(UTC) + timedelta(hours=1)
    await db_session.commit()
    await note_limit_hit(db_session, relay.id, "seat00000001", require_high_usage=True)
    await db_session.commit()
    await db_session.refresh(account)
    assert account.exhausted_until is not None

    # 2. 指定非默认模型触发 model_request_failed 时，不把 Runtime health_status 写成 down
    row, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="触发模型报错",
        request_id="req-fail",
        model="claude-haiku-4-5",
    )
    await db_session.commit()
    await _trigger_sent(db_session, row)
    task = await _claim(db_session)
    await _run(db_engine, task, relay=FakeRelay("http_500"))
    await db_session.refresh(relay)
    assert relay.health_status == "healthy"


async def test_multi_group_shared_service_account_does_not_cross_replay(db_session):
    bot, _, _, client, _ = await _setup(db_session, group_route=True)
    route1 = await db_session.scalar(
        select(ApiClientGroupRoute).where(ApiClientGroupRoute.chat_id == "oc_ops")
    )
    assert route1 is not None
    # 第二个群共用同一个服务账号
    db_session.add(
        ApiClientGroupRoute(
            client_key=client.app_key,
            bot_id=bot.id,
            chat_id="oc_ops_2",
            service_user_id=route1.service_user_id,
        )
    )
    await db_session.commit()

    first, created1 = await service.create_for_client(
        db_session,
        client=client,
        subject=None,
        bot_key="sales_bot",
        chat_id="oc_ops",
        prompt="检查告警",
        request_id="req-grp-cross",
        model="claude-haiku-4-5",
        new_session=True,
    )
    await db_session.commit()
    assert created1

    # 同 request_id 换群 → 409（不串群重放）
    with pytest.raises(TokenError) as conflict:
        await service.create_for_client(
            db_session,
            client=client,
            subject=None,
            bot_key="sales_bot",
            chat_id="oc_ops_2",
            prompt="检查告警",
            request_id="req-grp-cross",
            model="claude-haiku-4-5",
            new_session=True,
        )
    assert conflict.value.status == 409

    # 不同 request_id 在第二个群发起同内容同模型 → 新建任务（不跨群去重）
    second, created2 = await service.create_for_client(
        db_session,
        client=client,
        subject=None,
        bot_key="sales_bot",
        chat_id="oc_ops_2",
        prompt="检查告警",
        request_id="req-grp-2",
        model="claude-haiku-4-5",
        new_session=True,
    )
    await db_session.commit()
    assert created2 and second.id != first.id and second.chat_id == "oc_ops_2"


async def test_human_collab_resume_gets_footer_and_readable_rate_limit_without_card(
    db_engine, db_session
):
    from coreman.core.db.models import InteractionState

    bot, _, member, client, _ = await _setup(db_session)
    row, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="需要找同事确认的任务",
        request_id="req-collab-fin",
        model="claude-haiku-4-5",
    )
    await db_session.commit()
    source_task = await db_session.get(Task, row.task_id)
    assert source_task is not None

    helper = User(login_name="u-bob2", display_name="鲍勃二号", email="bob2@example.test")
    db_session.add(helper)
    await db_session.flush()
    partner = BotHumanPartner(source_bot_id=bot.id, user_id=helper.id, responsibility="审核")
    db_session.add(partner)
    await db_session.flush()
    reply_ev = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id="om_helper_reply_2",
        chat_id="p2p-bob2",
        chat_type="single",
        sender_platform_user_id="ou_bob2",
        kind="message",
        payload={"text": "同意"},
        reply_context={},
    )
    db_session.add(reply_ev)
    await db_session.flush()
    collab = HumanCollaboration(
        partner_id=partner.id,
        bot_id=bot.id,
        helper_user_id=helper.id,
        helper_platform_user_id="ou_bob2",
        source_task_id=source_task.id,
        origin_kind="chat",
        origin_user_id=member.id,
        origin_platform_user_id="ou_alice",
        origin_chat_id="p2p-alice",
        origin_chat_type="single",
        origin_event_id=source_task.inbound_event_id,
        channel="direct",
        question="能通过吗？",
        status="answered",
        reply_event_id=reply_ev.id,
        response="同意",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    db_session.add(collab)
    await db_session.flush()
    await human_collaboration.start_resume(db_session, collab)
    # 把源任务标成 succeeded，避免被 _claim 先领走
    source_task.status = "succeeded"
    await db_session.commit()

    resumed_task = await _claim(db_session)
    assert resumed_task.id == collab.resume_task_id
    fake = await _run(db_engine, resumed_task)
    assert fake.requests[0]["model"] == "claude-haiku-4-5"
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == resumed_task.id))
    assert log is not None and log.model == "claude-haiku-4-5"
    # P2-1：求助续接轮跑在 api:<uuid> 独立会话里，终稿带「不在当前对话上下文中」尾注
    assert "不在当前对话上下文中" in (log.response_content or "")

    # P2-2：不带 api_client 的 api:<uuid> 续接轮撞限时，返回可读说明且不发切换卡
    collab2_ev = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id="om_helper_reply_rl",
        chat_id="p2p-bob2",
        chat_type="single",
        sender_platform_user_id="ou_bob2",
        kind="message",
        payload={"text": "再试"},
        reply_context={},
    )
    db_session.add(collab2_ev)
    await db_session.flush()
    from coreman.core.bus import tasks as bus_tasks

    rl_task = await bus_tasks.enqueue(
        db_session,
        bus_tasks.NewTask(
            bot_id=bot.id,
            kind="chat",
            user_id=member.id,
            inbound_event_id=collab2_ev.id,
            session_key=f"api:{row.id}",
            dedupe_key=f"test-rl:{row.id}",
            payload={},
        ),
    )
    await db_session.commit()
    assert rl_task is not None
    claimed_rl = await _claim(db_session)
    assert claimed_rl.id == rl_task.id
    await _run(db_engine, claimed_rl, relay=FakeRelay("rate_limited"))
    rl_log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == claimed_rl.id))
    assert rl_log is not None
    assert "You've hit your limit" not in (rl_log.response_content or "")
    assert "不在当前对话上下文中" in (rl_log.response_content or "")
    # 不发切换卡
    card = await db_session.scalar(
        select(InteractionState).where(InteractionState.kind == "relay_switch")
    )
    assert card is None


async def test_background_watch_log_uses_origin_turn_overridden_model(db_engine, db_session):
    from coreman.core.db.models import BackgroundRun
    from coreman.runtime.worker.background_watch import _Watch
    from tests.integration.worker_helpers import build_ctx

    bot, relay, member, client, _ = await _setup(db_session)
    row, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="后台日志模型测试",
        request_id="req-bg-model",
        model="claude-haiku-4-5",
    )
    await db_session.commit()
    await _trigger_sent(db_session, row)
    task = await _claim(db_session)
    await _run(db_engine, task)

    bg_run = BackgroundRun(
        bot_id=bot.id,
        relay_server_id=relay.id,
        platform="feishu",
        chat_type="single",
        chat_id="p2p-alice",
        session_key=f"api:{row.id}",
        relay_session_id=uuid.uuid4(),
        origin_task_id=task.id,
        owner_user_id=member.id,
        owner_platform_user_id="ou_alice",
        state="running",
        deadline=datetime.now(UTC) + timedelta(minutes=10),
    )
    db_session.add(bg_run)
    await db_session.commit()

    from coreman.core.bus import tasks as bus_tasks

    watch_task = await bus_tasks.enqueue(
        db_session,
        bus_tasks.NewTask(
            bot_id=bot.id,
            kind="background_watch",
            user_id=member.id,
            session_key=f"api:{row.id}",
            dedupe_key=f"bg-watch:{bg_run.id}",
            payload={"run_id": bg_run.id},
        ),
    )
    await db_session.commit()
    assert watch_task is not None

    ctx = build_ctx(db_engine, watch_task)
    watch = _Watch(ctx, bg_run, bot, relay, False)
    watch.delivered = ["后台完成了"]
    await watch.flush_log()

    bg_log = await db_session.scalar(
        select(ChatLog)
        .where(ChatLog.task_id == watch_task.id, ChatLog.message_content == "（后台任务）")
        .order_by(ChatLog.id.desc())
    )
    assert bg_log is not None and bg_log.model == "claude-haiku-4-5"


async def test_same_runtime_node_switches_to_sibling_provider_and_falls_back_when_unready(
    db_engine, db_session
):
    bot, claude_relay, _, client, _ = await _setup(db_session)
    node = await db_session.get(RuntimeNode, claude_relay.runtime_node_id)
    assert node is not None
    node.capabilities = {
        **(node.capabilities or {}),
        "antigravity": {"installed": True, "login": "ready"},
    }
    ag_relay = RelayServer(
        name="node-antigravity",
        model_provider="antigravity",
        supported_models_mode="inherit",
        is_active=True,
        runtime_node_id=node.id,
        health_status="healthy",
    )
    db_session.add(ag_relay)
    await db_session.commit()

    # 1. 同 RuntimeNode 下 antigravity 实例就绪：路由到该实例执行，不回退
    row, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="用 antigravity 执行",
        request_id="req-ag-ok",
        model="antigravity/gemini-4-neon",
    )
    await db_session.commit()
    await _trigger_sent(db_session, row)
    task = await _claim(db_session)
    fake = await _run(db_engine, task)

    assert fake.requests[0]["model"] == "antigravity/gemini-4-neon"
    # bot.effort_level="max"，antigravity/gemini-4-neon 仅支持到 xhigh → 自动降档为 xhigh
    assert fake.requests[0]["effort"] == "xhigh"
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None
    assert log.relay_server_id == ag_relay.id
    assert log.model == "antigravity/gemini-4-neon"
    await db_session.refresh(row)
    assert row.effective_model == "antigravity/gemini-4-neon"
    assert row.model_overridden is True
    assert row.model_fallback is False
    assert row.model_fallback_reason is None
    # 员工原绑定不变
    await db_session.refresh(bot)
    assert bot.relay_server_id == claude_relay.id and bot.model == "claude-sonnet-4-6"

    # 2. 同节点 antigravity 未登录就绪时，安全回退到 claude 默认模型
    node.capabilities = {
        **(node.capabilities or {}),
        "antigravity": {"installed": True, "login": "required"},
    }
    await db_session.commit()
    row_unready, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="未就绪时回退",
        request_id="req-ag-unready",
        model="antigravity/gemini-4-neon",
    )
    await db_session.commit()
    target_relay, chosen, _ = await api_chat.resolve_turn_model(
        db_session, f"api:{row_unready.id}", bot, claude_relay
    )
    await db_session.commit()
    await db_session.refresh(row_unready)
    assert target_relay.id == claude_relay.id
    assert chosen == "claude-sonnet-4-6"
    assert row_unready.model_fallback is True
    assert row_unready.model_fallback_reason == service.MODEL_FALLBACK_UNSUPPORTED
