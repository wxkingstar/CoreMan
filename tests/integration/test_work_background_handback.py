"""任务的一轮开了后台任务：走后台阶段，主回合不定结果，收尾时把最后的结论交回任务。

子任务的一轮（`work_silent`）不给任何人回复：续出的回合、卡片与收尾通知都不发到聊天里，
结果交回牵头的任务。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import background_runs
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import (
    BackgroundRun,
    Bot,
    ChatLog,
    OutboxItem,
    RelayServer,
    Task,
    User,
    UserReached,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
)
from coreman.core.work_tasks import agent_tools, execute, view
from coreman.runtime.worker.background_watch import (
    BackgroundHandbackHandler,
    BackgroundWatchHandler,
)
from tests.fakes.fake_relay import DONE, USAGE, _chunk, _text
from tests.integration.test_background_runs import (
    DEADLINE,
    OWNER,
    LiveRelay,
    bg_task,
    claim_task,
    feishu_bot,
    feishu_task,
    main_turn_with_background,
    outbox_items,
    plain_turn,
    run_chat,
    runtime,
    system_task,
)
from tests.integration.worker_helpers import build_ctx

BASE = "http://localhost"


async def _owner(session: AsyncSession) -> User:
    user = await session.scalar(select(User).where(User.login_name == "owner"))
    assert user is not None
    return user


async def _subtask(session: AsyncSession, bot: Bot) -> tuple[WorkTask, WorkTask]:
    """牵头的任务在等一件派给这位员工的子任务；子任务不出声地开工。"""
    owner = await _owner(session)
    root = WorkTask(
        title="订单对接",
        status="waiting",
        source="web",
        requester_user_id=owner.id,
        requester_name="owner",
        principal_user_id=owner.id,
        assignee_bot_id=bot.id,
        tracked=True,
    )
    session.add(root)
    await session.flush()
    root.root_id = root.id
    child = WorkTask(
        title="跑回归",
        status="todo",
        source="web",
        requester_user_id=owner.id,
        requester_name="owner",
        principal_user_id=owner.id,
        assignee_bot_id=bot.id,
        parent_id=root.id,
        root_id=root.id,
        review_required=False,
    )
    session.add(child)
    await session.flush()
    root.waiting_on = {"kind": "task", "codes": [child.code], "human_text": "等子任务"}
    await execute.start(
        session, child, bot=bot, trigger="subtask", triggered_by={"name": "owner"}, silent=True
    )
    await session.commit()
    return root, child


async def _start_turn(session: AsyncSession, child: WorkTask) -> Task:
    turn = await session.scalar(
        select(Task).where(Task.session_key == work_session_key(child.code), Task.kind == "chat")
    )
    assert turn is not None and turn.payload["work_silent"] is True
    return await claim_task(session, turn.id)


async def _watch(engine: AsyncEngine, session: AsyncSession, bot: Bot, run: BackgroundRun, attach):
    relay = LiveRelay(attaches=[attach])
    t = await system_task(session, bot, background_runs.WATCH_KIND, {"run_id": run.id})
    await BackgroundWatchHandler().run(build_ctx(engine, t, relay_client_factory=relay.client))


async def _hand_back(engine: AsyncEngine, session: AsyncSession, bot: Bot, run: BackgroundRun):
    queued = await session.scalar(
        select(Task).where(Task.kind == background_runs.HANDBACK_KIND, Task.status == "queued")
    )
    assert queued is not None and queued.payload == {"run_id": run.id}
    t = await claim_task(session, queued.id, lane=queued.lane)
    await BackgroundHandbackHandler().run(build_ctx(engine, t))
    assert (await tasks.get(session, t.id)).status == "succeeded"


async def _fresh(session: AsyncSession, row: WorkTask) -> WorkTask:
    fresh = await session.scalar(
        select(WorkTask).where(WorkTask.id == row.id).execution_options(populate_existing=True)
    )
    assert fresh is not None
    return fresh


async def _chat_replies(session: AsyncSession) -> list[OutboxItem]:
    return [
        i
        for i in await outbox_items(session)
        if "markdown" in i.payload or "_background_card" in i.payload
    ]


async def test_silent_subtask_turn_hands_its_background_result_back_to_the_lead(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await feishu_bot(db_session)
    root, child = await _subtask(db_session, bot)
    turn = await _start_turn(db_session, child)
    relay = LiveRelay(chats=[main_turn_with_background()])
    await run_chat(db_engine, turn, relay)

    # 子任务的一轮也开后台阶段：主回合说完「在等」就收尾，进程交给平台看着。
    [body] = relay.bodies("/v1/chat/completions")
    assert body["live_owner"] == OWNER and body["live_deadline"] > datetime.now(UTC).timestamp()
    assert (await tasks.get(db_session, turn.id)).status == "succeeded"
    run = (await db_session.execute(select(BackgroundRun))).scalar_one()
    assert run.silent is True and run.handback is True and run.origin_task_id == turn.id
    # 主回合那句「已在后台开始」不是结果：子任务还在做，运行记录仍是运行中，牵头的还在等。
    child = await _fresh(db_session, child)
    assert child.status == "in_progress"
    work_run = await db_session.scalar(
        select(WorkTaskRun).where(WorkTaskRun.chat_task_id == turn.id)
    )
    assert work_run is not None and work_run.status == "running" and work_run.ended_at is None
    assert (await _fresh(db_session, root)).status == "waiting"
    # 任务页不把它当成「上一轮结束了却没人在做」。
    stalled = await view.stalled_of(db_session, [child], datetime.now(UTC) + timedelta(hours=1))
    assert stalled == {}

    # 后台任务做完、续出的回合写了结论：不发到聊天里（没有卡片、没有 @ 谁），记下交回。
    await _watch(
        db_engine,
        db_session,
        bot,
        run,
        [
            runtime({"background_tasks": [bg_task("a", "completed"), bg_task("b")]}),
            _text("a 跑完了，还在等 b"),
            _chunk(None, usage=USAGE),
            runtime({"turn_end": {"merged": False}}),
            runtime({"background_tasks": [bg_task("b", "completed")]}),
            _text(f"{child.code} 完成：回归全部通过"),
            _chunk(None, usage=USAGE),
            runtime({"turn_end": {"merged": False}}),
            runtime(
                {"background_end": {"state": "finished", "tasks": [bg_task("b", "completed")]}}
            ),
            DONE,
        ],
    )
    await db_session.refresh(run)
    assert run.state == "finished" and run.result_text == f"{child.code} 完成：回归全部通过"
    assert await _chat_replies(db_session) == []

    await _hand_back(db_engine, db_session, bot, run)
    child = await _fresh(db_session, child)
    assert child.status == "done" and child.summary == "回归全部通过"
    await db_session.refresh(work_run)
    assert work_run.status == "done" and work_run.ended_at is not None
    # 子任务有了结果：牵头的任务接着做。
    resumed = await db_session.scalar(
        select(Task).where(Task.session_key == work_session_key(root.code), Task.status == "queued")
    )
    assert resumed is not None and resumed.payload["work_trigger"] == "resume"


async def test_silent_background_phase_is_not_taken_for_the_owners_private_chat(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """不出声的一轮会话号是占位的 `work:<任务编号>`：后台收尾补的对话记录不能把它记成本人的
    私聊，否则之后发给他的私聊通知都投到这个不存在的会话，他真来私聊也纠正不了。"""
    bot, _ = await feishu_bot(db_session)
    owner = await _owner(db_session)
    _, child = await _subtask(db_session, bot)
    turn = await _start_turn(db_session, child)
    await run_chat(db_engine, turn, LiveRelay(chats=[main_turn_with_background()]))
    run = (await db_session.execute(select(BackgroundRun))).scalar_one()
    await _watch(
        db_engine,
        db_session,
        bot,
        run,
        [
            _text(f"{child.code} 完成：回归全部通过"),
            runtime({"turn_end": {"merged": False}}),
            runtime(
                {"background_end": {"state": "finished", "tasks": [bg_task("b", "completed")]}}
            ),
            DONE,
        ],
    )
    tail = await db_session.scalar(select(ChatLog).order_by(ChatLog.id.desc()).limit(1))
    assert tail is not None and tail.message_content == "（后台任务）"
    assert (tail.user_id, tail.chat_id) == (owner.id, work_session_key(child.code))
    assert (await db_session.scalars(select(UserReached))).all() == []

    # 他真来私聊：记下的是真实会话。
    message = await feishu_task(db_session, bot, "在吗", chat_id="oc_dm")
    await run_chat(db_engine, message, LiveRelay(chats=[plain_turn()]))
    reached = await db_session.get(UserReached, (bot.id, owner.id))
    assert reached is not None and reached.platform_chat_id == "oc_dm"


async def test_silent_subtask_that_runs_out_of_time_is_handed_back_as_unfinished(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await feishu_bot(db_session)
    root, child = await _subtask(db_session, bot)
    turn = await _start_turn(db_session, child)
    await run_chat(db_engine, turn, LiveRelay(chats=[main_turn_with_background()]))
    run = (await db_session.execute(select(BackgroundRun))).scalar_one()
    await _watch(
        db_engine,
        db_session,
        bot,
        run,
        [
            _text("还在等回归"),
            runtime({"turn_end": {"merged": False}}),
            runtime({"background_end": {"state": "expired", "tasks": [bg_task("b", "stopped")]}}),
            DONE,
        ],
    )
    await db_session.refresh(run)
    assert run.state == "expired"
    # 不出声的一轮没有人可告诉：不发到期通知，结局随结果交回。
    assert await _chat_replies(db_session) == []
    await _hand_back(db_engine, db_session, bot, run)
    child = await _fresh(db_session, child)
    assert child.status not in ("done", "in_progress")
    event = await db_session.scalar(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == child.id, WorkTaskEvent.chat_task_id == turn.id)
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    assert event is not None and event.human_text.startswith("后台任务到了时限还没做完")
    assert "还在等回归" in event.agent_detail["reply"]


async def test_cancelling_the_subtask_closes_its_background_phase(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await feishu_bot(db_session)
    root, child = await _subtask(db_session, bot)
    turn = await _start_turn(db_session, child)
    await run_chat(db_engine, turn, LiveRelay(chats=[main_turn_with_background()]))
    run = (await db_session.execute(select(BackgroundRun))).scalar_one()

    root = await _fresh(db_session, root)
    root.dispatcher_bot_id = bot.id  # 调度员牵头的事才能取消它派出的子任务
    await db_session.flush()
    await agent_tools.cancel_task(db_session, root, bot, {"code": child.code, "reason": "不做了"})
    await db_session.commit()
    await db_session.refresh(run)
    assert run.state == "stopped" and run.close_reason == "user"
    close = await db_session.scalar(
        select(Task).where(Task.kind == background_runs.CONTROL_KIND, Task.status == "queued")
    )
    assert close is not None and close.payload["action"] == "close"
    # 交回时任务已取消：不改任务，运行记录记为取消。
    await _hand_back(db_engine, db_session, bot, run)
    assert (await _fresh(db_session, child)).status == "cancelled"
    work_run = await db_session.scalar(
        select(WorkTaskRun).where(WorkTaskRun.chat_task_id == turn.id)
    )
    assert work_run is not None and work_run.status == "cancelled"


async def test_next_silent_turn_waits_for_the_background_phase_instead_of_joining(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await feishu_bot(db_session)
    root, child = await _subtask(db_session, bot)
    turn = await _start_turn(db_session, child)
    await run_chat(db_engine, turn, LiveRelay(chats=[main_turn_with_background()]))
    run = (await db_session.execute(select(BackgroundRun))).scalar_one()

    child = await _fresh(db_session, child)
    await execute.start(
        db_session, child, bot=bot, trigger="patrol", triggered_by={"name": "owner"}, silent=True
    )
    await db_session.commit()
    second = await db_session.scalar(
        select(Task).where(
            Task.session_key == work_session_key(child.code),
            Task.status == "queued",
            Task.kind == "chat",
        )
    )
    assert second is not None
    second = await claim_task(db_session, second.id)
    relay = LiveRelay()
    await run_chat(db_engine, second, relay)
    # 没有写进那个进程，也没有另起进程：排队等后台阶段收尾。
    assert relay.bodies("/v1/chat/completions") == []
    held = await tasks.get(db_session, second.id)
    assert held.status == "queued" and held.payload["background_hold"] == str(run.id)


async def test_task_turn_that_already_submitted_is_settled_by_the_main_turn(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await feishu_bot(db_session)
    root, child = await _subtask(db_session, bot)
    turn = await _start_turn(db_session, child)

    class Submitting(LiveRelay):
        async def _handle(self, request):  # type: ignore[no-untyped-def]
            if request.url.path == "/v1/chat/completions":
                # 主回合里已经用 submit_result 交付过：以它为准，不留到后台阶段收尾。
                from coreman.core.db.session import make_session_factory

                async with make_session_factory(db_engine)() as session:
                    row = await session.get(WorkTask, child.id)
                    assert row is not None
                    session.add(
                        WorkTaskEvent(
                            work_task_id=row.id,
                            kind="submitted",
                            actor_type="bot",
                            human_text="交付",
                            agent_detail={"result": "已交付"},
                            chat_task_id=turn.id,
                        )
                    )
                    await session.commit()
            return await super()._handle(request)

    await run_chat(db_engine, turn, Submitting(chats=[main_turn_with_background()]))
    run = (await db_session.execute(select(BackgroundRun))).scalar_one()
    assert run.handback is False and run.silent is True
    child = await _fresh(db_session, child)
    assert child.status == "done" and child.summary == "已交付"


async def test_handback_skips_runs_without_a_held_result(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay_row = await feishu_bot(db_session)
    run = BackgroundRun(
        bot_id=bot.id,
        session_key="oc_chat",
        relay_session_id=bot.id,
        origin_task_id=1,
        owner_platform_user_id=OWNER,
        node_id=relay_row.runtime_node_id,
        relay_server_id=relay_row.id,
        platform="feishu",
        chat_id="oc_chat",
        chat_type="single",
        deadline=datetime.fromtimestamp(DEADLINE, UTC),
        state="finished",
    )
    db_session.add(run)
    await db_session.commit()
    t = await system_task(db_session, bot, background_runs.HANDBACK_KIND, {"run_id": run.id})
    await BackgroundHandbackHandler().run(build_ctx(db_engine, t))
    done = await tasks.get(db_session, t.id)
    assert done.status == "succeeded" and done.result == {"outcome": "skipped"}
    assert isinstance(relay_row, RelayServer)


async def test_task_turn_in_the_principals_chat_still_reports_and_hands_back(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """出声的任务轮次：续出的回合照常回复在原消息下，结论同样等收尾时交回任务。"""
    bot, _ = await feishu_bot(db_session)
    owner = await _owner(db_session)
    db_session.add(UserReached(bot_id=bot.id, user_id=owner.id, platform_chat_id="oc_dm"))
    row = WorkTask(
        title="跑回归",
        status="todo",
        source="web",
        requester_user_id=owner.id,
        requester_name="owner",
        principal_user_id=owner.id,
        assignee_bot_id=bot.id,
        review_required=False,
    )
    db_session.add(row)
    await db_session.flush()
    row.root_id = row.id
    await execute.start(db_session, row, bot=bot, trigger="web", triggered_by={"name": "owner"})
    await db_session.commit()
    turn = await db_session.scalar(
        select(Task).where(Task.session_key == work_session_key(row.code), Task.kind == "chat")
    )
    assert turn is not None and turn.payload["work_silent"] is False
    turn = await claim_task(db_session, turn.id)
    await run_chat(db_engine, turn, LiveRelay(chats=[main_turn_with_background()]))
    run = (await db_session.execute(select(BackgroundRun))).scalar_one()
    assert run.silent is False and run.handback is True
    assert (await _fresh(db_session, row)).status == "in_progress"

    await _watch(
        db_engine,
        db_session,
        bot,
        run,
        [
            _text(f"{row.code} 完成：回归全部通过"),
            runtime({"turn_end": {"merged": False}}),
            runtime(
                {"background_end": {"state": "finished", "tasks": [bg_task("a", "completed")]}}
            ),
            DONE,
        ],
    )
    replies = [i for i in await outbox_items(db_session) if i.dedupe_key.startswith("bg-turn:")]
    assert len(replies) == 1 and "回归全部通过" in replies[0].payload["markdown"]
    await _hand_back(db_engine, db_session, bot, run)
    row = await _fresh(db_session, row)
    assert row.status == "done" and row.summary == "回归全部通过"
