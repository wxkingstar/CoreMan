"""一轮跑完之后网关怎么发：调度员在群里不展示思考、任务答复存档带编号、不出声的一轮超时也不推。

先让 worker 真实跑完一轮，再让网关把它发出去（只有飞书接口是假的）。
"""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, leases, tasks
from coreman.core.chat import dispatch
from coreman.core.db.models import (
    Bot,
    FeishuSentMessage,
    InboundEvent,
    OutboxItem,
    Task,
    TaskStream,
    WorkTask,
)
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.gateway_feishu import transport as gateway
from coreman.runtime.worker.background import DEFAULT_TIMING
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_api_task_clients import _create, _silent_setup
from tests.integration.test_background_runs import claim_task, feishu_bot, feishu_task
from tests.integration.test_chat_handler import run, stream_of
from tests.integration.test_feishu_transport import FakeAPI
from tests.integration.test_group_dispatch import (
    CHAT,
    LEAD,
    _dispatch_turn,
    _person,
    _run_work_turn,
    dispatcher_bot,
    plan,
)
from tests.integration.test_group_observe import say
from tests.integration.test_work_background_handback import _start_turn, _subtask
from tests.integration.worker_helpers import build_ctx, user_input

pytestmark = pytest.mark.usefixtures("runtime_settings")


@pytest.fixture(autouse=True)
def _no_call_spacing(monkeypatch: pytest.MonkeyPatch) -> None:
    """频控间隔只为保护真实的飞书接口。"""
    monkeypatch.setattr(gateway, "CALL_SPACING_SECONDS", 0)


UNTRACKED = plan(
    action="create",
    reason="数据问题",
    tasks=[{"title": "查上周退货率", "assignee": "data_bot", "summary": "算退货率"}],
)


class Gateway:
    """接手一位员工的飞书网关；`flush` 把还没发的都发出去，返回这一次发给飞书的全部内容。"""

    def __init__(self, transport: gateway.FeishuTransport, api: FakeAPI) -> None:
        self.transport, self.api = transport, api

    @classmethod
    async def of(cls, engine: AsyncEngine, session: AsyncSession, bot_id: uuid.UUID) -> Gateway:
        await instances.register(
            session, instance_id="gw", service="gateway-feishu", version="test", capacity=None
        )
        await leases.ensure_rows(session, "feishu")
        lease = await leases.acquire(session, bot_id=bot_id, platform="feishu", instance_id="gw")
        assert lease is not None
        await session.commit()
        api = FakeAPI()
        transport = gateway.FeishuTransport(
            make_session_factory(engine),
            api,  # type: ignore[arg-type]
            bot_id=bot_id,
            instance_id="gw",
            generation=lease.generation,
        )
        return cls(transport, api)

    async def flush(self) -> str:
        self.api.calls.clear()
        await self.transport.round()
        return json.dumps([body for _, _, body in self.api.calls], ensure_ascii=False)


# ---- 思考过程 --------------------------------------------------------------------


async def test_the_dispatcher_leading_a_task_hides_its_thinking_in_the_group(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """它的思考不代表接活的员工做得怎样，展示出来群里的人会看错。"""
    bot, *_ = await _dispatch_turn(
        db_engine,
        db_session,
        monkeypatch,
        plan(action="lead", reason="要分几步", lead=LEAD),
        mode="on",
    )
    feishu = await Gateway.of(db_engine, db_session, bot.id)
    await feishu.flush()  # 安排的那一轮先发掉，下面只看牵头那一轮的回复
    _, _, reply = await _run_work_turn(
        db_engine, db_session, monkeypatch, bot.id, "字段已经对完，等仓储那边回话"
    )
    sent = await feishu.flush()
    assert "字段已经对完" in sent
    assert gateway.HIDDEN_THINKING in sent and reply.session_url not in sent


async def test_an_employee_shows_its_thinking_in_the_group(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, _, _, _, staff = await _dispatch_turn(
        db_engine, db_session, monkeypatch, UNTRACKED, mode="on"
    )
    _, _, reply = await _run_work_turn(
        db_engine, db_session, monkeypatch, staff[0].bot_id, "上周退货率 4.2%"
    )
    sent = await (await Gateway.of(db_engine, db_session, staff[0].bot_id)).flush()
    assert "上周退货率 4.2%" in sent
    assert gateway.HIDDEN_THINKING not in sent and reply.session_url in sent


async def test_the_dispatcher_shows_its_thinking_in_a_private_chat(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await dispatcher_bot(db_session, "on")
    task = await feishu_task(db_session, bot, "你平时怎么安排任务")
    await run(db_engine, task, FakeRelay("normal"))
    stream = await stream_of(db_session, task.id)
    sent = await (await Gateway.of(db_engine, db_session, bot.id)).flush()
    assert "你好，世界" in sent
    assert gateway.HIDDEN_THINKING not in sent and stream.session_url in sent


# ---- 任务答复 --------------------------------------------------------------------


async def test_replying_to_a_delivered_task_answer_continues_that_task(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不跟进的任务答复里没有编号，别人回复它时只能靠发送存档认出是哪件事。"""
    _, _, _, _, _, staff = await _dispatch_turn(
        db_engine, db_session, monkeypatch, UNTRACKED, mode="on"
    )
    task = (await db_session.scalars(select(WorkTask))).one()
    await _run_work_turn(db_engine, db_session, monkeypatch, staff[0].bot_id, "上周退货率 4.2%")
    assignee = await db_session.get(Bot, staff[0].bot_id)
    assert assignee is not None
    await (await Gateway.of(db_engine, db_session, assignee.id)).flush()
    answer = (
        await db_session.scalars(
            select(FeishuSentMessage).where(FeishuSentMessage.bot_id == assignee.id)
        )
    ).one()
    assert "上周退货率 4.2%" in answer.text and task.code not in answer.text

    # 另一位同事回复了这条答复。
    await _person(db_session, "u2", "bob")
    asked = await say(db_session, assignee, "om2", "那上上周呢", mentions_bot=True, user="u2")
    event = await db_session.get(InboundEvent, asked.inbound_event_id)
    assert event is not None
    event.reply_context = {**event.reply_context, "parent_id": answer.message_id}
    await db_session.commit()
    done, body, _ = await _run_work_turn(
        db_engine, db_session, monkeypatch, assignee.id, "上上周 3.9%"
    )
    assert done.id == asked.id
    assert done.session_key == dispatch.work_session_key(task.code) != CHAT
    assert "那上上周呢" in str(user_input(body))


# ---- 不出声的一轮 ----------------------------------------------------------------


async def _run_past_the_time_limit(engine: AsyncEngine, task: Task) -> None:
    """请求发出去之后时钟一下子走过总时限，运行时一直没有下文。"""
    relay = FakeRelay("slow", first_byte_delay=60)

    def clock() -> float:
        return DEFAULT_TIMING.hard_ttl + 1 if relay.requests else 0.0

    ctx = build_ctx(engine, task, relay_client_factory=lambda _: relay.client(), clock=clock)
    handler = ChatTaskHandler()
    handler.TICK_SECONDS = 0.01
    await handler.run(ctx)
    await ctx.chat_logs.drain(5)
    assert len(relay.requests) == 1


async def _sent_to_chats(session: AsyncSession, task: Task) -> list[OutboxItem]:
    return list(
        await session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.startswith(f"{task.id}:"))
        )
    )


@pytest.mark.parametrize("kind", ["subtask", "system-task", "ordinary"])
async def test_a_silent_turn_that_runs_out_of_time_tells_nobody(
    db_engine: AsyncEngine, db_session: AsyncSession, kind: str
) -> None:
    """子任务、静默执行的系统任务超时：结局由平台交回，不往私聊或群里推；普通一轮照常通知。"""
    if kind == "subtask":
        bot, _ = await feishu_bot(db_session, capable=False)
        _, child = await _subtask(db_session, bot)
        task = await _start_turn(db_session, child)
    elif kind == "system-task":
        _, _, client = await _silent_setup(db_session)
        row, _ = await _create(
            db_session, client, silent=True, allowed_writes=["profile_admin.saveDraft"]
        )
        assert row.task_id is not None
        task = await claim_task(db_session, row.task_id)
    else:
        bot, _ = await feishu_bot(db_session, capable=False)
        task = await feishu_task(db_session, bot, "跑一下全量数据")
    await _run_past_the_time_limit(db_engine, task)
    done = await tasks.get(db_session, task.id)
    assert done is not None and done.status == "timed_out"
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == task.id))
    assert stream is not None and stream.is_complete
    sent = await _sent_to_chats(db_session, task)
    delivered = await (await Gateway.of(db_engine, db_session, task.bot_id)).flush()
    if kind == "ordinary":
        assert [msg("interrupt_resend") in item.payload["markdown"] for item in sent] == [True]
        assert msg("interrupt_resend") in delivered
    else:
        # 发件箱里没有，网关也不把这条流发成卡片。
        assert sent == [] and delivered == "[]"
