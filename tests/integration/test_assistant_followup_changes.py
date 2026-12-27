"""待跟进办到一半的改动：补标或取消「要他补信息」随即换组；审批单只能挂自己的。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import board, followup_tools, followups
from coreman.core.assistants import settings as assistant_settings
from coreman.core.db.models import AssistantApproval
from coreman.core.feishu_personal.policy import Scope
from coreman.core.timeutils import utcnow
from tests.integration.approval_helpers import assistant_turn
from tests.integration.test_assistant_approval_followup_link import _approval

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")
# 待跟进工具不用平台主密钥。
NO_CIPHER: Any = None


async def change(session: AsyncSession, scope: Scope, **arguments: Any) -> dict[str, Any]:
    out = await followup_tools.dispatch(session, NO_CIPHER, scope, "followup_update", arguments)
    await session.commit()
    return out


async def placed(session: AsyncSession, bot_id: uuid.UUID) -> tuple[str, str]:
    """总表里唯一那一条所在的组与原因。"""
    prefs = await assistant_settings.get(session, bot_id)
    result = await board.build(session, bot_id, prefs, utcnow())
    ((group, item),) = [(name, item) for name, items in result.groups.items() for item in items]
    return group, item.reason


async def test_asking_for_the_owners_information_moves_the_item_to_him_and_back(
    db_session: AsyncSession,
) -> None:
    bot, _, scope = await assistant_turn(db_session)
    await followups.add(db_session, bot.id, category="promised", title="给李四发合同")
    await db_session.commit()
    assert await placed(db_session, bot.id) == ("working", "assistant")
    # 做到一半发现缺他的信息：补标之后列进「等你」。
    out = await change(db_session, scope, id="F001", needs_owner=True)
    assert "error" not in out
    assert await placed(db_session, bot.id) == ("owner", "info")
    # 改别的项不影响这个标记。
    await change(db_session, scope, id="F001", title="给李四发新合同")
    assert await placed(db_session, bot.id) == ("owner", "info")
    # 他给了信息：取消标记，回到助理手上。
    out = await change(db_session, scope, id="F001", needs_owner=False)
    assert "error" not in out
    assert await placed(db_session, bot.id) == ("working", "assistant")


async def test_another_assistants_approval_cannot_be_linked(db_session: AsyncSession) -> None:
    bot, _, scope = await assistant_turn(db_session)
    other, _, _ = await assistant_turn(db_session, "wangwu")
    await followups.add(db_session, bot.id, category="promised", title="回复李四")
    theirs = await followups.add(db_session, other.id, category="promised", title="回复赵六")
    loose, linked = _approval(other.id), _approval(other.id, followup_id=theirs.id)
    db_session.add_all([loose, linked])
    await db_session.commit()
    before = (await followups.get(db_session, bot.id, 1)).progress_at
    for row in (loose, linked):
        out = await change(db_session, scope, id="F001", approval_id=str(row.id))
        # 与不存在的编号同一种回答，不透露这张单存在。
        assert out["error"] == "approval_not_found"
    # 对方的单原样不动，自己这一条也没有因此算有进展。
    found = [
        await db_session.get(AssistantApproval, row.id, populate_existing=True)
        for row in (loose, linked)
    ]
    assert [row and row.followup_id for row in found] == [None, theirs.id]
    item = await followups.get(db_session, bot.id, 1)
    await db_session.refresh(item)
    assert item.progress_at == before
