"""模型写出来的字都要到用户手里：企微的流中途失效、有人中途叫停、内容分成很碎的小块，都不能少。

对话走真的处理器，节点由用例扮演、说一段是一段；企微这边是一条真连接，推送和出站由用例一趟一趟地叫。
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, ChatLog, Task, TaskStream
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.gateway_wecom.runner import BotRunner, load_bot_info
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from coreman.runtime.gateway_wecom.ws_client import WsConfig
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from coreman.runtime.worker.context import TaskContext
from tests.fakes.fake_relay import DONE, FINISH, FakeRelay, _text, _think
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_chat_handler import chat_task, stream_of
from tests.integration.test_gateway_wecom import _wait
from tests.integration.worker_helpers import MASTER, build_ctx, seed_bot

# 只在卡住时才等满，机器再忙也够用。
LIMIT = 15


class Node(FakeRelay):
    """节点这一侧：用例说一段就回一段，说完才收尾。"""

    def __init__(self) -> None:
        super().__init__()
        self.lines: asyncio.Queue[str | None] = asyncio.Queue()
        self.asked = asyncio.Event()

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.asked.set()
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=self._frames()
        )

    async def _frames(self) -> AsyncIterator[bytes]:
        while (line := await self.lines.get()) is not None:
            yield line.encode()

    def thinks(self, *pieces: str) -> None:
        for piece in pieces:
            self.lines.put_nowait(_think(piece))

    def says(self, *pieces: str) -> None:
        for piece in pieces:
            self.lines.put_nowait(_text(piece))

    def finishes(self) -> None:
        self.lines.put_nowait(FINISH + DONE)
        self.lines.put_nowait(None)


class Turn:
    """正在答的一轮。worker 与网关共用一个拨得动的时钟，不等真实的节流间隔。"""

    def __init__(self, engine: AsyncEngine, task: Task) -> None:
        self.engine, self.task_id = engine, task.id
        self.node, self.now = Node(), 1000.0
        self.ctx: TaskContext = build_ctx(
            engine, task, relay_client_factory=lambda _r: self.node.client(), clock=self.clock
        )
        self.running = asyncio.create_task(ChatTaskHandler().run(self.ctx))

    def clock(self) -> float:
        return self.now

    async def stream(self) -> TaskStream:
        async with make_session_factory(self.engine)() as session:
            return await stream_of(session, self.task_id)

    async def writes(self, piece: str) -> str:
        """节点又回了一段，等 worker 写进库里；返回到此为止的全部正文（开头是会话链接）。"""
        await asyncio.wait_for(self.node.asked.wait(), LIMIT)
        written = ((await self.stream()).pending_text or "") + piece
        self.now += 10  # 过了写库的节流间隔，也过了企微错误码的延迟预算
        self.node.says(piece)
        async with asyncio.timeout(LIMIT):
            while (await self.stream()).pending_text != written:
                assert not self.running.done(), "这一轮提前结束了"
                await asyncio.sleep(0.01)
        return written

    async def ended(self) -> TaskStream:
        await asyncio.wait_for(self.running, LIMIT)
        await self.ctx.chat_logs.drain(5)
        return await self.stream()


@contextlib.asynccontextmanager
async def _answering(engine: AsyncEngine, task: Task) -> AsyncIterator[Turn]:
    turn = Turn(engine, task)
    try:
        yield turn
    finally:
        turn.running.cancel()
        await asyncio.gather(turn.running, return_exceptions=True)


# ---- 企微的流中途失效 --------------------------------------------------------


@contextlib.asynccontextmanager
async def _gateway(
    bot: Bot, fake: FakeWeComWs, clock: Callable[[], float]
) -> AsyncIterator[BotRunner]:
    service = GatewayWecomService(port=0, ws_config=WsConfig(url=await fake.start()))
    async with service.factory() as session:
        info = await load_bot_info(session, Cipher(MASTER), bot.id)
    assert info is not None
    runner = BotRunner(service, info, 0)
    runner.pusher.clock = clock
    try:
        await runner.start()
        await _wait(lambda: runner.ws.state == "subscribed", timeout=LIMIT)
        yield runner
    finally:
        await runner.stop()
        await service._engine.dispose()
        await fake.stop()


@pytest.mark.parametrize("errcode", [846606, 846608])
async def test_an_answer_outliving_the_wecom_stream_still_arrives_in_full(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings: Any, errcode: int
) -> None:
    """还在写的时候企微说这条流没了：用户已经看到的不重复，之后写的全部改发普通消息。"""
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "查一下最近的订单")
    fake = FakeWeComWs(accepted={"wx": "s"})
    async with _answering(db_engine, task) as turn:
        async with _gateway(bot, fake, turn.clock) as gateway:
            shown = await turn.writes("先说结论。")
            await gateway.pusher.push_pending()
            await turn.writes("明细在这里。")
            fake.stream_rejections.append((errcode, "stream expired"))
            await gateway.pusher.push_pending()

            # 没答完，没有终稿可发：余下的归 worker，从用户看到的位置接着推。
            row = await turn.stream()
            assert row.delivery_mode == "proactive" and row.finish_pushed_at is not None
            assert row.background_state["offset"] == len(shown)
            assert fake.sent_messages() == []

            turn.node.says("再补一句。")
            turn.node.finishes()
            await turn.ended()
            frames = [f for f in fake.frames if f["cmd"] == "aibot_respond_msg"]
            await gateway.pusher.push_pending()
            await asyncio.wait_for(gateway.outbox.consume(), LIMIT)
        # 失效的流不再碰，后半段作为一条消息送到原来的会话。
        assert [f for f in fake.frames if f["cmd"] == "aibot_respond_msg"] == frames
        assert "先说结论。" in frames[0]["body"]["stream"]["content"]
        [rest] = fake.sent_messages()
        assert rest["chatid"] == "zs"
        assert "明细在这里。再补一句。" in rest["markdown"]["content"]
        assert "先说结论。" not in rest["markdown"]["content"]


# ---- 有人中途叫停 ------------------------------------------------------------


@pytest.mark.parametrize(
    "reason,closing",
    [
        ("user_stop", "task_stopped_suffix"),
        ("superseded", "superseded_suffix"),
        ("user_reset", None),
        ("上级任务 T-1 已取消", None),
    ],
    ids=["user_stop", "superseded", "user_reset", "a_sentence"],
)
async def test_a_stopped_answer_keeps_what_was_already_written(
    db_engine: AsyncEngine, db_session: AsyncSession, reason: str, closing: str | None
) -> None:
    """停下来不等于撤回：写出来的半截留在回复和对话记录里；本人停的、被新消息替代的再接一句说明。"""
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "列一下待办")
    async with _answering(db_engine, task) as turn:
        written = await turn.writes("已经查到三条：\n- 甲\n- 乙")
        assert await tasks.request_cancel(db_session, task.id, reason) is True
        await db_session.commit()
        await turn.ctx.heartbeat()
        row = await turn.ended()
    assert row.is_complete
    assert row.final_text == written + (msg(closing) if closing else "")
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None and log.response_content == row.final_text


# ---- 内容分成很碎的小块 --------------------------------------------------------


async def test_blank_pieces_between_words_and_paragraphs_are_kept(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """换行和空格常常单独成一块：丢掉的话段落粘成一段、英文单词连在一起，列表也不成列表。"""
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "总结一下")
    pieces = ["Total", " ", "orders", ":", "\n\n", "- 本月 20 笔\n", "- 上月 18 笔", "\n", "\n完"]
    async with _answering(db_engine, task) as turn:
        turn.node.thinks("Check", " ", "stock")
        turn.node.says(*pieces)
        turn.node.finishes()
        row = await turn.ended()
    assert "Check stock" in row.thinking_md
    final = row.final_text or ""
    assert final[final.index("Total") :] == (
        "Total orders:\n\n- 本月 20 笔\n- 上月 18 笔\n\n完" + msg("done_suffix")
    )
