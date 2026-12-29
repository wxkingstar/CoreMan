import asyncio
import json
import re
import uuid
from typing import Literal

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, streams, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import chat_logs
from coreman.core.chat.redaction import PLACEHOLDER
from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    BusinessSystem,
    ChatLog,
    ChatSession,
    InboundEvent,
    OutboxItem,
    TaskStream,
    User,
    UserIdentity,
)
from coreman.core.i18n.messages import msg
from coreman.core.relay.observations import HealthObservation, save_health
from coreman.core.runtime_nodes.transport import NODE_DRAINING, NODE_ERRORS, NODE_OFFLINE
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.worker_helpers import build_ctx, seed_bot, turn_block, user_input


def message(
    text: str,
    *,
    platform: str = "wecom",
    sender: str = "zs",
    chat_type: str = "single",
    chat_id: str | None = None,
    parts=None,
    kind="message",
):  # type: ignore[no-untyped-def]
    return {
        "platform": platform,
        "kind": kind,
        "chat_type": chat_type,
        "chat_id": chat_id or sender,
        "sender": {"platform_user_id": sender, "open_id": None},
        "message_id": f"m-{uuid.uuid4()}",
        "mentions_bot": False,
        "parts": parts if parts is not None else [{"type": "text", "text": text}],
        "card_action": None,
        "raw": {},
    }


async def chat_task(session: AsyncSession, bot: Bot, text: str, **kw):  # type: ignore[no-untyped-def]
    m = message(text, platform=bot.platform, **kw)
    ev = InboundEvent(
        bot_id=bot.id,
        platform=m["platform"],
        platform_msg_id=m["message_id"],
        kind=m["kind"],
        chat_type=m["chat_type"],
        chat_id=m["chat_id"],
        sender_platform_user_id=m["sender"]["platform_user_id"],
        payload=m,
        reply_context={"gateway_instance": "gw", "req_id": f"r-{m['message_id']}"},
    )
    session.add(ev)
    await session.flush()
    t = await tasks.enqueue(
        session,
        NewTask(
            bot_id=bot.id,
            kind="chat",
            payload={
                "message": m,
                "bot_key": bot.bot_key,
                "platform_user_id": m["sender"]["platform_user_id"],
            },
            session_key=m["chat_id"],
            inbound_event_id=ev.id,
        ),
    )
    await session.commit()
    assert t
    # tasks.claimed_by 有外键，认领之前实例必须先登记（与 test_command_handler.py 同）。
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    claimed = await tasks.claim(session, lane="normal", instance_id="worker-test")
    await session.commit()
    assert claimed and claimed.id == t.id
    return claimed


async def run(engine: AsyncEngine, task, relay: FakeRelay):  # type: ignore[no-untyped-def]
    ctx = build_ctx(engine, task, relay_client_factory=lambda _r: relay.client())
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    return ctx


async def stream_of(session: AsyncSession, task_id: int) -> TaskStream:
    return (
        await session.execute(select(TaskStream).where(TaskStream.task_id == task_id))
    ).scalar_one()


async def test_normal_round_trip_new_session_then_resume(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay_row, _ = await seed_bot(db_session, env={"DB_PASSWORD": "pw"})
    fake = FakeRelay("normal_observed_model")
    t1 = await chat_task(db_session, bot, "你好")
    await run(db_engine, t1, fake)
    s = await stream_of(db_session, t1.id)
    assert s.is_complete and s.final_text and s.final_text.endswith(msg("done_suffix"))
    viewer = f"http://localhost/api/admin/runtime-nodes/{relay_row.runtime_node_id}/claude/session/"
    assert (
        s.final_text.startswith(f"📎 查看实时聊天记录：[链接>>]({viewer}")
        and "你好，世界\n\n。" in s.final_text
    )
    assert (
        "🔧 **Bash**" in s.thinking_md
        and s.thinking_md.startswith(msg("thinking_start"))
        and s.session_url
    )
    assert s.stream_id.startswith("bot:sales_bot|user:zs|ts:")
    row = await tasks.get(db_session, t1.id)
    assert row and row.status == "succeeded"
    await db_session.refresh(relay_row)
    assert relay_row.model_health["check_kind"] == "conversation"
    assert relay_row.model_health["reply_verified"] is True
    assert relay_row.model_health["model"] == "claude-observed"
    assert relay_row.model_health["requested_model"] != "claude-observed"
    log = (await db_session.execute(select(ChatLog))).scalar_one()
    assert (
        log.status == "success"
        and log.input_tokens == 100
        and log.output_tokens == 20
        and log.cache_read_tokens == 80
    )
    assert (
        log.tools_used == ["Bash"]
        and log.message_content == "你好"
        and log.chat_type == "single"
        and log.relay_server_id == relay_row.id
    )
    body = fake.requests[0]
    assert body["session_id"] == str(
        (await db_session.execute(select(ChatSession))).scalar_one().relay_session_id
    )
    assert (
        body["env_vars"]["DB_PASSWORD"] == "pw"
        and body["env_vars"]["BOT_KEY"] == "sales_bot"
        and body["env_vars"]["AGENT_CHAT_TYPE"] == "single"
    )
    assert (
        "BOT_USER_LOGIN" not in body["env_vars"]
        and "identity_unknown" in turn_block(body)
        and "identity_unknown" not in body["messages"][0]["content"]
    )
    assert "你是销售" in body["messages"][0]["content"] and user_input(body) == "你好"
    t2 = await chat_task(db_session, bot, "继续")
    await run(db_engine, t2, fake)
    s2 = await stream_of(db_session, t2.id)
    assert s2.final_text and not s2.final_text.startswith("📎")
    assert fake.requests[1]["session_id"] == body["session_id"]


async def test_first_turn_after_switch_carries_history(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.chat import sessions

    bot, _, _ = await seed_bot(db_session)
    fake = FakeRelay("normal")
    await run(db_engine, await chat_task(db_session, bot, "第一问"), fake)
    sid = fake.requests[0]["session_id"]
    # 会话文件带到了新运行时：原生续聊，续接文本只交给驱动备用，不进本轮块。
    await sessions.carry_over(db_session, bot.id, backend="claude", keep={uuid.UUID(sid)})
    await db_session.commit()
    await run(db_engine, await chat_task(db_session, bot, "第二问"), fake)
    native = fake.requests[1]
    assert native["session_id"] == sid
    assert "第一问" in native["resume_fallback"] and "第一问" not in turn_block(native)
    # 只在首轮带一次。
    await run(db_engine, await chat_task(db_session, bot, "第三问"), fake)
    assert "resume_fallback" not in fake.requests[2]
    # 带不过去：换新会话，续接文本直接进本轮块；首轮失败的话下一轮仍带上。
    await sessions.carry_over(db_session, bot.id, backend="claude", keep=set())
    await db_session.commit()
    fake.scenario = "relay_error"
    await run(db_engine, await chat_task(db_session, bot, "第四问"), fake)
    fake.scenario = "normal"
    await run(db_engine, await chat_task(db_session, bot, "第五问"), fake)
    for text in fake.requests[3:5]:
        assert text["session_id"] != sid and "resume_fallback" not in text
        assert "第三问" in turn_block(text)
    await run(db_engine, await chat_task(db_session, bot, "第六问"), fake)
    assert "上下文续接" not in turn_block(fake.requests[5])


async def test_first_turn_after_switching_back_carries_the_earliest_history(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.chat import sessions

    bot, _, _ = await seed_bot(db_session)
    fake = FakeRelay("normal")
    await run(db_engine, await chat_task(db_session, bot, "最早问"), fake)
    # 第一次换：带不过去，换新会话；中间这条会话里聊了一轮，首轮成功后续接记号清掉。
    await sessions.carry_over(db_session, bot.id, backend="claude", keep=set())
    await db_session.commit()
    await run(db_engine, await chat_task(db_session, bot, "中间问"), fake)
    assert "最早问" in turn_block(fake.requests[1])
    # 再换一次：原会话与更早的那条都在沿革里，本轮块要把两段都带上。
    await sessions.carry_over(db_session, bot.id, backend="claude", keep=set())
    await db_session.commit()
    await run(db_engine, await chat_task(db_session, bot, "最后问"), fake)
    block = turn_block(fake.requests[2])
    assert "最早问" in block and "中间问" in block


async def test_known_identity_and_group_speaker_change(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    u = User(login_name="zhangsan", display_name="张三")
    db_session.add(u)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=u.id, platform="wecom", platform_user_id="zs"))
    await db_session.commit()
    fake = FakeRelay("normal")
    await run(
        db_engine,
        await chat_task(db_session, bot, "hi", chat_type="group", chat_id="g1", sender="zs"),
        fake,
    )
    sp = fake.requests[0]["messages"][0]["content"]
    first = fake.requests[0]["messages"][1]["content"]
    # 身份行带会话标签、写在用户消息开头的本轮块里；system prompt 只声明标签，不写人。
    tag = re.search(r"\[SYS_TURN:([0-9a-f]{8})\]", first)
    assert tag and first.startswith(f"[SYS_TURN:{tag[1]}]\n")
    assert f"[SYS_USER:{tag[1]}] user_id=zs, login=zhangsan, name=张三" in first
    assert first.endswith(f"[/SYS_TURN:{tag[1]}]\n\nhi")
    assert f"identity tag is `{tag[1]}`" in sp and "user_id=zs" not in sp
    assert "换成了" not in first
    assert (
        fake.requests[0]["env_vars"]["BOT_USER_LOGIN"] == "zhangsan"
        and fake.requests[0]["env_vars"]["AGENT_CHAT_ID"] == "g1"
    )
    u2 = User(login_name="lisi", display_name="李四")
    db_session.add(u2)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=u2.id, platform="wecom", platform_user_id="ls"))
    await db_session.commit()
    await run(
        db_engine,
        await chat_task(db_session, bot, "me too", chat_type="group", chat_id="g1", sender="ls"),
        fake,
    )
    second = fake.requests[1]["messages"][1]["content"]
    # 群里换人：同一会话、同一标签，本轮块写新的发言者并点名前后两个人；system prompt 逐字不变。
    assert f"[SYS_USER:{tag[1]}] user_id=ls, login=lisi, name=李四" in second
    assert "发言者从 张三（zhangsan） 换成了 李四（lisi）" in second
    assert fake.requests[1]["messages"][0]["content"] == sp
    logs = (await db_session.execute(select(ChatLog).order_by(ChatLog.id))).scalars().all()
    assert [(x.user_login, x.chat_type, x.chat_id) for x in logs] == [
        ("zhangsan", "group", "g1"),
        ("lisi", "group", "g1"),
    ]


async def test_turn_after_the_user_stopped_the_previous_one_says_so(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.prompting.defaults import STOPPED_PREVIOUS_NOTE

    bot, _, _ = await seed_bot(db_session)
    fake = FakeRelay("normal")
    await run(db_engine, await chat_task(db_session, bot, "hi"), fake)
    assert STOPPED_PREVIOUS_NOTE not in fake.requests[0]["messages"][1]["content"]
    task = await chat_task(db_session, bot, "改成导出本周")
    task.payload = {**task.payload, "stopped_previous": True}
    await run(db_engine, task, fake)
    assert STOPPED_PREVIOUS_NOTE in turn_block(fake.requests[1])


async def test_relay_error_empty_and_tools_only(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay_row, _ = await seed_bot(db_session)
    t = await chat_task(db_session, bot, "a")
    await run(db_engine, t, FakeRelay("relay_error"))
    s = await stream_of(db_session, t.id)
    assert s.is_complete and "⚠️ claude exited" in (s.final_text or "")
    log = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == t.id))).scalar_one()
    assert log.status == "error" and log.error_code == "x_relay_error"
    await db_session.refresh(relay_row)
    assert relay_row.model_health["status"] == "down"
    failed_at = relay_row.model_health["observed_at"]
    t2 = await chat_task(db_session, bot, "b")
    await run(db_engine, t2, FakeRelay("empty"))
    log2 = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == t2.id))).scalar_one()
    assert (
        log2.status == "error" and log2.error_code == "empty_stream" and log2.input_tokens is None
    )
    assert (await stream_of(db_session, t2.id)).final_text.startswith("⚠️ AI 服务返回了空回复")  # type: ignore[union-attr]
    await db_session.refresh(relay_row)
    assert relay_row.model_health["observed_at"] == failed_at
    assert relay_row.last_model_failure["observed_at"] == failed_at
    t3 = await chat_task(db_session, bot, "c")
    await run(db_engine, t3, FakeRelay("tools_only"))
    assert "调用了 2 次工具" in ((await stream_of(db_session, t3.id)).final_text or "")
    assert (await tasks.get(db_session, t3.id)).status == "succeeded"  # type: ignore[union-attr]


async def test_unconfirmed_streams_keep_relay_reason_link_and_partial_text(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    t = await chat_task(db_session, bot, "a")
    await run(db_engine, t, FakeRelay("relay_error_no_finish"))
    s = await stream_of(db_session, t.id)
    assert s.is_complete and "[codex error] codex produced no output" in (s.final_text or "")
    log = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == t.id))).scalar_one()
    assert log.status == "error" and log.error_code == "x_relay_error"
    t2 = await chat_task(db_session, bot, "b")
    await run(db_engine, t2, FakeRelay("empty_no_finish"))
    log2 = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == t2.id))).scalar_one()
    assert log2.status == "error" and log2.error_code == "empty_stream"
    assert (await stream_of(db_session, t2.id)).final_text.startswith("⚠️ AI 服务返回了空回复")  # type: ignore[union-attr]
    t3 = await chat_task(db_session, bot, "c")
    await run(db_engine, t3, FakeRelay("no_finish"))
    log3 = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == t3.id))).scalar_one()
    assert log3.status == "error" and log3.error_code == "incomplete_result"
    assert "半截" in ((await stream_of(db_session, t3.id)).final_text or "")
    assert (await tasks.get(db_session, t3.id)).status == "failed"  # type: ignore[union-attr]


async def test_error_finish_records_model_failure(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay_row, _ = await seed_bot(db_session)
    assert relay_row.model_health is None
    assert relay_row.last_model_failure is None

    task = await chat_task(db_session, bot, "a")
    await run(db_engine, task, FakeRelay("error_finish"))

    result = await tasks.get(db_session, task.id)
    assert result is not None and result.status == "failed"
    log = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == task.id))).scalar_one()
    assert log.status == "error" and log.error_code == "incomplete_result"
    await db_session.refresh(relay_row)
    assert relay_row.model_health is not None
    assert relay_row.model_health["status"] == "down"
    assert relay_row.model_health["error_code"] == "model_request_failed"
    assert relay_row.model_health["reply_verified"] is False
    assert relay_row.last_model_failure == relay_row.model_health


@pytest.mark.parametrize("scenario", ["codex_refused_text", "codex_refused_code"])
@pytest.mark.parametrize("before", ["healthy", "down"])
async def test_a_policy_refusal_fails_only_this_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, scenario: str, before: str
) -> None:
    """模型的安全策略拒答说明不了运行时好坏：这一轮失败并写明原因，健康记录原样不动。"""
    bot, relay_row, _ = await seed_bot(db_session)
    relay_row.model_provider = "codex"
    relay_row.health_status = before
    relay_row.model_health = {"status": before, "observed_at": "2026-01-01T00:00:00+00:00"}
    await db_session.commit()

    task = await chat_task(db_session, bot, "a")
    await run(db_engine, task, FakeRelay(scenario))

    result = await tasks.get(db_session, task.id)
    assert result is not None and result.status == "failed"
    assert result.error_code == "model_refused"
    log = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == task.id))).scalar_one()
    assert log.status == "error" and "被模型安全策略拒答" in (log.error_message or "")
    final = (await stream_of(db_session, task.id)).final_text or ""
    assert "我先看一下改动" in final and msg("model_refused") in final
    assert "[codex error]" not in final
    await db_session.refresh(relay_row)
    assert relay_row.health_status == before and relay_row.health_fail_count == 0
    assert relay_row.model_health == {
        "status": before,
        "observed_at": "2026-01-01T00:00:00+00:00",
    }
    assert relay_row.last_model_failure is None


@pytest.mark.parametrize(
    ("scenario", "code"),
    [("codex_failed", "model_request_failed"), ("codex_rate_limit", "quota_limited")],
)
async def test_other_codex_errors_still_mark_the_runtime_down(
    db_engine: AsyncEngine, db_session: AsyncSession, scenario: str, code: str
) -> None:
    bot, relay_row, _ = await seed_bot(db_session)
    relay_row.model_provider = "codex"
    await db_session.commit()
    await run(db_engine, await chat_task(db_session, bot, "a"), FakeRelay(scenario))
    await db_session.refresh(relay_row)
    assert relay_row.health_status == "down"
    assert relay_row.model_health["error_code"] == code


@pytest.mark.parametrize("node_error", sorted(NODE_ERRORS))
@pytest.mark.parametrize("previous_status", [None, "healthy", "down"])
async def test_runtime_interruption_does_not_change_model_health(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    node_error: str,
    previous_status: Literal["healthy", "down"] | None,
) -> None:
    bot, relay_row, _ = await seed_bot(db_session)
    if previous_status is not None:
        await save_health(
            db_session,
            relay_row.id,
            HealthObservation(
                status=previous_status,
                check_kind="model",
                reply_verified=previous_status == "healthy",
            ),
        )
        await db_session.commit()
        await db_session.refresh(relay_row)
    before = (relay_row.model_health, relay_row.last_model_failure)

    task = await chat_task(db_session, bot, "a")
    await run(db_engine, task, FakeRelay(node_error))

    result = await tasks.get(db_session, task.id)
    assert result is not None and result.status == "failed"
    assert result.error_code == "run_interrupted"
    assert node_error in (result.error_message or "")
    log = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == task.id))).scalar_one()
    assert log.status == "error" and log.error_code == "run_interrupted"
    assert node_error in (log.error_message or "")
    if node_error == "control_lost":
        assert "本机运行时已放弃本轮请求" in (log.error_message or "")
        reply = (await stream_of(db_session, task.id)).final_text or ""
        assert "这一轮中断了" in reply and msg("interrupt_continue") in reply
        assert "control_lost" not in reply
        assert "控制轮询" not in reply
        assert "控制租约" not in reply
        assert "停止日志" not in reply
    await db_session.refresh(relay_row)
    assert (relay_row.model_health, relay_row.last_model_failure) == before


async def test_whitelist_unsupported_help_and_disabled(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    u = User(login_name="vip", display_name="VIP")
    db_session.add(u)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=u.id, platform="wecom", platform_user_id="vip"))
    await db_session.commit()
    bot, _, _ = await seed_bot(db_session, allowed_user_ids=[u.id])
    fake = FakeRelay("normal")
    from coreman.core.observability.metrics import REGISTRY

    def denied_count(reason: str) -> float:
        name = "coreman_whitelist_denied_total"
        return REGISTRY.get_sample_value(name, {"reason": reason}) or 0.0

    unknown_before, outsider_before = denied_count("identity_unknown"), denied_count("not_allowed")
    denied = await chat_task(db_session, bot, "hi", sender="zs")
    await run(db_engine, denied, fake)
    assert (await stream_of(db_session, denied.id)).final_text == msg(
        "no_permission"
    ) and fake.requests == []
    assert (await db_session.execute(select(ChatLog))).scalars().all() == []
    # 拒绝按原因计数：没映射到员工的账号与名单外的员工分开统计。
    assert denied_count("identity_unknown") == unknown_before + 1
    outsider = User(login_name="outsider", display_name="名单外")
    db_session.add(outsider)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=outsider.id, platform="wecom", platform_user_id="out"))
    await db_session.commit()
    await run(db_engine, await chat_task(db_session, bot, "hi", sender="out"), fake)
    assert denied_count("not_allowed") == outsider_before + 1
    assert denied_count("identity_unknown") == unknown_before + 1 and fake.requests == []
    ok = await chat_task(db_session, bot, "hi", sender="vip")
    await run(db_engine, ok, fake)
    assert len(fake.requests) == 1
    # 图片改走下载路径之后，「暂不支持」只剩视频这一类（见 test_chat_handler_media.py）。
    vid = await chat_task(
        db_session,
        bot,
        "",
        sender="vip",
        parts=[{"type": "video", "ref": {"url": "u", "aeskey": "k"}}],
    )
    await run(db_engine, vid, fake)
    assert (await stream_of(db_session, vid.id)).final_text == msg("unsupported_message")
    log = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == vid.id))).scalar_one()
    assert log.message_type == "video" and log.status == "success"
    help_task = await chat_task(db_session, bot, "帮助", sender="vip")
    await run(db_engine, help_task, fake)
    assert (await stream_of(db_session, help_task.id)).final_text == msg("help") and len(
        fake.requests
    ) == 1
    bot.enabled = False
    await db_session.commit()
    off = await chat_task(db_session, bot, "hi", sender="vip")
    await run(db_engine, off, fake)
    row = await tasks.get(db_session, off.id)
    assert row and row.status == "cancelled" and row.error_code == "bot_disabled"
    assert (
        await db_session.execute(select(TaskStream).where(TaskStream.task_id == off.id))
    ).scalar_one_or_none() is None


async def test_user_stop_and_superseded(db_engine: AsyncEngine, db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    fake = FakeRelay("slow", chunk_delay=0.25)
    t = await chat_task(db_session, bot, "long")
    ctx = build_ctx(db_engine, t, relay_client_factory=lambda _r: fake.client())
    runner = asyncio.create_task(ChatTaskHandler().run(ctx))
    # 等它开了流再停：固定睡眠在慢机器上会让取消抢在开流之前（那是另一条路径）。
    await _until_dispatched(fake)
    assert await tasks.request_cancel(db_session, t.id, "user_stop") is True
    await db_session.commit()
    await ctx.heartbeat()
    await asyncio.wait_for(runner, 5)
    await ctx.chat_logs.drain(5)
    s = await stream_of(db_session, t.id)
    assert s.is_complete and s.final_text and s.final_text.endswith(msg("task_stopped_suffix"))
    assert fake.aborted == 1
    row = await tasks.get(db_session, t.id)
    assert row and row.status == "cancelled"
    log = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == t.id))).scalar_one()
    assert (
        log.status == "stopped"
        and log.error_message == "用户主动停止"
        and log.output_tokens is None
    )
    old = await chat_task(db_session, bot, "first")
    old_fake = FakeRelay("slow", chunk_delay=0.25)
    old_ctx = build_ctx(db_engine, old, relay_client_factory=lambda _r: old_fake.client())
    old_runner = asyncio.create_task(ChatTaskHandler().run(old_ctx))
    await _until_dispatched(old_fake)
    new = await chat_task(db_session, bot, "second")
    new_ctx = build_ctx(
        db_engine, new, relay_client_factory=lambda _r: FakeRelay("normal").client()
    )
    hb = asyncio.create_task(_pump(old_ctx))
    await ChatTaskHandler().run(new_ctx)
    await asyncio.wait_for(old_runner, 6)
    hb.cancel()
    await old_ctx.chat_logs.drain(5)
    s_old = await stream_of(db_session, old.id)
    assert s_old.final_text and s_old.final_text.endswith(msg("superseded_suffix"))
    assert (await tasks.get(db_session, new.id)).status == "succeeded"  # type: ignore[union-attr]


async def test_cancel_with_a_sentence_keeps_it_out_of_the_error_code(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """取消原因是写给人看的一句话（牵头方取消、上级任务结束）：错误码归到 cancelled，句子进说明，
    对话记录记成停止而不是超时。"""
    bot, _, _ = await seed_bot(db_session)
    fake = FakeRelay("slow", chunk_delay=0.25)
    t = await chat_task(db_session, bot, "long")
    ctx = build_ctx(db_engine, t, relay_client_factory=lambda _r: fake.client())
    runner = asyncio.create_task(ChatTaskHandler().run(ctx))
    await _until_dispatched(fake)
    said = "上级任务 T-1 已取消"
    assert await tasks.request_cancel(db_session, t.id, said) is True
    await db_session.commit()
    await ctx.heartbeat()
    await asyncio.wait_for(runner, 5)
    await ctx.chat_logs.drain(5)
    row = await tasks.get(db_session, t.id)
    assert row and (row.status, row.error_code, row.error_message) == (
        "cancelled",
        "cancelled",
        said,
    )
    log = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == t.id))).scalar_one()
    assert (log.status, log.error_code, log.error_message) == ("stopped", "cancelled", said)


def test_cancel_outcome_splits_codes_from_sentences() -> None:
    assert tasks.cancel_outcome(None) == ("cancelled", None)
    assert tasks.cancel_outcome("user_stop") == ("user_stop", None)
    assert tasks.cancel_outcome("有人在进展卡上点了暂停") == ("cancelled", "有人在进展卡上点了暂停")


async def test_long_task_done_notice_only_for_streamed_success(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from datetime import UTC, datetime, timedelta

    bot, _, _ = await seed_bot(db_session)

    async def run_with(text: str, relay: FakeRelay, threshold: int):  # type: ignore[no-untyped-def]
        t = await chat_task(db_session, bot, text)
        ctx = build_ctx(db_engine, t, relay_client_factory=lambda _r: relay.client())
        handler = ChatTaskHandler()
        handler.LONG_TASK_SECONDS = threshold
        handler.LONG_TASK_NOTICE_DELAY_SECONDS = 600
        await handler.run(ctx)
        await ctx.chat_logs.drain(5)
        return t

    quick = await run_with("quick", FakeRelay("normal"), 60)
    slow = await run_with("slow", FakeRelay("normal"), 0)
    broken = await run_with("broken", FakeRelay("relay_error"), 0)
    items = {i.dedupe_key: i for i in (await db_session.execute(select(OutboxItem))).scalars()}
    # 流式气泡原地刷新不弹通知：只有按流收尾的成功长任务才另发一条提醒，出错不算完成。
    assert f"{quick.id}:send:long_done" not in items
    assert f"{broken.id}:send:long_done" not in items
    notice = items[f"{slow.id}:send:long_done"]
    assert notice.payload["markdown"] in {msg("long_task_done", seconds=s) for s in range(5)}
    assert notice.target == {"chat_id": "zs"} and notice.status == "pending"
    # 延后入队，让网关先推终稿的 finish 帧。
    assert notice.not_before > datetime.now(UTC) + timedelta(seconds=300)


async def test_busy_session_defers_new_message_instead_of_failing(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func, update

    from coreman.core.db.models import Task

    bot, _, _ = await seed_bot(db_session)
    fake = FakeRelay("normal")

    def handler(**overrides: float) -> ChatTaskHandler:
        h = ChatTaskHandler()
        h.SUPERSEDE_WAIT_SECONDS = 0.2
        h.SUPERSEDE_RETRY_SECONDS = 600
        for key, value in overrides.items():
            setattr(h, key, value)
        return h

    async def run_task(task, h: ChatTaskHandler) -> None:  # type: ignore[no-untyped-def]
        ctx = build_ctx(db_engine, task, relay_client_factory=lambda _r: fake.client())
        await h.run(ctx)
        await ctx.chat_logs.drain(5)

    async def reclaim(task_id: int):  # type: ignore[no-untyped-def]
        await db_session.execute(
            update(Task).where(Task.id == task_id).values(run_after=func.now())
        )
        await db_session.commit()
        claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
        await db_session.commit()
        assert claimed is not None and claimed.id == task_id
        return claimed

    async def stream_count(task_id: int) -> int:
        rows = await db_session.execute(select(TaskStream).where(TaskStream.task_id == task_id))
        return len(rows.scalars().all())

    # 上一轮一直停不下来（认领着却没人收尾）：新消息不再以 session_busy 失败，而是放回队列。
    stuck = await chat_task(db_session, bot, "first")
    new = await chat_task(db_session, bot, "second")
    await run_task(new, handler())
    row = await tasks.get(db_session, new.id)
    assert row is not None and row.status == "queued" and row.claimed_by is None
    assert row.run_after > datetime.now(UTC) + timedelta(seconds=300)
    assert (await tasks.get(db_session, stuck.id)).cancel_requested_at is not None  # type: ignore[union-attr]
    assert fake.requests == [] and await stream_count(new.id) == 0
    # 旧任务退出后再认领：照常作答，同会话仍是串行的。
    await tasks.finish(db_session, stuck.id, status="cancelled", error_code="superseded")
    await db_session.commit()
    again = await reclaim(new.id)
    assert again.attempts == 2
    await run_task(again, handler())
    assert (await tasks.get(db_session, new.id)).status == "succeeded"  # type: ignore[union-attr]
    assert len(fake.requests) == 1

    # 重排次数到头才告诉用户，文案走 i18n。
    stuck2 = await chat_task(db_session, bot, "third")
    busy = await chat_task(db_session, bot, "fourth")
    await run_task(busy, handler(SUPERSEDE_MAX_ATTEMPTS=1))
    row = await tasks.get(db_session, busy.id)
    assert row is not None and row.status == "failed" and row.error_code == "session_busy"
    assert (await stream_of(db_session, busy.id)).final_text == msg("session_busy")
    await tasks.finish(db_session, stuck2.id, status="cancelled", error_code="superseded")
    await db_session.commit()

    # 重排期间同会话又来了更新的消息：重排回来的旧消息已被替代，不再作答。
    stuck3 = await chat_task(db_session, bot, "fifth")
    older = await chat_task(db_session, bot, "sixth")
    await run_task(older, handler())
    assert (await tasks.get(db_session, older.id)).status == "queued"  # type: ignore[union-attr]
    await chat_task(db_session, bot, "seventh")
    await tasks.finish(db_session, stuck3.id, status="cancelled", error_code="superseded")
    await db_session.commit()
    await run_task(await reclaim(older.id), handler())
    row = await tasks.get(db_session, older.id)
    assert row is not None and row.status == "cancelled" and row.error_code == "superseded"
    assert len(fake.requests) == 1 and await stream_count(older.id) == 0


async def _until_dispatched(fake: FakeRelay) -> None:
    """等假 relay 收到对话请求（任务已过开流检查），再留一帧的时间让流真正跑起来。"""
    for _ in range(500):
        if fake.requests:
            break
        await asyncio.sleep(0.02)
    assert fake.requests, "10 秒内没有开流"
    await asyncio.sleep(fake.chunk_delay)


async def _pump(ctx) -> None:  # type: ignore[no-untyped-def]
    while True:
        await asyncio.sleep(0.2)
        await ctx.heartbeat()


async def test_reaped_task_is_not_finished_twice(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """库抖动 → reaper 判这个 worker 失联收了尸，而 worker 其实还活着。

    它必须听心跳的话立刻停手：中止 relay（别再烧算力）、不把任务改回 succeeded、不改写
    reaper 已经写好的终稿（那条没人会再推给用户）、也不补第二条 chat_log。
    """
    bot, _, _ = await seed_bot(db_session)
    fake = FakeRelay("slow", chunk_delay=0.25)
    t = await chat_task(db_session, bot, "会被收尸的长任务")
    tid = t.id
    ctx = build_ctx(db_engine, t, relay_client_factory=lambda _r: fake.client())
    runner = asyncio.create_task(ChatTaskHandler().run(ctx))
    try:
        for _ in range(200):  # 等 relay 真的开始吐帧，再模拟 reaper 在流式进行中收尸
            if fake.requests:
                break
            await asyncio.sleep(0.05)
        assert fake.requests
        await tasks.finish(
            db_session, tid, status="failed", error_code="worker_lost", error_message="收尸"
        )
        await streams.complete(db_session, tid, final_text=msg("worker_lost"))
        # 开流时写下的进行中记录，收尸在同一事务里结掉（同 reaper.reap_lost_tasks）。
        assert await chat_logs.close_running(
            db_session, tid, status="timeout", error_code="worker_lost", error_message="收尸"
        )
        await db_session.commit()
        await ctx.heartbeat()  # reaper 收尸后的第一次心跳：应当就地取消
        await asyncio.wait_for(runner, 10)
    finally:
        runner.cancel()
    await ctx.chat_logs.drain(5)
    db_session.expire_all()
    assert fake.aborted == 1
    row = await tasks.get(db_session, tid)
    assert row and row.status == "failed" and row.error_code == "worker_lost"
    s = await stream_of(db_session, tid)
    assert s.final_text == msg("worker_lost")
    logs = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == tid))).scalars()
    # 只有收尸结掉的那一行：worker 没有把它改回成功，也没有再补一行。
    assert [(r.status, r.error_code) for r in logs] == [("timeout", "worker_lost")]
    assert (await db_session.execute(select(OutboxItem))).scalars().all() == []


async def test_heartbeat_after_own_finish_is_not_taken_for_reaped(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """自己写完终态、协程还在收尾时赶上一次心跳：不是被收了尸，不该走取消。"""
    bot, _, _ = await seed_bot(db_session)
    t = await chat_task(db_session, bot, "hi")
    ctx = build_ctx(db_engine, t)
    assert await tasks.finish(db_session, t.id, status="succeeded", only_active=True)
    await db_session.commit()
    await ctx.heartbeat()
    assert not ctx.cancel_event.is_set()


async def test_long_task_reminder_is_queued_after_the_final_reply(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from datetime import UTC, datetime, timedelta

    bot, _, _ = await seed_bot(db_session)
    t = await chat_task(db_session, bot, "hi")
    now = [1000.0]
    ctx = build_ctx(
        db_engine,
        t,
        relay_client_factory=lambda _r: FakeRelay("normal").client(),
        clock=lambda: now[0],
    )
    handler = ChatTaskHandler()
    handler.LONG_TASK_NOTICE_DELAY_SECONDS = 600
    handler._on_first_event = lambda: now.__setitem__(0, 1075.0)  # 首事件后把时钟拨到 75 秒
    await handler.run(ctx)
    row = await tasks.get(db_session, t.id)
    assert row and row.status == "succeeded"
    assert (await stream_of(db_session, t.id)).is_complete
    (item,) = (await db_session.execute(select(OutboxItem))).scalars().all()
    # 终稿随流收尾；提醒是另一条新消息，且延后可领，不会跑到终稿前面。
    assert item.dedupe_key == f"{t.id}:send:long_done"
    assert item.payload == {"markdown": msg("long_task_done", seconds=75)}
    assert item.not_before > datetime.now(UTC) + timedelta(seconds=300)


async def test_feishu_long_task_reminder_carries_the_feed_card_details(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """飞书：完成提醒带上提问人与耗时，网关据此改发「已完成」消息流卡片；文字留作兜底。"""
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    t = await chat_task(db_session, bot, "@demo-bot 帮我  看看\n这单", chat_type="group")
    event = await db_session.get(InboundEvent, t.inbound_event_id)
    assert event is not None
    now = [1000.0]
    ctx = build_ctx(
        db_engine,
        t,
        relay_client_factory=lambda _r: FakeRelay("normal").client(),
        clock=lambda: now[0],
    )
    handler = ChatTaskHandler()
    handler._on_first_event = lambda: now.__setitem__(0, 1075.0)
    await handler.run(ctx)
    (item,) = (await db_session.execute(select(OutboxItem))).scalars().all()
    assert item.payload == {
        "markdown": msg("long_task_done", seconds=75),
        "_long_done": {
            "user": event.sender_platform_user_id,
            "task_id": t.id,
            "seconds": 75,
            "group": True,
            "question": "帮我 看看 这单",
        },
    }


async def test_allowlist_and_commands_come_before_relay_check(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay_row, _ = await seed_bot(db_session)
    relay_row.is_active = False
    stranger = User(login_name="stranger", display_name="路人")
    db_session.add(stranger)
    await db_session.flush()
    db_session.add(BotAllowedUser(bot_id=bot.id, user_id=stranger.id))
    await db_session.commit()
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好", sender="nobody")
    await run(db_engine, t, fake)
    s = await stream_of(db_session, t.id)
    assert s.final_text == msg("no_permission")  # 而不是 relay 错误
    assert (await db_session.execute(select(ChatLog))).scalars().all() == []
    db_session.add(UserIdentity(user_id=stranger.id, platform="wecom", platform_user_id="nobody"))
    await db_session.commit()
    t2 = await chat_task(db_session, bot, "help", sender="nobody")
    await run(db_engine, t2, fake)
    assert (await stream_of(db_session, t2.id)).final_text == msg("help")  # 命令不需要 relay
    t3 = await chat_task(db_session, bot, "你好", sender="nobody")
    await run(db_engine, t3, fake)
    # 没有可用的运行时：说清要找这位员工的管理员，不是「连接出错，稍后再试」。
    reply = (await stream_of(db_session, t3.id)).final_text or ""
    assert reply == msg("runtime_unconfigured")
    assert "请稍后再试" not in reply and "连接出现错误" not in reply and "未配置" not in reply
    result = await tasks.get(db_session, t3.id)
    assert result is not None and result.status == "failed"
    assert result.error_code == "relay_unavailable"


@pytest.mark.parametrize(
    ("reason", "key"), [(NODE_OFFLINE, "runtime_offline"), (NODE_DRAINING, "runtime_draining")]
)
async def test_unavailable_node_tells_the_user_to_wait_for_it_or_find_an_admin(
    db_engine: AsyncEngine, db_session: AsyncSession, reason: str, key: str
) -> None:
    """节点离线或在维护：回的是这件事本身，记录里的错误码与原因照旧。"""
    bot, _, _ = await seed_bot(db_session)
    fake = FakeRelay("normal")
    fake.transport = httpx.MockTransport(lambda request: httpx.Response(503, text=reason))
    task = await chat_task(db_session, bot, "你好")
    await run(db_engine, task, fake)

    reply = (await stream_of(db_session, task.id)).final_text or ""
    assert reply == msg(key, relay="node-1 / claude")
    assert "请稍后再试" not in reply and "连接出现错误" not in reply and "排空" not in reply
    result = await tasks.get(db_session, task.id)
    assert result is not None and result.status == "failed"
    assert result.error_code == "RelayError"
    assert result.error_message == f"RelayError: HTTP 503: {reason}"
    log = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == task.id))).scalar_one()
    assert log.status == "error" and log.error_code == "RelayError"
    assert log.error_message == f"RelayError: HTTP 503: {reason}"


async def test_feishu_union_private_message_establishes_notification_target(db_engine, db_session):
    from datetime import UTC, datetime

    from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
    from coreman.core.chat.reachability import private_target_valid
    from coreman.core.cron.delivery import enqueue_result
    from coreman.core.db.models import UserReached
    from coreman.runtime.gateway_feishu.inbound import normalize_event

    bot, _, cipher = await seed_bot(db_session)
    bot.platform = "feishu"
    bot.credentials_enc = encrypt_json(
        cipher, {"app_id": "cli_a", "app_secret": "secret"}, CREDENTIALS_AAD
    )
    user = User(login_name="union-human", display_name="Human")
    db_session.add(user)
    await db_session.flush()
    db_session.add(
        UserIdentity(
            user_id=user.id, platform="feishu", platform_user_id="canonical", union_id="on_stable"
        )
    )
    task = await chat_task(db_session, bot, "hello", sender="", chat_id="oc_private")
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    raw = {
        "header": {"app_id": "cli_a", "event_type": "im.message.receive_v1"},
        "event": {
            "sender": {
                "sender_type": "user",
                "sender_id": {"open_id": "ou_app", "union_id": "on_stable"},
            },
            "message": {
                "chat_id": "oc_private",
                "chat_type": "p2p",
                "message_id": event.platform_msg_id,
                "message_type": "text",
                "content": '{"text":"hello"}',
            },
        },
    }
    normalized = normalize_event(
        raw,
        bot_id=bot.id,
        app_id="cli_a",
        bot_open_id="ou_bot",
        gateway_instance="gw",
        now=datetime.now(UTC),
    )
    assert normalized is not None
    event.payload = normalized.model_dump(mode="json")
    event.sender_open_id = "ou_app"
    task.payload = {**task.payload, "message": event.payload}
    await db_session.commit()
    await run(db_engine, task, FakeRelay("normal"))
    reached = await db_session.get(UserReached, (bot.id, user.id))
    assert reached is not None and reached.platform_chat_id == "oc_private"
    log = (await db_session.scalars(select(ChatLog).where(ChatLog.task_id == task.id))).one()
    assert log.user_id == user.id and log.platform_user_id == "canonical"
    result = await enqueue_result(
        db_session,
        bot=bot,
        config={"target_users": [str(user.id)]},
        run_id="union-test",
        content="private notification",
        cipher=cipher,
    )
    assert not result["errors"] and len(result["outbox_ids"]) == 1
    item = await db_session.get(OutboxItem, result["outbox_ids"][0])
    assert item.target["chat_id"] == "oc_private"
    assert item.target["recipient_platform_user_id"] == "canonical"
    assert await private_target_valid(db_session, item)


async def test_leaked_credentials_never_reach_delivery_or_chat_logs(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """模型把本轮令牌复述出来时，用户看到的和库里留下的都只能是占位符。

    提示词已经要求它别这么做，但提示词不是边界：IM 聊天记录与 `chat_logs` 的可见范围都
    远大于「当前发言者」，一枚活着的令牌漏进去就是一次越权。
    """
    bot, _, _ = await seed_bot(db_session, env={"MY_API_KEY": "bot-level-secret-value"})
    u = User(login_name="zhangsan", display_name="张三", email="zhangsan@example.test")
    db_session.add_all([u, BusinessSystem(key="erp", name="ERP", default_for_all_bots=True)])
    await db_session.flush()
    db_session.add(UserIdentity(user_id=u.id, platform="wecom", platform_user_id="zs"))
    await db_session.commit()

    fake = FakeRelay("leaks_credentials")
    task = await chat_task(db_session, bot, "查一下 ERP", sender="zs")
    await run(db_engine, task, fake)

    # 令牌确实签发并注入了（否则这条测试就什么都没验到）。
    token = fake.requests[0]["env_vars"]["BOT_TOKEN_ERP"]
    assert token and token.startswith("eyJ")

    stream = await stream_of(db_session, task.id)
    written = "\n".join(filter(None, [stream.final_text, stream.pending_text, stream.thinking_md]))
    assert token not in written
    assert "bot_token=" + token not in written
    assert PLACEHOLDER in written
    # 正文骨架还在，只有凭据被换掉：不是整段丢弃。
    assert "已调用 ERP" in written

    log = (await db_session.execute(select(ChatLog))).scalar_one()
    assert log.response_content and token not in log.response_content
    # 机器人自己配的密钥同样拦住（env 里任何凭据类键都算）。
    assert "bot-level-secret-value" not in written


async def test_a_resumed_turn_reruns_the_same_message(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """续接（如提问人授权完成后）用同一条入站消息再开一轮：照常跑完、另起一条流。"""
    bot, _, _ = await seed_bot(db_session)
    first = await chat_task(db_session, bot, "看下文档")
    await run(db_engine, first, FakeRelay("normal_observed_model"))
    again = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind="chat",
            payload={**first.payload, "feishu_docs_resume": "x", "serialize_session": True},
            session_key=first.session_key,
            inbound_event_id=first.inbound_event_id,
            dedupe_key="resume-test",
        ),
    )
    await db_session.commit()
    assert again
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert claimed and claimed.id == again.id
    await run(db_engine, claimed, FakeRelay("normal_observed_model"))
    row = await tasks.get(db_session, again.id)
    assert row and row.status == "succeeded"
    assert (await stream_of(db_session, again.id)).is_complete


def _env_note(bot: Bot, **changes):  # type: ignore[no-untyped-def]
    from coreman.core.timeutils import utcnow

    note = {
        "left": [
            {
                "path": "web/node_modules",
                "manager": "npm",
                "lock": "package-lock.json",
                "state": "missing",
            }
        ],
        "more": 0,
        "truncated": False,
        "relay": str(bot.relay_server_id),
        "dir": bot.working_dir,
        "at": utcnow().isoformat(),
    }
    return note | changes


ENV_NOTE = "`web/node_modules`（这台机器上没有；旁边有 package-lock.json，可用 `npm ci` 重装）"


async def test_first_turn_of_each_session_after_a_switch_says_what_was_not_carried(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    fake = FakeRelay("normal")
    await run(db_engine, await chat_task(db_session, bot, "换之前的一轮"), fake)
    assert ENV_NOTE not in turn_block(fake.requests[0])
    bot.workspace_env_note = _env_note(bot)
    await db_session.commit()
    await run(db_engine, await chat_task(db_session, bot, "换之后的第一轮"), fake)
    assert ENV_NOTE in turn_block(fake.requests[1])
    # 同一个会话说过一次就不再说；另一个会话（另一个人的私聊）的第一轮照说。
    await run(db_engine, await chat_task(db_session, bot, "第二轮"), fake)
    assert ENV_NOTE not in turn_block(fake.requests[2])
    await run(db_engine, await chat_task(db_session, bot, "另一个会话", sender="ls"), fake)
    assert ENV_NOTE in turn_block(fake.requests[3])
    # 只读：说明不因为说过而改动员工那一行。
    version = bot.version
    await db_session.refresh(bot)
    assert bot.version == version and bot.workspace_env_note["left"]


@pytest.mark.parametrize("why", ["another-instance", "another-directory", "too-old", "nothing"])
async def test_note_that_no_longer_applies_is_not_shown(
    db_engine: AsyncEngine, db_session: AsyncSession, why: str
) -> None:
    from datetime import timedelta

    from coreman.core.timeutils import utcnow

    bot, _, _ = await seed_bot(db_session)
    bot.workspace_env_note = {
        "another-instance": lambda: _env_note(bot, relay=str(uuid.uuid4())),
        "another-directory": lambda: _env_note(bot, dir="/srv/elsewhere"),
        "too-old": lambda: _env_note(bot, at=(utcnow() - timedelta(hours=25)).isoformat()),
        "nothing": lambda: None,
    }[why]()
    await db_session.commit()
    fake = FakeRelay("normal")
    await run(db_engine, await chat_task(db_session, bot, "hi"), fake)
    assert "环境：换运行时的时候" not in turn_block(fake.requests[0])


async def test_turn_that_is_opened_again_still_carries_the_note(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """同一轮重新开流（它自己的进行中记录已经在库里）：说明还在，不算「说过了」。"""
    from coreman.core.bots import workspace_env
    from coreman.core.chat import chat_logs
    from coreman.core.timeutils import utcnow

    bot, _, _ = await seed_bot(db_session)
    bot.workspace_env_note = _env_note(bot)
    await db_session.commit()
    fake = FakeRelay("normal")
    task = await chat_task(db_session, bot, "hi")
    await run(db_engine, task, fake)
    log = (await db_session.execute(select(ChatLog))).scalar_one()
    same = {
        "session_key": log.session_key,
        "relay_session_id": log.relay_session_id,
        "now": utcnow(),
    }
    assert await workspace_env.take_note(db_session, bot, task_id=task.id, **same) is not None
    assert await workspace_env.take_note(db_session, bot, task_id=task.id + 1, **same) is None
    from datetime import timedelta

    where = {"bot_id": bot.id, "session_key": log.session_key, "except_task": None}
    earlier = utcnow() - timedelta(hours=1)
    assert await chat_logs.turned_since(
        db_session, relay_session_id=log.relay_session_id, since=earlier, **where
    )
    # 这个时刻之后还没有轮次。
    assert not await chat_logs.turned_since(
        db_session, relay_session_id=log.relay_session_id, since=utcnow(), **where
    )
    # 同一个会话键换了新的 relay 会话（过期、续不上原会话）：新会话还没有轮次，它的第一轮照说。
    assert not await chat_logs.turned_since(
        db_session, relay_session_id=uuid.uuid4(), since=earlier, **where
    )


async def test_tool_trace_is_recorded_with_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """每轮把工具名和操作对象记到对话记录上：驱动直接给的、参数里带的都认，没有的留空。"""
    bot, _, _ = await seed_bot(db_session)
    await run(db_engine, await chat_task(db_session, bot, "跑一下测试"), FakeRelay("tool_trace"))
    log = (await db_session.execute(select(ChatLog))).scalar_one()
    assert log.tools_used == ["Read", "Bash", "update_plan"]
    # t 是相对本轮开始的秒数，每条都有。
    assert all(isinstance(entry.pop("t"), float) for entry in log.tool_trace)
    assert log.tool_trace == [
        {"tool": "Read", "target": "docs/guide.md"},
        {"tool": "Bash", "target": "npm test"},
        {"tool": "update_plan", "target": ""},
    ]
    # 没调工具的一轮不记（NULL，不是空数组）。
    await run(db_engine, await chat_task(db_session, bot, "谢谢"), FakeRelay("no_usage"))
    logs = (await db_session.execute(select(ChatLog).order_by(ChatLog.id))).scalars().all()
    assert logs[1].tool_trace is None


async def test_tool_trace_goes_through_the_outbound_gate(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """命令里带着本轮注入的密钥：记到库里的操作对象只能是占位符。"""
    bot, _, _ = await seed_bot(db_session, env={"MY_API_KEY": "bot-level-secret-value"})
    fake = FakeRelay("leaks_in_tool")
    await run(db_engine, await chat_task(db_session, bot, "查订单"), fake)
    assert fake.requests[0]["env_vars"]["MY_API_KEY"] == "bot-level-secret-value"
    log = (await db_session.execute(select(ChatLog))).scalar_one()
    # 密钥不在，请求头的值被盖掉（新的口令写法表打成 ***，或闸门的占位符）。
    assert "bot-level-secret-value" not in json.dumps(log.tool_trace, ensure_ascii=False)
    [entry] = log.tool_trace
    assert entry["tool"] == "Bash" and "https://api.example.com/orders" in entry["target"]
    assert "***" in entry["target"] or PLACEHOLDER in entry["target"]
