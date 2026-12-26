"""流失效后改走主动消息的长答案：每一帧都不超过企微的上限，并带「看完整内容」的链接。"""

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import streams
from coreman.core.i18n.messages import msg
from coreman.core.wecom.stream_render import MAX_CONTENT_BYTES
from tests.integration.test_gateway_wecom import _bot
from tests.integration.wecom_runner_helpers import offline_runner, open_stream

URL = "https://coreman.example.com/s/1"
LINK = msg("truncated_suffix", url=URL)


async def _delivered(
    engine: AsyncEngine, session: AsyncSession, *, text: str, how: str, url: str | None = URL
) -> str:
    """让这段答案经指定的那条路改走主动消息，返回真正写进连接的正文。"""
    bot = await _bot(session)
    task_id = await open_stream(session, bot.id, pending_text=text, session_url=url)
    runner, ws = offline_runner(engine, bot)
    if how == "final":
        await streams.complete(session, task_id, final_text=text)
        await runner.pusher.deliver_final(session, task_id, offset=0)
    else:
        state = {"mode": "incremental", "offset": len(text)}
        await streams.update(session, task_id, delivery_mode="proactive", background_state=state)
        row = await streams.get(session, task_id)
        assert row is not None
        await runner.pusher.deliver_gap(session, row, confirmed=0)
    await session.commit()
    await runner.outbox.consume()
    (sent,) = ws.sent_texts()
    return sent


@pytest.mark.parametrize("how", ["final", "gap"])
async def test_a_long_answer_is_cut_within_the_limit_and_links_to_the_rest(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, how: str
) -> None:  # type: ignore[no-untyped-def]
    text = "答" * 10001
    sent = await _delivered(db_engine, db_session, text=text, how=how)
    assert len(sent.encode()) <= MAX_CONTENT_BYTES
    assert sent.endswith(LINK)
    kept = sent.removesuffix(LINK)
    assert kept and text.startswith(kept)  # 没有切坏的字
    assert len((kept + "答").encode()) + len(LINK.encode()) > MAX_CONTENT_BYTES  # 能放多少放多少


@pytest.mark.parametrize("how", ["final", "gap"])
async def test_an_answer_that_just_fits_is_sent_unchanged(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, how: str
) -> None:  # type: ignore[no-untyped-def]
    text = "答" * (MAX_CONTENT_BYTES // 3) + "ab"
    assert len(text.encode()) == MAX_CONTENT_BYTES
    assert await _delivered(db_engine, db_session, text=text, how=how) == text


async def test_without_a_session_link_the_answer_is_cut_without_an_empty_link(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    text = "答" * 10001
    sent = await _delivered(db_engine, db_session, text=text, how="final", url="")
    assert len(sent.encode()) <= MAX_CONTENT_BYTES and set(sent) == {"答"}
