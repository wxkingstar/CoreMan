"""AI 按关键词找同事：只列沾边的，不相干的人不占名额。"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    Bot,
    BotHumanPartner,
    Department,
    User,
    UserDepartment,
    UserIdentity,
)
from tests.integration.test_human_collaboration import call, setup


async def colleague(
    session: AsyncSession, bot: Bot, name: str, *, responsibility: str = "", **more: str
) -> User:
    """这位员工可以求助的又一位同事；`more` 里可以给 position、skills、department。"""
    department = more.pop("department", None)
    user = User(login_name=f"colleague-{name}", display_name=name, **more)
    session.add(user)
    await session.flush()
    session.add_all(
        [
            UserIdentity(user_id=user.id, platform="feishu", platform_user_id=f"id-{name}"),
            BotHumanPartner(source_bot_id=bot.id, user_id=user.id, responsibility=responsibility),
        ]
    )
    if department:
        row = Department(
            platform="feishu", platform_dept_id=f"d-{name}", name=department, path=department
        )
        session.add(row)
        await session.flush()
        session.add(UserDepartment(user_id=user.id, department_id=row.id, is_primary=True))
    await session.commit()
    return user


async def found(session: AsyncSession, task, actor, **query) -> list[str]:
    page = await call(session, task, actor, "search_collaborators", {"limit": 10, **query})
    return sorted(item["name"] for item in page["items"])


async def test_unrelated_colleagues_are_left_out_and_take_no_place(db_session) -> None:
    bot, asker, _, _, task = await setup(db_session)
    for name in ("甲", "乙", "丙"):
        await colleague(
            db_session,
            bot,
            name,
            responsibility="负责合同审核",
            position="法务",
            department="法务部",
            skills="合同、诉讼",
        )
    # 一页只要一个：真正负责的人就在这一页，后面也没有别人了。
    page = await call(
        db_session, task, asker, "search_collaborators", {"query": "库存", "limit": 1}
    )
    assert [item["name"] for item in page["items"]] == ["库存专家"]
    assert page["next_cursor"] is None
    # 不带关键词时他们都在，说明不是本来就找不到。
    assert await found(db_session, task, asker) == sorted(["库存专家", "甲", "乙", "丙"])
    assert await found(db_session, task, asker, query="海关") == []


@pytest.mark.parametrize(
    "about",
    [
        {"responsibility": "管 ERP 对账"},
        {"position": "ERP 顾问"},
        {"department": "ERP 组"},
        {"skills": "SAP、ERP"},
    ],
    ids=lambda about: next(iter(about)),
)
async def test_a_match_in_any_part_of_the_profile_counts(db_session, about) -> None:
    bot, asker, _, _, task = await setup(db_session)
    await colleague(db_session, bot, "小周", **about)
    # 大小写不同也算；几个词里沾上一个就算。
    assert await found(db_session, task, asker, query="Erp") == ["小周"]
    assert await found(db_session, task, asker, query="海关 Erp") == ["小周"]
    assert await found(db_session, task, asker, query="小周") == ["小周"]
