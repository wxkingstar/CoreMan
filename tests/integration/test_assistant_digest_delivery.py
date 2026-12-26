"""主动汇报的送达：一次攒得多就分几张卡，一条不丢；一位助理出错时，别的助理照常收到。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from structlog.testing import capture_logs

from coreman.core.assistants import digest
from coreman.core.assistants import settings as assistant_settings
from coreman.core.assistants.kinds import JOB_RESULT_KIND
from coreman.core.bus import outbox
from coreman.core.db.models import AssistantReport, Bot, OutboxItem
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import policy
from tests.integration.assistant_helpers import SECRET, raw
from tests.integration.delivery_helpers import ready
from tests.integration.job_helpers import owner_with_key
from tests.integration.test_assistant_digest import AFTERNOON, finish, sent, texts
from tests.integration.test_assistant_platform_turn_handler import queued as claimed_turn
from tests.integration.test_assistant_undecryptable import _corrupt

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")
DIGEST, URGENT = "assistant_digests_sent", "assistant_urgent_sent"


@pytest.mark.parametrize("watching", [False, True], ids=["passive", "active"])
async def test_more_reports_than_one_card_holds_are_split_and_none_is_lost(
    db_engine: AsyncEngine, db_session: AsyncSession, watching: bool
) -> None:
    bot, owner = await ready(db_session)
    (await assistant_settings.get(db_session, bot.id)).watch_enabled = watching
    turn = await claimed_turn(db_session, bot, JOB_RESULT_KIND, {})
    scope = await policy.task_scope(db_session, turn.id, str(owner.id))
    lines = [f"办好了第 {number:02d} 件" for number in range(digest.LIST_MAX + 2)]
    for line in lines:
        out = await digest.record(db_session, scope, line, urgent=True)
        assert out["status"] == "recorded"
    await finish(db_session, scope)
    factory = make_session_factory(db_engine)
    assert (await digest.tick(factory, AFTERNOON))[URGENT] == 1
    # 一张卡放不下：分成两张，按先后排，合起来正好是全部。
    cards = [texts(item.payload["card"]) for item in await sent(db_session, bot)]
    held = [[line for line in lines if line in card] for card in cards]
    assert held == [lines[: digest.LIST_MAX], lines[digest.LIST_MAX :]]
    # 两张都算发过了：下一次不再重发。
    assert (await digest.tick(factory, AFTERNOON))[URGENT] == 0
    assert len(await sent(db_session, bot)) == 2


async def _waiting(session: AsyncSession, tag: str, *, urgent: bool) -> Bot:
    """一位助理：摘要到了时点，手里有一条还没发的汇报。"""
    bot, _ = await owner_with_key(
        session, chat_id=f"oc_{tag}", platform_user_id=f"pid_{tag}", open_id=f"ou_{tag}"
    )
    prefs = await assistant_settings.get(session, bot.id)
    prefs.watch_enabled = True
    # 只看紧急汇报时把摘要时点放到以后，免得紧急的先被并进摘要。
    prefs.digest_next_at = AFTERNOON + timedelta(hours=1 if urgent else -1)
    session.add(AssistantReport(bot_id=bot.id, text_enc=f"{tag} 的报价已回复", urgent=urgent))
    await session.commit()
    return bot


async def _set_report(session: AsyncSession, bot: Bot, token: str) -> None:
    await session.execute(
        text("UPDATE assistant_reports SET text_enc = :t WHERE bot_id = :bot"),
        {"t": token, "bot": bot.id},
    )
    await session.commit()


@pytest.mark.parametrize(
    ("urgent", "event"),
    [(False, "assistant_digest_failed"), (True, "assistant_urgent_failed")],
    ids=["digest", "urgent"],
)
async def test_one_assistant_with_an_unreadable_report_does_not_hold_up_the_others(
    db_engine: AsyncEngine, db_session: AsyncSession, urgent: bool, event: str
) -> None:
    # 出错的那位夹在中间：不管从哪头轮起，它后面都还有人。
    before = await _waiting(db_session, "a", urgent=urgent)
    broken = await _waiting(db_session, "b", urgent=urgent)
    after = await _waiting(db_session, "c", urgent=urgent)
    good = str(
        await raw(
            db_session,
            "SELECT text_enc FROM assistant_reports WHERE bot_id = :bot",
            bot=broken.id,
        )
    )
    await _set_report(db_session, broken, _corrupt(good))
    factory = make_session_factory(db_engine)
    count = URGENT if urgent else DIGEST
    with capture_logs() as logs:
        counts = await digest.tick(factory, AFTERNOON)
    assert counts[count] == 2
    for bot, tag in ((before, "a"), (after, "c")):
        (item,) = await sent(db_session, bot)
        assert item.target == {"chat_id": f"oc_{tag}"}
        assert f"{tag} 的报价已回复" in texts(item.payload["card"])
    assert await sent(db_session, broken) == []
    (entry,) = [entry for entry in logs if entry["event"] == event]
    assert (entry["bot_id"], entry["error"]) == (str(broken.id), "DecryptError")
    # 那一条没有被当成发过：能读了就照常送到，别人的不重发。
    await _set_report(db_session, broken, good)
    assert (await digest.tick(factory, AFTERNOON))[count] == 1
    (item,) = await sent(db_session, broken)
    assert "b 的报价已回复" in texts(item.payload["card"])
    assert len(await sent(db_session, before)) == len(await sent(db_session, after)) == 1


async def test_a_failed_delivery_is_logged_without_the_error_text(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """异常文字可能夹带汇报内容：日志里只有哪位助理、什么错。"""
    bots = [
        await _waiting(db_session, "a", urgent=False),
        await _waiting(db_session, "b", urgent=True),
    ]

    async def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError(f"synthetic {SECRET}")

    monkeypatch.setattr(outbox, "add", refuse)
    with capture_logs() as logs:
        counts = await digest.tick(make_session_factory(db_engine), AFTERNOON)
    assert counts == {DIGEST: 0, URGENT: 0}
    failed = {entry["event"]: entry for entry in logs}
    for bot, event in zip(
        bots, ("assistant_digest_failed", "assistant_urgent_failed"), strict=True
    ):
        assert (failed[event]["bot_id"], failed[event]["error"]) == (str(bot.id), "RuntimeError")
    assert SECRET not in str(logs)
    assert list(await db_session.scalars(select(OutboxItem.id))) == []
