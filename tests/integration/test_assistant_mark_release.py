"""助理忘了撤的「处理中」表情由平台撤：一轮结束时撤一次，没撤成的由每 5 分钟的检查再撤。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import delivery_checks as checks
from coreman.core.assistants import settings
from coreman.core.assistants.approvals import marks
from coreman.core.assistants.kinds import HANDOVER_KIND
from coreman.core.db.models import AssistantMark, Bot
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal.service import PersonalError
from coreman.core.timeutils import utcnow
from tests.integration.approval_helpers import FakeFeishu, install
from tests.integration.delivery_helpers import ready
from tests.integration.lifecycle_helpers import CIPHER
from tests.integration.test_assistant_delivery_feishu_checks import (
    Feishu,
    ms,
    pending,
    seen,
    status_of,
)
from tests.integration.test_assistant_platform_turn_handler import Handover, queued, run

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


async def marked(session: AsyncSession, bot: Bot, *message_ids: str, task_id: int = -1) -> None:
    """打在这些消息上还没撤的表情，按顺序先后打的；默认是早已结束的一轮（任务行已清理）打的。"""
    start = utcnow() - timedelta(minutes=30)
    session.add_all(
        AssistantMark(
            bot_id=bot.id,
            message_id=mid,
            chat_id="oc_li",
            reaction_id=f"r_{mid}",
            task_id=task_id,
            created_at=start + timedelta(minutes=n),
        )
        for n, mid in enumerate(message_ids)
    )
    await session.commit()


async def left(session: AsyncSession, bot: Bot) -> list[str]:
    """还记着没撤的表情打在哪些消息上。"""
    return list(
        await session.scalars(
            select(AssistantMark.message_id)
            .where(AssistantMark.bot_id == bot.id)
            .order_by(AssistantMark.created_at)
        )
    )


def lifted(feishu: FakeFeishu) -> list[tuple[str, str]]:
    return [(method, path) for method, path, _ in feishu.writes]


async def sweep(engine: AsyncEngine) -> dict[str, int]:
    """每 5 分钟的检查跑一次。"""
    return await checks.tick(make_session_factory(engine), CIPHER, utcnow() + timedelta(minutes=1))


UNMARK = ("DELETE", "/im/v1/messages/om_2/reactions/r_om_2")


async def test_a_mark_left_behind_is_lifted_when_the_turn_ends(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu, _ = install(monkeypatch)
    bot, _ = await ready(db_session)
    task = await queued(db_session, bot, HANDOVER_KIND, {"note": "李四问报价"})
    await marked(db_session, bot, "om_2", task_id=task.id)
    done, _ = await run(db_engine, db_session, task, Handover())
    assert done.status == "succeeded"
    assert lifted(feishu) == [UNMARK]
    assert await left(db_session, bot) == []


async def test_a_mark_the_turn_could_not_lift_is_lifted_by_the_next_check(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu, _ = install(monkeypatch)
    bot, _ = await ready(db_session)
    task = await queued(db_session, bot, HANDOVER_KIND, {"note": "李四问报价"})
    await marked(db_session, bot, "om_2", task_id=task.id)
    feishu.fail = "feishu_request_failed"
    done, _ = await run(db_engine, db_session, task, Handover())
    # 撤不掉不影响这一轮，表情还记着。
    assert done.status == "succeeded"
    assert feishu.writes == [] and await left(db_session, bot) == ["om_2"]
    feishu.fail = None
    counts = await sweep(db_engine)
    assert counts["assistant_marks_released"] == 1
    assert lifted(feishu) == [UNMARK]
    assert await left(db_session, bot) == []


class Reactions(Feishu):
    """能撤表情的飞书替身：`gone` 里的消息已被对方删掉，撤它上面的表情会报错。"""

    def __init__(self, *gone: str) -> None:
        super().__init__()
        self.gone = set(gone)
        self.lifted: list[str] = []

    async def __call__(self, key: str, **kw: Any) -> dict[str, Any]:
        if key != "im.reaction_delete":
            return await super().__call__(key, **kw)
        if kw["path"]["message_id"] in self.gone:
            raise PersonalError("feishu_request_failed")
        self.lifted.append(kw["path"]["message_id"])
        return {}


async def test_one_mark_that_cannot_be_lifted_does_not_hold_up_the_others(
    db_session: AsyncSession,
) -> None:
    bot, _ = await ready(db_session)
    await marked(db_session, bot, "om_gone", "om_2", "om_3")
    feishu = Reactions("om_gone")
    assert await marks.release_due(db_session, feishu, bot.id) == 2
    await db_session.commit()
    assert feishu.lifted == ["om_2", "om_3"]
    # 没撤成的留着，下次还会再试。
    assert await left(db_session, bot) == ["om_gone"]
    feishu.gone.clear()
    assert await marks.release_due(db_session, feishu, bot.id) == 1
    await db_session.commit()
    assert feishu.lifted == ["om_2", "om_3", "om_gone"] and await left(db_session, bot) == []


async def test_outdated_drafts_are_still_withdrawn_when_a_mark_cannot_be_lifted(
    db_session: AsyncSession,
) -> None:
    """同一次检查里先撤表情、再看草稿过没过时：前一步报错不能让后一步每次都轮不到。"""
    bot, _ = await ready(db_session)
    now = utcnow()
    created = now - timedelta(minutes=10)
    draft = await pending(db_session, bot, created)
    # 起草之后所有者已经自己回了。
    await seen(db_session, bot, owner=ms(created) + 60_000, latest=ms(created) + 60_000)
    await marked(db_session, bot, "om_gone", "om_2")
    prefs = await settings.get(db_session, bot.id)
    counts = await checks.feishu_checks(db_session, bot, prefs, Reactions("om_gone"), now)
    await db_session.commit()
    assert counts["assistant_marks_released"] == 1
    assert counts["assistant_approvals_auto_withdrawn"] == 1
    assert await status_of(db_session, draft) == ("withdrawn", "owner_replied")
    assert await left(db_session, bot) == ["om_gone"]
