"""收尾那一刻的交接：网关刚把流改成主动推送、旧节点上还挂着一段后台任务。"""

from collections.abc import AsyncIterator, Awaitable, Callable

import httpx
import pytest
from sqlalchemy import select

from coreman.core.bus import streams
from coreman.core.chat import background_runs
from coreman.core.db.models import BackgroundRun, OutboxItem, Task
from coreman.core.db.session import make_session_factory
from coreman.runtime.worker.background_watch import BackgroundWatchHandler
from coreman.runtime.worker.stream_writer import StreamWriter
from tests.fakes.fake_relay import DONE, FINISH, USAGE, _chunk, _text
from tests.integration.test_background_runs import (
    LiveRelay,
    bg_task,
    claim_task,
    feishu_bot,
    feishu_task,
    main_turn_with_background,
    rebound,
    run_chat,
    runtime,
)
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import build_ctx, seed_bot


class _Body(httpx.AsyncByteStream):
    def __init__(self, frames: list[str], last_moment: Callable[[], Awaitable[None]]) -> None:
        self.frames, self.last_moment = frames, last_moment

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for frame in self.frames:
            yield frame.encode()
        # 走到这里，前面每一帧都已经被处理完，流还没结束：收尾前的最后一刻。
        await self.last_moment()
        yield DONE.encode()


class LastMomentRelay(LiveRelay):
    """假节点：所有内容都交出去之后、流结束之前，先让 `last_moment` 发生。"""

    def __init__(self, frames: list[str], last_moment: Callable[[], Awaitable[None]]) -> None:
        super().__init__()
        self.body = _Body(frames[:-1], last_moment)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/v1/chat/completions":
            return await super()._handle(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=self.body)


@pytest.mark.parametrize("delivered", [False, True], ids=["nothing-yet", "all-delivered"])
async def test_a_reply_pushed_at_closing_says_done_only_once(
    db_engine, db_session, monkeypatch, delivered
):
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "写一段")
    shown: list[str] = []
    original = StreamWriter.add_text

    def add_text(self, text):
        original(self, text)
        shown.append(self.pending_text)

    monkeypatch.setattr(StreamWriter, "add_text", add_text)

    async def hand_over():
        async with make_session_factory(db_engine)() as session:
            state = {"mode": "proactive", "offset": len(shown[-1]) if delivered else 0}
            await streams.switch_to_proactive(session, task.id, state=state)
            await session.commit()

    frames = [_text("正文。"), FINISH, _chunk(None, usage=USAGE), DONE]
    await run_chat(db_engine, task, LastMomentRelay(frames, hand_over))
    [item] = await db_session.scalars(select(OutboxItem))
    assert item.payload["markdown"].count("✅ 回复已生成") == 1
    # 网关已经送出去的正文不再重复。
    assert ("正文。" in item.payload["markdown"]) is not delivered


async def test_work_left_on_the_previous_runtime_is_still_reported(db_engine, db_session):
    bot, relay_row = await feishu_bot(db_session)
    first = await feishu_task(db_session, bot, "开工")
    await run_chat(db_engine, first, LiveRelay(chats=[main_turn_with_background()]))
    watch_id = await db_session.scalar(
        select(Task.id).where(Task.kind == background_runs.WATCH_KIND)
    )
    watch = await claim_task(db_session, watch_id)
    await rebound(db_session, bot, relay_row)
    second = await feishu_task(db_session, bot, "换个地方接着做")
    await run_chat(db_engine, second, LiveRelay(chats=[main_turn_with_background()]))
    finished = [bg_task("a", "completed"), bg_task("b", "completed")]
    old_node = LiveRelay(
        attaches=[
            [
                runtime({"background_tasks": finished}),
                _text("A 做完了，结论在这里"),
                runtime({"turn_end": {"merged": False}}),
                runtime({"background_end": {"state": "finished", "tasks": finished}}),
                DONE,
            ]
        ]
    )
    await BackgroundWatchHandler(reconnect=(0.01,)).run(
        build_ctx(db_engine, watch, relay_client_factory=old_node.client)
    )
    items = list(await db_session.scalars(select(OutboxItem)))
    # 旧的一段被结掉了：告诉提问人停了、哪些没做完。
    assert any("后台任务已停止" in item.payload.get("markdown", "") for item in items)
    # 开工那张卡片也该刷新，不再显示「2 项进行中」。
    assert any("_background_card" in item.payload for item in items)
    # 旧节点上的进程也被要求关掉，不会没人管地接着跑。
    old = await db_session.scalar(select(BackgroundRun).order_by(BackgroundRun.id).limit(1))
    control = await db_session.scalar(select(Task).where(Task.kind == background_runs.CONTROL_KIND))
    assert (control.payload["run_id"], control.payload["action"]) == (old.id, "close")
