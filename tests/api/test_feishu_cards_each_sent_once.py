"""飞书里的补权限卡、写入确认卡、共享文档卡：同一件事只发一份，两件事各有各的，同时处理不丢结果。"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import respx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD, decrypt_json
from coreman.core.db.models import (
    Bot,
    FeishuAppRegistration,
    FeishuDocConsent,
    InteractionState,
    OutboxItem,
    Task,
)
from coreman.core.feishu_apps import registration, scope_prompt
from coreman.core.timeutils import utcnow
from tests.api import test_feishu_app_scope_prompt as scopes
from tests.api import test_feishu_group_docs as docs
from tests.api import test_feishu_group_write as writes
from tests.api.test_feishu_personal import rpc, value
from tests.api.test_scan_session_races import Held
from tests.integration.lockstep import TIMEOUT, at_once, waiting_on_locks
from tests.integration.overlap import alongside, uncommitted

SUCCEEDED = registration.Poll("succeeded", "cli_test", "rotated-secret", "ou_x")


async def cards(session: AsyncSession, kind: str) -> list[str]:
    items = await session.scalars(
        select(OutboxItem).where(OutboxItem.kind == kind).order_by(OutboxItem.id)
    )
    return [json.dumps(item.payload["card"], ensure_ascii=False) for item in items]


# ---- 补齐应用权限 -----------------------------------------------------------


async def test_each_click_refreshes_the_permission_card_once(
    app: Any, db_session: AsyncSession, monkeypatch: Any
) -> None:
    bot, _, task = await scopes._creator_setup(db_session, app)
    scopes._app_lacks(monkeypatch, [])
    # 第一次点击被放回队列又处理了一遍，之后他又点了一次。
    for click in (1, 1, 2):
        await scope_prompt.handle(
            db_session, app.state.cipher, bot, scopes._click(click), scopes._action(task)
        )
        await db_session.commit()
    shown = await cards(db_session, "card_update")
    assert ["已经补齐" in card for card in shown] == [True, True]


async def test_clicking_again_replaces_the_link_and_each_scan_reports_its_result(
    app: Any, db_session: AsyncSession, monkeypatch: Any
) -> None:
    bot, _, task, fake, first = await scopes._started(db_session, app, monkeypatch)

    async def click(n: int) -> FeishuAppRegistration:
        await scope_prompt.handle(
            db_session, app.state.cipher, bot, scopes._click(n), scopes._action(task)
        )
        pending = await db_session.scalars(
            select(FeishuAppRegistration).where(FeishuAppRegistration.status == "pending")
        )
        row = pending.one()  # 只有最新那个链接有效
        row.next_poll_at = None
        await db_session.commit()
        return row

    async def sweep() -> dict[str, int]:
        return await scope_prompt.sweep(app.state.session_factory, app.state.cipher)

    second = await click(2)
    await db_session.refresh(first)
    assert (first.status, second.id == first.id) == ("cancelled", False)
    fake.results.append(registration.Poll("denied"))
    assert await sweep() == {"feishu_app_scopes_polled": 1}
    await click(3)
    fake.results.append(SUCCEEDED)
    assert await sweep() == {"feishu_app_scopes_polled": 1}
    # 三次点击各换一次链接，两次有结果的扫码各说一次。
    shown = await cards(db_session, "card_update")
    says = ("去飞书确认", "取消了确认", "权限补上了")
    assert [next(s for s in says if s in card) for card in shown] == [
        "去飞书确认",
        "去飞书确认",
        "取消了确认",
        "去飞书确认",
        "权限补上了",
    ]


async def test_double_clicking_keeps_one_scan_and_the_success_on_the_card(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: Any
) -> None:
    """连点两下、同时处理：只留一个有效链接，确认成功之后卡片不会又被另一个的过期盖掉。"""
    bot, _, task = await scopes._creator_setup(db_session, app)
    scopes._app_lacks(monkeypatch, scopes.MISSING)
    fake = scopes._fake_scan(monkeypatch)

    async def click(session: AsyncSession, n: int) -> str:
        mine = await session.get_one(Bot, bot.id)
        return await scope_prompt.handle(
            session, app.state.cipher, mine, scopes._click(n), scopes._action(task)
        )

    async with uncommitted(db_engine) as first:
        assert await click(first, 1) == "feishu_app_scopes_started"
        done, _ = await alongside(db_engine, first, lambda s: click(s, 2))
    assert done == "feishu_app_scopes_started"
    rows = await db_session.scalars(select(FeishuAppRegistration.status))
    assert sorted(rows) == ["cancelled", "pending"]
    fake.results += [SUCCEEDED, registration.Poll("expired")]
    await db_session.execute(update(FeishuAppRegistration).values(next_poll_at=None))
    await db_session.commit()
    await scope_prompt.sweep(app.state.session_factory, app.state.cipher)
    assert "权限补上了" in (await cards(db_session, "card_update"))[-1]


async def test_an_employee_being_edited_still_gets_the_granted_permissions(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: Any
) -> None:
    """确认结果只能取一次：正好有人在改这个员工，也要两边都留下、把结果告诉创建者。"""
    bot, _, _, fake, row = await scopes._started(db_session, app, monkeypatch)
    fake.results.append(SUCCEEDED)
    async with uncommitted(db_engine) as editing:
        edited = await editing.get(Bot, bot.id)
        assert edited is not None
        edited.name = "改过的名字"
        await editing.flush()
        counts, waited = await alongside(
            db_engine,
            editing,
            lambda _: scope_prompt.sweep(app.state.session_factory, app.state.cipher),
        )
    assert waited and counts == {"feishu_app_scopes_polled": 1}
    await db_session.refresh(row)
    await db_session.refresh(bot)
    creds = decrypt_json(app.state.cipher, bot.credentials_enc, CREDENTIALS_AAD)
    assert (row.status, bot.name, creds["app_secret"]) == (
        "consumed",
        "改过的名字",
        "rotated-secret",
    )
    assert "权限补上了" in (await cards(db_session, "card_update"))[-1]


async def test_a_scan_being_checked_is_left_to_whoever_is_checking_it(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: Any
) -> None:
    """确认结果只能取一次：第二个看护跳过它，不重复问飞书，也不停下来等。"""
    _, _, _, _, row = await scopes._started(db_session, app, monkeypatch)
    held = Held(SUCCEEDED, registration.Poll("expired"))
    monkeypatch.setattr(registration, "poll", held)

    async def sweep() -> dict[str, int]:
        return await scope_prompt.sweep(app.state.session_factory, app.state.cipher)

    running = [asyncio.create_task(sweep())]
    try:
        async with asyncio.timeout(TIMEOUT):
            await held.entered.wait()
            running.append(asyncio.create_task(sweep()))
            blocked = asyncio.create_task(waiting_on_locks(db_engine, running[1:]))
            running.append(blocked)
            await asyncio.wait(running[1:], return_when=asyncio.FIRST_COMPLETED)
            assert running[1].done(), "第二个看护停下来等了"
            assert running[1].result() == {"feishu_app_scopes_polled": 0}
            held.release.set()
            assert await running[0] == {"feishu_app_scopes_polled": 1}
    finally:
        held.release.set()
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
    await db_session.refresh(row)
    assert (held.calls, row.status) == (1, "consumed")


# ---- 群里以本人身份写入 -----------------------------------------------------


async def test_the_same_write_proposed_twice_at_once_asks_once(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, user, task = await docs.group(db_session, app, "写到那篇文档")
    await writes.connected(db_session, app, bot, user)

    def propose() -> Any:
        return writes.call(client, app, task, "feishu_append_document", writes.BLOCKS)

    # 建会话会占着任务行：先做完，两次调用才都停在提议上。
    await docs.headers(app, task)
    out = await at_once(db_engine, select(Task.id).where(Task.id == task.id), propose(), propose())
    assert [o["status"] for o in out] == ["pending_confirmation"] * 2
    assert len(await cards(db_session, "send")) == 1
    assert len(list(await db_session.scalars(select(InteractionState.id)))) == 1


async def test_different_writes_of_one_turn_each_get_their_card(
    client: Any, app: Any, db_session: AsyncSession
) -> None:
    bot, user, task = await docs.group(db_session, app, "写到那篇文档")
    await writes.connected(db_session, app, bot, user)
    for line in ("第一段", "第二段", "第一段"):
        arguments = {**writes.BLOCKS, "blocks": [{"type": "text", "text": line}]}
        out = await writes.call(client, app, task, "feishu_append_document", arguments)
        assert out["status"] == "pending_confirmation"
    shown = await cards(db_session, "send")
    states = list(
        await db_session.scalars(select(InteractionState).order_by(InteractionState.created_at))
    )
    assert len(shown) == len(states) == 2
    # 每张卡写着自己那一段，按钮指向自己那一次确认。
    for card, state, line in zip(shown, states, ("第一段", "第二段"), strict=True):
        assert line in card and f"confirm:{state.id}" in card


async def test_an_expired_write_card_is_replaced_by_a_new_one(
    client: Any, app: Any, db_session: AsyncSession
) -> None:
    """卡片过了时限就点不动了：再提议同样的写入要重新发一张，不能让他等一张死卡。"""
    bot, user, task = await docs.group(db_session, app, "写到那篇文档")
    await writes.connected(db_session, app, bot, user)

    async def propose() -> int:
        out = await writes.call(client, app, task, "feishu_append_document", writes.BLOCKS)
        assert out["status"] == "pending_confirmation"
        return len(await cards(db_session, "send"))

    assert await propose() == 1
    state = (await db_session.scalars(select(InteractionState))).one()
    state.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    assert await propose() == 2


# ---- 把文档共享给本群 -------------------------------------------------------


async def test_each_document_gets_one_share_card(
    client: Any, app: Any, db_session: AsyncSession
) -> None:
    bot, user, task = await docs.group(db_session, app, f"总结 {docs.DOC} 和 {docs.OTHER}")
    await docs.connected(db_session, app, bot, user)

    async def offer(url: str) -> str:
        with respx.mock as mock:
            docs.tenant(mock)
            response = await client.post(
                docs.URL,
                headers=await docs.headers(app, task),
                json=rpc("feishu_doc_offer_share", {"urls": [url]}),
            )
        return str(value(response)["status"])

    answers = [await offer(url) for url in (docs.DOC, docs.OTHER, docs.DOC)]
    assert answers == ["access_requested", "access_requested", "already_requested"]
    shown = await cards(db_session, "send")
    assert [(docs.DOC in card, docs.OTHER in card) for card in shown] == [
        (True, False),
        (False, True),
    ]
    # 每张卡都记在自己那次请求上，点了才找得到。
    linked = set(await db_session.scalars(select(FeishuDocConsent.card_outbox_id)))
    assert linked == set(
        await db_session.scalars(select(OutboxItem.id).where(OutboxItem.kind == "send"))
    )
    # 点过「不共享」的那张已经结束，之后又要共享就再发一张。
    first = await db_session.scalar(
        select(FeishuDocConsent).where(FeishuDocConsent.tokens == [docs.DOC.rsplit("/", 1)[-1]])
    )
    assert first is not None
    first.status = "declined"
    await db_session.commit()
    assert await offer(docs.DOC) == "access_requested"
    assert len(await cards(db_session, "send")) == 3
