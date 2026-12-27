"""同一个人几乎同时从两个平台第一次登录：只建一个账号。"""

from __future__ import annotations

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.contacts.sync import ContactSyncService
from coreman.core.db.models import User, UserIdentity
from coreman.core.db.session import make_session_factory
from tests.integration.overlap import TIMEOUT
from tests.integration.test_contact_sync_membership import (
    _blocked,
    _directory,
    _identities,
    _people,
    _person,
)


async def test_two_first_logins_at_once_make_one_account(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_directory(_person("old", "老员工")))
    running: list[asyncio.Task[object]] = []
    try:
        async with asyncio.timeout(TIMEOUT), factory() as holder:
            # 占住同一个飞书身份，让先到的那次停在「人已写入、还没提交」的地方。
            old = await holder.scalar(select(User.id).where(User.login_name == "old"))
            holder.add(UserIdentity(user_id=old, platform="feishu", platform_user_id="feishu-new"))
            await holder.flush()
            for count, platform in enumerate(("feishu", "wecom"), start=1):
                person = _person(f"{platform}-new", "新人", email="new@example.com")
                running.append(asyncio.create_task(svc.merge_one(platform, person)))
                await _blocked(factory, count)
            await holder.rollback()
            done = await asyncio.gather(*running, return_exceptions=True)
    finally:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    # 后到的那次看得到先到的刚建的人，认成同一人，登录不报错。
    assert [getattr(d, "created", d) for d in done] == [1, 0]
    people, identities = await _people(factory), await _identities(factory)
    assert set(people) == {"老员工", "新人"}
    for key in (("feishu", "feishu-new"), ("wecom", "wecom-new")):
        assert identities[key] == people["新人"].id
