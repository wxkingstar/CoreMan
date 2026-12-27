"""调度员派活的边界：谁能派给谁、为什么叫不动、同一句话拆出的几件事与补充说明带了什么。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.bus import instances, tasks
from coreman.core.chat import dispatch
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    BotAllowedUser,
    InboundEvent,
    Task,
    WorkTask,
)
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_group_dispatch import (
    _dispatch_turn,
    _person,
    _staff_id,
    _web_task,
    another_bot,
    dispatcher_bot,
    plan,
)
from tests.integration.test_group_observe import CHAT, say
from tests.integration.worker_helpers import MASTER, build_ctx


async def allow_only(session, bot, *people):
    session.add_all([BotAllowedUser(bot_id=bot.id, user_id=person.id) for person in people])
    await session.commit()


async def fresh(session, row):
    return await session.get(WorkTask, row.id, populate_existing=True)


async def turns_of(session, row):
    """这件任务排给员工的执行回合。"""
    return list(
        await session.scalars(
            select(Task)
            .where(Task.session_key == dispatch.work_session_key(row.code))
            .order_by(Task.id)
        )
    )


async def group_task(session, dispatcher, assignee, principal, **fields):
    """群里派出去、还开着的一件事。"""
    values = {
        "title": "查退货率",
        "status": "in_progress",
        "source": "dispatch",
        "platform": "feishu",
        "chat_id": CHAT,
        "assignee_bot_id": assignee.id,
        "dispatcher_bot_id": dispatcher.id,
        "requester_user_id": principal.id,
        "principal_user_id": principal.id,
        "tracked": True,
    }
    row = WorkTask(**{**values, **fields})
    session.add(row)
    await session.flush()
    row.root_id = row.root_id or row.id
    await session.commit()
    return row


async def decide(session, dispatcher, decision, *, speaker, pid, name="李四", live=True):
    """`speaker` 在群里说了一句，调度员据此作出 `decision`；返回要回在群里的那一行。"""
    mid = f"om-{pid}-{decision.action}"
    await say(session, dispatcher, mid, decision.note or decision.task_code, user=pid)
    event_id = await session.scalar(
        select(InboundEvent.id).where(InboundEvent.platform_msg_id == mid)
    )
    _, line = await dispatch.record(
        session,
        plan=decision,
        dispatcher=dispatcher,
        chat_id=CHAT,
        event_id=event_id,
        requester_id=speaker.id if speaker else None,
        requester_name=name,
        staff=[],
        decision_id=None,
        chat_task_id=1,
        live=live,
        requester_pid=pid,
    )
    await session.commit()
    return line


async def run_next(db_engine, session):
    """员工认领并跑下一轮；返回结束后的回合与收到请求的假运行时。"""
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    await session.commit()
    turn = await tasks.claim(session, lane="normal", instance_id="worker-test")
    await session.commit()
    assert turn is not None
    relay = FakeRelay("normal")
    ctx = build_ctx(db_engine, turn, relay_client_factory=lambda _r: relay.client())
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    return await session.get(Task, turn.id, populate_existing=True), relay


# ---------------------------------------------------------------- 可用名单


async def test_only_employees_the_speaker_may_use_are_offered(db_session, monkeypatch):
    """设了可用名单的员工，名单外的人（含认不出的人）说话时不出现在可派名录里。"""

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/is_in_chat"):
            return httpx.Response(200, json={"code": 0, "data": {"is_in_chat": True}})
        return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(**kw, transport=httpx.MockTransport(answer))
    )
    boss = await dispatcher_bot(db_session, "on")
    boss.credentials_enc = Cipher(MASTER).encrypt(
        json.dumps({"app_id": "cli_demo", "app_secret": "s"}), CREDENTIALS_AAD
    )
    await db_session.commit()
    await another_bot(db_session, boss, "open_bot", "公共助手")
    finance = await another_bot(db_session, boss, "finance_bot", "财务助手")
    asker = await _person(db_session, "u1", "张三")
    accountant = await _person(db_session, "u2", "李四")
    await allow_only(db_session, finance, accountant)

    async def offered(user_id):
        staff, unverified = await dispatch.employees(
            db_session, boss, CHAT, user_id, Cipher(MASTER)
        )
        assert unverified == []
        return {e.key for e in staff}

    assert await offered(asker.id) == {"open_bot"}
    assert await offered(None) == {"open_bot"}
    assert await offered(accountant.id) == {"open_bot", "finance_bot"}


@pytest.mark.parametrize("case", ["not_listed", "listed", "unrestricted"])
async def test_adding_to_a_task_does_not_get_around_the_employees_user_list(
    db_engine, db_session, case
):
    """补充会换成补充的人的身份做：他不在执行员工的名单里，这一轮就不做，并在任务上说清楚。"""
    boss = await dispatcher_bot(db_session, "on")
    finance = await another_bot(db_session, boss, "finance_bot", "财务助手")
    owner = await _person(db_session, "u1", "张三")
    other = await _person(db_session, "u2", "李四")
    if case == "unrestricted":
        # 它自己没设名单，人人可用；别的员工的名单管不到它。
        await allow_only(db_session, boss, owner)
    else:
        await allow_only(db_session, finance, owner, *([other] if case == "listed" else []))
    row = await group_task(db_session, boss, finance, owner)
    await decide(
        db_session,
        boss,
        dispatch.Plan(action="append", task_code=row.code, note="顺便把明细发我"),
        speaker=other,
        pid="u2",
    )
    done, relay = await run_next(db_engine, db_session)
    row = await fresh(db_session, row)
    if case != "not_listed":
        assert done.status == "succeeded" and len(relay.requests) == 1
        return
    assert (done.status, done.error_code) == ("failed", "work_unavailable")
    assert relay.requests == []
    assert row.status == "waiting" and row.waiting_on["kind"] == "human"
    assert "代表人不在执行员工的可用名单里" in row.waiting_on["human_text"]


async def test_a_queued_note_is_refused_when_its_speaker_is_off_the_list(db_engine, db_session):
    """甲的补充还在排队，代表人又换成了乙：甲那一轮仍以甲的身份做，所以照样查甲在不在名单。"""
    boss = await dispatcher_bot(db_session, "on")
    finance = await another_bot(db_session, boss, "finance_bot", "财务助手")
    owner = await _person(db_session, "u1", "张三")
    other = await _person(db_session, "u2", "李四")
    await allow_only(db_session, finance, owner)
    row = await group_task(db_session, boss, finance, owner)
    await decide(
        db_session,
        boss,
        dispatch.Plan(action="append", task_code=row.code, note="顺便把明细发我"),
        speaker=other,
        pid="u2",
    )
    row = await fresh(db_session, row)
    assert row.principal_user_id == other.id
    row.principal_user_id = owner.id
    await db_session.commit()

    done, relay = await run_next(db_engine, db_session)
    assert (done.status, done.error_code) == ("failed", "work_unavailable")
    assert relay.requests == []
    row = await fresh(db_session, row)
    assert "说话的人不在执行员工的可用名单里" in row.waiting_on["human_text"]


# ---------------------------------------------------------------- 叫不动时说明原因


@pytest.mark.parametrize(
    ("case", "said"),
    [
        ("unknown_speaker", "认不出是谁叫"),
        ("absent_employee", "指派给的员工不在这个群里"),
        ("mirrored", "是自动记下的记录，要在原处处理"),
    ],
)
async def test_live_dispatcher_explains_the_other_reasons_it_cannot_start_a_task(
    db_engine, db_session, monkeypatch, case, said
):
    holder = {}

    async def prepare(bot):
        if case == "unknown_speaker":
            # 群里说话的 u1 没有平台账号；任务指派给调度员，不拦就会悄无声息。
            holder["task"] = await _web_task(db_session, bot.id, requester="u9", principal="u9")
        elif case == "absent_employee":
            away = await another_bot(db_session, bot, "away_bot", "不在群的助手")
            holder["task"] = await _web_task(db_session, away.id)
        else:
            now = datetime.now(UTC)
            holder["task"] = await _web_task(
                db_session,
                await _staff_id(db_session, "data_bot"),
                status="in_progress",
                origin_ref="api:demo",
                claimed_at=now,
            )
        holder["before"] = holder["task"].status, holder["task"].principal_user_id

    _, _, stream, decision, _, _ = await _dispatch_turn(
        db_engine,
        db_session,
        monkeypatch,
        "",
        mode="on",
        prepare=prepare,
        text_factory=lambda: f"做一下 {holder['task'].code}",
        answer_factory=lambda: plan(action="adopt", task_code=holder["task"].code),
    )
    task = await fresh(db_session, holder["task"])
    assert task.code in stream.final_text and said in stream.final_text
    assert decision.outcome == "dispatch_adopt"
    assert (task.status, task.principal_user_id) == holder["before"]
    assert task.dispatcher_bot_id is None and await turns_of(db_session, task) == []


@pytest.mark.parametrize("case", ["missing", "trial"])
async def test_starting_a_task_that_does_not_exist_is_said_so(db_session, case):
    """编号对不上任何任务，或只是旁听时记下、从没交出去的：都说不存在。"""
    boss = await dispatcher_bot(db_session, "on")
    owner = await _person(db_session, "u1", "张三")
    trial = await group_task(db_session, boss, boss, owner, status="shadow")
    code = trial.code if case == "trial" else "T-999999"
    order = dispatch.Plan(action="adopt", task_code=code)
    assert await decide(db_session, boss, order, speaker=owner, pid="u1") == f"{code} 不存在"
    trial = await fresh(db_session, trial)
    assert trial.status == "shadow" and await turns_of(db_session, trial) == []


@pytest.mark.parametrize("case", ["missing", "mirrored"])
async def test_a_dispatcher_on_trial_keeps_the_reason_to_itself(db_session, case):
    """试运行只记录、不出声：叫不动的原因也不往群里说。"""
    boss = await dispatcher_bot(db_session, "shadow")
    owner = await _person(db_session, "u1", "张三")
    row = await _web_task(db_session, boss.id, origin_ref="api:demo")
    order = dispatch.Plan(action="adopt", task_code=row.code if case == "mirrored" else "T-999999")
    assert await decide(db_session, boss, order, speaker=owner, pid="u1", live=False) is None
    assert await turns_of(db_session, row) == []


async def test_a_disabled_member_cannot_start_a_task(db_session):
    """说话之后账号被停用：不能再以他的身份开工。"""
    boss = await dispatcher_bot(db_session, "on")
    speaker = await _person(db_session, "u1", "张三")
    row = await _web_task(db_session, boss.id, requester="u9", principal="u9")
    speaker.status = "disabled"
    await db_session.commit()
    order = dispatch.Plan(action="adopt", task_code=row.code)
    line = await decide(db_session, boss, order, speaker=speaker, pid="u1")
    assert line == f"认不出是谁叫 {row.code} 开工的，没法以他的身份去做"
    row = await fresh(db_session, row)
    assert (row.status, row.claimed_at) == ("todo", None)
    assert row.principal_user_id != speaker.id and await turns_of(db_session, row) == []


# ---------------------------------------------------------------- 派活与补充的细节


async def test_tasks_split_from_one_message_point_at_each_other(db_engine, db_session, monkeypatch):
    holder = {}

    async def prepare(bot):
        owner = await _person(db_session, "u1", "张三")
        holder["old"] = await group_task(db_session, bot, bot, owner, status="done")

    def answer():
        first = {"title": "查上周退货率", "assignee": "data_bot", "related": [holder["old"].code]}
        return plan(
            action="create",
            tasks=[first, {"title": "给看板加白名单", "assignee": "ops_bot", "track": True}],
        )

    await _dispatch_turn(
        db_engine,
        db_session,
        monkeypatch,
        "",
        mode="on",
        prepare=prepare,
        answer_factory=answer,
    )
    rows = await db_session.scalars(
        select(WorkTask).where(WorkTask.id != holder["old"].id).order_by(WorkTask.id)
    )
    data, ops = rows.all()
    # 调度员自己标的相关任务留着，另外互相挂上；不把自己算进去。
    assert data.related_codes == [holder["old"].code, ops.code]
    assert ops.related_codes == [data.code]


@pytest.mark.parametrize(
    ("speaker", "ask", "pinned", "left"),
    [
        ("u2", {"kind": "handle"}, False, False),
        ("u3", {"kind": "handle"}, False, True),
        # 批准只认点击：他在群里说了话，卡也还在。
        ("u2", {"kind": "approve", "action": "导出明细", "holds": True}, False, True),
        # 代表人锁定时别人说的只算讨论，还没有结论，卡留着。
        ("u2", {"kind": "handle"}, True, True),
    ],
    ids=["asked_person", "someone_else", "approval", "discussion"],
)
async def test_the_asked_person_speaking_up_withdraws_his_card(
    db_session, speaker, ask, pinned, left
):
    boss = await dispatcher_bot(db_session, "on")
    helper = await another_bot(db_session, boss, "data_bot", "数据助手")
    owner = await _person(db_session, "u1", "张三")
    asked = await _person(db_session, "u2", "李四")
    await _person(db_session, "u3", "王五")
    row = await group_task(
        db_session,
        boss,
        helper,
        owner,
        status="waiting",
        principal_pinned=pinned,
        waiting_on={"kind": "human", "user_id": str(asked.id), "human_text": "等李四给口径"},
        ask={"id": "ask-1", "to_user_id": str(asked.id), "reason": "口径怎么算", **ask},
    )
    await decide(
        db_session,
        boss,
        dispatch.Plan(action="append", task_code=row.code, note="按签收单数算"),
        speaker=await _person(db_session, speaker, ""),
        pid=speaker,
    )
    row = await fresh(db_session, row)
    assert (row.ask is not None) is left
    # 不管卡还在不在，说的话都交给了执行员工。
    (turn,) = await turns_of(db_session, row)
    assert "按签收单数算" in turn.payload["work_note"]


async def test_the_lead_is_told_what_is_already_waiting_for_approval(db_session):
    """牵头的事下面有在等审批的：有人来问时一并告诉它在等什么，并立刻叫人复查。"""
    boss = await dispatcher_bot(db_session, "on")
    helper = await another_bot(db_session, boss, "data_bot", "数据助手")
    owner = await _person(db_session, "u1", "张三")
    goal = await group_task(db_session, boss, boss, owner, title="订单与仓储对接")
    before = datetime.now(UTC)
    checked = (before - timedelta(hours=1)).isoformat()
    later = (before + timedelta(hours=1)).isoformat()
    child = await group_task(
        db_session,
        boss,
        helper,
        owner,
        title="申请库存库只读权限",
        parent_id=goal.id,
        root_id=goal.id,
        status="waiting",
        waiting_on={
            "kind": "approval",
            "human_text": "等审批",
            "approval": {"what": "库存库只读权限", "checked_at": checked, "next_at": later},
        },
    )
    await decide(
        db_session,
        boss,
        dispatch.Plan(action="append", task_code=goal.code, note="现在到哪一步了"),
        speaker=owner,
        pid="u1",
        name="张三",
    )
    (turn,) = await turns_of(db_session, goal)
    note = turn.payload["work_note"]
    assert note.startswith("现在到哪一步了")
    assert f"{child.code}「申请库存库只读权限」：在等「库存库只读权限」" in note
    child = await fresh(db_session, child)
    recheck = datetime.fromisoformat(child.waiting_on["approval"]["next_at"])
    assert before <= recheck <= datetime.now(UTC)
