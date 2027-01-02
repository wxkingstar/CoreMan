"""上一条还在处理时又发了一条：新消息排队，卡片让本人选停下上一条还是等它做完。"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, tasks
from coreman.core.chat import busy_choice, liveness
from coreman.core.db.models import Bot, OutboxItem, Task, TaskStream
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.integration.worker_helpers import build_ctx, seed_bot


async def _say(session: AsyncSession, bot: Bot, text: str, *, user: str = "zs") -> Task:
    mid = f"m-{uuid.uuid4()}"
    message = InboundMessage(
        platform=bot.platform,
        bot_id=bot.id,
        kind="message",
        chat_type="single",
        chat_id=user,
        sender={"platform_user_id": user},
        message_id=mid,
        parts=[{"type": "text", "text": text}],
        reply_context={"chat_id": user, "chat_type": "single", "message_id": mid},
    )
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    task = await enqueue_inbound(session, snapshot, message, lease_generation=1)
    await session.commit()
    assert task is not None
    return task


async def _click(
    engine: AsyncEngine,
    session: AsyncSession,
    bot: Bot,
    target: Task,
    key: str,
    *,
    user="zs",
    message_id: str = "",
) -> OutboxItem | None:
    message = InboundMessage(
        platform=bot.platform,
        bot_id=bot.id,
        kind="card_action",
        chat_type="single",
        chat_id="zs",
        sender={"platform_user_id": user},
        message_id=f"a-{uuid.uuid4()}",
        card_action={
            "task_id": busy_choice.card_task_id(target.id),
            "card_type": "button_interaction",
            "event_key": key,
        },
        reply_context={
            "chat_id": "zs",
            "chat_type": "single",
            "req_id": "r1",
            **({"message_id": message_id} if message_id else {}),
        },
    )
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    task = await enqueue_inbound(session, snapshot, message, lease_generation=1)
    await session.commit()
    assert task is not None
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    claimed = await tasks.claim(session, lane="fast", instance_id="worker-test")
    await session.commit()
    assert claimed and claimed.id == task.id
    await CardActionHandler().run(build_ctx(engine, claimed))
    return await session.scalar(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id.desc())
    )


async def _refresh(session: AsyncSession, task: Task) -> Task:
    row = await session.get(Task, task.id, populate_existing=True)
    assert row is not None
    return row


async def test_a_second_message_waits_and_offers_a_choice(db_session: AsyncSession) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "导出上周订单")
    assert not first.payload.get("serialize_session")
    assert await db_session.scalar(select(OutboxItem)) is None

    second = await _say(db_session, bot, "改成导出本周")
    assert second.payload["serialize_session"] is True
    card = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert card.target == {"chat_id": "zs"}
    assert card.payload["card"] == busy_choice.offer_card("wecom", second.id)
    assert card.payload["card"]["main_title"]["title"] == msg("busy_title")

    # 连着再发：照样排队，但不再刷一张卡。
    third = await _say(db_session, bot, "再加上退货")
    assert third.payload["serialize_session"] is True
    sends = (await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))).all()
    assert len(sends) == 1
    assert (await _refresh(db_session, first)).cancel_requested_at is None


async def test_feishu_card_quotes_the_new_message(db_session: AsyncSession) -> None:
    bot, _r, _c = await seed_bot(db_session)
    bot.platform = "feishu"
    await db_session.commit()
    await _say(db_session, bot, "导出上周订单")
    second = await _say(db_session, bot, "改成导出本周")
    card = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert card.payload["_reply"] is True
    assert card.target["message_id"] == second.payload["message"]["message_id"]
    assert card.payload["card"]["task_id"] == busy_choice.card_task_id(second.id)


async def _sent(session: AsyncSession) -> OutboxItem:
    """模拟网关把卡片发出去了，回填平台消息 id。"""
    offer = await session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert offer is not None
    offer.status = "sent"
    offer.payload = {**offer.payload, "_feishu_message_id": "om-card"}
    await session.commit()
    return offer


async def _updates(session: AsyncSession) -> list[OutboxItem]:
    rows = await session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    return list(rows)


async def test_feishu_follow_ups_refresh_the_card_already_sent(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    bot.platform = "feishu"
    await db_session.commit()
    first = await _say(db_session, bot, "找一下脚本")
    await db_session.execute(update(Task).where(Task.id == first.id).values(status="running"))
    now = datetime.now(UTC)
    db_session.add(
        TaskStream(
            task_id=first.id,
            bot_id=bot.id,
            platform="feishu",
            stream_id="s1",
            reply_context={},
            lease_generation=1,
            running_since=now - timedelta(minutes=48),
            activity={
                "at": (now - timedelta(minutes=36, seconds=5)).isoformat(),
                "label": "写回复",
                "step": "运行命令：find *.py",
            },
        )
    )
    await db_session.commit()
    second = await _say(db_session, bot, "再查一下库存")
    # 卡还没发出去：不改。
    await _say(db_session, bot, "在吗")
    assert await _updates(db_session) == []

    await _sent(db_session)
    await _click(db_engine, db_session, bot, second, busy_choice.WAIT, message_id="om-card")
    await _say(db_session, bot, "人呢")
    refreshed = (await _updates(db_session))[-1]
    card_id = busy_choice.card_task_id(second.id)
    assert refreshed.target == {"message_id": "om-card", "chat_id": "zs", "task_id": card_id}
    elements = refreshed.payload["card"]["body"]["elements"]
    head = elements[0]["content"]
    assert head.startswith("上一条已经处理了 48 分 ") and "最近 36 分 " in head
    assert "最近一步：运行命令：find &#42;&#46;py" in head
    assert head.endswith("前面还有 3 条。")
    # 点过「等它做完」，这时仍能改主意停下。
    keys = [e["behaviors"][0]["value"]["event_key"] for e in elements if e["tag"] == "button"]
    assert busy_choice.STOP in keys
    sends = await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert len(sends.all()) == 1

    # 已经点了停下：后面再发的不把结果卡改回去。
    await _click(db_engine, db_session, bot, second, busy_choice.STOP, message_id="om-card")
    count = len(await _updates(db_session))
    await _say(db_session, bot, "再加一条")
    assert len(await _updates(db_session)) == count


async def test_wecom_follow_ups_leave_the_card_alone(db_session: AsyncSession) -> None:
    bot, _r, _c = await seed_bot(db_session)
    await _say(db_session, bot, "找一下脚本")
    await _say(db_session, bot, "再查一下库存")
    await _sent(db_session)
    await _say(db_session, bot, "人呢")
    assert await _updates(db_session) == []


async def test_stop_cancels_the_running_message(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "导出上周订单")
    await db_session.execute(update(Task).where(Task.id == first.id).values(status="running"))
    await db_session.commit()
    second = await _say(db_session, bot, "改成导出本周")

    reply = await _click(db_engine, db_session, bot, second, busy_choice.STOP)
    first = await _refresh(db_session, first)
    assert first.cancel_requested_at is not None and first.cancel_reason == "user_stop"
    second = await _refresh(db_session, second)
    assert second.cancel_requested_at is None
    assert second.payload["stopped_previous"] is True
    assert reply is not None
    assert reply.payload["card"]["main_title"]["title"] == msg("busy_stopped_title")


async def test_stopping_a_message_that_never_started_adds_no_note(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "导出上周订单")
    second = await _say(db_session, bot, "改成导出本周")
    await _click(db_engine, db_session, bot, second, busy_choice.STOP)
    assert (await _refresh(db_session, first)).cancel_requested_at is not None
    assert not (await _refresh(db_session, second)).payload.get("stopped_previous")


async def test_wait_leaves_the_running_message_alone(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "导出上周订单")
    second = await _say(db_session, bot, "改成导出本周")
    reply = await _click(db_engine, db_session, bot, second, busy_choice.WAIT)
    assert (await _refresh(db_session, first)).cancel_requested_at is None
    assert reply is not None
    assert reply.payload["card"]["main_title"]["title"] == msg("busy_wait_title")


async def test_cancel_drops_the_new_message_only(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "导出上周订单")
    second = await _say(db_session, bot, "改成导出本周")
    reply = await _click(db_engine, db_session, bot, second, busy_choice.CANCEL)
    assert (await _refresh(db_session, first)).cancel_requested_at is None
    dropped = await _refresh(db_session, second)
    assert (dropped.status, dropped.error_code) == ("cancelled", "user_dropped")
    assert reply is not None
    assert reply.payload["card"]["main_title"]["title"] == msg("busy_dropped_title")


async def test_dropping_a_message_just_picked_up_says_it_has_started(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """点「放弃这条」时它正好开始处理：不能卡片说已放弃、它照样跑完再回一遍。"""
    bot, _r, _c = await seed_bot(db_session)
    await _say(db_session, bot, "导出上周订单")
    second = await _say(db_session, bot, "改成导出本周")
    factory = make_session_factory(db_engine)
    async with factory() as worker, factory() as watcher:
        # 认领了还没提交：点击此刻读到的仍是「排队」。
        await worker.execute(update(Task).where(Task.id == second.id).values(status="claimed"))
        click = asyncio.create_task(_click(db_engine, db_session, bot, second, busy_choice.CANCEL))
        async with asyncio.timeout(10):
            while not await watcher.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            ):
                assert not click.done()
                await watcher.rollback()
                await asyncio.sleep(0.01)
        await worker.commit()
        reply = await click
    assert (await _refresh(db_session, second)).status == "claimed"
    assert reply is not None
    assert reply.payload["card"]["main_title"]["title"] == msg("busy_late_title")


async def test_someone_else_cannot_stop_it(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "导出上周订单")
    second = await _say(db_session, bot, "改成导出本周")
    reply = await _click(db_engine, db_session, bot, second, busy_choice.STOP, user="ls")
    assert reply is None
    assert (await _refresh(db_session, first)).cancel_requested_at is None


async def test_a_late_click_only_says_it_has_started(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "导出上周订单")
    second = await _say(db_session, bot, "改成导出本周")
    await db_session.execute(update(Task).where(Task.id == first.id).values(status="succeeded"))
    await db_session.execute(update(Task).where(Task.id == second.id).values(status="running"))
    await db_session.commit()
    reply = await _click(db_engine, db_session, bot, second, busy_choice.STOP)
    assert reply is not None
    assert reply.payload["card"]["main_title"]["title"] == msg("busy_late_title")


async def test_progress_shows_a_progress_card_and_drops_the_new_message(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "导出上周订单")
    await db_session.execute(update(Task).where(Task.id == first.id).values(status="running"))
    db_session.add(
        TaskStream(
            task_id=first.id,
            bot_id=bot.id,
            platform="wecom",
            stream_id="s1",
            reply_context={},
            lease_generation=1,
            running_since=datetime.now(UTC) - timedelta(minutes=6, seconds=3),
            thinking_md="🤔 开始\n🔧 **Bash**\n🔧 **Read**",
            pending_text="我先查一下订单表。\n\n正在汇总上周的退货数据",
        )
    )
    await db_session.commit()
    second = await _say(db_session, bot, "顺便看看退款")

    reply = await _click(db_engine, db_session, bot, second, busy_choice.PROGRESS)
    assert reply is not None
    card = reply.payload["card"]
    # 看完进度这条就放弃：卡上没有按钮，上一条不受影响。
    assert "button_list" not in card
    assert card["main_title"]["title"] == msg("busy_progress_title")
    desc = card["sub_title_text"]
    assert desc.startswith("已处理 6 分 ")
    assert " · 做了 2 步\n" in desc
    assert "最近几步：Bash → Read" in desc
    assert "最近写到：正在汇总上周的退货数据" in desc
    assert desc.endswith(msg("busy_progress_dropped"))
    assert (await _refresh(db_session, first)).cancel_requested_at is None
    dropped = await _refresh(db_session, second)
    assert (dropped.status, dropped.error_code) == ("cancelled", "user_dropped")


async def test_progress_after_the_previous_one_finished_keeps_the_new_message(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    first = await _say(db_session, bot, "导出上周订单")
    second = await _say(db_session, bot, "顺便看看退款")
    await db_session.execute(update(Task).where(Task.id == first.id).values(status="succeeded"))
    await db_session.commit()

    reply = await _click(db_engine, db_session, bot, second, busy_choice.PROGRESS)
    assert reply is not None
    card = reply.payload["card"]
    assert card["main_title"]["title"] == msg("busy_prevdone_title")
    assert "button_list" not in card
    assert (await _refresh(db_session, second)).status == "queued"


def test_feishu_progress_card_shows_steps_and_recent_lines() -> None:
    view = busy_choice.Progress(
        status="running",
        seconds=1368,
        quiet_seconds=451,
        thinking_md="🤔 开始\n🔧 **Bash**\n🔧 **Bash**\n🔧 **Read**\n💭 想一下\n🔧 **Edit**",
        reply_text="# 小结\n- 改好了\n```\n测试在重跑",
        mark="m",
    )
    card = busy_choice.progress_card("feishu", 7, view)
    assert card["header"]["title"]["content"] == msg("busy_progress_title")
    assert card["config"]["summary"]["content"] == "已处理 22 分 48 秒 · 做了 4 步"
    texts = [e["content"] for e in card["body"]["elements"] if e["tag"] == "markdown"]
    assert texts[0] == (
        "**已处理 22 分 48 秒 · 做了 4 步**\n<font color='orange'>最近 7 分 31 秒 没有新动作</font>"
    )
    assert texts[1].endswith("\nBash ×2 → Read → Edit")
    assert texts[2].endswith("\n小结\n改好了\n测试在重跑")
    assert msg("busy_ask") not in "".join(texts)
    assert msg("busy_progress_dropped") in texts[-1]
    assert all(e["tag"] in ("markdown", "hr") for e in card["body"]["elements"])


def test_progress_card_shows_steps_written_with_a_description() -> None:
    now = datetime.now(UTC)
    calls = [
        ("Bash", "查订单表", "mysql"),
        ("Bash", "", "echo '**加粗**：x'"),
        ("Read", "", ""),
        ("Bash", "", "gh run watch 1"),
    ]
    lines = ["🔧 " + liveness.tool_activity(*call, now)[1] for call in calls]
    view = busy_choice.Progress(
        status="running",
        seconds=60,
        quiet_seconds=0,
        thinking_md="\n".join(lines),
        reply_text="",
        mark="m",
    )
    card = busy_choice.progress_card("feishu", 7, view)
    texts = [e["content"] for e in card["body"]["elements"] if e["tag"] == "markdown"]
    assert texts[1] == f"**{msg('busy_progress_tools')}**\n运行命令 ×2 → Read → 运行命令"


def test_progress_card_names_unknown_tools_and_counts_only_real_steps() -> None:
    now = datetime.now(UTC)
    calls = [
        ("run_command", "加个🔧图标", "echo 🔧"),
        ("call_mcp_tool", "MCP Tool sheet_read", ""),
        ("call_mcp_tool", "MCP Tool sheet_read", ""),
        ("call_mcp_tool", "看文件（约 3 行）", ""),
        ("call_mcp_tool", "x" * 40, ""),
        ("call_mcp_tool", "x" * 41, ""),
    ]
    lines = ["🔧 " + liveness.tool_activity(*call, now)[1] for call in calls]
    lines.insert(1, '💭 工具参数 · run_command\n{"CommandLine": "echo 🔧 🔧"}')
    view = busy_choice.Progress(
        status="running",
        seconds=60,
        quiet_seconds=0,
        thinking_md="\n".join(lines),
        reply_text="",
        mark="m",
    )
    steps = msg("busy_progress_head_steps", steps=6)
    tools = f"sheet_read ×2 → 看文件（约 3 行） → {'x' * 29}… → {'x' * 29}…"
    wecom = busy_choice.progress_card("wecom", 7, view)["sub_title_text"]
    assert steps in wecom and tools in wecom
    # 飞书是 markdown，说明里的标点要转义。
    card = busy_choice.progress_card("feishu", 7, view)
    texts = [e["content"] for e in card["body"]["elements"] if e["tag"] == "markdown"]
    assert steps in texts[0] and texts[1].endswith("\n" + liveness.escape_markdown(tools))
    text = busy_choice.progress_text(
        status="running", seconds=60, thinking_md=view.thinking_md, reply_text=""
    )
    assert msg("busy_progress_steps", steps=6) in text


@pytest.mark.parametrize(
    ("summary", "shown"),
    [
        ("回归结果", "回归结果（通常 1–30 分钟）"),
        ("等" * 20, "等" * 20 + "…"),
        ("等" * 40, "等" * 29 + "…"),
        ("部署（" + "等" * 40 + "）", "部署（" + "等" * 26 + "…"),
    ],
)
def test_a_long_step_is_not_cut_inside_the_expected_time(summary: str, shown: str) -> None:
    line = liveness.tool_activity("Monitor", summary, "", datetime.now(UTC))[1]
    assert busy_choice._recent_tools(f"🔧 {line}") == shown


def test_progress_of_a_message_still_waiting_in_line() -> None:
    text = busy_choice.progress_text(status="queued", seconds=0, thinking_md="", reply_text="")
    assert text == msg("busy_progress_queued")


def test_progress_without_steps_or_text_only_says_how_long() -> None:
    text = busy_choice.progress_text(status="running", seconds=42, thinking_md="", reply_text="")
    assert text == "上一条已经处理了 42 秒。"


def test_feishu_buttons_stack_full_width() -> None:
    elements = busy_choice.offer_card("feishu", 7)["body"]["elements"]
    buttons = [e for e in elements if e["tag"] == "button"]
    assert [b["behaviors"][0]["value"]["event_key"] for b in buttons] == [
        busy_choice.WAIT,
        busy_choice.STOP,
        busy_choice.PROGRESS,
        busy_choice.CANCEL,
    ]
    assert all(b["width"] == "fill" for b in buttons)
    assert all(e["tag"] != "column_set" for e in elements)


async def test_feishu_wait_keeps_a_working_preview(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _r, _c = await seed_bot(db_session)
    bot.platform = "feishu"
    await db_session.commit()
    await _say(db_session, bot, "导出上周订单")
    second = await _say(db_session, bot, "改成导出本周")
    # 飞书只认已经发出去的卡：模拟网关发送成功，回填平台消息 id。
    offer = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    offer.status = "sent"
    offer.payload = {**offer.payload, "_feishu_message_id": "om-card"}
    await db_session.commit()
    reply = await _click(db_engine, db_session, bot, second, busy_choice.WAIT, message_id="om-card")
    assert reply is not None
    card = reply.payload["card"]
    assert card["header"]["title"]["content"] == msg("busy_wait_title")
    # 会话列表预览得说上一条还在跑，不然盖掉「生成中」后看着像挂了。
    assert card["config"]["summary"]["content"] == msg("busy_wait_summary")


def test_other_results_keep_the_default_preview() -> None:
    card = busy_choice.result_card("feishu", "busy@1", title="t", desc="d")
    assert "config" not in card


async def test_messages_sent_while_switching_runtimes_get_one_notice_and_no_busy_card(
    db_session: AsyncSession,
) -> None:
    bot, _, _ = await seed_bot(db_session)
    bot.workspace_state, bot.workspace_operation_id = "migrating", uuid.uuid4()
    await db_session.commit()
    first = await _say(db_session, bot, "第一条")
    second = await _say(db_session, bot, "第二条")
    items = (await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id))).all()
    # 这个会话只提示一次；没有「上一条还在处理」的卡片。
    notices = [i for i in items if i.dedupe_key.startswith("migrating:")]
    assert [n.payload["markdown"] for n in notices] == [msg("switch_in_progress")]
    assert all("card" not in i.payload for i in items)
    for task in (first, second):
        await db_session.refresh(task)
        assert task.payload["queued_migrating"] is True
        assert "busy_offer" not in task.payload
    # 第二条仍排在第一条后面按顺序处理。
    assert second.payload.get("serialize_session") is True


async def test_messages_queued_during_a_switch_are_not_asked_about_again(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.runtime.worker.chat import queued_batch

    bot, _, _ = await seed_bot(db_session)
    bot.workspace_state, bot.workspace_operation_id = "migrating", uuid.uuid4()
    await db_session.commit()
    await _say(db_session, bot, "第一条")
    queued_second = await _say(db_session, bot, "第二条")
    assert queued_second.payload.get("serialize_session") is True
    # 换好了：任务开始被认领。
    bot.workspace_state, bot.workspace_operation_id = "ready", None
    await db_session.commit()
    await instances.register(
        db_session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    head = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    if head is not None and head.id != queued_second.id:
        await tasks.finish(db_session, head.id, status="succeeded")
        head = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert head is not None and head.id == queued_second.id
    ctx = build_ctx(db_engine, head)
    long_ago = datetime.now(UTC) - timedelta(hours=1)
    held = await queued_batch.hold_if_stale(
        db_session,
        ctx,
        SimpleNamespace(bot=bot, chat_id="zs", inbound=SimpleNamespace(reply_context={})),  # type: ignore[arg-type]
        head,
        [queued_batch.Entry(text="第二条", at=long_ago)],
    )
    assert held is False
    stale = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.startswith(f"task:{head.id}:stale_hold"))
    )
    assert stale.all() == []


async def test_migration_notice_on_feishu_quotes_the_message_with_text(
    db_session: AsyncSession,
) -> None:
    from coreman.runtime.gateway_common import inbound

    bot, _, _ = await seed_bot(db_session)
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    message = SimpleNamespace(
        platform="feishu", chat_id="oc_demo", reply_context={"message_id": "om_demo"}
    )
    await inbound._notice_migrating(db_session, snapshot, message, "oc_demo", uuid.uuid4())  # type: ignore[arg-type]
    await db_session.commit()
    item = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.startswith("migrating:"))
    )
    assert item is not None
    assert item.payload == {"text": msg("switch_in_progress"), "_reply": True}
    assert item.target == {"chat_id": "oc_demo", "message_id": "om_demo"}


NOON = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "seconds,expected",
    [(None, None), (42, 45), (40, 40), (3, 5), (0, None), (-30, None)],
)
async def test_migration_notice_says_how_long_when_an_estimate_exists(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    seconds: int | None,
    expected: int | None,
) -> None:
    from coreman.core.chat import switch_notice

    monkeypatch.setattr(switch_notice, "utcnow", lambda: NOON)
    bot, _, _ = await seed_bot(db_session)
    bot.workspace_state, bot.workspace_operation_id = "migrating", uuid.uuid4()
    if seconds is not None:
        bot.workspace_eta = NOON + timedelta(seconds=seconds)
    await db_session.commit()
    await _say(db_session, bot, "在吗")
    notice = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.startswith("migrating:"))
    )
    assert notice is not None
    text = (
        msg("switch_in_progress")
        if expected is None
        else msg("switch_in_progress_eta", seconds=expected)
    )
    assert notice.payload["markdown"] == text
    if expected is not None:
        # 说的是预计，不是保证；「换好后自动处理」那半句与原来一样。
        assert f"预计还要大约 {expected} 秒" in text and "换好后自动处理这条消息" in text


async def test_migration_notice_with_an_estimate_on_feishu_quotes_with_text(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.chat import switch_notice
    from coreman.runtime.gateway_common import inbound

    monkeypatch.setattr(switch_notice, "utcnow", lambda: NOON)
    bot, _, _ = await seed_bot(db_session)
    bot.workspace_state = "migrating"
    bot.workspace_eta = NOON + timedelta(seconds=18)
    await db_session.commit()
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    message = SimpleNamespace(
        platform="feishu", chat_id="oc_demo", reply_context={"message_id": "om_demo"}
    )
    await inbound._notice_migrating(db_session, snapshot, message, "oc_demo", uuid.uuid4())  # type: ignore[arg-type]
    await db_session.commit()
    item = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.startswith("migrating:"))
    )
    assert item is not None
    # 飞书引用回复读的是 text。
    assert item.payload == {"text": msg("switch_in_progress_eta", seconds=20), "_reply": True}


async def test_estimate_left_over_from_an_earlier_switch_is_not_used(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """估计时间只在迁移中才看：上一次留下的（员工已经回到 ready）不会被说出去。"""
    from coreman.core.chat import switch_notice

    monkeypatch.setattr(switch_notice, "utcnow", lambda: NOON)
    bot, _, _ = await seed_bot(db_session)
    bot.workspace_eta = NOON + timedelta(seconds=60)
    await db_session.commit()
    assert await switch_notice.seconds_left(db_session, bot.id) is None
    bot.workspace_state = "migrating"
    await db_session.commit()
    assert await switch_notice.seconds_left(db_session, bot.id) == 60


def test_estimate_wording_exists_in_both_languages() -> None:
    assert "预计还要大约 15 秒" in msg("switch_in_progress_eta", "zh", seconds=15)
    assert "15" in msg("switch_in_progress_eta", "ja", seconds=15)
    assert msg("switch_in_progress_eta", "ja", seconds=15) != msg(
        "switch_in_progress_eta", "zh", seconds=15
    )
