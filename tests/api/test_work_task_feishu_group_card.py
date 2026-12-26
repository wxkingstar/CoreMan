"""「以你的身份操作飞书文档」的同意卡发在任务群里：群里谁都看得到、点得到，只有本人点才算。"""

import pytest
from sqlalchemy import func, select

from coreman.core.chat import collaboration_setup
from coreman.core.db.models import FeishuPersonalGrant, OutboxItem, User, UserIdentity
from tests.api.test_work_task_feishu_access import (
    ask,
    click,
    connected,
    fresh,
    only_grant,
    press,
    queued,
    scene,
)

GROUP = "oc_task_group"


async def _outbox(db_session) -> int:
    return await db_session.scalar(select(func.count()).select_from(OutboxItem))


@pytest.mark.parametrize("verb", ["approve", "decline"])
async def test_only_the_person_himself_can_answer_the_card_in_the_group(
    app, db_session, db_engine, monkeypatch, verb
):
    async def in_group(bot_row, chat_id, cipher, *, cached=False):
        return True

    monkeypatch.setattr(collaboration_setup, "in_chat", in_group)
    bot, user, row, turn = await scene(db_session, app)
    row.platform, row.chat_id, row.dispatcher_bot_id = "feishu", GROUP, bot.id
    await connected(db_session, app, bot, user)
    colleague = User(login_name="colleague", display_name="Colleague", source="sync")
    db_session.add(colleague)
    await db_session.flush()
    db_session.add(
        UserIdentity(user_id=colleague.id, platform="feishu", platform_user_id="colleague")
    )
    await ask(db_session, app, row, bot, turn)
    grant_row = await only_grant(db_session)
    assert grant_row.chat_id == GROUP

    pressed = await press(
        db_session, bot, grant_row, verb, user_id="colleague", open_id="ou_colleague"
    )
    before = await _outbox(db_session)
    assert await click(db_session, db_engine, pressed) == "ignored"
    # 什么都没变：还等他本人，没给点的人发授权链接，卡片没改，员工没被叫起来，他原来的授权还在。
    grant_row = await only_grant(db_session)
    assert (grant_row.status, grant_row.open_id) == ("asked", None)
    assert await _outbox(db_session) == before
    assert await queued(db_session, row) == []
    personal = await fresh(db_session, FeishuPersonalGrant, (bot.id, user.id))
    assert (personal.status, personal.open_id) == ("connected", "ou_human")

    # 之后他本人在群里点，照样算数。
    pressed = await press(db_session, bot, grant_row, verb)
    said = await click(db_session, db_engine, pressed)
    ended = "active" if verb == "approve" else "declined"
    assert said == f"work_feishu_grant_{ended}"
    grant_row = await only_grant(db_session)
    assert (grant_row.status, grant_row.chat_id) == (ended, GROUP)
    assert len(await queued(db_session, row)) == 1

    # 卡片还在群里，再点一次不会重复交回，也改不了刚才的答复。
    pressed = await press(db_session, bot, grant_row, "decline")
    assert await click(db_session, db_engine, pressed) == "expired"
    assert (await only_grant(db_session)).status == ended
    assert len(await queued(db_session, row)) == 1
