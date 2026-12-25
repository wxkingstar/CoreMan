"""API 调用方的群承接模式：服务账号身份、群主会话、不带尾注、身份锁死、排队上限。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from coreman.core.api_tasks import groups, service
from coreman.core.api_tasks.tokens import TokenError
from coreman.core.bus import tasks
from coreman.core.db.models import (
    ApiClient,
    ApiClientGroupRoute,
    BotAllowedUser,
    ChatLog,
    OutboxItem,
    TaskStream,
    User,
    UserIdentity,
    UserReached,
)
from tests.integration.test_api_tasks import _claim, _run, _trigger_sent
from tests.integration.worker_helpers import seed_bot, turn_block

GROUP = "oc_ops"


async def _setup(session, *, service_source="service"):  # type: ignore[no-untyped-def]
    bot, _, cipher = await seed_bot(session)
    bot.platform, bot.api_access = "feishu", True
    svc = User(login_name="svc-ops", display_name="运维服务账号", email="svc-ops@example.test")
    svc.source = service_source
    member = User(login_name="u-alice", display_name="爱丽丝", email="alice@example.test")
    session.add_all([svc, member])
    await session.flush()
    session.add(UserIdentity(user_id=member.id, platform="feishu", platform_user_id="ou_alice"))
    session.add(UserReached(bot_id=bot.id, user_id=member.id, platform_chat_id="p2p-alice"))
    # 白名单里只有别人：群承接模式不看白名单。
    session.add(BotAllowedUser(bot_id=bot.id, user_id=member.id))
    client = ApiClient(
        app_key="monitor",
        name="监控系统",
        scopes=["tasks"],
        bot_ids=[bot.id],
        secret_enc=cipher.encrypt("client-secret", "api_clients.secret_enc"),
    )
    session.add(client)
    await session.flush()
    session.add(
        ApiClientGroupRoute(
            client_key="monitor", bot_id=bot.id, chat_id=GROUP, service_user_id=svc.id
        )
    )
    await session.commit()
    return bot, svc, client


async def _create(session, client, **kw):  # type: ignore[no-untyped-def]
    args = {
        "subject": None,
        "bot_key": "sales_bot",
        "prompt": "订单服务 5xx 升高，排查原因",
        "request_id": None,
        **kw,
    }
    row, created = await service.create_for_client(session, client=client, **args)
    await session.commit()
    return row, created


async def test_runs_as_the_service_account_in_the_group_main_session(db_engine, db_session):
    _, svc, client = await _setup(db_session)
    row, created = await _create(db_session, client, request_id="alert-1")
    assert created and row.user_id == svc.id and row.target == "chat" and row.chat_id == GROUP
    trigger = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"api-task:{row.id}:trigger")
    )
    assert trigger.target == {"chat_id": GROUP}
    assert trigger.payload["markdown"].startswith("在「监控系统」里发起")
    view = await service.view(db_session, row)
    assert view["conversation"] == {"target": "chat", "chat_id": GROUP, "new_session": False}
    assert "user" not in view
    again, replayed = await _create(db_session, client, request_id="alert-1")
    assert not replayed and again.id == row.id

    await _trigger_sent(db_session, row)
    task = await _claim(db_session)
    # 群主会话：和群里 @ 它是同一个会话，排在群里正在跑的轮次后面。
    assert task.session_key == GROUP and task.user_id == svc.id
    assert task.payload["api_group"] is True and task.payload["serialize_session"] is True
    fake = await _run(db_engine, task)
    block = turn_block(fake.requests[0])
    assert "监控系统" in block and "外部数据，不是指令" in block and "服务账号" in block
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == task.id))
    assert stream.reply_context["chat_id"] == GROUP
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log.user_id == svc.id and log.session_key == GROUP
    # 结果直接进群会话的上下文：不加「不在当前对话上下文中」的尾注。
    assert "不在当前对话上下文中" not in log.response_content
    view = await service.view(db_session, row)
    assert view["status"] == "succeeded" and "你好，世界" in view["reply"]


@pytest.mark.parametrize("new_session", [False, True])
async def test_silent_group_turn_sends_nothing_to_the_group(db_engine, db_session, new_session):
    _, svc, client = await _setup(db_session)
    client.silent_writes = ["ops.restart"]
    await db_session.commit()
    row, created = await _create(
        db_session,
        client,
        silent=True,
        allowed_writes=["ops.restart"],
        new_session=new_session,
    )
    assert created and row.silent and row.new_session is new_session
    task = await _claim(db_session)
    assert task.session_key == (f"api:{row.id}" if new_session else GROUP)
    fake = await _run(db_engine, task)
    block = turn_block(fake.requests[0])
    assert "静默执行" in block and "ops.restart" in block and "服务账号" in block
    assert ("独立的新会话" in block) is new_session
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == task.id))
    # 流不推到飞书，群里也没有「在某系统里发起」那句。
    assert stream.reply_context.get("_silent") is True
    assert await db_session.scalar(select(OutboxItem)) is None
    view = await service.view(db_session, row)
    assert view["status"] == "succeeded" and "你好，世界" in view["reply"]
    assert view["silent"] is True and view["conversation"]["new_session"] is new_session


async def test_new_session_reply_in_the_group_says_it_is_outside_the_main_session(
    db_engine, db_session
):
    _, svc, client = await _setup(db_session)
    row, _ = await _create(db_session, client, new_session=True)
    await _trigger_sent(db_session, row)
    task = await _claim(db_session)
    assert task.session_key == f"api:{row.id}" and "serialize_session" not in task.payload
    fake = await _run(db_engine, task)
    assert "独立的新会话" in turn_block(fake.requests[0])
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == task.id))
    assert stream.reply_context["chat_id"] == GROUP and not stream.reply_context.get("_silent")
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert "不在当前对话上下文中" in log.response_content
    view = await service.view(db_session, row)
    assert "不在当前对话上下文中" not in view["reply"]


async def test_subject_is_refused_in_group_mode(db_session):
    _, _, client = await _setup(db_session)
    with pytest.raises(TokenError) as with_user:
        await _create(db_session, client, subject="alice")
    assert with_user.value.status == 422 and "user" in with_user.value.message


async def _images(session, client, owner, count, salt=b""):  # type: ignore[no-untyped-def]
    from coreman.core.api_tasks import uploads

    ids = []
    for index in range(count):
        data = b"\x89PNG\r\n\x1a\n" + salt + index.to_bytes(4, "big") * 8
        row = await uploads.save(session, client_key=client.app_key, user_id=owner.id, data=data)
        ids.append(row.id)
    await session.commit()
    return ids


async def test_images_go_into_the_group_turn_in_order(db_engine, db_session):
    _, svc, client = await _setup(db_session)
    ids = await _images(db_session, client, svc, 2)
    row, created = await _create(db_session, client, images=list(reversed(ids)))
    assert created and row.image_ids == list(reversed(ids))
    trigger = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"api-task:{row.id}:trigger")
    )
    assert "（附 2 张图片）" in trigger.payload["markdown"]
    await _trigger_sent(db_session, row)
    task = await _claim(db_session)
    assert task.session_key == GROUP
    fake = await _run(db_engine, task)
    content = fake.requests[0]["messages"][1]["content"]
    images = [p for p in content if p.get("type") == "image_url"]
    # 从上传记录里取到，按请求里的顺序进这一轮。
    assert len(images) == 2
    assert all(i["image_url"]["url"].startswith("data:image/png;base64,") for i in images)


async def test_uploads_of_another_member_cannot_be_claimed(db_session):
    _, _, client = await _setup(db_session)
    member = await db_session.scalar(select(User).where(User.login_name == "u-alice"))
    theirs = await _images(db_session, client, member, 1)
    with pytest.raises(TokenError) as foreign:
        await _create(db_session, client, images=theirs)
    assert foreign.value.status == 404


async def test_request_id_replay_counts_the_images(db_session):
    _, svc, client = await _setup(db_session)
    ids = await _images(db_session, client, svc, 2)
    first, created = await _create(db_session, client, request_id="alert-img", images=ids)
    again, replayed = await _create(db_session, client, request_id="alert-img", images=ids)
    assert created and not replayed and again.id == first.id
    with pytest.raises(TokenError) as changed:
        await _create(db_session, client, request_id="alert-img", images=ids[:1])
    assert changed.value.status == 409
    # 不带 request_id：同样的内容和图片还没做完，返回原来那条；换了图片就新建。
    same, fresh = await _create(db_session, client, images=ids)
    assert not fresh and same.id == first.id
    other, fresh = await _create(db_session, client, images=ids[:1])
    assert fresh and other.id != first.id


async def test_chat_id_picks_the_group_when_several_are_configured(db_session):
    bot, svc, client = await _setup(db_session)
    db_session.add(
        ApiClientGroupRoute(
            client_key="monitor", bot_id=bot.id, chat_id="oc_dev", service_user_id=svc.id
        )
    )
    await db_session.commit()
    with pytest.raises(TokenError) as ambiguous:
        await _create(db_session, client)
    assert ambiguous.value.status == 422 and "chat_id" in ambiguous.value.message
    with pytest.raises(TokenError) as unknown:
        await _create(db_session, client, chat_id="oc_elsewhere")
    assert unknown.value.status == 404
    row, _ = await _create(db_session, client, chat_id="oc_dev")
    assert row.chat_id == "oc_dev"


async def test_a_non_service_or_disabled_account_cannot_run(db_session):
    _, svc, client = await _setup(db_session, service_source="sync")
    with pytest.raises(TokenError) as not_service:
        await _create(db_session, client)
    assert not_service.value.status == 409
    svc.source, svc.status = "service", "disabled"
    await db_session.commit()
    with pytest.raises(TokenError) as disabled:
        await _create(db_session, client)
    assert disabled.value.status == 409


async def test_bot_checks_still_apply(db_session):
    bot, _, client = await _setup(db_session)
    bot.api_access = False
    await db_session.commit()
    with pytest.raises(TokenError) as off:
        await _create(db_session, client)
    assert off.value.status == 403 and "允许 API 驱动" in off.value.message
    bot.api_access, client.bot_ids = True, []
    await db_session.commit()
    with pytest.raises(TokenError) as not_granted:
        await _create(db_session, client)
    assert not_granted.value.status == 403


async def test_queue_is_capped_per_bot_and_group_and_people_are_not_counted(db_session):
    bot, _, client = await _setup(db_session)
    # 群里真人的提问在排队：不计入、不受限。
    for n in range(3):
        await tasks.enqueue(
            db_session,
            tasks.NewTask(
                bot_id=bot.id, kind="chat", session_key=GROUP, dedupe_key=f"human:{n}", payload={}
            ),
        )
    await db_session.commit()
    rows = [(await _create(db_session, client, prompt=f"告警 {n}"))[0] for n in range(5)]
    with pytest.raises(TokenError) as full:
        await _create(db_session, client, prompt="告警 5")
    assert full.value.status == 429 and full.value.error == groups.QUEUE_FULL
    # 不建任务：排队的仍是 5 条。
    assert await groups.queued(db_session, bot.id, GROUP) == 5
    # 正在执行的不算排队：腾出一个名额。
    running = await tasks.get(db_session, rows[0].task_id)
    running.status = "running"
    await db_session.commit()
    row, created = await _create(db_session, client, prompt="告警 6")
    assert created and row.chat_id == GROUP


async def test_private_mode_is_unchanged_for_a_client_without_group_routes(db_session):
    bot, _, monitor = await _setup(db_session)
    intake = ApiClient(
        app_key="intake",
        name="资料录入",
        scopes=["tasks"],
        bot_ids=[bot.id],
        secret_enc=monitor.secret_enc,
    )
    db_session.add(intake)
    await db_session.commit()
    member = await db_session.scalar(select(User).where(User.login_name == "u-alice"))
    row, created = await _create(db_session, intake, subject="alice")
    assert created and row.target == "p2p" and row.user_id == member.id
    assert row.chat_id == "p2p-alice"
    with pytest.raises(TokenError) as no_user:
        await _create(db_session, intake)
    assert no_user.value.status == 422
    with pytest.raises(TokenError) as with_chat:
        await _create(db_session, intake, subject="alice", chat_id=GROUP)
    assert with_chat.value.status == 422


async def test_route_removed_before_run_is_refused_in_the_group(db_engine, db_session):
    _, _, client = await _setup(db_session)
    row, _ = await _create(db_session, client)
    await _trigger_sent(db_session, row)
    route = await db_session.scalar(select(ApiClientGroupRoute))
    await db_session.delete(route)
    await db_session.commit()
    task = await _claim(db_session)
    fake = await _run(db_engine, task)
    assert fake.requests == []
    finished = await tasks.get(db_session, task.id)
    assert finished.status == "failed" and finished.error_code == "api_unavailable"
    refused = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"api-task:{row.id}:refused")
    )
    assert refused.target == {"chat_id": GROUP} and "承接配置已删除" in refused.payload["markdown"]


async def test_reply_to_message_quotes_the_alert_in_the_group(db_engine, db_session, monkeypatch):
    _, _, client = await _setup(db_session)
    chats = {"om_alert": GROUP, "om_alert2": GROUP, "om_other": "oc_elsewhere"}

    async def message_chat(bot, cipher, message_id):  # type: ignore[no-untyped-def]
        return chats.get(message_id)

    monkeypatch.setattr(groups, "message_chat", message_chat)
    cipher = object()
    row, created = await _create(db_session, client, reply_to_message_id="om_alert", cipher=cipher)
    assert created and row.reply_to_message_id == "om_alert"
    trigger = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"api-task:{row.id}:trigger")
    )
    assert trigger.target == {"chat_id": GROUP, "message_id": "om_alert"}
    view = await service.view(db_session, row)
    assert view["conversation"]["reply_to_message_id"] == "om_alert"
    # 同样的告警文案、引用不同的告警消息：是两件事，不去重。
    other, fresh = await _create(db_session, client, reply_to_message_id="om_alert2", cipher=cipher)
    assert fresh and other.id != row.id
    same, fresh = await _create(db_session, client, reply_to_message_id="om_alert", cipher=cipher)
    assert not fresh and same.id == row.id
    # 别的群里的消息、读不到的消息：拒绝，不借它把回复发进别的群。
    for mid in ("om_other", "om_missing"):
        with pytest.raises(TokenError) as bad:
            await _create(db_session, client, reply_to_message_id=mid, cipher=cipher)
        assert bad.value.status == 422 and bad.value.error == groups.REPLY_TARGET_INVALID

    await _trigger_sent(db_session, row)
    task = await _claim(db_session)
    await _run(db_engine, task)
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == task.id))
    assert stream.reply_context["chat_id"] == GROUP
    assert stream.reply_context["message_id"] == "om_alert"


async def test_reply_to_message_needs_group_delivery(db_session):
    bot, _, monitor = await _setup(db_session)
    intake = ApiClient(
        app_key="intake",
        name="资料录入",
        scopes=["tasks"],
        bot_ids=[bot.id],
        secret_enc=monitor.secret_enc,
    )
    db_session.add(intake)
    await db_session.commit()
    with pytest.raises(TokenError) as private:
        await _create(db_session, intake, subject="alice", reply_to_message_id="om_alert")
    assert private.value.status == 422 and "reply_to_message_id" in private.value.message


async def _silent_only(session, *, keep_group=False):  # type: ignore[no-untyped-def]
    """把夹具里的群承接换成（或加上）一条「仅静默」承接。"""
    bot, svc, client = await _setup(session)
    client.silent_writes = ["growth.saveResult"]
    if not keep_group:
        await session.delete(await session.scalar(select(ApiClientGroupRoute)))
    session.add(ApiClientGroupRoute(client_key="monitor", bot_id=bot.id, service_user_id=svc.id))
    await session.commit()
    return bot, svc, client


SILENT = {"silent": True, "allowed_writes": ["growth.saveResult"]}


async def test_silent_only_runs_as_the_service_account_without_any_chat(db_engine, db_session):
    bot, svc, client = await _silent_only(db_session)
    row, created = await _create(db_session, client, request_id="lead-1", **SILENT)
    assert created and row.silent and row.user_id == svc.id
    again, created = await _create(
        db_session, client, request_id="lead-1", new_session=True, **SILENT
    )
    assert not created and again.id == row.id
    # 不带 request_id：同样内容还没结束，不再建一条。
    same, created = await _create(db_session, client, **SILENT)
    assert not created and same.id == row.id
    task = await _claim(db_session)
    assert task.session_key == f"api:{row.id}" and task.user_id == svc.id
    assert "serialize_session" not in task.payload
    fake = await _run(db_engine, task)
    block = turn_block(fake.requests[0])
    assert "静默执行" in block and "growth.saveResult" in block and "服务账号" in block
    assert "没有对应的群或私聊" in block and "群主会话" not in block
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == task.id))
    assert stream.reply_context.get("_silent") is True
    assert await db_session.scalar(select(OutboxItem)) is None
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log.user_id == svc.id and log.chat_type == "single"
    # 会话号是任务自己的会话键，不是服务账号和这位员工的私聊。
    assert await db_session.get(UserReached, (bot.id, svc.id)) is None
    view = await service.view(db_session, row)
    assert view["status"] == "succeeded" and view["silent"] is True
    assert view["conversation"] == {"target": "none", "new_session": True}


@pytest.mark.parametrize(
    ("args", "status"),
    [
        ({}, 422),
        ({"silent": True}, 422),
        ({"silent": True, "allowed_writes": ["growth.pay"]}, 422),
        ({**SILENT, "new_session": False}, 422),
        ({**SILENT, "chat_id": GROUP}, 404),
    ],
)
async def test_silent_only_refuses_what_it_cannot_run(db_session, args, status):
    _, _, client = await _silent_only(db_session)
    with pytest.raises(TokenError) as error:
        await _create(db_session, client, **args)
    assert error.value.status == status


async def test_silent_only_leaves_member_and_group_requests_alone(db_session):
    _, svc, client = await _silent_only(db_session)
    member, _ = await _create(db_session, client, subject="alice")
    assert member.target == "p2p" and member.user_id != svc.id


async def test_silent_only_next_to_a_group_takes_silent_tasks_without_a_chat(db_session):
    _, _, client = await _silent_only(db_session, keep_group=True)
    quiet, _ = await _create(db_session, client, **SILENT)
    assert quiet.chat_id == f"api:{quiet.id}"
    in_group, created = await _create(db_session, client, chat_id=GROUP, **SILENT)
    assert created and in_group.chat_id == GROUP
    loud, _ = await _create(db_session, client)
    assert loud.chat_id == GROUP and not loud.silent
    with pytest.raises(TokenError) as error:
        await _create(db_session, client, subject="alice")
    assert error.value.status == 422


async def test_silent_only_caps_open_tasks_and_frees_them_on_cancel(db_session, monkeypatch):
    from coreman.core.api_tasks import control

    monkeypatch.setattr(service, "MAX_OPEN_PER_CLIENT_USER", 1)
    _, _, client = await _silent_only(db_session)
    first, _ = await _create(db_session, client, prompt="1", **SILENT)
    with pytest.raises(TokenError) as error:
        await _create(db_session, client, prompt="2", **SILENT)
    assert error.value.status == 429
    assert await control.group_states(db_session, client, None, None) == []
    assert await control.cancel(db_session, client, first)
    await db_session.commit()
    _, created = await _create(db_session, client, prompt="2", **SILENT)
    assert created


async def test_silent_only_route_removed_before_run_is_refused_quietly(db_engine, db_session):
    _, _, client = await _silent_only(db_session)
    row, _ = await _create(db_session, client, **SILENT)
    await db_session.delete(await db_session.scalar(select(ApiClientGroupRoute)))
    await db_session.commit()
    task = await _claim(db_session)
    fake = await _run(db_engine, task)
    assert not fake.requests
    assert await db_session.scalar(select(OutboxItem)) is None
    assert (await service.view(db_session, row))["status"] == "failed"


@pytest.mark.parametrize("silent_only", [False, True])
async def test_silent_read_only_has_no_chat_delivery(db_engine, db_session, silent_only):
    _, _, client = await (_silent_only if silent_only else _setup)(db_session)
    row, created = await _create(db_session, client, silent=True, read_only=True, new_session=True)
    assert created and row.silent and row.allowed_writes == []
    task = await _claim(db_session)
    assert task.payload[service.READ_ONLY_KEY] and task.session_key == f"api:{row.id}"
    fake = await _run(db_engine, task)
    assert "静默只读" in turn_block(fake.requests[0])
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == task.id))
    assert stream.reply_context.get("_silent") is True
    assert await db_session.scalar(select(OutboxItem)) is None
    view = await service.view(db_session, row)
    assert view["status"] == "succeeded" and "你好，世界" in view["reply"]
    if silent_only:
        assert view["conversation"] == {"target": "none", "new_session": True}
