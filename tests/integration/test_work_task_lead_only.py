"""只有牵头的调度员能做的事，和它自己也不能做错的地方：改负责人和截止、处理子任务、约时间、拉人。

退回时什么都不能变：不动别人的任务，不发消息，不留下半截的改动。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select

from coreman.core.config import reset_settings_cache
from coreman.core.db.models import (
    BotAllowedUser,
    OutboxItem,
    Task,
    User,
    UserIdentity,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools
from tests.integration.test_work_task_acceptance import Dev, dev  # noqa: F401  dev 是夹具
from tests.integration.test_work_task_batches import _live
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_group_create import _person
from tests.integration.test_work_task_group_manage import _group, _use
from tests.integration.test_work_task_group_owners import _discussion
from tests.integration.test_work_task_watch import _gate, _send


async def _facts(db_session, *rows: WorkTask) -> list[Any]:
    """这几件事现在的样子，加上一共有几件事、发了几条消息、排了几轮。"""
    out: list[Any] = []
    for row in rows:
        await db_session.refresh(row)
        events = select(func.count()).where(WorkTaskEvent.work_task_id == row.id)
        out.append(
            (
                row.status,
                row.summary,
                row.goal_kind,
                row.owners,
                row.principal_user_id,
                row.principal_pinned,
                row.due_at,
                row.ask,
                row.waiting_on,
                await db_session.scalar(events),
            )
        )
    for model in (WorkTask, OutboxItem, Task):
        out.append(await db_session.scalar(select(func.count()).select_from(model)))
    return out


async def _refused(
    db_session, row, bot, cipher, turn, name: str, args: dict[str, Any], says: str, *also: WorkTask
) -> None:
    before = await _facts(db_session, row, *also)
    result = await _use(db_session, row, bot, cipher, turn, name, args)
    # 写错了的：不结束这一轮，改了能再交。
    assert result.get("error") == "invalid_arguments" and result["stop"] is False, result
    assert says in result["message"]
    assert await _facts(db_session, row, *also) == before


async def _give(db_session, row, lead, cipher, turn, bot) -> WorkTask:
    made = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "create_task",
        {
            "title": "改退货页面",
            "brief": "两步提交",
            "assignee": {"type": "bot", "id": str(bot.id)},
        },
    )
    assert made.get("code"), made
    return await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))


# ---- 改类型、技术负责人、截止，在群里 @ 人 -----------------------------------------------------


@pytest.mark.parametrize("whose", ["subtask", "handed_on"])
@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"goal_kind": "operation"}, "goal_kind 只有牵头的调度员"),
        ({"tech_owner_id": "alice"}, "tech_owner_id 只有牵头任务群的调度员"),
        ({"due_at": "2026-12-05T18:00:00+08:00"}, "due_at 只有牵头的调度员"),
        ({"notify_user_id": "alice", "human_text": "报告出来了"}, "notify_user_id 只有牵头"),
    ],
    ids=["kind", "tech_owner", "deadline", "notify"],
)
async def test_an_employee_that_does_not_lead_cannot_change_the_task(
    db_session, monkeypatch: pytest.MonkeyPatch, whose, change, says
):
    """拆给他的那一件，和整件转交给他、已经不由调度员牵头的，都改不了。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    mine = await _give(db_session, row, lead, cipher, turn, staff[0])
    if whose == "handed_on":
        mine.status, mine.waiting_on = "done", None
        row.assignee_bot_id, mine = staff[0].id, row
    await db_session.commit()
    people = {"alice": str(alice.id)}
    args = {"detail": "x", **{k: people.get(v, v) for k, v in change.items()}}
    # 上级那件的负责人、代表人、截止也都不能变。
    also = () if mine is row else (row,)
    await _refused(db_session, mine, staff[0], cipher, turn, "update_task", args, says, *also)


async def test_the_lead_itself_is_told_what_it_wrote_wrong(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    gone = await _person(db_session, "gone")
    gone.status = "disabled"
    quiet = User(login_name="quiet", display_name="quiet", email="quiet@example.test")
    db_session.add(quiet)
    await db_session.commit()
    ping = {"human_text": "报告出来了"}
    for change, says in (
        ({"goal_kind": "research"}, "goal_kind 要是 operation 或 development"),
        ({"tech_owner_id": str(gone.id)}, "不是在职同事"),
        ({"tech_owner_id": str(uuid.uuid4())}, "不是在职同事"),
        ({"due_at": "周五下班前"}, "due_at 要是 ISO 8601 时间"),
        ({"due_at": "2026-12-05T18:00:00"}, "due_at 要带时区"),
        ({"notify_user_id": str(quiet.id), **ping}, "quiet没有飞书身份，@ 不到他"),
        ({"notify_user_id": str(gone.id), **ping}, "不存在或未启用"),
    ):
        await _refused(
            db_session, row, lead, cipher, turn, "update_task", {"detail": "x", **change}, says
        )
    # 写对了的照改：带时区的截止换成同一时刻存下来。
    done = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "update_task",
        {"detail": "x", "due_at": "2026-12-05T18:00:00+08:00", "goal_kind": "operation"},
    )
    assert done["ok"], done
    await db_session.refresh(row)
    assert row.due_at == datetime(2026, 12, 5, 10, tzinfo=UTC) and row.goal_kind == "operation"


async def test_nobody_is_mentioned_when_the_task_has_no_group(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """牵头的事不是从群里发起的：没有群可发，@ 人当场退回，不留一条发不出去的消息。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    row.chat_id = None
    await db_session.commit()
    args = {"detail": "x", "human_text": "报告出来了", "notify_user_id": str(alice.id)}
    says = "notify_user_id 只有牵头"
    await _refused(db_session, row, lead, cipher, turn, "update_task", args, says)


# ---- 取消、重启、记完成子任务 -----------------------------------------------------------------

TOOLS = [
    ("cancel_task", {"reason": "不做了"}),
    ("restart_task", {"note": "接着做"}),
    ("resolve_task", {"result": "他在群里答复了"}),
]


def _open_for(tool: str, staff, alice) -> dict[str, Any]:
    """这个工具真的动得了的一件事：记完成的在人手里，另外两个在 AI 员工手里。"""
    if tool == "resolve_task":
        return {"assignee_user_id": alice.id}
    return {"assignee_bot_id": staff[0].id}


@pytest.mark.parametrize("whose", ["another_task", "deeper"])
@pytest.mark.parametrize(("tool", "args"), TOOLS, ids=[t for t, _ in TOOLS])
async def test_a_wrong_code_never_touches_someone_elses_task(
    db_session, monkeypatch: pytest.MonkeyPatch, tool, args, whose
):
    """编号写错一位：同一位调度员牵头的另一件事下面的、自己这件事隔了一层的，都不动。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    if whose == "another_task":
        above = WorkTask(
            title="别的团队的事",
            status="in_progress",
            source="agent",
            principal_user_id=bob.id,
            assignee_bot_id=lead.id,
            dispatcher_bot_id=lead.id,
        )
        db_session.add(above)
        await db_session.flush()
        above.root_id = above.id
    else:
        above = await _give(db_session, row, lead, cipher, turn, staff[1])
    theirs = WorkTask(
        title="别人派出去的",
        status="in_progress",
        source="agent",
        principal_user_id=bob.id,
        parent_id=above.id,
        root_id=above.root_id,
        depth=above.depth + 1,
        **_open_for(tool, staff, alice),
    )
    db_session.add(theirs)
    await db_session.flush()
    below = WorkTask(
        title="它下面的一步",
        status="waiting",
        source="agent",
        principal_user_id=bob.id,
        assignee_bot_id=staff[1].id,
        parent_id=theirs.id,
        root_id=above.root_id,
        depth=theirs.depth + 1,
    )
    db_session.add(below)
    await db_session.commit()
    says = f"{theirs.code} 不是这件事直接派出的子任务"
    given = {"code": theirs.code, **args}
    await _refused(db_session, row, lead, cipher, turn, tool, given, says, above, theirs, below)
    # 根本没有的编号也一样。
    nothing = {"code": "T-999999", **args}
    await _refused(db_session, row, lead, cipher, turn, tool, nothing, "T-999999 不是这件事")


@pytest.mark.parametrize("status", ["done", "cancelled"])
@pytest.mark.parametrize(("tool", "args"), TOOLS, ids=[t for t, _ in TOOLS])
async def test_a_finished_subtask_keeps_its_result(
    db_session, monkeypatch: pytest.MonkeyPatch, tool, args, status
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    child = WorkTask(
        title="查退货率",
        status=status,
        source="agent",
        summary="上周退货率 4.2%",
        closed_at=utcnow(),
        principal_user_id=bob.id,
        parent_id=row.id,
        root_id=row.id,
        depth=1,
        **_open_for(tool, staff, alice),
    )
    db_session.add(child)
    await db_session.commit()
    says = f"{child.code} 已经结束了"
    given = {"code": child.code, **args}
    await _refused(db_session, row, lead, cipher, turn, tool, given, says, child)


# ---- 登记等待 ---------------------------------------------------------------------------------


async def test_a_wait_that_makes_no_sense_is_sent_back(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    child = await _give(db_session, row, lead, cipher, turn, staff[0])
    # 另一件已经做完了：只要还有一件没结果，就不能转去等审批。
    ready = await _give(db_session, row, lead, cipher, turn, staff[1])
    ready.status, ready.waiting_on, ready.summary = "done", None, "文案定了"
    await db_session.commit()
    far = (utcnow() + timedelta(days=7, hours=1)).isoformat()
    for args, says in (
        ({"wake_at": far}, "wake_at 最多 7 天以后"),
        ({"wake_at": "明天"}, "wake_at 要写成带时区的时间"),
        ({"wake_on": "both"}, "wake_on 要是 all 或 any"),
        ({"seen": 30}, "seen 只在做线上验收时写"),
    ):
        await _refused(db_session, row, lead, cipher, turn, "wait_for", args, says, child)
    # 还有子任务没结果：转去等审批的话，子任务的结果没人看。
    await _refused(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "wait_for_approval",
        {"what": "等安全组批端口"},
        "还有子任务或问题没结果：用 wait_for 等它们",
        child,
    )
    near = utcnow() + timedelta(days=6, hours=23)
    args = {"wake_at": near.isoformat(), "wake_on": "all"}
    assert (await _use(db_session, row, lead, cipher, turn, "wait_for", args))["ok"]
    assert datetime.fromisoformat(row.waiting_on["wake_at"]) == near
    assert row.waiting_on["wake_on"] == "all" and row.waiting_on["codes"] == [child.code]


@pytest.mark.usefixtures("runtime_settings")
async def test_checks_are_not_waited_for_when_nobody_would_report_them(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """平台没接收 GitHub 事件：登记了也永远等不到，当场说清，这件事不停下。"""
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "")
    reset_settings_cache()
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    before = await _facts(db_session, row)
    pr = "https://github.com/acme/shop/pull/7"
    result = await _use(db_session, row, lead, cipher, turn, "wait_for_ci", {"pr_url": pr})
    assert result["error"] == "refused" and "照旧自己看 CI" in result["message"]
    assert await _facts(db_session, row) == before
    # 配上接收事件的密钥就能登记，轮到核对写的是不是 PR 地址。
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "hook-secret")
    reset_settings_cache()
    result = await _use(db_session, row, lead, cipher, turn, "wait_for_ci", {"pr_url": "nope"})
    assert result["error"] == "invalid_arguments"


async def test_someone_watching_a_release_can_still_wait_for_a_subtask(dev: Dev):  # noqa: F811
    """做线上验收的员工等的是自己拆出去的一件：没写看到多少次，不当成来约下次再看。"""
    await _gate(dev)
    await _live(dev, PR)
    child = await _send(dev)
    me = dev.staff[0]
    made = await agent_tools.invoke(
        dev.db,
        child,
        me,
        "create_task",
        {
            "title": "查接口日志",
            "brief": "看近一小时的报错",
            "assignee": {"type": "bot", "id": str(dev.staff[1].id)},
        },
        chat_task_id=dev.turn.id,
        base_url="https://coreman.example.com",
    )
    assert made.get("code"), made
    waited = await agent_tools.invoke(
        dev.db,
        child,
        me,
        "wait_for",
        {},
        chat_task_id=dev.turn.id,
        base_url="https://coreman.example.com",
    )
    assert waited.get("ok"), waited
    assert child.waiting_on["codes"] == [made["code"]] and not child.waiting_on.get("wake_at")


# ---- 只读排查 ---------------------------------------------------------------------------------


async def _reported(db_session, monkeypatch):
    """alice 在任务群里报了个问题，这一轮是讨论汇总。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    row.owners = {**row.owners, "requirement": {"id": str(bob.id), "name": "bob"}}
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    talk = await _discussion(db_session, row, alice, [alice])
    plan = {
        "summary": "alice 说首页图片打不开",
        "plan": "派员工只读查图片来源",
        "reporter": str(alice.id),
    }
    return lead, cipher, alice, bob, row, talk, plan


async def test_a_reporter_who_cannot_use_the_lead_gets_a_card_instead(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """以他的身份交回的那一轮一开始就会被拒，群里没有任何回应：改成发确认卡。"""
    lead, cipher, alice, bob, row, talk, plan = await _reported(db_session, monkeypatch)
    db_session.add(BotAllowedUser(bot_id=lead.id, user_id=bob.id))
    await db_session.commit()
    args = {**plan, "readonly": True}
    says = "alice不在你的可用名单里：去掉 readonly，改用确认卡"
    await _refused(db_session, row, lead, cipher, talk, "propose_plan", args, says)

    asked = await _use(db_session, row, lead, cipher, talk, "propose_plan", plan)
    assert asked.get("code"), asked
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    assert child.ask["to_user_id"] == str(alice.id) and "图片打不开" in child.brief


async def test_a_reporter_without_a_chat_identity_is_not_acted_for(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, row, talk, plan = await _reported(db_session, monkeypatch)
    await db_session.execute(delete(UserIdentity).where(UserIdentity.user_id == alice.id))
    await db_session.commit()
    args = {**plan, "readonly": True}
    says = "他的飞书身份：去掉 readonly，改用确认卡"
    await _refused(db_session, row, lead, cipher, talk, "propose_plan", args, says)


# ---- 往任务群里拉人 ---------------------------------------------------------------------------


async def test_one_person_who_cannot_join_is_named_and_nobody_is_added(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    gone = await _person(db_session, "gone")
    gone.status = "disabled"
    quiet = User(login_name="quiet", display_name="quiet", email="quiet@example.test")
    db_session.add(quiet)
    # 这件事以 bob 的身份做，他用不了这位员工。
    db_session.add(BotAllowedUser(bot_id=staff[1].id, user_id=alice.id))
    await db_session.commit()
    ok = str(carol.id)
    for ids, says in (
        ([], "ids 要是 find_assignees 返回的 id 列表"),
        (ok, "ids 要是 find_assignees 返回的 id 列表"),
        ([ok, 7], "ids 要是 find_assignees 返回的 id 列表"),
        ([ok] * (agent_tools.ADD_MAX + 1), f"ids 一次最多 {agent_tools.ADD_MAX} 个"),
        ([ok, "carol"], "carol 不是 find_assignees 返回的 id"),
        ([ok, str(gone.id)], "gone的账号没有启用；去掉这位再试"),
        ([ok, str(quiet.id)], "quiet没有飞书身份，拉不进群；去掉这位再试"),
        ([ok, str(staff[1].id)], f"代表人不在「{staff[1].name}」的可用名单里；去掉这位再试"),
        ([str(lead.id)], "ids 里没有要拉的人"),
    ):
        await _refused(db_session, row, lead, cipher, turn, "add_to_group", {"ids": ids}, says)
        assert fake.calls == [], ids  # 一位也没有拉
    # 正好到上限的照收，写重了的只拉一次。
    ids = [ok] * agent_tools.ADD_MAX
    added = await _use(db_session, row, lead, cipher, turn, "add_to_group", {"ids": ids})
    assert added["added"] == ["carol"]
    assert [call["json"] for call in fake.calls] == [{"id_list": ["ou_carol"]}]
