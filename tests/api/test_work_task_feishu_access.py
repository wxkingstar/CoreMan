"""任务里以本人身份操作飞书文档：点一次同意，整件事里都能用。"""

import uuid
from datetime import timedelta

import httpx
import respx
from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.chat import sessions
from coreman.core.db.models import (
    FeishuGroupAction,
    FeishuPersonalGrant,
    InboundEvent,
    OutboxItem,
    Task,
    User,
    UserIdentity,
    WorkTask,
    WorkTaskFeishuGrant,
)
from coreman.core.feishu_open import webpage
from coreman.core.feishu_personal import service as personal_service
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools, execute, flow
from coreman.core.work_tasks import feishu_access as fa
from coreman.core.work_tasks import service as task_service
from coreman.runtime.worker.card_actions import CardActionHandler
from coreman.runtime.worker.chat import work
from tests.api.test_feishu_group_docs import OPEN
from tests.api.test_feishu_inflow import device
from tests.api.test_feishu_personal import grant, rpc, setup, value
from tests.integration.worker_helpers import build_ctx

URL = "/api/runtime/work-feishu/mcp"
DOCS = [
    "docx:document",
    "sheets:spreadsheet",
    "drive:drive",
]
SHEET = "ShtToken1234"
PURPOSE = "新建 11 月待改归属表，请你填写后交回"


async def scene(db_session, app):
    """员工在做一件以 Reader 的身份交出去的事：没有群，卡按 user_id 私信给他。"""
    bot, user, _ = await setup(db_session, app)
    row = await task_service.create(
        db_session, user, title="出一张填写表", assignee=task_service.Assignee("bot", bot.id)
    )
    row.start_mode = "auto"
    await execute.start(db_session, row, bot=bot, trigger="chat", triggered_by={"name": "Reader"})
    await db_session.commit()
    turn = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{row.code}").order_by(Task.id.desc())
    )
    turn.status = "running"
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    return bot, user, row, turn


async def connected(db_session, app, bot, user):
    row = await grant(db_session, app, bot, user)
    row.authorization_level, row.requested_scopes, row.scopes = "all_except_send", DOCS, DOCS
    await db_session.commit()
    return row


async def ask(db_session, app, row, bot, turn):
    out = await agent_tools.invoke(
        db_session,
        row,
        bot,
        "request_feishu_access",
        {"purpose": PURPOSE},
        chat_task_id=turn.id,
        base_url="http://localhost",
        cipher=app.state.cipher,
    )
    await db_session.commit()
    return out


async def fresh(db_session, model, key):
    return await db_session.get(model, key, populate_existing=True)


async def only_grant(db_session):
    return (
        await db_session.scalars(
            select(WorkTaskFeishuGrant).execution_options(populate_existing=True)
        )
    ).one()


async def press(db_session, bot, grant_row, verb, *, user_id="human", open_id="ou_human"):
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-feishu-grant:{grant_row.id}")
    )
    card.status = "sent"
    card.payload = {**card.payload, "_feishu_message_id": "om_card"}
    action = {
        "task_id": f"{fa.CARD_PREFIX}{grant_row.id}",
        "event_key": fa.CARD_EVENT,
        "level": f"{verb}:{grant_row.id}",
    }
    # 私信发的卡：点击来自他和员工的私聊。
    chat_id = grant_row.chat_id or "oc_private"
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=str(uuid.uuid4()),
        kind="card_action",
        chat_type="single",
        chat_id=chat_id,
        sender_platform_user_id=user_id,
        sender_open_id=open_id,
        reply_context={"chat_id": chat_id, "message_id": "om_card"},
        payload={
            "raw": {
                "header": {
                    "event_type": "card.action.trigger",
                    "app_id": "cli_test",
                    "tenant_key": "tenant-test",
                },
                "event": {
                    "operator": {"user_id": user_id, "open_id": open_id},
                    "context": {"open_chat_id": chat_id, "open_message_id": "om_card"},
                    "action": {"value": action},
                },
            }
        },
    )
    db_session.add(event)
    await db_session.flush()
    task = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="card_action",
            lane="fast",
            payload={"card_action": action, "platform_user_id": user_id},
            session_key=chat_id,
            inbound_event_id=event.id,
            dedupe_key=f"click:{event.id}",
        ),
    )
    task.status = "running"
    await db_session.commit()
    return task


async def click(db_session, db_engine, pressed):
    await CardActionHandler().run(build_ctx(db_engine, pressed))
    return (await fresh(db_session, Task, pressed.id)).result["card"]


async def queued(db_session, row):
    return list(
        await db_session.scalars(
            select(Task)
            .where(Task.session_key == f"work:{row.code}", Task.status == "queued")
            .execution_options(populate_existing=True)
        )
    )


async def headers(app, turn, grant_row):
    async with app.state.session_factory() as session:
        info = await sessions.get_or_create(
            session,
            bot_id=turn.bot_id,
            session_key=turn.session_key,
            backend="claude",
            ttl_hours=72,
            speaker_user_id=None,
        )
        await session.commit()
    token = fa.issue_capability(
        app.state.cipher,
        task_id=turn.id,
        grant_id=grant_row.id,
        session_id=info.relay_session_id,
        ttl_seconds=600,
    )
    return {"Authorization": "Bearer " + token}


async def granted(db_session, app, db_engine):
    """他已连接飞书、在卡上点了同意：这件事有一条有效授权，员工又排上了一轮。"""
    bot, user, row, turn = await scene(db_session, app)
    await connected(db_session, app, bot, user)
    await ask(db_session, app, row, bot, turn)
    grant_row = await only_grant(db_session)
    pressed = await press(db_session, bot, grant_row, "approve")
    assert await click(db_session, db_engine, pressed) == "work_feishu_grant_active"
    (next_turn,) = await queued(db_session, row)
    next_turn.status = "running"
    await db_session.commit()
    return bot, user, row, next_turn, await only_grant(db_session)


async def call(client, app, turn, grant_row, name, arguments=None):
    return value(
        await client.post(
            URL, headers=await headers(app, turn, grant_row), json=rpc(name, arguments or {})
        )
    )


# ---- 请求 ----------------------------------------------------------------------------------


async def test_asking_sends_one_card_and_parks_the_task_without_waking_the_parent(app, db_session):
    bot, user, row, turn = await scene(db_session, app)
    out = await ask(db_session, app, row, bot, turn)
    assert out["ok"] and "结束这一轮" in out["next"]

    grant_row = await only_grant(db_session)
    assert (grant_row.status, grant_row.user_id, grant_row.chat_id) == ("asked", user.id, "")
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-feishu-grant:{grant_row.id}")
    )
    assert card.target == {"user_id": "human"} and card.bot_id == bot.id
    assert PURPOSE in str(card.payload["card"]) and "同意" in str(card.payload["card"])

    row = await fresh(db_session, WorkTask, row.id)
    assert row.status == "waiting" and row.waiting_on["kind"] == fa.WAITING_KIND
    # 不算有结果：派它的上级不会被叫醒去取消它。
    assert not flow.settled(row)

    # 再请求一次：接着等同一张卡，不重复发。
    await ask(db_session, app, row, bot, turn)
    assert len(list(await db_session.scalars(select(WorkTaskFeishuGrant)))) == 1
    cards = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("work-feishu-grant:%"))
    )
    assert len(list(cards)) == 1


async def test_purpose_is_required_and_bounded(app, db_session):
    bot, _, row, turn = await scene(db_session, app)
    for purpose in ("", "很" * (fa.PURPOSE_MAX + 1)):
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
        assert out["error"] == "invalid_arguments" and out["stop"] is False


async def test_the_turn_ending_keeps_the_task_waiting_for_the_card(app, db_session):
    bot, _, row, turn = await scene(db_session, app)
    await ask(db_session, app, row, bot, turn)
    await work.settle_turn(
        db_session,
        code=row.code,
        bot_id=bot.id,
        chat_task_id=turn.id,
        body="请 Reader 点卡片同意。",
        log_status="success",
        error_message=None,
        base_url="",
    )
    await db_session.commit()
    row = await fresh(db_session, WorkTask, row.id)
    assert row.status == "waiting" and row.waiting_on["kind"] == fa.WAITING_KIND


# ---- 点卡 ----------------------------------------------------------------------------------


async def test_approving_with_a_connected_account_resumes_the_employee(app, db_session, db_engine):
    bot, user, row, next_turn, grant_row = await granted(db_session, app, db_engine)
    assert grant_row.status == "active"
    assert (grant_row.open_id, grant_row.platform_user_id, grant_row.tenant_key) == (
        "ou_human",
        "human",
        "tenant-test",
    )
    assert next_turn.payload["work_trigger"] == "feishu"
    assert "已同意" in next_turn.payload["work_note"]


async def test_someone_else_clicking_changes_nothing(app, db_session, db_engine):
    bot, _, row, turn = await scene(db_session, app)
    other = User(login_name="other", display_name="Other", source="sync")
    db_session.add(other)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=other.id, platform="feishu", platform_user_id="intruder"))
    await ask(db_session, app, row, bot, turn)
    grant_row = await only_grant(db_session)
    pressed = await press(
        db_session, bot, grant_row, "approve", user_id="intruder", open_id="ou_intruder"
    )
    assert await click(db_session, db_engine, pressed) == "ignored"
    assert (await only_grant(db_session)).status == "asked"
    assert await queued(db_session, row) == []


async def test_declining_tells_the_employee_not_to_ask_again(app, db_session, db_engine):
    bot, _, row, turn = await scene(db_session, app)
    await ask(db_session, app, row, bot, turn)
    grant_row = await only_grant(db_session)
    pressed = await press(db_session, bot, grant_row, "decline")
    assert await click(db_session, db_engine, pressed) == "work_feishu_grant_declined"
    assert (await only_grant(db_session)).status == "declined"
    (resumed,) = await queued(db_session, row)
    assert "不要再请求" in resumed.payload["work_note"]


async def test_first_use_sends_the_authorization_link_privately_then_resumes(
    app, db_session, db_engine, monkeypatch
):
    bot, user, row, turn = await scene(db_session, app)
    await ask(db_session, app, row, bot, turn)
    grant_row = await only_grant(db_session)

    async def scopes(*a, **k):
        return DOCS + ["offline_access"]

    monkeypatch.setattr(personal_service.permissions, "app_user_scopes", scopes)
    with respx.mock as mock:
        device(mock)
        pressed = await press(db_session, bot, grant_row, "approve")
        assert await click(db_session, db_engine, pressed) == "work_feishu_grant_authorizing"
    grant_row = await only_grant(db_session)
    assert grant_row.status == "authorizing" and grant_row.click_task_id == pressed.id
    dm = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-feishu-grant:{grant_row.id}:auth")
    )
    # 授权链接只私信给他本人，不发到卡片所在的会话。
    assert dm.target == {"user_id": "human"}
    assert webpage("https://accounts.feishu.cn/verify") in str(dm.payload["card"])
    assert await queued(db_session, row) == []

    issued = {
        "access_token": "user-secret",
        "refresh_token": "refresh",
        "expires_in": 7200,
        "scope": " ".join(DOCS),
    }
    ident = {"user_id": "human", "open_id": "ou_human", "tenant_key": "tenant-test"}
    with respx.mock as mock:
        mock.post("https://open.feishu.cn/open-apis/authen/v2/oauth/token").mock(
            return_value=httpx.Response(200, json=issued)
        )
        mock.get("https://open.feishu.cn/open-apis/authen/v1/user_info").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": ident})
        )
        assert await fa.tick(db_session, app.state.cipher, utcnow()) == 1
    await db_session.commit()
    assert (await only_grant(db_session)).status == "active"
    (resumed,) = await queued(db_session, row)
    assert resumed.payload["work_trigger"] == "feishu"


async def test_an_unanswered_card_expires_and_hands_back(app, db_session):
    bot, _, row, turn = await scene(db_session, app)
    await ask(db_session, app, row, bot, turn)
    assert await fa.tick(db_session, app.state.cipher, utcnow()) == 0
    later = utcnow() + fa.ASK_TTL + timedelta(minutes=1)
    assert await fa.tick(db_session, app.state.cipher, later) == 1
    await db_session.commit()
    assert (await only_grant(db_session)).status == "expired"
    (resumed,) = await queued(db_session, row)
    assert "24 小时" in resumed.payload["work_note"]


# ---- 以他的身份操作 ------------------------------------------------------------------------


def create_sheet(mock):
    return mock.post(f"{OPEN}/sheets/v3/spreadsheets").mock(
        return_value=httpx.Response(
            200, json={"code": 0, "data": {"spreadsheet": {"spreadsheet_token": SHEET}}}
        )
    )


def write_sheet(mock, token=SHEET):
    return mock.put(f"{OPEN}/sheets/v2/spreadsheets/{token}/values").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"updatedCells": 2}})
    )


WRITE = {"spreadsheet_token": SHEET, "range": "Sheet1!A1:B1", "values": [["Item ID", "要改成谁"]]}


async def test_created_sheets_are_written_as_the_person_and_others_are_refused(
    client, app, db_session, db_engine
):
    bot, user, row, turn, grant_row = await granted(db_session, app, db_engine)
    with respx.mock as mock:
        created = create_sheet(mock)
        out = await call(client, app, turn, grant_row, "feishu_create_sheet", {"title": "填写表"})
        assert "error" not in out
        assert created.calls[0].request.headers["authorization"] == "Bearer user-secret"
        wrote = write_sheet(mock)
        out = await call(client, app, turn, grant_row, "feishu_sheet_write", WRITE)
        assert "error" not in out and wrote.call_count == 1
        # 同一轮同参数只写一次。
        out = await call(client, app, turn, grant_row, "feishu_sheet_write", WRITE)
        assert out["status"] == "already_done" and wrote.call_count == 1
        # 结果未知的也不重写：先核对。
        unsure = {**WRITE, "range": "Sheet1!A2:B2"}
        wrote.mock(side_effect=httpx.ReadTimeout(""))
        for _ in range(2):
            out = await call(client, app, turn, grant_row, "feishu_sheet_write", unsure)
            assert out["error"] == "outcome_unknown" and wrote.call_count == 2
        assert "没有再写" in out["hint"]
        foreign = write_sheet(mock, "OtherSheet99")
        out = await call(
            client,
            app,
            turn,
            grant_row,
            "feishu_sheet_write",
            {**WRITE, "spreadsheet_token": "OtherSheet99"},
        )
        assert out["error"] == "not_own_document" and foreign.call_count == 0
    actions = list(await db_session.scalars(select(FeishuGroupAction)))
    assert {(a.tool, a.target, a.status) for a in actions} == {
        ("feishu_create_sheet", SHEET, "succeeded"),
        ("feishu_sheet_write", SHEET, "succeeded"),
        ("feishu_sheet_write", SHEET, "unknown"),
    }
    assert all(a.chat_id == fa.marker(grant_row) and a.user_id == user.id for a in actions)


async def test_folders_sharing_and_other_tools_are_refused(client, app, db_session, db_engine):
    _, _, _, turn, grant_row = await granted(db_session, app, db_engine)
    with respx.mock:
        out = await call(
            client,
            app,
            turn,
            grant_row,
            "feishu_create_sheet",
            {"title": "填写表", "folder_token": "fldShared123"},
        )
        assert out["error"] == "folder_not_allowed"
        out = await call(
            client,
            app,
            turn,
            grant_row,
            "feishu_share_document",
            {"token": SHEET, "type": "sheet", "member_id": "ou_x", "perm": "edit"},
        )
        assert out["error"] == "not_allowed"
    listed = await client.post(URL, headers=await headers(app, turn, grant_row), json=rpc_list())
    names = {item["name"] for item in listed.json()["result"]["tools"]}
    assert names == set(fa.ALLOWED)


def rpc_list():
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


async def test_a_finished_task_or_another_persons_turn_cannot_use_the_grant(
    client, app, db_session, db_engine
):
    _, _, row, turn, grant_row = await granted(db_session, app, db_engine)
    other = User(login_name="other2", display_name="Other", source="sync")
    db_session.add(other)
    await db_session.flush()
    turn.user_id = other.id
    await db_session.commit()
    response = await client.post(URL, headers=await headers(app, turn, grant_row), json=rpc_list())
    assert response.status_code == 403
    turn.user_id = grant_row.user_id
    row = await fresh(db_session, WorkTask, row.id)
    row.status = "done"
    await db_session.commit()
    response = await client.post(URL, headers=await headers(app, turn, grant_row), json=rpc_list())
    assert response.status_code == 403


async def test_a_lost_authorization_asks_again_instead_of_pretending(
    client, app, db_session, db_engine
):
    bot, user, row, turn, grant_row = await granted(db_session, app, db_engine)
    personal = await fresh(db_session, FeishuPersonalGrant, (bot.id, user.id))
    personal.status, personal.token_enc = "expired", None
    await db_session.commit()
    with respx.mock:
        out = await call(client, app, turn, grant_row, "feishu_create_sheet", {"title": "x"})
    assert out["error"] == "authorization_lost"
    # 员工再请求：作废这次同意，重新发卡。
    row = await fresh(db_session, WorkTask, row.id)
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    out = await ask(db_session, app, row, bot, turn)
    assert out["ok"]
    statuses = sorted(await db_session.scalars(select(WorkTaskFeishuGrant.status)))
    assert statuses == ["asked", "failed"]


# ---- 挂工具 --------------------------------------------------------------------------------


DOCS_NODE = {"claude": {"feishu_group_docs_v1": True, "feishu_work_docs_v1": True}}
# 旧节点只在群聊里挂 coreman_feishu_docs：群外的任务回合会被驱动丢掉，不该签发。
GROUP_ONLY_NODE = {"claude": {"feishu_group_docs_v1": True}}


async def test_the_turn_mounts_the_tools_only_with_an_active_grant(app, db_session, db_engine):
    from coreman.runtime.worker.chat import work_feishu
    from tests.api.test_feishu_personal_worker import intake_for

    bot, user, row, turn = await scene(db_session, app)
    await connected(db_session, app, bot, user)
    ctx = build_ctx(db_engine, turn)
    intake = await intake_for(db_session, bot, turn, "出表", DOCS_NODE)
    prompt, env = await work_feishu.configure(db_session, ctx, intake, uuid.uuid4(), "", {})
    assert env == {} and prompt == ""

    await ask(db_session, app, row, bot, turn)
    grant_row = await only_grant(db_session)
    await click(db_session, db_engine, await press(db_session, bot, grant_row, "approve"))
    (next_turn,) = await queued(db_session, row)
    next_turn.status = "running"
    await db_session.commit()
    ctx = build_ctx(db_engine, next_turn)
    intake = await intake_for(db_session, bot, next_turn, "出表", DOCS_NODE)
    prompt, env = await work_feishu.configure(db_session, ctx, intake, uuid.uuid4(), "", {})
    assert env[fa.ENV_PREFIX + "URL"].endswith("/api/runtime/work-feishu/mcp")
    # 群外的任务回合是 single：驱动靠这个标记才挂。
    assert env[fa.SCOPE_ENV] == "work"
    assert fa.read_capability(app.state.cipher, env[fa.ENV_PREFIX + "TOKEN"]).grant_id == (
        grant_row.id
    )
    assert "Reader" in prompt and "coreman_feishu_docs" in prompt

    old = await intake_for(db_session, bot, next_turn, "出表", GROUP_ONLY_NODE)
    prompt, env = await work_feishu.configure(db_session, ctx, old, uuid.uuid4(), "", {})
    assert env == {} and prompt == ""


async def test_the_card_goes_to_the_group_only_when_the_employee_is_in_it(
    app, db_session, db_engine, monkeypatch
):
    from coreman.core.chat import collaboration_setup
    from coreman.core.work_tasks import patrol

    bot, user, row, turn = await scene(db_session, app)
    row.platform, row.chat_id, row.dispatcher_bot_id = "feishu", "oc_task_group", bot.id
    await db_session.commit()
    seen = []

    async def not_in_group(bot_row, chat_id, cipher, *, cached=False):
        seen.append(chat_id)
        return False

    monkeypatch.setattr(collaboration_setup, "in_chat", not_in_group)
    await ask(db_session, app, row, bot, turn)
    grant_row = await only_grant(db_session)
    assert seen == ["oc_task_group"] and grant_row.chat_id == ""
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-feishu-grant:{grant_row.id}")
    )
    assert card.target == {"user_id": "human"}
    # 等本人点卡：算在人手里，巡检不叫调度员。
    assert await patrol._with_human(db_session, await fresh(db_session, WorkTask, row.id))

    # 他在私聊里点同意：记下这个会话。
    await connected(db_session, app, bot, user)
    assert await click(
        db_session, db_engine, await press(db_session, bot, grant_row, "approve")
    ) == ("work_feishu_grant_active")
    assert (await only_grant(db_session)).chat_id == "oc_private"


async def test_the_card_goes_to_the_task_group_when_the_employee_is_in_it(
    app, db_session, monkeypatch
):
    from coreman.core.chat import collaboration_setup

    bot, user, row, turn = await scene(db_session, app)
    row.platform, row.chat_id, row.dispatcher_bot_id = "feishu", "oc_task_group", bot.id
    await db_session.commit()

    async def in_group(bot_row, chat_id, cipher, *, cached=False):
        return True

    monkeypatch.setattr(collaboration_setup, "in_chat", in_group)
    await ask(db_session, app, row, bot, turn)
    grant_row = await only_grant(db_session)
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-feishu-grant:{grant_row.id}")
    )
    assert grant_row.chat_id == "oc_task_group" and card.target == {"chat_id": "oc_task_group"}


async def test_an_app_that_cannot_look_up_its_own_scopes_is_explained(app, db_session, db_engine):
    bot, _, row, turn = await scene(db_session, app)
    await ask(db_session, app, row, bot, turn)
    pressed = await press(db_session, bot, await only_grant(db_session), "approve")
    with respx.mock as mock:
        mock.post(f"{OPEN}/auth/v3/tenant_access_token/internal").mock(
            return_value=httpx.Response(200, json={"code": 0, "tenant_access_token": "t"})
        )
        mock.get(f"{OPEN}/application/v6/applications/cli_test").mock(
            return_value=httpx.Response(200, json={"code": 99991672, "msg": "no permission"})
        )
        assert await click(db_session, db_engine, pressed) == "work_feishu_grant_app_missing"
    assert (await only_grant(db_session)).status == "failed"
    # 员工被叫醒，说明里写的是真正缺的那一项。
    (resumed,) = await queued(db_session, row)
    assert "application:application:self_manage" in str(resumed.payload)
