"""开一轮时交给模型什么、替谁跑、回复里遮掉什么：手机与排队的提示、引用单独成轮、文件操作结果
只认原来的私聊、开轮前复核发言人，以及员工自己的密钥和后台进程里的旧令牌不外泄。
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.auth.provider_config import HTTPTokenProviderConfig
from coreman.core.bots.secrets import ENV_AAD
from coreman.core.bus import tasks
from coreman.core.chat import sessions
from coreman.core.chat.redaction import PLACEHOLDER
from coreman.core.db.models import (
    Bot,
    BusinessSystem,
    ChatLog,
    ChatSession,
    FeishuSentMessage,
    InboundEvent,
    Task,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import browser_files
from coreman.core.i18n.messages import msg
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes import fake_relay
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_background_runs import (
    OWNER,
    LiveRelay,
    bg_task,
    claim_task,
    feishu_bot,
    feishu_task,
    main_turn_with_background,
    plain_turn,
    runtime,
)
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.worker_helpers import build_ctx, seed_bot, turn_block, user_input

ISSUER = "https://identity.example/token"


def _providers() -> dict[str, HTTPTokenProviderConfig]:
    return {
        "company": HTTPTokenProviderConfig(
            token_url=ISSUER, client_id="agent", client_secret="worker-service-secret"
        )
    }


def _issued(token: str) -> httpx.Response:
    return httpx.Response(
        200, json={"access_token": token, "token_type": "Bearer", "expires_in": 1200}
    )


# ---- 本轮提示 --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("chat_type", "client", "told"),
    [
        ("single", "mobile", True),
        ("single", "desktop", False),
        # 群里读的人设备不一，不按提问人的设备排。
        ("group", "mobile", False),
    ],
)
async def test_the_model_is_told_when_a_private_question_comes_from_a_phone(
    db_engine: AsyncEngine, db_session: AsyncSession, chat_type: str, client: str, told: bool
) -> None:
    bot, _ = await feishu_bot(db_session, capable=False)
    task = await feishu_task(db_session, bot, "怎么导出报表", chat_type=chat_type)
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    assert event is not None
    event.reply_context = {**event.reply_context, "client": client}
    await db_session.commit()
    relay = FakeRelay("normal")
    await run(db_engine, task, relay)
    assert ("提问人这条消息是在手机上发的" in turn_block(relay.requests[0])) is told


@pytest.mark.parametrize(("waited", "shown"), [(42, True), (5, False)])
async def test_a_long_wait_in_the_queue_is_shown_when_the_turn_starts(
    db_engine: AsyncEngine, db_session: AsyncSession, waited: int, shown: bool
) -> None:
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "你好")
    assert task.claimed_at is not None
    task.run_after = task.claimed_at - timedelta(seconds=waited)
    await db_session.commit()
    await run(db_engine, task, FakeRelay("normal"))
    stream = await stream_of(db_session, task.id)
    assert (msg("queued_notice", seconds=waited) in stream.thinking_md) is shown
    assert msg("thinking_start") in stream.thinking_md


# ---- 排队的消息 ------------------------------------------------------------------


async def _say(session: AsyncSession, bot: Bot, text: str, *, parent_id: str | None = None) -> Task:
    mid = f"om_{uuid.uuid4().hex[:12]}"
    context: dict[str, Any] = {"chat_id": "oc_chat", "chat_type": "single", "message_id": mid}
    message = InboundMessage(
        platform="feishu",
        bot_id=bot.id,
        kind="message",
        chat_type="single",
        chat_id="oc_chat",
        sender={"platform_user_id": OWNER},
        message_id=mid,
        parts=[{"type": "text", "text": text}],
        reply_context={**context, "parent_id": parent_id} if parent_id else context,
    )
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    task = await enqueue_inbound(session, snapshot, message, lease_generation=1)
    await session.commit()
    assert task is not None
    return task


async def test_a_queued_message_quoting_another_one_gets_its_own_turn(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """合并只带文字：引用别的消息的那条并进去，模型就不知道「这个」指什么。"""
    bot, _ = await feishu_bot(db_session, capable=False)
    db_session.add(
        FeishuSentMessage(
            bot_id=bot.id, message_id="om_old", chat_id="oc_chat", text="第三列的口径是签收单数"
        )
    )
    await db_session.commit()
    first = await _say(db_session, bot, "先看销售表")
    plain = await _say(db_session, bot, "再看库存表")
    quoting = await _say(db_session, bot, "这个改一下", parent_id="om_old")
    later = await _say(db_session, bot, "顺便加上单位")

    relay = FakeRelay("normal")
    await run(db_engine, await claim_task(db_session, first.id), relay)
    asked = str(user_input(relay.requests[0]))
    assert "先看销售表" in asked and "再看库存表" in asked and "这个改一下" not in asked
    assert (await tasks.get(db_session, plain.id)).error_code == "merged"
    # 引用的那条和它后面的都留着，顺序不乱。
    assert "顺便加上单位" not in asked
    for waiting in (quoting, later):
        assert (await tasks.get(db_session, waiting.id)).status == "queued"

    await run(db_engine, await claim_task(db_session, quoting.id), relay)
    asked = str(user_input(relay.requests[1]))
    assert "这个改一下" in asked and "第三列的口径是签收单数" in asked
    # 引用的那条自己开轮时照样收后面的纯文字，引用内容不丢。
    assert "顺便加上单位" in asked


# ---- 文件操作的结果 --------------------------------------------------------------


@pytest.mark.parametrize("moved", [False, True], ids=["same-chat", "new-session"])
async def test_a_file_result_from_an_earlier_session_tells_the_model_to_stop(
    db_engine: AsyncEngine, db_session: AsyncSession, moved: bool
) -> None:
    """点完卡、续接还在排队时本人开了新会话：结果解不开，要让模型停手，不能当没这回事。"""
    bot, _ = await feishu_bot(db_session, capable=False)
    owner = await db_session.scalar(select(User).where(User.login_name == "owner"))
    assert owner is not None
    relay = FakeRelay("normal")
    asked = await feishu_task(db_session, bot, "看看我的文件")
    await run(db_engine, asked, relay)
    chat = await db_session.get(ChatSession, (bot.id, "oc_chat"))
    assert chat is not None
    sealed = build_ctx(db_engine, asked).cipher.encrypt(
        json.dumps({"tool": "personal_file_list", "result": {"files": ["notes.txt"]}}),
        browser_files.result_aad(bot.id, owner.id, chat.relay_session_id, asked.inbound_event_id),
    )
    follow = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="chat",
            user_id=owner.id,
            session_key="oc_chat",
            inbound_event_id=asked.inbound_event_id,
            dedupe_key="file-card:resume",
            payload={**asked.payload, browser_files.RESULT: sealed, "serialize_session": True},
        ),
    )
    assert follow is not None
    if moved:
        assert await sessions.clear(db_session, bot.id, "oc_chat")
    await db_session.commit()
    await run(db_engine, await claim_task(db_session, follow.id), relay)
    block = turn_block(relay.requests[1])
    assert ("请停止文件操作，不得重试" in block) is moved
    assert ("notes.txt" in block) is not moved


# ---- 开轮前复核发言人 ------------------------------------------------------------


async def test_an_account_rebound_to_someone_else_before_the_turn_opens_runs_as_nobody(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """认出发言人之后、开轮之前，这个聊天账号改绑给了另一位同事：两个人的身份都不能用。"""
    bot, _, _ = await seed_bot(db_session)
    before = User(login_name="before", display_name="原来的人", email="before@example.test")
    after = User(login_name="after", display_name="后来的人", email="after@example.test")
    db_session.add_all(
        [
            before,
            after,
            BusinessSystem(
                key="erp", name="ERP", default_for_all_bots=True, token_provider="company"
            ),
        ]
    )
    await db_session.flush()
    db_session.add(UserIdentity(user_id=before.id, platform="wecom", platform_user_id="zs"))
    await db_session.commit()
    task = await chat_task(db_session, bot, "查 ERP", sender="zs")
    relay = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: relay.client())
    ctx.business_token_providers = _providers()

    async def rebind_while_issuing(request: httpx.Request) -> httpx.Response:
        # 开轮前替原来那位签令牌的这一会儿，管理员改了绑定。
        async with make_session_factory(db_engine)() as other:
            await other.execute(
                update(UserIdentity)
                .where(UserIdentity.platform_user_id == "zs")
                .values(user_id=after.id)
            )
            await other.commit()
        return _issued("external-opaque-token")

    with respx.mock:
        route = respx.post(ISSUER).mock(side_effect=rebind_while_issuing)
        await ChatTaskHandler().run(ctx)
        await ctx.chat_logs.drain(5)
    assert route.call_count == 1
    [body] = relay.requests
    assert "BOT_TOKEN_ERP" not in body["env_vars"] and "BOT_USER_LOGIN" not in body["env_vars"]
    assert "identity_unknown" in turn_block(body)
    log = (await db_session.execute(select(ChatLog))).scalar_one()
    assert log.user_id is None and log.platform_user_id == "zs"


# ---- 回复里遮掉密钥 --------------------------------------------------------------


async def test_the_employees_own_secrets_are_masked_wherever_the_model_repeats_them(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """员工环境变量里的密钥不是 JWT，没有按形状遮挡的兜底，只能靠本轮收集的字面量。"""
    env = {"MY_API_KEY": "bot-level-secret-value", "DB_PASSWORD": "reports-db-pass"}
    bot, _, _ = await seed_bot(db_session, env=env)
    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "repeats_own_secrets",
        lambda: [
            fake_relay._think(f"我打算用 {env['MY_API_KEY']} 查"),
            fake_relay._text(f"密钥是 {env['MY_API_KEY']}。"),
            fake_relay._tool("Bash", "t1"),
            fake_relay._text(f"数据库密码是 {env['DB_PASSWORD']}。"),
            fake_relay.FINISH,
            fake_relay._chunk(None, usage=fake_relay.USAGE),
            fake_relay.DONE,
        ],
    )
    relay = FakeRelay("repeats_own_secrets")
    task = await chat_task(db_session, bot, "查订单")
    await run(db_engine, task, relay)
    # 密钥确实进了这一轮的环境，否则下面什么都没验到。
    assert env.items() <= relay.requests[0]["env_vars"].items()
    stream = await stream_of(db_session, task.id)
    log = (await db_session.execute(select(ChatLog))).scalar_one()
    for written in (stream.final_text, stream.pending_text, log.response_content):
        assert written is not None
        assert f"密钥是 {PLACEHOLDER}。" in written and f"数据库密码是 {PLACEHOLDER}。" in written
    assert f"我打算用 {PLACEHOLDER} 查" in stream.thinking_md
    everything = f"{stream.final_text}{stream.pending_text}{stream.thinking_md}"
    everything += str(log.response_content)
    assert not any(value in everything for value in env.values())


async def test_a_joined_turn_masks_what_the_background_process_was_started_with(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """后台进程里还是开工那一轮的令牌和配置；接进去的一轮自己没有这些，也要照样遮住。"""
    bot, _ = await feishu_bot(db_session)
    erp = await db_session.scalar(select(BusinessSystem).where(BusinessSystem.key == "erp"))
    assert erp is not None
    erp.token_provider = "company"
    cipher = build_ctx(db_engine, Task(id=0, bot_id=bot.id, payload={})).cipher
    bot.env_vars_enc = cipher.encrypt(json.dumps({"MY_API_KEY": "key-before-rotation"}), ENV_AAD)
    await db_session.commit()

    async def turn(text: str, relay: LiveRelay) -> Task:
        task = await feishu_task(db_session, bot, text)
        ctx = build_ctx(db_engine, task, relay_client_factory=relay.client)
        ctx.business_token_providers = _providers()
        with respx.mock(assert_all_called=False) as mock:
            mock.post(ISSUER).mock(return_value=_issued("external-opaque-token"))
            await ChatTaskHandler().run(ctx)
        await ctx.chat_logs.drain(5)
        return task

    started = LiveRelay(chats=[main_turn_with_background()])
    await turn("开工", started)
    [body] = started.bodies("/v1/chat/completions")
    assert body["env_vars"]["BOT_TOKEN_ERP"] == "external-opaque-token"
    assert body["env_vars"]["MY_API_KEY"] == "key-before-rotation"

    # 后台任务还在跑，员工的密钥换过了。
    bot.env_vars_enc = cipher.encrypt(json.dumps({"MY_API_KEY": "key-after-rotation"}), ENV_AAD)
    await db_session.commit()
    said = "令牌是 external-opaque-token，密钥是 key-before-rotation。"
    joined = LiveRelay(
        chats=[[runtime({"live_joined": {"tasks": [bg_task("a")]}}), *plain_turn(said)]]
    )
    task = await turn("用的什么令牌", joined)
    [body] = joined.bodies("/v1/chat/completions")
    assert body["live_join"] is True and "BOT_TOKEN_ERP" not in body.get("env_vars", {})
    stream = await stream_of(db_session, task.id)
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None
    for written in (stream.final_text, stream.pending_text, log.response_content):
        assert written is not None
        assert f"令牌是 {PLACEHOLDER}，密钥是 {PLACEHOLDER}。" in written
        assert "external-opaque-token" not in written and "key-before-rotation" not in written
