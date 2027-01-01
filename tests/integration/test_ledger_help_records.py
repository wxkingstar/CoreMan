"""账本镜像：AI 员工互相求助、向同事求助、人工求助和接口任务在任务页上怎么记。"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import client_session_key
from coreman.core.chat import chat_logs
from coreman.core.chat.chat_logs import ChatLogEntry
from coreman.core.db.models import (
    ApiClient,
    ApiTask,
    Bot,
    BotCollaboration,
    BotCollaborationRoute,
    BotHumanPartner,
    Escalation,
    HumanCollaboration,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.work_tasks import ledger, view
from tests.integration.worker_helpers import seed_bot

GROUP = "oc_group"
QUESTION = "上周退货率是多少？\n要按渠道拆开"


async def _people(session: AsyncSession) -> tuple[Bot, User, User]:
    bot, _, _ = await seed_bot(session)
    bot.platform = "feishu"
    alice = User(login_name="alice", display_name="爱丽丝")
    bob = User(login_name="bob", display_name="鲍勃")
    session.add_all([alice, bob])
    await session.flush()
    return bot, alice, bob


async def _turn(session: AsyncSession, bot: Bot, key: str, **fields: Any) -> Task:
    turn = Task(bot_id=bot.id, kind="chat", payload={}, session_key=key, **fields)
    session.add(turn)
    await session.flush()
    return turn


async def _route(session: AsyncSession, bot: Bot) -> BotCollaborationRoute:
    helper = Bot(
        bot_key="data_bot",
        platform="feishu",
        name="数据助手",
        created_by=bot.created_by,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir="/data/skills/data_bot",
        credentials_enc=bot.credentials_enc,
        env_vars_enc=bot.env_vars_enc,
    )
    session.add(helper)
    await session.flush()
    route = BotCollaborationRoute(
        source_bot_id=bot.id,
        target_bot_id=helper.id,
        chat_id=GROUP,
        tenant_key="tenant",
        source_open_id="oa",
        target_open_id="ob",
        source_union_id="ua",
        target_union_id="ub",
        enabled=True,
    )
    session.add(route)
    await session.flush()
    return route


def _bot_help(
    route: BotCollaborationRoute, turn: Task, user_id: uuid.UUID, **fields: Any
) -> BotCollaboration:
    return BotCollaboration(
        **{
            "route_id": route.id,
            "source_task_id": turn.id,
            "origin_user_id": user_id,
            "origin_platform_user_id": "ou_alice",
            "source_session_key": turn.session_key,
            "source_relay_session_id": uuid.uuid4(),
            "source_relay_id": uuid.uuid4(),
            "question": QUESTION,
            "status": "waiting_helper",
            "expires_at": datetime.now(UTC) + timedelta(minutes=5),
            **fields,
        }
    )


async def _synced(session: AsyncSession, ref: str) -> WorkTask | None:
    """同步一轮（和调度器一样单独提交），再重新读出那条记录。"""
    await session.commit()
    await ledger.sync(session, datetime.now(UTC))
    await session.commit()
    row: WorkTask | None = await session.scalar(
        select(WorkTask).where(WorkTask.origin_ref == ref).execution_options(populate_existing=True)
    )
    return row


async def test_help_between_ai_employees_hangs_under_the_task_it_came_from(
    db_session: AsyncSession,
) -> None:
    bot, alice, _ = await _people(db_session)
    route = await _route(db_session, bot)
    root = WorkTask(title="写周报", status="in_progress")
    db_session.add(root)
    await db_session.flush()
    root.root_id = root.id
    step = WorkTask(
        title="算退货率", status="in_progress", parent_id=root.id, root_id=root.id, depth=1
    )
    db_session.add(step)
    await db_session.flush()
    inside = _bot_help(route, await _turn(db_session, bot, f"work:{step.code}"), alice.id)
    # 普通群聊里的求助不属于哪件任务。
    outside = _bot_help(route, await _turn(db_session, bot, GROUP), alice.id, status="requested")
    db_session.add_all([inside, outside])
    await db_session.flush()

    mirror = await _synced(db_session, f"bot_help:{inside.id}")
    assert mirror is not None and mirror.status == "in_progress" and mirror.closed_at is None
    assert mirror.title == "求助：上周退货率是多少？" and mirror.brief == QUESTION
    assert (mirror.parent_id, mirror.root_id, mirror.depth) == (step.id, root.id, 2)
    assert (mirror.requester_bot_id, mirror.assignee_bot_id) == (bot.id, route.target_bot_id)
    assert mirror.principal_user_id == alice.id and mirror.chat_id == GROUP
    said = await db_session.scalar(
        select(WorkTaskEvent.human_text).where(WorkTaskEvent.work_task_id == mirror.id)
    )
    assert said == "销售向数据助手求助"
    other = await _synced(db_session, f"bot_help:{outside.id}")
    assert other is not None and other.status == "in_progress"
    assert (other.parent_id, other.root_id, other.depth) == (None, None, 0)

    # 答复了：记录跟着完成，一句话去掉 Markdown 记号，答复原文留给后面的任务当背景。
    inside.status, inside.response = "completed", "**3.2%**，比上周低"
    outside.status, outside.error = "failed", "对方处理失败"
    mirror = await _synced(db_session, f"bot_help:{inside.id}")
    assert mirror is not None and mirror.status == "done" and mirror.closed_at is not None
    assert mirror.summary == "3.2%，比上周低" and mirror.digest == "**3.2%**，比上周低"
    other = await _synced(db_session, f"bot_help:{outside.id}")
    assert other is not None and other.status == "cancelled"
    assert other.summary == "没完成：对方处理失败"
    # 重复同步只更新那两条，不会再多记。
    mirrored = await db_session.scalars(select(WorkTask.id).where(WorkTask.origin_ref.is_not(None)))
    assert len(list(mirrored)) == 2


@pytest.mark.parametrize(
    ("status", "shown", "said"),
    [
        ("completed", "done", "已答复"),
        # 没有写下原因的，至少说清停在哪一步。
        ("timed_out", "cancelled", "没完成：timed_out"),
    ],
)
async def test_help_between_ai_employees_that_ended_without_words_still_says_how(
    db_session: AsyncSession, status: str, shown: str, said: str
) -> None:
    bot, alice, _ = await _people(db_session)
    route = await _route(db_session, bot)
    row = _bot_help(route, await _turn(db_session, bot, GROUP), alice.id, status=status)
    db_session.add(row)
    await db_session.flush()
    mirror = await _synced(db_session, f"bot_help:{row.id}")
    assert mirror is not None and (mirror.status, mirror.summary) == (shown, said)


async def _ask_person(
    session: AsyncSession, bot: Bot, alice: User, bob: User, **fields: Any
) -> HumanCollaboration:
    partner = BotHumanPartner(source_bot_id=bot.id, user_id=bob.id)
    session.add(partner)
    await session.flush()
    turn = await _turn(session, bot, "oc_any")
    row = HumanCollaboration(
        **{
            "partner_id": partner.id,
            "bot_id": bot.id,
            "helper_user_id": bob.id,
            "helper_platform_user_id": "ou_bob",
            "source_task_id": turn.id,
            "origin_kind": "chat",
            "origin_user_id": alice.id,
            "origin_platform_user_id": "ou_alice",
            "origin_chat_id": "oc_any",
            "channel": "direct",
            "question": "薪资条上的扣款是哪来的？\n是不是社保",
            "status": "waiting",
            "expires_at": datetime.now(UTC) + timedelta(hours=1),
            **fields,
        }
    )
    session.add(row)
    await session.flush()
    return row


@pytest.mark.parametrize(
    ("kind", "chat_type"),
    [
        pytest.param("chat", "single", id="private-chat"),
        pytest.param("cron", "cron", id="scheduled"),
        # 定时任务一律不抄，哪怕记下的会话是群。
        pytest.param("cron", "group", id="scheduled-for-a-group"),
    ],
)
async def test_private_questions_to_a_colleague_are_recorded_without_their_words(
    db_session: AsyncSession, kind: str, chat_type: str
) -> None:
    bot, alice, bob = await _people(db_session)
    row = await _ask_person(
        db_session,
        bot,
        alice,
        bob,
        origin_kind=kind,
        origin_chat_type=chat_type,
        # 刚建好、还没确认送到的，也算在等他。
        status="pending",
    )
    ref = f"human_help:{row.id}"

    async def everyone_sees() -> str:
        """任务页所有成员都能打开：给页面的整份数据里都不能有原话。"""
        mirror = await db_session.scalar(select(WorkTask).where(WorkTask.origin_ref == ref))
        shown = json.dumps(
            await view.detail(db_session, mirror, None), ensure_ascii=False, default=str
        )
        assert "薪资" not in shown and "社保" not in shown and "公积金" not in shown
        return shown

    mirror = await _synced(db_session, ref)
    assert mirror is not None and mirror.title == "向鲍勃求助" and mirror.brief == ""
    assert mirror.status == "waiting" and mirror.waiting_on is not None
    assert mirror.waiting_on["human_text"] == "等鲍勃在飞书里回复"
    assert mirror.assignee_user_id == bob.id and mirror.principal_user_id == alice.id
    assert "销售向鲍勃求助" in await everyone_sees()

    row.status, row.response = "answered", "是公积金补缴"
    mirror = await _synced(db_session, ref)
    assert mirror is not None and mirror.status == "done" and mirror.summary == "已答复"
    await everyone_sees()


@pytest.mark.parametrize("mark", ["solo_group", "private_log", "chat_log"])
async def test_help_asked_where_only_the_asker_is_present_is_recorded_without_words(
    db_session: AsyncSession, mark: str
) -> None:
    """单人群按私聊：向同事、向 AI 员工求助都只记谁找谁，任务页上看不到问题和答复。"""
    bot, alice, bob = await _people(db_session)
    route = await _route(db_session, bot)
    row = await _ask_person(
        db_session, bot, alice, bob, origin_chat_type="group", origin_chat_id=GROUP
    )
    asked = await _turn(db_session, bot, GROUP)
    for task_id in (row.source_task_id, asked.id):
        if mark == "chat_log":
            entry = ChatLogEntry(
                bot_id=bot.id,
                bot_key=bot.bot_key,
                platform="feishu",
                chat_type="group",
                message_type="text",
                status="success",
                request_at=datetime.now(UTC),
                task_id=task_id,
                private=True,
            )
            assert await chat_logs.insert_turn(db_session, entry)
        else:
            source = await db_session.get(Task, task_id)
            assert source is not None
            source.payload = {mark: True}
    peer = _bot_help(route, asked, alice.id, question=row.question)
    db_session.add(peer)
    await db_session.flush()
    refs = {f"human_help:{row.id}": "向鲍勃求助", f"bot_help:{peer.id}": "向数据助手求助"}

    async def check(status: str) -> None:
        for ref, title in refs.items():
            mirror = await _synced(db_session, ref)
            assert mirror is not None and (mirror.title, mirror.status) == (title, status)
            assert not mirror.digest
            shown = json.dumps(
                await view.detail(db_session, mirror, None), ensure_ascii=False, default=str
            )
            assert "薪资" not in shown and "社保" not in shown and "公积金" not in shown

    for ref in refs:
        assert await _synced(db_session, ref) is not None
    row.status, row.response = "answered", "是公积金补缴"
    peer.status, peer.response = "completed", "是公积金补缴"
    await check("done")


# 答复到了，还没接着往下做、正在接着做、做完了，都算答复了。
@pytest.mark.parametrize("answered", ["answered", "resuming", "completed"])
async def test_questions_asked_in_a_group_are_recorded_in_full(
    db_session: AsyncSession, answered: str
) -> None:
    bot, alice, bob = await _people(db_session)
    work = WorkTask(title="对账", status="in_progress")
    db_session.add(work)
    await db_session.flush()
    turn = await _turn(db_session, bot, f"work:{work.code}")
    row = await _ask_person(
        db_session,
        bot,
        alice,
        bob,
        origin_chat_type="group",
        origin_chat_id=GROUP,
        source_task_id=turn.id,
        question=QUESTION,
    )
    ref = f"human_help:{row.id}"
    mirror = await _synced(db_session, ref)
    assert mirror is not None and mirror.title == "问：上周退货率是多少？"
    assert mirror.brief == QUESTION and mirror.chat_id == GROUP
    assert mirror.parent_id == work.id and mirror.status == "waiting"
    detail = await db_session.scalar(
        select(WorkTaskEvent.agent_detail).where(WorkTaskEvent.work_task_id == mirror.id)
    )
    assert detail == {"question": QUESTION}
    row.status, row.response = answered, "3.2%"
    mirror = await _synced(db_session, ref)
    assert mirror is not None and (mirror.status, mirror.summary) == ("done", "3.2%")


@pytest.mark.parametrize(
    ("error", "said"),
    [
        ("1 小时内未收到答复", "没完成：1 小时内未收到答复"),
        (None, "没完成：timed_out"),
    ],
)
async def test_an_unanswered_question_to_a_colleague_is_closed_with_the_reason(
    db_session: AsyncSession, error: str | None, said: str
) -> None:
    bot, alice, bob = await _people(db_session)
    row = await _ask_person(db_session, bot, alice, bob, origin_chat_type="single")
    ref = f"human_help:{row.id}"
    await _synced(db_session, ref)
    row.status, row.error = "timed_out", error
    mirror = await _synced(db_session, ref)
    assert mirror is not None and mirror.status == "cancelled" and mirror.waiting_on is None
    assert mirror.summary == said


async def test_one_unrecordable_row_does_not_stop_the_others(db_session: AsyncSession) -> None:
    bot, alice, bob = await _people(db_session)
    route = await _route(db_session, bot)
    now = datetime.now(UTC)
    # 发起人的账号不在库里：这条记录写不进去。它最新，排在同一类的最前面处理。
    broken = _bot_help(route, await _turn(db_session, bot, "a"), uuid.uuid4(), created_at=now)
    fine = _bot_help(
        route,
        await _turn(db_session, bot, "b"),
        alice.id,
        question="库存还有多少？",
        created_at=now - timedelta(minutes=1),
    )
    db_session.add_all([broken, fine])
    await db_session.flush()
    later = await _ask_person(db_session, bot, alice, bob, origin_chat_type="single")

    recorded = await _synced(db_session, f"bot_help:{fine.id}")
    assert recorded is not None and recorded.title == "求助：库存还有多少？"
    refs = select(WorkTask.origin_ref).where(WorkTask.origin_ref.is_not(None))
    assert set(await db_session.scalars(refs)) == {f"bot_help:{fine.id}", f"human_help:{later.id}"}
    # 数据补好后，下一轮接着记上。
    broken.origin_user_id = alice.id
    recorded = await _synced(db_session, f"bot_help:{broken.id}")
    assert recorded is not None and recorded.status == "in_progress"


async def _api_task(
    session: AsyncSession, bot: Bot, user: User, *, status: str = "queued", **fields: Any
) -> ApiTask:
    if await session.get(ApiClient, "watch") is None:
        session.add(ApiClient(app_key="watch", name="监控系统", secret_enc="x"))
    turn = await _turn(session, bot, "oc", status=status, error_code=fields.pop("error_code", None))
    row = ApiTask(
        **{
            "id": uuid.uuid4(),
            "client_key": "watch",
            "user_id": user.id,
            "bot_id": bot.id,
            "prompt": "## 排查告警\n看一下磁盘",
            "target": "chat",
            "chat_id": GROUP,
            "task_id": turn.id,
            **fields,
        }
    )
    session.add(row)
    return row


async def test_group_api_tasks_keep_their_words_and_silent_ones_no_group(
    db_session: AsyncSession,
) -> None:
    bot, alice, _ = await _people(db_session)
    in_group = await _api_task(db_session, bot, alice)
    mirror = await _synced(db_session, f"api:{in_group.id}")
    assert mirror is not None and mirror.title == "排查告警" and mirror.chat_id == GROUP
    assert mirror.brief == "## 排查告警\n看一下磁盘" and mirror.status == "in_progress"

    # 静默执行的没有群：会话键不能当成群编号写上去。
    key = uuid.uuid4()
    silent = await _api_task(
        db_session, bot, alice, id=key, chat_id=client_session_key(key), silent=True
    )
    mirror = await _synced(db_session, f"api:{silent.id}")
    assert mirror is not None and mirror.title == "排查告警" and mirror.chat_id is None


@pytest.mark.parametrize(
    ("status", "error_code", "said"),
    [
        ("failed", "relay_unreachable", "没做完：relay_unreachable"),
        ("cancelled", None, "没做完：cancelled"),
        ("timed_out", None, "没做完：timed_out"),
    ],
)
async def test_an_api_task_that_did_not_finish_says_why(
    db_session: AsyncSession, status: str, error_code: str | None, said: str
) -> None:
    bot, alice, _ = await _people(db_session)
    api = await _api_task(db_session, bot, alice, status=status, error_code=error_code)
    mirror = await _synced(db_session, f"api:{api.id}")
    assert mirror is not None and mirror.status == "cancelled" and mirror.closed_at is not None
    assert mirror.summary == said


async def test_an_api_task_waiting_for_quota_is_shown_as_waiting(db_session: AsyncSession) -> None:
    bot, alice, _ = await _people(db_session)
    api = await _api_task(db_session, bot, alice, quota_waiting_since=datetime.now(UTC))
    mirror = await _synced(db_session, f"api:{api.id}")
    assert mirror is not None and mirror.status == "waiting" and mirror.waiting_on is not None
    assert mirror.waiting_on["human_text"] == "等运行时额度恢复"


@pytest.mark.parametrize(
    ("status", "resolution", "shown", "said"),
    [
        ("cancelled", None, "cancelled", "已取消"),
        ("expired", "expired", "cancelled", "没人回复，已过期"),
        ("completed", "agent", "done", "已答复"),
        ("completed", "offline", "done", "对方不在，已改线下处理"),
    ],
)
async def test_a_human_escalation_is_followed_from_the_queue_to_its_end(
    db_session: AsyncSession, status: str, resolution: str | None, shown: str, said: str
) -> None:
    bot, _, bob = await _people(db_session)
    db_session.add(ApiClient(app_key="skill", name="技能", secret_enc="x"))
    await db_session.flush()
    row = Escalation(
        escalation_id="e1",
        owner_client_key="skill",
        request_fingerprint="f",
        to_platform_user_id="ou_bob",
        bot_id=bot.id,
        to_user_id=bob.id,
        notify_platform="feishu_bot",
        question="要不要回滚？",
        status="queued",
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
    )
    db_session.add(row)
    await db_session.flush()
    ref = f"escalation:{row.id}"
    mirror = await _synced(db_session, ref)
    assert mirror is not None and mirror.status == "waiting" and mirror.waiting_on is not None
    assert mirror.waiting_on["human_text"] == "排队等前一条求助结束"
    # 对方回了、还没收尾：不再写在等他。
    row.status = "replied"
    mirror = await _synced(db_session, ref)
    assert mirror is not None and mirror.status == "in_progress" and mirror.waiting_on is None
    row.status, row.resolution = status, resolution
    mirror = await _synced(db_session, ref)
    assert mirror is not None and (mirror.status, mirror.summary) == (shown, said)
    assert mirror.closed_at is not None
