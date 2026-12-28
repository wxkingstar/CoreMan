"""中途插话送不出去（节点连不上、附件一时取不到）：不影响正在跑的回复，之后再送，或留给下一轮。"""

from __future__ import annotations

import asyncio

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from tests.fakes.fake_media import FakeMedia
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_busy_merge import _claim, _row, _sent
from tests.integration.test_chat_handler import run, stream_of
from tests.integration.test_chat_handler_media import KEY, PNG
from tests.integration.test_steering import (
    SteerRelay,
    _seed,
    _start,
    _tell,
    fast,  # noqa: F401 不等真实的轮询间隔
)


class DroppingRelay(SteerRelay):
    """送话的请求前 `drops` 次连不上节点（一直连不上时，第三次之后让这一轮照常说完）。"""

    def __init__(self, *, drops: int) -> None:
        super().__init__()
        self.drops, self.tries = drops, 0

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/steer":
            self.tries += 1
            if self.tries <= self.drops:
                if self.tries == 3:
                    self.release.set()
                raise httpx.ConnectError("connection refused")
        return await super()._handle(request)


async def test_a_note_is_sent_again_after_a_failed_connection(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await _seed(db_session)
    relay = DroppingRelay(drops=1)
    first, turn = await _start(db_engine, db_session, relay, bot)
    note = await _tell(db_engine, db_session, bot, "只看本月的")
    # 没再送成也别一直挂着：到时放它说完，由下面的断言报出来。
    asyncio.get_running_loop().call_later(5, relay.release.set)
    await asyncio.wait_for(turn, 10)

    assert [s["text"] for s in relay.steers] == ["只看本月的"]
    row = await _row(db_session, note)
    assert (row.status, row.result) == ("cancelled", {"merged_into": first.id})
    done = await _row(db_session, first)
    assert done.status == "succeeded"
    assert "做完了" in (await stream_of(db_session, first.id)).final_text


async def test_a_note_that_never_gets_through_waits_for_the_next_turn(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """节点一直连不上：正在跑的那一轮照常说完、不带出这个错误，补的话由下一轮处理。"""
    bot = await _seed(db_session)
    relay = DroppingRelay(drops=10_000)
    first, turn = await _start(db_engine, db_session, relay, bot)
    note = await _tell(db_engine, db_session, bot, "只看本月的")
    asyncio.get_running_loop().call_later(5, relay.release.set)
    await asyncio.wait_for(turn, 10)

    assert relay.tries >= 3 and relay.steers == []
    assert (await _row(db_session, first)).status == "succeeded"
    assert "做完了" in (await stream_of(db_session, first.id)).final_text
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == note.id
    following = FakeRelay("codex_normal")
    await run(db_engine, claimed, following)
    assert "只看本月的" in _sent(following)


class FlakyMedia(FakeMedia):
    """第一次取附件时意外报错（不是下载失败那几种能归类的），之后正常。"""

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if not self.hits:
            self.hits.append(request.url.path)
            raise RuntimeError("client has been closed")
        return await super()._handle(request)


async def test_an_unexpected_error_while_preparing_a_note_is_tried_again(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await _seed(db_session, media=True)
    media = FlakyMedia()
    image = {"type": "image", "ref": {"url": media.add("/p1", PNG, aeskey=KEY), "aeskey": KEY}}
    relay = SteerRelay()
    first, turn = await _start(db_engine, db_session, relay, bot, media=media)
    note = await _tell(
        db_engine, db_session, bot, parts=[image, {"type": "text", "text": "照图上的改"}]
    )
    asyncio.get_running_loop().call_later(5, relay.release.set)
    await asyncio.wait_for(turn, 10)

    assert media.hits == ["/p1", "/p1"]
    (steer,) = relay.steers
    assert [p["type"] for p in steer["content"]] == ["image_url", "text"]
    assert (await _row(db_session, first)).status == "succeeded"
    assert (await _row(db_session, note)).error_code == "merged"
