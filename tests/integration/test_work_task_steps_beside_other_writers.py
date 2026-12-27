"""任务上的一步正要动手，别处刚好在改同一件：等它写完按新的状态做，或让给它；各张卡各发各的。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import (
    Bot,
    FeishuDocConsent,
    GithubWebhookEvent,
    InteractionState,
    OutboxItem,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import confirm
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    delivery,
    execute,
    flow,
    github_hooks,
    group_manage,
    later,
    merge_review,
    service,
    tools,
)
from tests.integration.lockstep import TIMEOUT
from tests.integration.test_work_task_github_hooks import (
    HEAD,
    NEW_HEAD,
    PR,
    _ask_merge,
    _event,
    _pr_open,
    _turns,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)
from tests.integration.test_work_task_github_retry import (
    PR8,
    _another,
    _cannot_start,
    _closed,
    _tick,
)
from tests.integration.test_work_task_group_create import BASE, CHAT, _args, _person, _setup
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_group_manage import _use as _manage
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_people import (
    HOUR,
    _delivered,
    _employee,
    _expiry,
    _lapses,
    _staged,
)
from tests.integration.test_work_task_waits import _call, _child, _ends, _lead


async def beside(
    engine: AsyncEngine, first: AsyncSession, step: Callable[[AsyncSession], Awaitable[Any]]
) -> tuple[Any, bool]:
    """`first` 改了还没提交时，另一个进程做 `step`；它停在锁上（或自己做完）后才提交 `first`。
    返回 `step` 的结果、它有没有被 `first` 挡住。"""

    async def second() -> Any:
        async with make_session_factory(engine)() as session:
            result = await step(session)
            await session.commit()
            return result

    running = asyncio.create_task(second())
    try:
        async with asyncio.timeout(TIMEOUT), make_session_factory(engine)() as probe:
            blocked = False
            while not running.done() and not blocked:
                blocked = bool(
                    await probe.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity"
                            " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                        )
                    )
                )
                await probe.rollback()
                await asyncio.sleep(0.01)
            await first.commit()
            return await running, blocked
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


# ---- 子任务的结果交回上级 ------------------------------------------------------


@pytest.mark.parametrize("cancelling", [True, False], ids=["cancelled", "renamed"])
async def test_a_result_goes_by_what_is_being_saved_on_the_parent(
    db_session, db_engine, monkeypatch, cancelling: bool
):
    """子任务做完要交回时，人正在改整件事、还没写完：是取消就不再排一轮，只是改名的照样交回。"""
    s = await _lead(db_session, monkeypatch)
    child = await _child(s)
    assert (await _call(s, "wait_for"))["ok"]
    await _finish_runs(s.db, s.row)
    await s.db.commit()
    parent_id, child_id = s.row.id, child.id

    async def done(session: AsyncSession) -> None:
        mine = await session.get(WorkTask, child_id)
        # 做这一步的先前读过上级，手里那份是旧的。
        seen = await session.get(WorkTask, parent_id)
        assert seen.status == "waiting"
        mine.status, mine.waiting_on, mine.summary = "done", None, "改好了"
        await flow.settle(
            session,
            mine,
            before_ask=None,
            before_status="in_progress",
            actor_id=None,
            base_url=BASE,
        )

    async with make_session_factory(db_engine)() as person:
        parent = await person.get(WorkTask, parent_id, with_for_update=True)
        if cancelling:
            await service.cancel(person, parent, await person.get(User, s.alice.id), "不做了")
        else:
            parent.title = "改过的名字"
        await person.flush()
        await beside(db_engine, person, done)
    await s.db.refresh(s.row)
    turns = await _turns(s.db, s.row)
    if cancelling:
        assert (s.row.status, s.row.waiting_on, turns) == ("cancelled", None, [])
        return
    (turn,) = turns
    assert s.row.title == "改过的名字" and child.code in turn.payload["work_note"]


# ---- GitHub 的动静 -------------------------------------------------------------


async def test_a_new_commit_keeps_what_another_step_is_writing_on_the_task(
    db_session, db_engine, monkeypatch
):
    """记新提交时别的循环正在同一件任务上记另一个 PR 关掉了：两样都留下。"""
    s = await _lead(db_session, monkeypatch)
    await _event(
        s.db,
        "pull_request",
        {"action": "synchronize", "pull_request": {"number": 7, "head": {"sha": NEW_HEAD}}},
    )
    await s.db.commit()
    async with make_session_factory(db_engine)() as other:
        mine = await other.get(WorkTask, s.row.id, with_for_update=True)
        delivery.set_closed(mine, PR8, True)
        await other.flush()
        await beside(db_engine, other, _tick)
    await s.db.refresh(s.row)
    assert s.row.delivery["head_sha"] == NEW_HEAD
    assert delivery.closed(s.row) == {"acme/shop#8"}


async def test_a_new_commit_is_not_noted_on_a_task_being_cancelled_right_now(
    db_session, db_engine, monkeypatch
):
    """推了新提交时人正在取消这件事、还没写完：取消的不再往上记。"""
    s = await _lead(db_session, monkeypatch)
    await _event(
        s.db,
        "pull_request",
        {"action": "synchronize", "pull_request": {"number": 7, "head": {"sha": NEW_HEAD}}},
    )
    await s.db.commit()
    async with make_session_factory(db_engine)() as person:
        mine = await person.get(WorkTask, s.row.id, with_for_update=True)
        await service.cancel(person, mine, await person.get(User, s.alice.id), "不做了")
        await person.flush()
        _, blocked = await beside(db_engine, person, _tick)
    await s.db.refresh(s.row)
    assert blocked and s.row.status == "cancelled"
    assert "head_sha" not in s.row.delivery
    last = await s.db.scalar(
        select(WorkTaskEvent.human_text)
        .where(WorkTaskEvent.work_task_id == s.row.id)
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    assert "新提交" not in last


@pytest.mark.parametrize("answering", [True, False], ids=["answered", "renamed"])
async def test_an_approval_on_github_goes_by_what_is_being_saved_on_the_card(
    db_session, db_engine, monkeypatch, answering: bool
):
    """他在 GitHub 上批准时合并卡正在被改、还没写完：卡上刚答了「先别合」的按卡上的，
    只是改名的，批准照样算数。"""
    lead, _, _, bob, _, turn, _, row = await _group(db_session, monkeypatch)
    await _pr_open(db_session, row, lead, turn)
    question = await _ask_merge(db_session, row, lead, turn, bob)
    bob.github_login = "bob-gh"
    review = await _event(
        db_session,
        "pull_request_review",
        {
            "action": "submitted",
            "pull_request": {"number": 7, "html_url": PR},
            "review": {"state": "APPROVED", "commit_id": HEAD, "user": {"login": "bob-gh"}},
        },
    )
    await db_session.commit()
    async with make_session_factory(db_engine)() as clicked:
        mine = await clicked.get(WorkTask, question.id, with_for_update=True)
        if answering:
            await execute.answer(
                clicked,
                mine,
                await clicked.get(User, bob.id),
                ask_id=mine.ask["id"],
                option=service.OTHER,
                text="先别合，还要改",
                channel="feishu",
            )
        else:
            mine.title = "改过的名字"
        await clicked.flush()
        await beside(db_engine, clicked, _tick)
    await db_session.refresh(review)
    if not answering:
        assert review.outcome == "approved: 1 card(s)"
        assert await merge_review.approval(db_session, row, str(bob.id), PR) is not None
        return
    assert review.outcome == "approved: 0 card(s)"
    said = await db_session.scalars(
        select(WorkTaskEvent.human_text).where(
            WorkTaskEvent.work_task_id == question.id, WorkTaskEvent.kind == "answer"
        )
    )
    (only,) = said
    assert "先别合" in only
    assert await merge_review.approval(db_session, row, str(bob.id), PR) is None


async def test_an_event_another_process_is_handling_is_left_to_it(
    db_session, db_engine, monkeypatch
):
    """一条 GitHub 事件别的进程正在处理：这边不等它、也不再处理一遍，接着处理后面的。"""
    s = await _lead(db_session, monkeypatch)
    other = await _another(s.db, s.row, PR8)
    first = await _event(s.db, "pull_request", _closed(7))
    second = await _event(s.db, "pull_request", _closed(8))
    await s.db.commit()
    async with (
        make_session_factory(db_engine)() as busy,
        httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(404))) as http,
    ):
        await github_hooks._handle(busy, first.id, utcnow(), github_hooks.Config(), http)
        await busy.flush()
        woke, blocked = await beside(db_engine, busy, _tick)
    assert (woke, blocked) == (1, False)
    for each in (first, second):
        await s.db.refresh(each)
        assert each.outcome == "closed: 1 task(s)"
    await s.db.refresh(s.row)
    await s.db.refresh(other)
    assert len(await _turns(s.db, other)) == 1 and await _turns(s.db, s.row) == []
    assert len(s.row.delivery["github_wake"]) == 1
    # 那边处理完的，下一轮照常叫醒一次。
    assert await _tick(s.db) == 1 and len(await _turns(s.db, s.row)) == 1


async def test_an_event_handled_since_the_round_began_is_not_handled_again(
    db_session, db_engine, monkeypatch
):
    """这一轮取到两条，做第一条时别的进程已经把第二条处理完了：不再处理一遍、不改它的结果。"""
    s = await _lead(db_session, monkeypatch)
    await _another(s.db, s.row, PR8)
    first = await _event(s.db, "pull_request", _closed(7))
    second = await _event(s.db, "pull_request", _closed(8))
    await s.db.commit()
    async with (
        make_session_factory(db_engine)() as busy,
        httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(404))) as http,
    ):
        # 占着第一件事，这一轮停在第一条上。
        await busy.get(WorkTask, s.row.id, with_for_update=True)
        await github_hooks._handle(busy, second.id, utcnow(), github_hooks.Config(), http)
        await busy.flush()
        _, blocked = await beside(db_engine, busy, _tick)
    assert blocked
    for each in (first, second):
        await s.db.refresh(each)
        assert each.outcome == "closed: 1 task(s)"


async def test_an_old_event_still_waiting_to_be_retried_is_not_swept(db_session):
    """清理只删处理完、过了保留期的：还没处理成的、刚处理完的都留着。"""
    push = {"ref": "refs/heads/x", "after": HEAD}
    old, stuck, _ = [await _event(db_session, "push", push) for _ in range(3)]
    old.received_at = stuck.received_at = utcnow() - github_hooks.KEEP - timedelta(days=1)
    again = {"n": 1, "at": (utcnow() + HOUR).isoformat()}
    stuck.payload = {**stuck.payload, github_hooks.RETRY_KEY: again}
    gone = old.id
    await db_session.commit()
    await _tick(db_session)
    left = {
        row.id: row.processed_at is None
        for row in await db_session.scalars(
            select(GithubWebhookEvent).execution_options(populate_existing=True)
        )
    }
    assert gone not in left and sorted(left.values()) == [False, True] and left[stuck.id]


async def test_a_word_kept_while_a_turn_is_being_queued_is_not_lost(
    db_session, db_engine, monkeypatch
):
    """排一轮时取走留着的话，别处正好又记了一句：两句都交给它。"""
    s = await _lead(db_session, monkeypatch)
    later.keep(s.row, "first", "先记下的一句")
    await s.db.commit()

    async def starts(session: AsyncSession) -> None:
        mine = await session.get(WorkTask, s.row.id)
        await execute.start(
            session,
            mine,
            bot=await session.get(Bot, s.lead.id),
            trigger="patrol",
            triggered_by={"patrol": True},
            note="巡检",
            silent=True,
        )

    async with make_session_factory(db_engine)() as other:
        mine = await other.get(WorkTask, s.row.id, with_for_update=True)
        later.keep(mine, "second", "刚记下的一句")
        await other.flush()
        await beside(db_engine, other, starts)
    (turn,) = await _turns(s.db, s.row)
    assert "先记下的一句" in turn.payload["work_note"]
    assert "刚记下的一句" in turn.payload["work_note"]


async def test_each_task_that_cannot_be_woken_tells_its_owner_once_each_time(
    db_session, monkeypatch
):
    """两件事跟同一个 PR，都叫不起来：各发一张；之后又一次叫不起来，再发一张。"""
    s = await _lead(db_session, monkeypatch)
    twin = await _another(s.db, s.row, PR)
    twin.owners = s.row.owners
    gone = await _cannot_start(s.db, s.row)
    twin.principal_user_id = gone.id
    await s.db.commit()

    async def told(row: WorkTask) -> int:
        prefix = f"work-task:{row.id}:github:"
        found = await s.db.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.startswith(prefix, autoescape=True))
        )
        cards = list(found)
        assert all(card.target == {"user_id": "ou_bob"} for card in cards)
        return len(cards)

    async def gives_up(action: dict[str, Any]) -> None:
        await _event(s.db, "pull_request", action)
        start = utcnow()
        for minutes in (0, 2, 8, 24, 60):
            assert await _tick(s.db, start + timedelta(minutes=minutes)) == 0

    await gives_up(_closed(7))
    keys = list(
        await s.db.scalars(
            select(OutboxItem.dedupe_key).where(OutboxItem.dedupe_key.contains(":github"))
        )
    )
    assert len(keys) == 2, keys
    assert (await told(s.row), await told(twin)) == (1, 1)

    # 代表人恢复，留着的话随这一轮交了；之后又停用、又来了动静。
    s.row.principal_user_id = s.alice.id
    await execute.start(
        s.db, s.row, bot=s.lead, trigger="patrol", triggered_by={}, note="巡检", silent=True
    )
    await _finish_runs(s.db, s.row)
    s.row.principal_user_id = gone.id
    await s.db.commit()
    reopened = {"number": 7, "state": "open", "html_url": PR, "head": {"sha": HEAD}}
    await gives_up({"action": "reopened", "pull_request": reopened})
    await gives_up(_closed(7))
    assert (await told(s.row), await told(twin)) == (2, 1)


# ---- 过期的卡 ------------------------------------------------------------------


async def test_every_lapsed_card_of_a_turn_is_closed_once(db_session, monkeypatch):
    """一轮里发了几张卡、一起过期：每一张都改成已过期，各改一次。"""
    s = await _employee(db_session, monkeypatch)
    writes = [_staged(s, s.turn), _staged(s, s.turn)]
    posts = [_staged(s, s.turn, "feishu_group_write", expires_at=utcnow() + HOUR) for _ in range(2)]
    for state in (writes[1], *posts):
        state.scope_key = f"{s.turn.id}:{uuid.uuid4()}"
        state.state = {**state.state, "origin_task_id": s.turn.id}
    docs = [
        FeishuDocConsent(
            bot_id=s.lead.id,
            user_id=s.alice.id,
            chat_id="oc_team",
            tokens=[f"t{n}"],
            urls=[f"https://example.com/doc{n}"],
            origin_task_id=s.turn.id,
            expires_at=utcnow() + HOUR,
        )
        for n in range(2)
    ]
    s.db.add_all(docs)
    await s.db.flush()
    keys = [f"feishu-group-write:{x.id}" for x in posts] + [
        f"feishu-docs:{x.id}:card" for x in docs
    ]
    for key in keys:
        s.db.add(
            OutboxItem(
                bot_id=s.lead.id,
                platform="feishu",
                kind="send",
                dedupe_key=key,
                target={"chat_id": "oc_team"},
                payload={"card": {}},
            )
        )
    await s.db.flush()
    await _ends(s, s.turn, "提交了，等她确认。")
    for n, state in enumerate(writes):
        await confirm.send_card(s.db, state, {"card": n}, now=utcnow())
        keys.append(state.state["card_key"])
    await s.db.flush()
    messages = []
    for n, key in enumerate(keys):
        await _delivered(s, key)
        sent = await s.db.scalar(select(OutboxItem).where(OutboxItem.dedupe_key == key))
        sent.payload = {**sent.payload, "_feishu_message_id": f"om_{n}"}
        messages.append(f"om_{n}")
    for card in (*writes, *posts, *docs):
        card.expires_at = utcnow() - timedelta(seconds=1)
    assert await _lapses(s, writes[0]) == 1

    async def closed() -> list[str]:
        items = await s.db.scalars(select(OutboxItem).where(OutboxItem.kind == "card_update"))
        return sorted(
            item.target["message_id"]
            for item in items
            if "已告诉 AI 员工" in str(item.payload) or "卡片已过期" in str(item.payload)
        )

    assert await closed() == messages
    assert await _expiry(s) == 0 and await closed() == messages


# ---- 建群、解散群的确认卡 ------------------------------------------------------


async def _group_cards(db_session) -> list[OutboxItem]:
    return list(
        await db_session.scalars(
            select(OutboxItem)
            .where(OutboxItem.kind == "send", OutboxItem.target == {"chat_id": CHAT})
            .order_by(OutboxItem.id)
        )
    )


async def test_the_same_group_proposed_twice_at_once_shows_one_card(db_session, db_engine):
    """同一轮同样的建群请求撞在一起：只出一张确认卡，不会让人确认两次、建两个群。"""
    lead, _, alice, bob, staff, turn = await _setup(db_session)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    args = _args(staff, [bob])

    async def propose(session: AsyncSession) -> dict[str, Any]:
        bot = await session.get(Bot, lead.id)
        return await tools.invoke(session, cap, bot, "create_task_group", args)

    async with make_session_factory(db_engine)() as first:
        one = await propose(first)
        await first.flush()
        two, _ = await beside(db_engine, first, propose)
    assert one == two and "error" not in one, (one, two)
    assert len(await _group_cards(db_session)) == 1
    assert len(list(await db_session.scalars(select(InteractionState.id)))) == 1


async def test_two_different_groups_in_one_turn_get_a_card_each(db_session):
    """名字不同、拉的人不同都是另一个群；完全一样的不再发。"""
    lead, _, alice, bob, staff, turn = await _setup(db_session)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    third = await _person(db_session, "carol")
    for title, people in (
        ("上线退货新流程", [bob]),
        ("上线换货新流程", [bob]),
        ("上线退货新流程", [bob, third]),
        ("上线退货新流程", [bob]),
    ):
        args = {**_args(staff, people), "title": title}
        await tools.invoke(db_session, cap, lead, "create_task_group", args)
        await db_session.commit()
    cards = await _group_cards(db_session)
    shown = [str(card.payload) for card in cards]
    assert ["换货新流程" in card for card in shown] == [False, True, False]
    assert ["carol" in card for card in shown] == [False, False, True]


async def test_asking_to_dissolve_again_after_a_no_sends_a_new_card(db_session, monkeypatch):
    """上次点了「先不解散」，之后又要解散：重新发一张，不能悄悄没有卡。"""
    lead, cipher, _, _, _, turn, _, row = await _group(db_session, monkeypatch)
    for reason in ("做完了", "这次真的做完了"):
        asked = await _manage(
            db_session, row, lead, cipher, turn, "dissolve_group", {"reason": reason}
        )
        assert asked["ok"]
        state = await db_session.scalar(
            select(InteractionState).where(
                InteractionState.kind == group_manage.DISSOLVE_KIND,
                InteractionState.status == "open",
            )
        )
        state.status = "cancelled"
        await db_session.commit()
    cards = list(
        await db_session.scalars(
            select(OutboxItem)
            .where(OutboxItem.kind == "send", OutboxItem.target == {"chat_id": row.chat_id})
            .where(OutboxItem.dedupe_key.like("work-task-dissolve:%"))
            .order_by(OutboxItem.id)
        )
    )
    assert ["这次真的" in str(card.payload) for card in cards] == [False, True]
