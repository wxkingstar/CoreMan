"""答复的人起不来这一轮时，改以代表人的身份交回，答案不丢。

答了卡片、验收退回的，本来以答的人的身份接着做；他用不了这位员工、没有飞书身份时，以代表人的
身份做，说明里写清话是谁说的。「同意，交给 AI 做」「交给 AI 试试」「交给 AI 接着做」一定要用他
本人的身份，不在这里退回。
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import allowed_to_use, feishu_user_id
from coreman.core.db.models import Bot, User, WorkTask
from coreman.core.work_tasks.service import name_of


async def needed(session: AsyncSession, row: WorkTask, bot: Bot, user: User) -> str:
    """不能以 `user` 的身份叫 `bot` 做 `row`、要改用代表人的身份时，返回写进说明的话。"""
    if row.principal_user_id is None or row.principal_user_id == user.id:
        return ""
    if not await allowed_to_use(session, bot, user.id):
        why = f"他不在「{bot.name}」的可用名单里"
    elif not await feishu_user_id(session, user.id):
        why = "他没有飞书身份"
    else:
        return ""
    who = name_of(user)
    return (
        f"\n（这次是{who}答的，但没法以他的身份叫你：{why}。这一轮以代表人的身份做：{who}的话"
        "不是代表人说的，要动用代表人的权限、或超出代表人已经同意的，先请代表人确认。）"
    )
