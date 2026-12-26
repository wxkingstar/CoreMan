"""以本人身份操作飞书文档的边界：谁能被请求、同意什么时候失效、没完成授权时怎么交回。"""

import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import delete, func, select

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.chat import collaboration_setup
from coreman.core.db.models import (
    BotAllowedUser,
    FeishuPersonalGrant,
    InboundEvent,
    OutboxItem,
    User,
    UserIdentity,
    WorkTask,
    WorkTaskFeishuGrant,
)
from coreman.core.feishu_personal import service as personal_service
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools
from coreman.core.work_tasks import feishu_access as fa
from tests.api.test_feishu_inflow import device
from tests.api.test_work_task_feishu_access import (
    DOCS,
    ask,
    call,
    click,
    connected,
    create_sheet,
    fresh,
    granted,
    only_grant,
    press,
    queued,
    scene,
)
from tests.integration.test_work_task_group_create import _employee

TOKEN_URL = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
USER_INFO_URL = "https://open.feishu.cn/open-apis/authen/v1/user_info"


async def _colleague(db_session, name: str) -> User:
    user = User(login_name=name, display_name=name, source="sync")
    db_session.add(user)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=name))
    return user


async def _cards_sent(db_session) -> int:
    return await db_session.scalar(
        select(func.count())
        .select_from(OutboxItem)
        .where(OutboxItem.dedupe_key.like("work-feishu-grant:%"))
    )


# ---- 同意之后失去资格 ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "lost",
    [
        "off_the_user_list",
        "connecting_again",
        "other_open_id",
        "other_user_id",
        "other_tenant",
        "narrower_scopes",
        "bot_app_changed",
        "bot_app_broken",
    ],
)
async def test_an_approval_stops_working_once_the_person_or_the_app_no_longer_matches(
    client, app, db_session, db_engine, lost
):
    """同一轮里先能建，情况变了之后就不能再以他的身份建，请求也不发给飞书。"""
    bot, user, _, turn, grant_row = await granted(db_session, app, db_engine)
    other = await _colleague(db_session, "other")
    db_session.add_all([BotAllowedUser(bot_id=bot.id, user_id=u.id) for u in (user, other)])
    # 他在别的机器人的名单上，不等于还能用这一个。
    elsewhere = await _employee(db_session, bot, app.state.cipher, "elsewhere")
    db_session.add(BotAllowedUser(bot_id=elsewhere.id, user_id=user.id))
    await db_session.commit()
    with respx.mock as mock:
        created = create_sheet(mock)
        out = await call(client, app, turn, grant_row, "feishu_create_sheet", {"title": "一"})
        assert "error" not in out and created.call_count == 1

        personal = await fresh(db_session, FeishuPersonalGrant, (bot.id, user.id))
        if lost == "off_the_user_list":
            await db_session.execute(
                delete(BotAllowedUser).where(
                    BotAllowedUser.bot_id == bot.id, BotAllowedUser.user_id == user.id
                )
            )
        elif lost == "connecting_again":
            personal.status = "pending"
        elif lost == "other_open_id":
            personal.open_id = "ou_someone_else"
        elif lost == "other_user_id":
            personal.platform_user_id = "someone_else"
        elif lost == "other_tenant":
            personal.tenant_key = "tenant-other"
        elif lost == "narrower_scopes":
            personal.scopes = ["docx:document"]
        else:
            app_id = "cli_other" if lost == "bot_app_changed" else ""
            bot.credentials_enc = app.state.cipher.encrypt(
                json.dumps({"app_id": app_id, "app_secret": "app-secret"}), CREDENTIALS_AAD
            )
        await db_session.commit()

        out = await call(client, app, turn, grant_row, "feishu_create_sheet", {"title": "二"})
        assert out["error"] == "authorization_lost" and "request_feishu_access" in out["hint"]
        assert created.call_count == 1


# ---- 发给本人的卡 --------------------------------------------------------------------------


async def test_the_group_card_mentions_the_person_and_shows_the_purpose_as_plain_text(
    app, db_session, monkeypatch
):
    bot, _, row, turn = await scene(db_session, app)
    row.platform, row.chat_id, row.dispatcher_bot_id = "feishu", "oc_task_group", bot.id
    # 他在这个群里说过话：@ 用的 open_id 从这里来。
    db_session.add(
        InboundEvent(
            bot_id=bot.id,
            platform="feishu",
            platform_msg_id="om_group",
            kind="message",
            chat_type="group",
            chat_id="oc_task_group",
            sender_platform_user_id="human",
            sender_open_id="ou_human",
            payload={},
            reply_context={"chat_id": "oc_task_group", "message_id": "om_group"},
        )
    )
    await db_session.commit()

    async def in_group(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(collaboration_setup, "in_chat", in_group)
    purpose = "建表 <at id=all></at> [看这里](https://example.com)"
    out = await agent_tools.invoke(
        db_session,
        row,
        bot,
        "request_feishu_access",
        {"purpose": purpose},
        chat_task_id=turn.id,
        base_url="",
        cipher=app.state.cipher,
    )
    assert out["ok"]
    await db_session.commit()
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("work-feishu-grant:%"))
    )
    assert card.target == {"chat_id": "oc_task_group"}
    elements = card.payload["card"]["body"]["elements"]
    rich = "\n".join(e["content"] for e in elements if e["tag"] == "markdown")
    assert "<at id=ou_human></at>" in rich
    # 员工写的字里的 @所有人、链接不能生效：只出现在纯文本里。
    plain = [e["text"] for e in elements if e["tag"] == "div"]
    assert plain == [{"tag": "plain_text", "content": purpose}]
    assert "id=all" not in rich and "example.com" not in rich


# ---- 点了同意，飞书授权没完成 --------------------------------------------------------------


async def _authorizing(db_session, app, db_engine, monkeypatch):
    """他点了同意、还没连过飞书：授权链接发出去了，等他完成。"""
    bot, _, row, turn = await scene(db_session, app)
    await ask(db_session, app, row, bot, turn)

    async def scopes(*_: Any, **__: Any) -> list[str]:
        return [*DOCS, "offline_access"]

    monkeypatch.setattr(personal_service.permissions, "app_user_scopes", scopes)
    with respx.mock as mock:
        device(mock)
        pressed = await press(db_session, bot, await only_grant(db_session), "approve")
        assert await click(db_session, db_engine, pressed) == "work_feishu_grant_authorizing"
    grant_row = await only_grant(db_session)
    assert grant_row.status == "authorizing"
    return bot, row, grant_row


async def _tick(db_session, app, after: timedelta = timedelta()) -> int:
    done = await fa.tick(db_session, app.state.cipher, utcnow() + after)
    await db_session.commit()
    return done


@pytest.mark.parametrize("how", ["not_in_time", "click_gone"])
async def test_an_unfinished_authorization_hands_the_task_back(
    app, db_session, db_engine, monkeypatch, how
):
    _, row, grant_row = await _authorizing(db_session, app, db_engine, monkeypatch)
    with respx.mock as mock:
        mock.post(TOKEN_URL).mock(
            return_value=httpx.Response(400, json={"error": "authorization_pending"})
        )
        # 还在时限内、他还没点完：接着等。
        assert await _tick(db_session, app, timedelta(minutes=28)) == 0
        assert (await only_grant(db_session)).status == "authorizing"
        assert await queued(db_session, row) == []
        if how == "click_gone":
            # 点击那条记录被清掉了，没法再查授权结果。
            grant_row = await only_grant(db_session)
            grant_row.click_task_id = None
            await db_session.commit()
            assert await _tick(db_session, app) == 1
        else:
            assert await _tick(db_session, app, timedelta(minutes=31)) == 1
    assert (await only_grant(db_session)).status == "expired"
    (resumed,) = await queued(db_session, row)
    note = resumed.payload["work_note"]
    assert "Reader同意了，但没在 30 分钟内完成飞书授权" in note
    # 只交回一次。
    assert await _tick(db_session, app, timedelta(minutes=32)) == 0


@pytest.mark.parametrize("how", ["denied", "someone_else", "app_broken"])
async def test_a_failed_authorization_hands_the_task_back(
    app, db_session, db_engine, monkeypatch, how
):
    bot, row, _ = await _authorizing(db_session, app, db_engine, monkeypatch)
    if how == "app_broken":
        bot.credentials_enc = app.state.cipher.encrypt("{}", CREDENTIALS_AAD)
        await db_session.commit()
    issued = {"access_token": "t", "refresh_token": "r", "expires_in": 7200, "scope": DOCS[0]}
    answer = {"error": "access_denied"} if how == "denied" else issued
    ident = {"user_id": "intruder", "open_id": "ou_intruder", "tenant_key": "tenant-test"}
    with respx.mock(assert_all_called=False) as mock:
        mock.post(TOKEN_URL).mock(return_value=httpx.Response(200, json=answer))
        mock.get(USER_INFO_URL).mock(
            return_value=httpx.Response(200, json={"code": 0, "data": ident})
        )
        assert await _tick(db_session, app) == 1
    assert (await only_grant(db_session)).status == "failed"
    (resumed,) = await queued(db_session, row)
    assert "Reader的飞书授权没有成功" in resumed.payload["work_note"]


# ---- 再请求、旧卡 --------------------------------------------------------------------------


async def test_asking_again_while_the_approval_works_sends_nothing(app, db_session, db_engine):
    bot, _, row, turn, grant_row = await granted(db_session, app, db_engine)
    row = await fresh(db_session, WorkTask, row.id)
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    before = await _cards_sent(db_session)
    out = await ask(db_session, app, row, bot, turn)
    assert out["status"] == "already_granted" and "直接用" in out["next"]
    assert await _cards_sent(db_session) == before
    assert (await only_grant(db_session)).id == grant_row.id
    assert (await only_grant(db_session)).status == "active"
    row = await fresh(db_session, WorkTask, row.id)
    assert row.status == "in_progress" and row.waiting_on is None


async def test_asking_again_while_he_is_reconnecting_sends_a_new_card(app, db_session, db_engine):
    """他正在重新连接飞书、还没连上：旧的同意用不了，不能说「直接用」，重新请他。"""
    bot, user, row, turn, old = await granted(db_session, app, db_engine)
    (await fresh(db_session, FeishuPersonalGrant, (bot.id, user.id))).status = "pending"
    await db_session.commit()
    before = await _cards_sent(db_session)
    assert (await ask(db_session, app, row, bot, turn))["ok"]
    assert await _cards_sent(db_session) == before + 1
    assert (await fresh(db_session, WorkTaskFeishuGrant, old.id)).status == "failed"
    row = await fresh(db_session, WorkTask, row.id)
    assert row.status == "waiting" and row.waiting_on["grant_id"] != str(old.id)


@pytest.mark.parametrize("waits_for", ["a_person", "another_grant"])
async def test_a_late_yes_does_not_break_what_the_task_waits_for_now(
    app, db_session, db_engine, waits_for
):
    """发卡之后它改去等别的：同意照样记下，在等的不打断。"""
    bot, user, row, turn = await scene(db_session, app)
    await connected(db_session, app, bot, user)
    await ask(db_session, app, row, bot, turn)
    first = await only_grant(db_session)
    other = await _colleague(db_session, "other")
    if waits_for == "a_person":
        row = await fresh(db_session, WorkTask, row.id)
        row.status = "waiting"
        row.waiting_on = {"kind": "human", "user_id": str(other.id), "human_text": "等同事补材料"}
        await db_session.commit()
    else:
        # 后来的一轮以另一个人的身份做，也请他同意：现在等的是他那一张。
        turn.user_id = other.id
        await db_session.commit()
        assert (await ask(db_session, app, row, bot, turn))["ok"]
    waiting = dict((await fresh(db_session, WorkTask, row.id)).waiting_on)
    assert waiting["user_id"] == str(other.id)

    pressed = await press(db_session, bot, first, "approve")
    assert await click(db_session, db_engine, pressed) == "work_feishu_grant_active"
    assert (await fresh(db_session, WorkTaskFeishuGrant, first.id)).status == "active"
    assert await queued(db_session, row) == []
    row = await fresh(db_session, WorkTask, row.id)
    assert row.status == "waiting" and row.waiting_on == waiting


# ---- 不能请求的情况 ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("why", "said"),
    [
        ("not_feishu", "只有飞书上的 AI 员工"),
        ("nobody", "不以任何人的身份做"),
        ("no_identity", "没有飞书身份"),
        ("disabled", "没有飞书身份"),
        ("done", "已经结束了"),
        ("cancelled", "已经结束了"),
    ],
    ids=["not_feishu", "nobody", "no_identity", "disabled", "done", "cancelled"],
)
async def test_asking_is_refused_when_nobody_could_answer_the_card(app, db_session, why, said):
    bot, user, row, turn = await scene(db_session, app)
    if why == "not_feishu":
        bot.platform = "wecom"
    elif why == "nobody":
        turn.user_id = None
    elif why == "no_identity":
        await db_session.execute(delete(UserIdentity).where(UserIdentity.user_id == user.id))
    elif why == "disabled":
        user.status = "disabled"
    else:
        # 顶层任务已经结束，这一件还在跑。
        root = WorkTask(title="整件事", status=why, source="web", code=f"T-{uuid.uuid4().hex[:6]}")
        db_session.add(root)
        await db_session.flush()
        row.root_id = row.parent_id = root.id
    await db_session.commit()
    out = await ask(db_session, app, row, bot, turn)
    assert out["error"] == "invalid_arguments" and out["stop"] is False
    assert said in out["message"]
    assert await _cards_sent(db_session) == 0
    assert await db_session.scalar(select(WorkTaskFeishuGrant.id)) is None
    row = await fresh(db_session, WorkTask, row.id)
    assert row.status == "in_progress" and row.waiting_on is None
