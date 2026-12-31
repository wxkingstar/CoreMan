"""AI 员工卡住了：交到人手上（知道谁就找谁，不清楚就回需求方并给建议人选），人回复后它接着做。"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from coreman.core.db.models import (
    OutboxItem,
    RelayServer,
    RuntimeNode,
    Task,
    User,
    UserIdentity,
    UserReached,
    WorkTask,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools, execute, service
from tests.fakes import fake_relay
from tests.integration.test_work_task_execution import _run
from tests.integration.whose_helpers import needs
from tests.integration.worker_helpers import seed_bot


async def _person(db_session, bot, name: str, pid: str) -> User:
    user = User(login_name=name, display_name=name, email=f"{name}@example.test")
    db_session.add(user)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=pid))
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id=f"oc_{name}"))
    return user


async def _started(db_session):
    """调度员那样自动交出去的任务（不是人派、等人叫开工的），已经排了一轮。"""
    bot, relay, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    # 用例会把时间往后拨：节点一直在线。
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    node.heartbeat_at = utcnow() + timedelta(days=30)
    alice = await _person(db_session, bot, "alice", "ou_a")
    bob = await _person(db_session, bot, "bob", "ou_b")
    carol = await _person(db_session, bot, "carol", "ou_c")
    row = await service.create(
        db_session, alice, title="重置群里的上下文", assignee=service.Assignee("bot", bot.id)
    )
    row.start_mode = "auto"
    await execute.start(db_session, row, bot=bot, trigger="chat", triggered_by={"name": "alice"})
    await db_session.commit()
    turn = await db_session.scalar(select(Task).where(Task.session_key == f"work:{row.code}"))
    return bot, row, turn, alice, bob, carol


async def _fresh(db_session, row: WorkTask) -> WorkTask:
    return await db_session.scalar(
        select(WorkTask).where(WorkTask.id == row.id).execution_options(populate_existing=True)
    )


async def _queued(db_session, row: WorkTask) -> list[Task]:
    return list(
        await db_session.scalars(
            select(Task)
            .where(Task.session_key == f"work:{row.code}", Task.status == "queued")
            .order_by(Task.id)
            .execution_options(populate_existing=True)
        )
    )


async def test_stuck_without_a_named_handler_goes_back_to_the_requester_and_resumes(
    db_engine, db_session, monkeypatch
):
    bot, row, _, alice, _, _ = await _started(db_session)
    done, _ = await _run(db_engine, db_session, monkeypatch, f"{row.code} 卡住了：没有数据库写权限")
    assert done.status == "succeeded", (done.error_code, done.error_message)

    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.assignee_bot_id == bot.id
    assert row.waiting_on["user_id"] == str(alice.id)
    assert row.ask["kind"] == "handle" and row.ask["to_user_id"] == str(alice.id)
    assert service.current_line(row, {str(alice.id): "alice"}) == (
        "卡住了，等alice处理：没有数据库写权限"
    )
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-task:{row.id}:ask:{row.ask['id']}")
    )
    assert card is not None and card.target["user_id"] == "ou_a"

    # 需求方处理好了：交回 AI 员工接着做，带上他的话。
    await execute.answer(
        db_session,
        row,
        alice,
        ask_id=row.ask["id"],
        option=service.HANDLED,
        text="只要发 /new",
        channel="web",
    )
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "comment"
    assert queued.payload["work_note"] == "alice处理好了：只要发 /new"


async def test_stuck_with_a_handler_goes_to_that_person_and_their_comment_resumes(
    db_engine, db_session, monkeypatch
):
    bot, row, turn, _, bob, _ = await _started(db_session)
    invalid = await agent_tools.invoke(
        db_session,
        row,
        bot,
        "report_stuck",
        {"reason": "没有权限", "handler_id": "nobody"},
        chat_task_id=turn.id,
        base_url="http://localhost",
    )
    assert invalid["error"] == "invalid_arguments"
    reported = await agent_tools.invoke(
        db_session,
        row,
        bot,
        "report_stuck",
        {
            "reason": "要 bob 开数据库写权限",
            "handler_id": str(bob.id),
            "todo": "给执行账号开写权限",
            "where": "数据库管理台",
            "human_only": "只有管理员能开权限",
            "human_reason": "account",
        },
        chat_task_id=turn.id,
        base_url="http://localhost",
    )
    assert reported["ok"] is True
    await db_session.commit()
    await _run(db_engine, db_session, monkeypatch, f"{row.code} 卡住了：要 bob 开数据库写权限")

    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.assignee_bot_id == bot.id
    assert row.waiting_on["user_id"] == str(bob.id)
    assert row.ask["kind"] == "handle" and row.ask["to_user_id"] == str(bob.id)
    assert [t.id for t in await needs(db_session, bob)] == [row.id]

    # 处理人在任务页评论：以他的身份交回 AI 员工接着做。
    await service.comment(db_session, row, bob, "权限开好了")
    await execute.resume(db_session, row, bob, "权限开好了")
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_note"] == "权限开好了" and queued.user_id == bob.id
    assert (await _fresh(db_session, row)).principal_user_id == bob.id


async def test_unclear_handler_lets_the_requester_pick_from_suggestions(
    db_engine, db_session, monkeypatch
):
    bot, row, turn, alice, bob, carol = await _started(db_session)
    await agent_tools.invoke(
        db_session,
        row,
        bot,
        "report_stuck",
        {
            "reason": "要有人开数据库写权限",
            "candidate_ids": [str(bob.id), str(carol.id)],
            "todo": "给执行账号开写权限",
            "where": "数据库管理台",
            "human_only": "只有管理员能开权限",
            "human_reason": "account",
        },
        chat_task_id=turn.id,
        base_url="http://localhost",
    )
    await db_session.commit()
    await _run(db_engine, db_session, monkeypatch, f"{row.code} 卡住了：要有人开数据库写权限")

    row = await _fresh(db_session, row)
    assert row.waiting_on["user_id"] == str(alice.id)
    assert row.ask["kind"] == "pick" and row.ask["to_user_id"] == str(alice.id)
    assert [o["label"] for o in row.ask["options"]] == ["bob", "carol", "我来处理"]

    # 需求方指定 bob：交到 bob 手上，还不唤起 AI 员工。
    await execute.answer(
        db_session,
        row,
        alice,
        ask_id=row.ask["id"],
        option=f"{service.CANDIDATE}{bob.id}",
        text="",
        channel="web",
    )
    await db_session.commit()
    row = await _fresh(db_session, row)
    assert row.ask["kind"] == "handle" and row.ask["to_user_id"] == str(bob.id)
    assert row.ask["human_only"] == "要本人账号或权限：只有管理员能开权限"
    assert row.ask["steps"] == {"todo": "给执行账号开写权限", "where": "数据库管理台"}
    assert row.waiting_on["user_id"] == str(bob.id)
    assert await _queued(db_session, row) == []

    # bob 写了一句补充：交回 AI 员工接着做。
    await execute.answer(
        db_session,
        row,
        bob,
        ask_id=row.ask["id"],
        option=service.OTHER,
        text="已加白名单",
        channel="feishu",
    )
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_note"] == "bob补充：已加白名单"


async def test_stuck_decision_shows_the_choices_instead_of_handled(
    db_engine, db_session, monkeypatch
):
    bot, row, turn, alice, bob, _ = await _started(db_session)
    invalid = await agent_tools.invoke(
        db_session,
        row,
        bot,
        "report_stuck",
        {"reason": "要 bob 定旧数据留不留", "handler_id": str(bob.id), "choices": ["保留", "保留"]},
        chat_task_id=turn.id,
        base_url="http://localhost",
    )
    assert invalid["error"] == "invalid_arguments"
    await agent_tools.invoke(
        db_session,
        row,
        bot,
        "report_stuck",
        {"reason": "要 bob 定旧数据留不留", "handler_id": str(bob.id), "choices": ["保留", "删掉"]},
        chat_task_id=turn.id,
        base_url="http://localhost",
    )
    await db_session.commit()
    await _run(db_engine, db_session, monkeypatch, f"{row.code} 卡住了：要 bob 定旧数据留不留")

    row = await _fresh(db_session, row)
    assert row.ask["kind"] == "handle" and row.ask["to_user_id"] == str(bob.id)
    assert [o["label"] for o in row.ask["options"]] == ["保留", "删掉"]

    await execute.answer(
        db_session,
        row,
        bob,
        ask_id=row.ask["id"],
        option=f"{service.CHOICE}2",
        text="等周一",
        channel="feishu",
    )
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_note"] == "bob选了「删掉」：等周一"


async def test_picked_handler_keeps_the_choices(db_engine, db_session, monkeypatch):
    bot, row, turn, alice, bob, carol = await _started(db_session)
    await agent_tools.invoke(
        db_session,
        row,
        bot,
        "report_stuck",
        {
            "reason": "要人定旧数据留不留",
            "candidate_ids": [str(bob.id), str(carol.id)],
            "choices": ["保留", "删掉"],
        },
        chat_task_id=turn.id,
        base_url="http://localhost",
    )
    await db_session.commit()
    await _run(db_engine, db_session, monkeypatch, f"{row.code} 卡住了：要人定旧数据留不留")
    row = await _fresh(db_session, row)
    assert row.ask["kind"] == "pick"
    await execute.answer(
        db_session,
        row,
        alice,
        ask_id=row.ask["id"],
        option=f"{service.CANDIDATE}{bob.id}",
        text="",
        channel="web",
    )
    await db_session.commit()
    row = await _fresh(db_session, row)
    assert [o["label"] for o in row.ask["options"]] == ["保留", "删掉"]


async def test_a_policy_refusal_is_named_on_the_task_and_not_retried(
    db_engine, db_session, monkeypatch
):
    """被模型拒答的一轮多半先写了几句进度：任务上写的是拒答，不是那几句；重来也一样，不自动重来。"""
    bot, row, _, _, _, _ = await _started(db_session)
    (await db_session.get(RelayServer, bot.relay_server_id)).model_provider = "codex"
    relay = fake_relay.FakeRelay("codex_refused_text")
    done, _ = await _run(db_engine, db_session, monkeypatch, "", relay)
    assert done.status == "failed" and done.error_code == "model_refused"

    row = await _fresh(db_session, row)
    assert row.status == "waiting"
    assert row.waiting_on["human_text"].startswith("卡住了：被模型安全策略拒答")
    assert await _queued(db_session, row) == []
