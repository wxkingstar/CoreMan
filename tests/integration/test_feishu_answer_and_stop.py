"""飞书里的一轮回答：从写到一半到写完收尾，或者中途被提问人停下。

整条链路：长连接 → 网关子进程 → PostgreSQL → worker（假节点）→ 网关子进程 → 飞书卡片。
网关是真的 supervisor 加它拉起的真子进程，worker 也是真的；中间只有测试库这一条总线。假的只有
两头：飞书（本地起的长连接与开放平台接口）和节点。断的是用户在飞书里看得见的东西。
"""

from __future__ import annotations

import asyncio
import functools
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.db.models import BotLease, ChatLog, OutboxItem, Task, TaskStream
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.core.platforms import feishu as feishu_api
from coreman.runtime.gateway_feishu import service as gateway_service
from coreman.runtime.gateway_feishu.service import GatewayFeishuService
from coreman.runtime.worker.card_actions import CardActionHandler
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from coreman.runtime.worker.commands import CommandHandler
from coreman.runtime.worker.service import WorkerService
from tests.fakes import fake_relay
from tests.fakes.fake_feishu import FakeFeishu, Message, run_child_against
from tests.fakes.fake_relay import FakeRelay
from tests.integration.worker_helpers import seed_bot, user_input

APP, SECRET = "cli_example", "synthetic"
ENV = ("DATABASE_URL", "MASTER_KEY", "SESSION_SECRET", "PUBLIC_BASE_URL")
# 机器很忙时也不误报；正常几百毫秒内就等到。
LIMIT = 60.0


class PausedAnswer(fake_relay._Stream):
    """说完「你好，世界」停住，等用例放行再接着吐。"""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        assert isinstance(self._relay, PausingRelay)
        async for frame in super().__aiter__():
            yield frame
            if "，世界" in frame.decode():
                await self._relay.go_on.wait()


class PausingRelay(FakeRelay):
    def __init__(self) -> None:
        super().__init__("normal")
        self.go_on = asyncio.Event()

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        response = await super()._handle(request)
        if isinstance(response.stream, fake_relay._Stream):
            response.stream = PausedAnswer(self, response.stream._frames)
        return response


@dataclass
class Chain:
    factory: async_sessionmaker[AsyncSession]
    feishu: FakeFeishu
    node: PausingRelay
    running: list[asyncio.Task[None]] = field(default_factory=list)

    async def until(self, ready: Callable[[], Any], what: str) -> Any:
        try:
            async with asyncio.timeout(LIMIT):
                while True:
                    value = ready()
                    if value := (await value if asyncio.iscoroutine(value) else value):
                        return value
                    for service in self.running:
                        assert not service.done(), f"{service.get_name()} 自己退出了"
                    await asyncio.sleep(0.02)
        except TimeoutError:
            raise AssertionError(f"没等到：{what}") from None

    async def rows(self, model: Any) -> list[Any]:
        async with self.factory() as session:
            return list(await session.scalars(select(model)))

    async def ask(self) -> Message:
        """问一句，等到回答写了一半（节点停在那里）。"""
        ack = await self.feishu.say("帮我看看", message_id="om_question")
        assert ack["code"] == 200
        await self.until(
            lambda: self.feishu.messages and "你好，世界" in self.feishu.messages[0].answer,
            "卡片上出现写到一半的回答",
        )
        card = self.feishu.messages[0]
        assert card.reply_to == "om_question" and card.streaming
        return card

    async def settled(self) -> None:
        async def pushed() -> bool:
            streams = await self.rows(TaskStream)
            tasks = await self.rows(Task)
            unsent = [item for item in await self.rows(OutboxItem) if item.status != "sent"]
            return (
                all(s.finish_pushed_at for s in streams)
                and all(t.finished_at for t in tasks)
                and not unsent
            )

        await self.until(pushed, "任务结束、卡片收尾、该发的都发完")


@pytest.fixture
def chain(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings: None,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    @asynccontextmanager
    async def start() -> AsyncIterator[Chain]:
        bot, _, cipher = await seed_bot(db_session)
        bot.platform = "feishu"
        credentials = {"app_id": APP, "app_secret": SECRET}
        bot.credentials_enc = encrypt_json(cipher, credentials, CREDENTIALS_AAD)
        await db_session.commit()

        feishu, node = FakeFeishu(APP, SECRET), PausingRelay()
        await feishu.start()
        env = {name: os.environ[name] for name in ENV}
        entry = functools.partial(run_child_against, feishu.url, env)
        monkeypatch.setattr(gateway_service, "run_child_process", entry)
        monkeypatch.setattr(feishu_api, "BASE_URL", feishu.url)  # worker 自己也会调飞书
        gateway = GatewayFeishuService(port=0, interval=0.3)
        worker = WorkerService(
            port=0,
            handlers={
                "chat": ChatTaskHandler(),
                "command": CommandHandler(),
                "card_action": CardActionHandler(),
            },
            relay_client_factory=lambda _relay: node.client(),
            # 心跳会兜底传导取消（默认最多晚 10 秒）；拉长它，停止就只能靠立即通知生效。
            heartbeat_seconds=600,
            stop_grace_seconds=10,
        )
        chain = Chain(make_session_factory(db_engine), feishu, node)
        chain.running = [
            asyncio.create_task(gateway.run(), name="网关"),
            asyncio.create_task(worker.run(), name="worker"),
        ]

        async def subscribed() -> bool:
            return [row.connection_state for row in await chain.rows(BotLease)] == ["subscribed"]

        try:
            await chain.until(lambda: worker.ready, "worker 就绪")
            await chain.until(subscribed, "网关子进程连上飞书")
            yield chain
        finally:
            node.go_on.set()
            worker.request_stop("test")
            gateway.request_stop("test")
            await asyncio.wait_for(asyncio.gather(*chain.running), 40)
            await feishu.stop()

    return start


async def test_the_answer_grows_on_one_card_and_settles_there(chain: Any) -> None:
    async with chain() as c:
        card = await c.ask()
        # 飞书没及时收到应答时会重推同一条：不能再答一遍。
        assert (await c.feishu.say("帮我看看", message_id="om_question"))["code"] == 200
        c.node.go_on.set()
        await c.settled()

        assert not card.streaming and card.button("停止") is None
        assert "你好，世界\n\n。" in card.answer
        assert c.feishu.messages == [card]
        assert c.feishu.rejected == []
        # 「处理中」表情打上过，答完就撤。
        assert set(c.feishu.reacted) == {"om_question"} and c.feishu.reactions == {}
        assert [user_input(body) for body in c.node.requests] == ["帮我看看"]
        assert [(t.kind, t.status) for t in await c.rows(Task)] == [("chat", "succeeded")]
        logs = await c.until(lambda: c.rows(ChatLog), "对话记录")
        assert [(log.message_content, log.status) for log in logs] == [("帮我看看", "success")]
        assert c.node.aborted == 0


@pytest.mark.parametrize("how", ["typed", "clicked"])
async def test_the_asker_stops_an_answer_halfway(chain: Any, how: str) -> None:
    async with chain() as c:
        card = await c.ask()
        if how == "typed":
            assert (await c.feishu.say("停止", message_id="om_stop"))["code"] == 200
        else:
            value = card.button("停止")
            assert value is not None, "写到一半的卡片上没有「停止」按钮"
            assert (await c.feishu.click(card, value))["toast"]["content"] == "正在停止…"
        await c.until(lambda: c.node.aborted, "节点收到取消")
        await c.settled()

        # 节点一直没放行：卡片是因为停止才收尾的，已经写出来的留着，没写的不再出现。
        assert not c.node.go_on.is_set() and c.node.aborted == 1
        assert not card.streaming and card.button("停止") is None
        assert "你好，世界" in card.answer and "。" not in card.answer.split("⏹")[0]
        assert card.answer.endswith(msg("task_stopped_suffix").strip())
        if how == "typed":
            await c.until(lambda: len(c.feishu.messages) == 2, "「已停止」的回执")
            assert msg("stopped") in c.feishu.messages[1].answer
        else:
            assert c.feishu.messages == [card]
        assert c.feishu.rejected == [] and c.feishu.reactions == {}
        chat = [t for t in await c.rows(Task) if t.kind == "chat"]
        assert [t.status for t in chat] == ["cancelled"]
        assert len(c.node.requests) == 1
