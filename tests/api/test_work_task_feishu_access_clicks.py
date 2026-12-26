"""「以你的身份操作飞书文档」授权卡的点击：别人点的、点过又点的、过期的、应用没配好的。"""

from __future__ import annotations

import json
from contextlib import suppress
from datetime import timedelta
from typing import Any

import pytest
import respx
from sqlalchemy import select

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.chat import collaboration_setup
from coreman.core.db.models import OutboxItem, User, UserIdentity, WorkTask
from coreman.core.feishu_personal import service as personal_service
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api.test_feishu_inflow import device
from tests.api.test_work_task_feishu_access import (
    DOCS,
    ask,
    click,
    connected,
    fresh,
    only_grant,
    press,
    queued,
    scene,
)
from tests.integration.worker_helpers import build_ctx


async def _asked(db_session: Any, app: Any, *, connect: bool = True) -> tuple[Any, ...]:
    """员工请他授权，卡片已私信给他。"""
    bot, user, row, turn = await scene(db_session, app)
    if connect:
        await connected(db_session, app, bot, user)
    await ask(db_session, app, row, bot, turn)
    return bot, user, row, await only_grant(db_session)


async def _shown(db_session: Any) -> list[str]:
    """卡片被改成了什么，按先后。"""
    items = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    return [i.payload["card"]["body"]["elements"][0]["text"]["content"] for i in items]


@pytest.mark.parametrize("verb", ["approve", "decline"])
async def test_only_the_named_person_answers_the_card_in_the_task_group(
    app, db_session, db_engine, monkeypatch: pytest.MonkeyPatch, verb
) -> None:
    bot, user, row, turn = await scene(db_session, app)
    row.platform, row.chat_id, row.dispatcher_bot_id = "feishu", "oc_task_group", bot.id
    other = User(login_name="other", display_name="Other", source="sync")
    db_session.add(other)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=other.id, platform="feishu", platform_user_id="mate"))
    await db_session.commit()

    async def in_group(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(collaboration_setup, "in_chat", in_group)
    await connected(db_session, app, bot, user)
    await ask(db_session, app, row, bot, turn)
    grant_row = await only_grant(db_session)
    assert grant_row.chat_id == "oc_task_group"

    pressed = await press(db_session, bot, grant_row, verb, user_id="mate", open_id="ou_mate")
    with respx.mock:
        assert await click(db_session, db_engine, pressed) == "ignored"
    # 卡片照旧等本人，员工没被叫起来，也没替谁记下身份。
    still = await only_grant(db_session)
    assert (still.status, still.open_id, still.platform_user_id) == ("asked", None, None)
    assert await queued(db_session, row) == [] and await _shown(db_session) == []
    assert (await fresh(db_session, WorkTask, row.id)).status == "waiting"

    own = await press(db_session, bot, still, "approve")
    assert await click(db_session, db_engine, own) == "work_feishu_grant_active"
    assert (await only_grant(db_session)).open_id == "ou_human"


@pytest.mark.parametrize(
    ("first", "second", "kept"),
    [("approve", "decline", "active"), ("decline", "approve", "declined")],
)
async def test_the_first_answer_stands_when_the_card_is_clicked_again(
    app, db_session, db_engine, first, second, kept
) -> None:
    bot, _, row, grant_row = await _asked(db_session, app)
    await click(db_session, db_engine, await press(db_session, bot, grant_row, first))
    assert (await only_grant(db_session)).status == kept
    shown = await _shown(db_session)
    again = await press(db_session, bot, grant_row, second)
    assert await click(db_session, db_engine, again) == "expired"
    assert (await only_grant(db_session)).status == kept
    assert len(await queued(db_session, row)) == 1 and await _shown(db_session) == shown


@pytest.mark.parametrize("again", ["approve", "decline"])
async def test_an_old_card_does_not_interrupt_the_authorization_under_way(
    app, db_session, db_engine, monkeypatch: pytest.MonkeyPatch, again
) -> None:
    """点了同意、正在飞书里授权：再点旧卡不能把等着的授权改掉。"""
    bot, _, row, grant_row = await _asked(db_session, app, connect=False)

    async def scopes(*_: Any, **__: Any) -> list[str]:
        return [*DOCS, "offline_access"]

    monkeypatch.setattr(personal_service.permissions, "app_user_scopes", scopes)
    first = await press(db_session, bot, grant_row, "approve")
    with respx.mock as mock:
        device(mock)
        assert await click(db_session, db_engine, first) == "work_feishu_grant_authorizing"
    shown = await _shown(db_session)
    pressed = await press(db_session, bot, grant_row, again)
    with respx.mock:
        assert await click(db_session, db_engine, pressed) == "expired"
    still = await only_grant(db_session)
    assert (still.status, still.click_task_id) == ("authorizing", first.id)
    assert await queued(db_session, row) == [] and await _shown(db_session) == shown


@pytest.mark.parametrize("verb", ["approve", "decline"])
async def test_a_click_after_the_card_lapsed_grants_nothing(
    app, db_session, db_engine, verb
) -> None:
    """定时清理还没轮到这一条，人先点了。"""
    bot, _, row, grant_row = await _asked(db_session, app)
    grant_row.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    late = await press(db_session, bot, grant_row, verb)
    assert await click(db_session, db_engine, late) == "work_feishu_grant_expired"
    assert (await only_grant(db_session)).status == "expired"
    assert await _shown(db_session) == ["这张卡片已过期，没有授权。"]
    (resumed,) = await queued(db_session, row)
    note = resumed.payload["work_note"]
    assert "卡片已过期" in note and "request_feishu_access" in note


@pytest.mark.parametrize("why", ["no_document_scope", "no_app_secret"])
async def test_an_app_that_cannot_ask_for_the_grant_is_explained_and_handed_back(
    app, db_session, db_engine, monkeypatch: pytest.MonkeyPatch, why
) -> None:
    bot, _, row, grant_row = await _asked(db_session, app, connect=False)
    if why == "no_document_scope":

        async def scopes(*_: Any, **__: Any) -> list[str]:
            # 应用只开了发消息的用户权限，一项云文档的都没有。
            return ["im:message.send_as_user"]

        monkeypatch.setattr(personal_service.permissions, "app_user_scopes", scopes)
    else:
        bot.credentials_enc = app.state.cipher.encrypt(
            json.dumps({"app_id": "cli_test"}), CREDENTIALS_AAD
        )
        await db_session.commit()
    pressed = await press(db_session, bot, grant_row, "approve")
    with respx.mock:
        assert await click(db_session, db_engine, pressed) == "work_feishu_grant_app_missing"
    ended = await only_grant(db_session)
    assert (ended.status, ended.reason) == ("failed", "机器人的飞书应用权限不够")
    (shown,) = await _shown(db_session)
    assert f"{bot.name}的飞书应用权限不够" in shown and "管理员" in shown
    # 员工当场接着做：去找管理员，不是干等到卡片过期。
    (resumed,) = await queued(db_session, row)
    note = resumed.payload["work_note"]
    assert "report_stuck" in note and "用户权限" in note
    # 没有给他发打不开的授权链接。
    assert not await db_session.scalar(
        select(OutboxItem.id).where(OutboxItem.dedupe_key.like("work-feishu-grant:%:auth"))
    )


async def test_a_feishu_outage_is_not_reported_as_a_missing_permission(
    app, db_session, db_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """飞书一时没应答：不能告诉员工「应用缺权限」，这张卡还等着，他可以再点一次。"""
    bot, _, row, grant_row = await _asked(db_session, app, connect=False)

    async def down(*_: Any, **__: Any) -> list[str]:
        raise personal_service.PersonalError("upstream_unavailable")

    monkeypatch.setattr(personal_service.permissions, "app_user_scopes", down)
    pressed = await press(db_session, bot, grant_row, "approve")
    # 点击任务怎么收场（报错或提示稍后再试）不在这里定。
    with suppress(personal_service.PersonalError):
        await CardActionHandler().run(build_ctx(db_engine, pressed))
    assert (await only_grant(db_session)).status == "asked"
    assert await queued(db_session, row) == []
    assert not any("权限不够" in text for text in await _shown(db_session))
