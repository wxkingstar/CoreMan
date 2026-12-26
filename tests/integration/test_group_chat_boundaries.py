"""群聊里几条容易越界的规则：附件只认本群、旁听等到上限就判断、协作停掉后不再开口。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, leases
from coreman.core.chat import bot_collaboration
from coreman.core.db.models import Bot, BotCollaboration, GroupObserveState, OutboxItem
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from coreman.runtime.worker.chat import lead_in
from coreman.runtime.worker.commands import do_stop
from tests.integration.test_bot_collaboration import setup as collaboration
from tests.integration.test_collaboration_tools import call, fresh
from tests.integration.test_feishu_transport import FakeAPI
from tests.integration.test_group_observe import CHAT as OBSERVED
from tests.integration.test_group_observe import (
    FakeDecider,
    observing_bot,
    run_observe,
    say,
    tasks_of,
)
from tests.integration.test_lead_in_attachments import _event, _file, _image, _mention
from tests.integration.worker_helpers import build_ctx, seed_bot

# 发消息要读平台设置（公网地址等）。
pytestmark = pytest.mark.usefixtures("runtime_settings")


@pytest.fixture(autouse=True)
def _no_call_spacing(monkeypatch: pytest.MonkeyPatch) -> None:
    """频控间隔只为保护真实的飞书接口；假接口不限频。"""
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)


# ---- 先发附件、再单独 @ ----


async def test_files_sent_to_another_group_are_not_brought_in(db_session: AsyncSession) -> None:
    """同一个人刚在别的群发的文件不能带进这个群的回答里。"""
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    elsewhere = _event(bot, "om_else", [_file("om_else", "别的群.pdf")])
    elsewhere.chat_id = "oc_other"
    db_session.add(elsewhere)
    await db_session.flush()
    alone = await _mention(db_session, bot)
    assert await lead_in.find(db_session, alone) == []

    db_session.add(_event(bot, "om_here", [_file("om_here", "本群.pdf")]))
    await db_session.flush()
    again = _event(bot, "om_at2", [], mentions=True, ago=timedelta(0))
    db_session.add(again)
    await db_session.flush()
    # 第一次 @ 之后只有本群这一个文件。
    assert [p["filename"] for p in await lead_in.find(db_session, again)] == ["本群.pdf"]


async def test_only_the_latest_nine_images_and_five_files_are_brought_in(
    db_session: AsyncSession,
) -> None:
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    sent = [("image", f"om_i{n}") for n in range(11)] + [("file", f"om_f{n}") for n in range(7)]
    for order, (kind, mid) in enumerate(sent):
        part = _image(mid) if kind == "image" else _file(mid, f"{mid}.pdf")
        db_session.add(_event(bot, mid, [part], ago=timedelta(seconds=60 - order)))
        # 逐条落库：先后以入库顺序为准。
        await db_session.flush()
    found = await lead_in.find(db_session, await _mention(db_session, bot))
    kept = [(p["type"], p["ref"]["message_id"]) for p in found]
    assert kept == sent[2:11] + sent[13:]


# ---- 群聊旁听：最多等多久 ----


async def _batch_started(
    session: AsyncSession, bot: Bot, *, seconds: float, idle: float = 0
) -> datetime:
    """这一批从多久以前开始攒、最后一条是多久以前。"""
    now = datetime.now(UTC)
    since = now - timedelta(seconds=seconds)
    await session.execute(
        update(GroupObserveState)
        .where(GroupObserveState.bot_id == bot.id, GroupObserveState.chat_id == OBSERVED)
        .values(pending_since=since, last_message_at=now - timedelta(seconds=idle))
    )
    await session.commit()
    return since


async def test_a_busy_group_is_judged_once_the_wait_is_up(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """群里一直有人说话：等满上限就判断，不会因为总有更新的消息而一直轮空。"""
    bot = await observing_bot(db_session)
    await say(db_session, bot, "om1", "上周退货率多少？")
    await say(db_session, bot, "om2", "有人知道吗")
    earlier, later = await tasks_of(db_session, bot, "group_observe")
    await _batch_started(db_session, bot, seconds=61)
    decider = FakeDecider(0.0)
    done = await run_observe(db_engine, db_session, earlier, decider)
    assert done.status == "succeeded" and len(decider.calls) == 1
    asked = [m["text"] for m in decider.calls[0]["recent_messages"]]
    assert asked == ["上周退货率多少？", "有人知道吗"]
    # 后一条的那次已经一起判断过了：不再判断第二遍。
    rest = await run_observe(db_engine, db_session, later, decider)
    assert rest.result == {"skipped": "nothing_pending"} and len(decider.calls) == 1


async def test_the_latest_message_is_not_put_off_past_the_limit(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """最后一条刚到、还没安静够，但已经等满上限：现在就判断。"""
    bot = await observing_bot(db_session)
    await say(db_session, bot, "om1", "上周退货率多少？")
    (task,) = await tasks_of(db_session, bot, "group_observe")
    await _batch_started(db_session, bot, seconds=61)
    decider = FakeDecider(0.0)
    done = await run_observe(db_engine, db_session, task, decider)
    assert done.status == "succeeded" and len(decider.calls) == 1


async def test_the_last_wait_ends_at_the_limit(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """已经等了 50 秒：再等也只等到第 60 秒，不是从现在起再等满 15 秒的安静。"""
    bot = await observing_bot(db_session)
    await say(db_session, bot, "om1", "上周退货率多少？")
    (task,) = await tasks_of(db_session, bot, "group_observe")
    since = await _batch_started(db_session, bot, seconds=50)
    decider = FakeDecider()
    waiting = await run_observe(db_engine, db_session, task, decider)
    assert waiting.status == "queued" and decider.calls == []
    # 判断时刻与推迟写库之间差几毫秒到几百毫秒；从现在起等满安静时长会落在第 65 秒。
    assert timedelta(seconds=59) < waiting.run_after - since < timedelta(seconds=64)


# ---- 协作停掉之后 ----


async def _send_all(engine: AsyncEngine, session: AsyncSession, bot: Bot) -> str:
    """网关把这位员工待发的消息都处理一遍；返回真正发到飞书的内容。"""
    await instances.register(
        session, instance_id="gw", service="gateway-feishu", version="test", capacity=None
    )
    await leases.ensure_rows(session, "feishu")
    lease = await leases.acquire(session, bot_id=bot.id, platform="feishu", instance_id="gw")
    assert lease is not None
    await session.commit()
    api = FakeAPI()
    transport = FeishuTransport(
        make_session_factory(engine),
        api,
        bot_id=bot.id,
        instance_id="gw",
        generation=lease.generation,
    )
    while await transport.consume_one():
        pass
    return "\n".join(str(body.get("content")) for _, _, body in api.calls)


async def _request_waiting(
    session: AsyncSession,
) -> tuple[Bot, Bot, object, BotCollaboration, OutboxItem]:
    """求助消息已经排进出站队列，还没发出去。"""
    a, b, _, route, task, row = await collaboration(session)
    await bot_collaboration.send_message(session, row, route)
    await session.commit()
    item = await session.get(OutboxItem, row.request_outbox_id)
    assert item is not None and item.status == "pending"
    return a, b, task, row, item


async def test_a_waiting_request_is_sent(db_engine: AsyncEngine, db_session: AsyncSession) -> None:
    """对照：协作还在进行，求助照常发到群里。"""
    a, _, _, row, item = await _request_waiting(db_session)
    assert row.question in await _send_all(db_engine, db_session, a)
    await db_session.refresh(item)
    assert item.status == "sent"


async def test_stopping_withdraws_the_request_that_was_not_sent_yet(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """人已经让它停了：群里只看到「已停止」，不会再冒出一句求助。"""
    a, _, task, row, item = await _request_waiting(db_session)
    await do_stop(db_session, build_ctx(db_engine, task), a.id, "group", "human-id")
    await db_session.commit()
    await db_session.refresh(item)
    # 停的那一刻就不再待发，队列积压和待发统计里也没有它。
    assert row.status == "cancelled" and item.status == "skipped"
    said = await _send_all(db_engine, db_session, a)
    assert "本次协作已停止" in said and row.question not in said


async def test_stopping_withdraws_the_answer_that_was_not_sent_yet(
    db_session: AsyncSession,
) -> None:
    """帮忙的那位已经写好反馈、还没发出：协作停掉后也不发。"""
    _, _, _, row, request = await _request_waiting(db_session)
    request.payload = {**request.payload, "_feishu_message_id": "om_request"}
    request.status = "sent"
    row.response = "库存 73"
    route = await db_session.get(bot_collaboration.BotCollaborationRoute, row.route_id)
    assert route is not None
    await bot_collaboration.send_message(db_session, row, route, response=True)
    await bot_collaboration.close(db_session, row, "cancelled", "用户停止")
    await db_session.commit()
    answer = await db_session.get(OutboxItem, row.response_outbox_id, populate_existing=True)
    await db_session.refresh(request)
    # 已经发出去的那条不改状态。
    assert answer is not None and (request.status, answer.status) == ("sent", "skipped")


@pytest.mark.parametrize("change", ["over", "expired", "peer-closed", "peer-off"])
async def test_the_gateway_checks_the_collaboration_again_before_sending(
    db_engine: AsyncEngine, db_session: AsyncSession, change: str
) -> None:
    """排队期间协作结束、过期，或对方停用、关掉求助：轮到发送时再核对一次，不发。"""
    a, b, _, row, item = await _request_waiting(db_session)
    if change == "over":
        row.status = "completed"
    elif change == "expired":
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    elif change == "peer-closed":
        b.accept_bot_help = False
    else:
        b.enabled = False
    await db_session.commit()
    assert row.question not in await _send_all(db_engine, db_session, a)
    await db_session.refresh(item)
    assert item.status == "skipped"


async def test_a_disabled_colleague_cannot_be_found(db_session: AsyncSession) -> None:
    """停用的 AI 员工收不到消息：搜不到、按编号也看不到、求助不了。"""
    _, b, actor, _, task = await fresh(db_session)
    listed = await call(db_session, task, actor, "search_collaborators", {})
    assert [i["id"] for i in listed["items"]] == [b.bot_key]
    b.enabled = False
    await db_session.commit()
    assert (await call(db_session, task, actor, "search_collaborators", {}))["items"] == []
    assert (await call(db_session, task, actor, "get_collaborator", {"id": b.bot_key}))["error"]
    ask = {"collaborator_id": b.bot_key, "question": "可用库存?"}
    assert (await call(db_session, task, actor, "request_collaboration", ask))["error"]
    made = select(BotCollaboration.id).where(BotCollaboration.source_task_id == task.id)
    assert (await db_session.scalars(made)).all() == []
