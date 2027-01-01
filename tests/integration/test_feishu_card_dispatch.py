"""飞书卡片从真实发出到点击生效：每种卡都经分发器落到自己的处理，点了一定有结果。

按钮取自真正发出的那张卡，点击走 `CardActionHandler`；各卡自己的规则在各自的用例里测，
这里只认「点下去事情真的发生了」。
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import asyncpg
import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import sealed, settings
from coreman.core.bus import outbox, tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    FeishuAppRegistration,
    FeishuAuthWait,
    InboundEvent,
    InteractionState,
    OutboxItem,
    Setting,
    SystemAccessRequest,
    Task,
    WorkTask,
)
from coreman.core.feishu_personal import inflow, permissions, policy
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import cards, chat_create, due, progress, service, waiting_digest
from coreman.runtime.worker import assistant_range, assistant_scope, work_task_control_cards
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api import test_feishu_app_scope_prompt as app_scopes
from tests.api.test_feishu_inflow import device
from tests.api.test_feishu_personal import grant, setup
from tests.integration import test_assistant_gap_tools as gap_cards
from tests.integration import test_assistant_message_range as range_cards
from tests.integration import test_work_task_chat_create as create_cards
from tests.integration import test_work_task_follow_up as follow_cards
from tests.integration import test_work_task_progress as progress_cards
from tests.integration import test_work_task_waiting_digest as digest_cards
from tests.integration.lifecycle_helpers import CIPHER as ASSISTANT_CIPHER
from tests.integration.test_assistant_scope_card import CHOICES
from tests.integration.test_work_task_group_manage import GROUP as GROUP_API
from tests.integration.test_work_task_group_manage import _group, _use
from tests.integration.watch_helpers import assistant
from tests.integration.worker_helpers import MASTER, build_ctx, seed_bot

CARD = "om_card"
BASE = "https://coreman.example.com"


def _buttons(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        if node.get("tag") == "button":
            yield node
        for child in node.values():
            yield from _buttons(child)
    elif isinstance(node, list):
        for child in node:
            yield from _buttons(child)


def _value(card: dict[str, Any], label: str) -> dict[str, Any]:
    """卡上这个按钮点下去回传的内容。"""
    for button in _buttons(card):
        if button["text"]["content"] == label:
            return dict(button["behaviors"][0]["value"])
    raise AssertionError(f"卡上没有「{label}」")


async def _press(
    engine: AsyncEngine,
    session: AsyncSession,
    item: OutboxItem | None,
    label: str,
    user: str,
    *,
    selected: dict[str, list[str]] | None = None,
    cipher: Cipher | None = None,
) -> str:
    """网关把 `item` 发出去之后，`user` 点了上面的 `label`；返回这次点击记下的结果。"""
    assert item is not None
    await sealed.open_row(session, item)
    item.status = "sent"
    item.payload = {**item.payload, "_feishu_message_id": CARD}
    action = _value(item.payload["card"], label)
    if selected is not None:
        action["selected"] = selected
    chat_id = str(item.target.get("chat_id") or "oc_private")
    event = InboundEvent(
        bot_id=item.bot_id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="group" if "group" in chat_id else "single",
        chat_id=chat_id,
        sender_platform_user_id=user,
        sender_open_id=f"ou_{user}",
        payload={"raw": {"header": {"tenant_key": "tenant-test"}}},
        reply_context={"chat_id": chat_id, "message_id": CARD},
    )
    session.add(event)
    await session.flush()
    click = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=item.bot_id,
            kind="card_action",
            lane="fast",
            payload={"card_action": action, "platform_user_id": user, "chat_id": chat_id},
            session_key=chat_id,
            inbound_event_id=event.id,
        ),
    )
    assert click is not None
    click.status = "running"
    await session.commit()
    ctx = build_ctx(engine, click, public_base_url=BASE)
    ctx.cipher = cipher or ctx.cipher
    await CardActionHandler().run(ctx)
    done = await session.get(Task, click.id, populate_existing=True)
    assert done is not None and done.status == "succeeded" and done.result is not None
    return str(done.result["card"])


async def _sent(session: AsyncSession, *where: Any) -> OutboxItem | None:
    found: OutboxItem | None = await session.scalar(
        select(OutboxItem)
        .where(OutboxItem.kind == "send", *where)
        .order_by(OutboxItem.id.desc())
        .limit(1)
    )
    return found


async def _shown(session: AsyncSession) -> str:
    """点完之后原卡换成的样子。"""
    item = await session.scalar(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id.desc())
    )
    assert item is not None and item.target["message_id"] == CARD
    await sealed.open_row(session, item)
    return json.dumps(item.payload["card"], ensure_ascii=False)


def _app() -> Any:
    """只要密钥的 `app` 替身：造个人授权用例的公共件从它上面取加解密器。"""
    return SimpleNamespace(state=SimpleNamespace(cipher=Cipher(MASTER)))


# ---- 授权与个人助理 ----------------------------------------------------------------


async def test_upgrading_the_personal_authorization_starts_a_new_one(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app()
    bot, user, task = await setup(db_session, app)
    await grant(db_session, app, bot, user, authorization_level="messages_readonly")
    scope = await policy.task_scope(db_session, task.id, str(user.id))
    await inflow.request(db_session, app.state.cipher, scope)

    async def scopes(*_: Any, **__: Any) -> list[str]:
        return ["docx:document", "offline_access"]

    monkeypatch.setattr(permissions, "app_user_scopes", scopes)
    with respx.mock as mock:
        device(mock)
        mock.post("https://accounts.feishu.cn/oauth/v1/revoke").mock(
            return_value=httpx.Response(200, json={})
        )
        out = await _press(db_engine, db_session, await _sent(db_session), "升级授权", "human")
    assert out == "personal_authorization_pending"
    wait = (await db_session.scalars(select(FeishuAuthWait))).one()
    await db_session.refresh(wait)
    assert wait.status == "waiting" and "前往飞书授权" in await _shown(db_session)


async def test_topping_up_the_apps_permissions_starts_a_scan(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app()
    bot, user, task = await app_scopes._creator_setup(db_session, app)
    app_scopes._app_lacks(monkeypatch, app_scopes.MISSING)
    scan = app_scopes._fake_scan(monkeypatch)
    assert await app_scopes.scope_prompt.offer(
        db_session, app.state.cipher, bot, user.id, "oc_private", task.id
    )
    out = await _press(db_engine, db_session, await _sent(db_session), "补齐权限", "human")
    assert out == "feishu_app_scopes_started" and len(scan.begins) == 1
    row = (await db_session.scalars(select(FeishuAppRegistration))).one()
    assert (row.purpose, row.bot_id) == ("update", bot.id)
    assert "去飞书确认" in await _shown(db_session)


async def _assistant_card(session: AsyncSession, bot: Bot, chat_id: str, card: Any) -> OutboxItem:
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key="assistant-card:1",
        target={"chat_id": chat_id},
        payload={"card": card},
    )
    await session.flush()
    item = await _sent(session)
    assert item is not None
    return item


@pytest.mark.usefixtures("assistant_master")
async def test_saving_the_assistants_chat_scope_changes_what_it_watches(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    who = await assistant(db_session)
    row = await settings.get(db_session, who.bot.id)
    card = assistant_scope.card(ASSISTANT_CIPHER, who.bot.id, 7, time.time(), row, CHOICES)
    out = await _press(
        db_engine,
        db_session,
        await _assistant_card(db_session, who.bot, who.chat_id, card),
        "保存",
        who.pid,
        selected={"chats": ["oc_li"]},
        cipher=ASSISTANT_CIPHER,
    )
    assert out == "scope_saved"
    bot_id = who.bot.id
    db_session.expire_all()
    shown = settings.view(await settings.get(db_session, bot_id), utcnow())
    assert shown["ignored_chats"] == ["oc_li"]


@pytest.mark.usefixtures("assistant_master")
async def test_narrowing_the_assistants_message_range_reauthorizes(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who = await assistant(db_session)
    range_cards.authorizing(monkeypatch, who)
    card = assistant_range.card(ASSISTANT_CIPHER, who.bot.id, 7, time.time(), "all")
    out = await _press(
        db_engine,
        db_session,
        await _assistant_card(db_session, who.bot, who.chat_id, card),
        "只群聊",
        who.pid,
        cipher=ASSISTANT_CIPHER,
    )
    assert out == "range_changed"
    granted = await range_cards.grant_row(db_session, who)
    assert (granted.message_range, granted.status) == ("group", "pending")


@pytest.mark.usefixtures("assistant_master")
async def test_asking_for_a_missing_system_files_the_request(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    _, owner, scope = await gap_cards._requestable(db_session)
    card = await gap_cards._stage(db_session, scope)
    out = await _press(db_engine, db_session, card, "提交申请", "zhangsan")
    assert out == "gap_request_submitted"
    row = (await db_session.scalars(select(SystemAccessRequest))).one()
    assert (row.status, row.requested_by) == ("pending", owner.id)


# ---- 任务平台 --------------------------------------------------------------------


async def test_answering_on_the_progress_card_settles_the_question(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    lead, _, _, root = await progress_cards._setup(db_session)
    question = {
        "question": "退货单作废还是放宽校验？",
        "options": ["作废", "放宽"],
        "context": "背景",
        "must": "only_he",
    }
    asked = await progress_cards._tool(db_session, root, lead, "ask_human", question)
    card = (await progress_cards._progress_items(db_session, root))[-1]
    assert await _press(db_engine, db_session, card, "放宽", "ou_alice") == "answered"
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    await db_session.refresh(child)
    assert child.ask is None and child.status == "done"


async def test_postponing_from_the_due_card_moves_the_deadline(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    alice = await create_cards._person(db_session, "alice")
    db_session.add(Setting(key=cards.NOTIFIER_SETTING, value=str(bot.id)))
    now = utcnow()
    row = await service.create(
        db_session, alice, title="交季度预算", due_at=now - timedelta(hours=1)
    )
    assert await due.tick(db_session, now, BASE) == 1
    card = await _sent(db_session)
    assert await _press(db_engine, db_session, card, "延期 1 天", "ou_alice") == "postponed"
    await db_session.refresh(row)
    assert row.due_at > now + timedelta(hours=23)
    assert "已延期 1 天" in await _shown(db_session)


async def test_starting_what_follows_from_the_result_card(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    lead, helper, _, root = await progress_cards._setup(db_session)
    helper.enabled = True
    items = follow_cards._items(helper, "补重试测试")
    await follow_cards._deliver(db_session, root, lead, items)
    card = (await progress_cards._progress_items(db_session, root))[-1]
    out = await _press(db_engine, db_session, card, "按选的办（1 件）", "ou_alice")
    assert out == "started"
    (task,) = await follow_cards._planned(db_session, root)
    assert task.claimed_at is not None and len(await follow_cards._queued(db_session, task)) == 1


async def test_confirming_a_task_proposed_in_private_creates_it(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, alice, bob, turn = await create_cards._setup(db_session)
    args = create_cards._args("human", bob.id)
    await chat_create.propose(db_session, bot=bot, chat_task=turn, user=alice, args=args)
    card = await _sent(db_session)
    out = await _press(db_engine, db_session, card, "确认建立", "ou_alice")
    assert out == "work_task_created"
    row = (await db_session.scalars(select(WorkTask))).one()
    assert row.requester_user_id == alice.id and row.assignee_user_id == bob.id


async def test_confirming_the_dissolve_card_dissolves_the_group(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead, cipher, _, _, _, turn, fake, row = await _group(db_session, monkeypatch)
    await _use(db_session, row, lead, cipher, turn, "dissolve_group", {"reason": "做完了"})
    card = await _sent(db_session, OutboxItem.dedupe_key.like("work-task-dissolve:%"))
    out = await _press(db_engine, db_session, card, "确认解散", "ou_alice")
    assert out == "work_task_group_dissolved"
    assert fake.calls[-1] == {"method": "DELETE", "path": GROUP_API}
    state = await db_session.scalar(
        select(InteractionState).order_by(InteractionState.created_at.desc()).limit(1)
    )
    await db_session.refresh(state)
    assert state.status == "submitted"


async def test_parking_from_the_daily_digest_pauses_the_task(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead, _, alice, _, _, turn, _, row = await _group(db_session, monkeypatch)
    await digest_cards._ask(db_session, row, lead, turn, alice)
    assert await waiting_digest.tick(db_session, digest_cards.TEN, BASE) == 1
    (card,) = await digest_cards._cards(db_session)
    out = await _press(db_engine, db_session, card, "先放着", "ou_alice")
    assert out == "work_task_paused"
    await db_session.refresh(row)
    assert progress.is_paused(row)
    assert "现在没有在等你处理的事了" in await _shown(db_session)


async def _controllable(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[WorkTask, OutboxItem]:
    """一件正在推进的事和它的进展卡（带「暂停」）。"""
    lead, cipher, _, _, staff, turn, _, row = await _group(session, monkeypatch)
    helper = {"type": "bot", "id": str(staff[0].id)}
    made = await _use(
        session,
        row,
        lead,
        cipher,
        turn,
        "create_task",
        {"title": "改页面", "brief": "b", "assignee": helper},
    )
    assert made.get("code"), made
    return row, (await progress_cards._progress_items(session, row))[-1]


async def test_pausing_from_the_progress_card_parks_the_task(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    row, card = await _controllable(db_session, monkeypatch)
    assert await _press(db_engine, db_session, card, "暂停", "ou_alice") == "work_task_paused"
    await db_session.refresh(row)
    assert progress.is_paused(row)


async def test_a_pause_that_hits_a_deadlock_is_run_again_from_the_start(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """数据库挑中点击这一方退出时，第一遍写的全部回滚，重跑一遍才算数。"""
    row, card = await _controllable(db_session, monkeypatch)
    real: Callable[..., Awaitable[str]] = work_task_control_cards.handle
    results: list[str] = []

    async def deadlocked_once(*args: Any) -> str:
        results.append(await real(*args))
        if len(results) == 1:
            raise asyncpg.DeadlockDetectedError("deadlock detected")
        return results[-1]

    monkeypatch.setattr(work_task_control_cards, "handle", deadlocked_once)
    assert await _press(db_engine, db_session, card, "暂停", "ou_alice") == "work_task_paused"
    # 第二遍看到的是还没暂停的任务：第一遍没有留下一半。
    assert results == ["work_task_paused", "work_task_paused"]
    await db_session.refresh(row)
    assert progress.is_paused(row)
