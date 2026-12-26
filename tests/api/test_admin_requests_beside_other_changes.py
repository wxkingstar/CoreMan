"""管理台改员工、定时任务、业务系统：别人的改动还没提交时进来的，等它落定再按最新状态处理。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.api.routers import bot_workspace
from coreman.core.bots.secrets import CREDENTIALS_AAD, decrypt_json, encrypt_json
from coreman.core.chat import sessions
from coreman.core.db.models import (
    ApiClient,
    Bot,
    BusinessSystem,
    ChatSession,
    CronJob,
    FeishuAppRegistration,
    OutboxItem,
    Task,
    User,
    UserIdentity,
    UserReached,
)
from coreman.core.db.session import make_session_factory
from coreman.core.errors import VERSION_CONFLICT
from coreman.core.feishu_apps import registration
from tests.api import test_feishu_personal as personal
from tests.api.conftest import login_as, login_existing
from tests.api.test_feishu_app_registrations import CIPHER, _body, _due, _fake, _member
from tests.fakes.runtime_node import add_node_relay
from tests.integration.overlap import alongside, uncommitted
from tests.integration.worker_helpers import seed_bot

Call = Callable[[AsyncSession], Awaitable[Any]]


async def _bot(client: httpx.AsyncClient, session: AsyncSession) -> Bot:
    """一位员工，创建人已登录。"""
    bot, _, _ = await seed_bot(session, model="claude-sonnet-5-6")
    await session.commit()
    await login_existing(client, session, await session.get_one(User, bot.created_by))
    return bot


async def _while_changing(
    engine: AsyncEngine, bot_id: uuid.UUID, change: dict[str, Any], call: Call
) -> httpx.Response:
    """员工这一行正被改成 `change`、还没提交时发出 `call`。"""
    async with uncommitted(engine) as first:
        bot = await first.get_one(Bot, bot_id, with_for_update=True)
        for key, value in change.items():
            setattr(bot, key, value)
        await first.flush()
        response, _ = await alongside(engine, first, call)
    return response  # type: ignore[no-any-return]


async def test_a_file_is_not_written_while_the_directory_starts_moving(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = await _bot(client, db_session)
    sent: list[str] = []

    async def agent(relay: Any, cipher: Any, operation: str, payload: Any = None) -> Any:
        sent.append(operation)
        return {"workspace_protocol": 1}

    monkeypatch.setattr(bot_workspace, "call_agent", agent)
    response = await _while_changing(
        db_engine,
        bot.id,
        {"workspace_state": "migrating"},
        lambda _: client.put(
            f"/api/admin/bots/{bot.id}/workspace/file",
            json={"path": "AGENTS.md", "content": "新内容", "expected_hash": None},
        ),
    )
    # 写进旧目录的内容换过去之后就丢了：一个字都不能发给节点。
    assert response.status_code == 409 and "正在处理中" in response.json()["message"]
    assert sent == []


async def test_saving_the_old_value_does_not_hide_someone_elses_change(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot = await _bot(client, db_session)
    response = await _while_changing(
        db_engine,
        bot.id,
        {"verbosity_level": 1},
        lambda _: client.patch(
            f"/api/admin/bots/{bot.id}", json={"verbosity_level": 4}, headers={"If-Match": "1"}
        ),
    )
    # 他要的 4 正好是旧值：不核对最新一版就会回「已保存」，库里其实是别人改的 1。
    assert (response.status_code, response.json()["code"]) == (409, VERSION_CONFLICT)
    assert await db_session.scalar(select(Bot.verbosity_level)) == 1


@pytest.mark.parametrize("action", ["delete", "toggle", "switch"])
async def test_a_bot_whose_directory_starts_moving_is_left_alone(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine, action: str
) -> None:
    bot = await _bot(client, db_session)
    target = await add_node_relay(db_session, name="target")
    await db_session.commit()
    path = f"/api/admin/bots/{bot.id}"

    async def call(_: AsyncSession) -> httpx.Response:
        if action == "delete":
            return await client.delete(path)
        if action == "toggle":
            return await client.post(f"{path}/toggle")
        return await client.post(
            f"{path}/switch-relay?background=true",
            json={"relay_server_id": str(target.id)},
            headers={"If-Match": "1"},
        )

    response = await _while_changing(db_engine, bot.id, {"workspace_state": "migrating"}, call)
    assert response.status_code == 409 and "工作目录" in response.json()["message"]
    assert "正在" in response.json()["message"]
    assert list(await db_session.scalars(select(Bot.enabled))) == [True]
    assert await db_session.scalar(select(func.count()).select_from(Task)) == 0


async def test_browsing_files_does_not_wait_for_a_change(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """换机要占着员工好几分钟：只是看看文件的人不能跟着一直转圈。"""
    bot = await _bot(client, db_session)

    async def agent(relay: Any, cipher: Any, operation: str, payload: Any = None) -> Any:
        return {"workspace_protocol": 1, "entries": []}

    monkeypatch.setattr(bot_workspace, "call_agent", agent)
    async with uncommitted(db_engine) as first:
        await first.get_one(Bot, bot.id, with_for_update=True)
        response, waited = await alongside(
            db_engine, first, lambda _: client.get(f"/api/admin/bots/{bot.id}/workspace/files")
        )
    assert response.status_code == 200, response.text
    assert not waited


async def test_a_bot_just_edited_can_still_be_deleted(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot = await _bot(client, db_session)
    response = await _while_changing(
        db_engine,
        bot.id,
        {"name": "新名字"},
        lambda _: client.delete(f"/api/admin/bots/{bot.id}"),
    )
    assert response.status_code == 200, response.text
    assert await db_session.scalar(select(func.count()).select_from(Bot)) == 0


async def test_each_toggle_flips_once(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot = await _bot(client, db_session)
    response = await _while_changing(
        db_engine,
        bot.id,
        {"enabled": False},
        lambda _: client.post(f"/api/admin/bots/{bot.id}/toggle"),
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["enabled"] is True
    assert await db_session.scalar(select(Bot.enabled)) is True


async def test_two_switches_asked_at_once_queue_one(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot = await _bot(client, db_session)
    target = await add_node_relay(db_session, name="target")
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        await first.get_one(Bot, bot.id, with_for_update=True)
        first.add(Task(bot_id=bot.id, kind="relay_switch", status="queued", payload={}))
        await first.flush()
        response, _ = await alongside(
            db_engine,
            first,
            lambda _: client.post(
                f"/api/admin/bots/{bot.id}/switch-relay?background=true",
                json={"relay_server_id": str(target.id)},
                headers={"If-Match": "1"},
            ),
        )
    assert response.status_code == 409 and "已有一个切换" in response.json()["message"]
    assert await db_session.scalar(select(func.count()).select_from(Task)) == 1


async def test_no_test_notice_with_recipients_being_replaced(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot = await _bot(client, db_session)
    db_session.add_all(
        [
            UserIdentity(user_id=bot.created_by, platform="wecom", platform_user_id="creator"),
            UserReached(bot_id=bot.id, user_id=bot.created_by, platform_chat_id="private"),
        ]
    )
    job = CronJob(
        bot_id=bot.id,
        name="日报",
        cron_expression="0 9 * * *",
        prompt="写日报",
        target_users=[bot.created_by],
        created_by=bot.created_by,
    )
    db_session.add(job)
    await db_session.commit()
    path = f"/api/admin/cron-jobs/{job.id}/test-notification"
    async with uncommitted(db_engine) as first:
        (await first.get_one(CronJob, job.id)).target_users = []
        await first.flush()
        response, _ = await alongside(
            db_engine, first, lambda _: client.post(path, headers={"If-Match": "1"})
        )
    # 接收人刚被换掉：不能再给原来的人发。
    assert (response.status_code, response.json()["code"]) == (409, VERSION_CONFLICT)
    assert await db_session.scalar(select(func.count()).select_from(OutboxItem)) == 0


async def test_scan_result_notices_the_bot_changing_apps(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake(monkeypatch)
    await _member(client, db_session)
    made = await client.post(
        "/api/admin/bots", json=_body(credentials={"app_id": "cli_first", "app_secret": "s1"})
    )
    bot_id = made.json()["data"]["id"]
    started = await client.post(
        "/api/admin/feishu-app-registrations", json={"purpose": "update", "bot_id": bot_id}
    )
    scan = started.json()["data"]["id"]
    fake.results.append(registration.Poll("succeeded", "cli_first", "rotated", "ou"))
    await _due(db_session, scan)
    other = {"app_id": "cli_second", "app_secret": "s2"}
    response = await _while_changing(
        db_engine,
        uuid.UUID(bot_id),
        {"credentials_enc": encrypt_json(CIPHER, other, CREDENTIALS_AAD)},
        lambda _: client.get(f"/api/admin/feishu-app-registrations/{scan}"),
    )
    # 飞书的扫码结果只给一次：要当场记成失败并说明原因，机器人保留新换的应用。
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["status"], data["error"]) == ("failed", "app_mismatch")
    assert await db_session.scalar(select(FeishuAppRegistration.status).limit(1)) == "failed"
    stored = await db_session.scalar(select(Bot.credentials_enc))
    assert stored is not None and decrypt_json(CIPHER, stored, CREDENTIALS_AAD) == other


async def test_a_personal_call_stops_when_the_conversation_is_replaced(
    app: FastAPI, client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, user, task = await personal.setup(db_session, app)
    await personal.grant(db_session, app, bot, user)
    auth = await personal.headers(app, task, user)
    body = personal.rpc("feishu_search_messages", {"query": "x"})
    async with uncommitted(db_engine) as first:
        chat = await first.scalar(select(ChatSession))
        assert chat is not None
        chat.relay_session_id = uuid.uuid4()
        await first.flush()
        with respx.mock as mock:
            response, _ = await alongside(
                db_engine, first, lambda _: client.post(personal.URL, headers=auth, json=body)
            )
            assert not mock.calls
    # 本人已经开了新会话：旧会话里还没做的操作不再替他做。
    assert response.status_code == 403


async def test_a_new_conversation_waits_for_the_personal_call_in_flight(
    app: FastAPI, client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """已经发往飞书的操作没做完时，「开新会话」不能先回话说旧的已经结束。"""
    bot, user, task = await personal.setup(db_session, app)
    await personal.grant(db_session, app, bot, user)
    auth = await personal.headers(app, task, user)
    body = personal.rpc("feishu_search_messages", {"query": "x"})
    bot_id, key = bot.id, task.session_key
    pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    resets: list[asyncio.Task[None]] = []
    finished_first: list[bool] = []

    async def reset() -> None:
        async with make_session_factory(db_engine)() as session:
            pid.set_result(await session.scalar(text("SELECT pg_backend_pid()")) or 0)
            assert await sessions.clear(session, bot_id, key)
            await session.commit()

    async def feishu(_: httpx.Request) -> httpx.Response:
        if not resets:
            resets.append(asyncio.create_task(reset()))
            async with make_session_factory(db_engine)() as probe:
                waiting = text("SELECT cardinality(pg_blocking_pids(:pid)) > 0")
                blocked = False
                while not resets[0].done() and not blocked:
                    blocked = bool(await probe.scalar(waiting, {"pid": await pid}))
                    await asyncio.sleep(0.01)
            finished_first.append(resets[0].done())
        return httpx.Response(200, json={"code": 0, "data": {"items": []}})

    try:
        async with asyncio.timeout(15):
            with respx.mock as mock:
                mock.route(host="open.feishu.cn").mock(side_effect=feishu)
                response = await client.post(personal.URL, headers=auth, json=body)
            assert response.status_code == 200, response.text
            assert finished_first == [False]
            await resets[0]
    finally:
        for running in resets:
            running.cancel()
        await asyncio.gather(*resets, return_exceptions=True)
    assert await db_session.scalar(select(func.count()).select_from(ChatSession)) == 0


@pytest.mark.parametrize("kind", ["systems", "api-clients"])
async def test_the_same_key_created_at_once_is_reported_as_taken(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine, kind: str
) -> None:
    await login_as(client, db_session, role="platform_admin")
    row: BusinessSystem | ApiClient
    if kind == "systems":
        row, body = BusinessSystem(key="demo", name="先到的"), {"key": "demo", "name": "后到的"}
    else:
        row = ApiClient(app_key="demo", name="先到的", secret_enc="x", scopes=[])
        body = {"app_key": "demo", "name": "后到的"}
    async with uncommitted(db_engine) as first:
        first.add(row)
        await first.flush()
        response, _ = await alongside(
            db_engine, first, lambda _: client.post(f"/api/admin/{kind}", json=body)
        )
    assert response.status_code == 409
    assert response.json()["message"] == "记录已存在或关联数据已变化，请刷新后重试"
    assert list(await db_session.scalars(select(type(row).name))) == ["先到的"]


async def test_saving_a_system_unchanged_does_not_hide_someone_elses_change(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    await login_as(client, db_session, role="platform_admin")
    made = await client.post("/api/admin/systems", json={"key": "demo", "name": "原来的"})
    assert made.status_code == 201, made.text
    async with uncommitted(db_engine) as first:
        (await first.get_one(BusinessSystem, "demo")).name = "别人改的"
        await first.flush()
        response, _ = await alongside(
            db_engine,
            first,
            lambda _: client.put(
                "/api/admin/systems/demo", json={"name": "原来的"}, headers={"If-Match": "1"}
            ),
        )
    assert (response.status_code, response.json()["code"]) == (409, VERSION_CONFLICT)
    assert await db_session.scalar(select(BusinessSystem.name)) == "别人改的"
