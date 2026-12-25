"""调度员牵头的事里请人批准：没人点时有人管，打字不算同意，合并和发布只认合并卡、发布卡。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from coreman.core.chat import dispatch
from coreman.core.db.models import OutboxItem, Task, WorkTaskEvent, WorkTaskRun
from coreman.core.work_tasks import approval, due, execute, flow, nudges, patrol, progress, service
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_approval import (
    PLAN,
    _answer,
    _child,
    _ends,
    _queued,
    _use,
)
from tests.integration.test_work_task_progress import (
    BASE,
    GROUP,
    _finish,
    _mark_sent,
    _progress_items,
    _setup,
    _subtask,
)

MERGE = PLAN | {"action": "合并 PR #12 到默认分支"}


async def _lead_turn(db_session, root, lead) -> Task:
    turn = Task(
        bot_id=lead.id,
        kind="chat",
        session_key=f"work:{root.code}",
        status="running",
        payload={},
    )
    db_session.add(turn)
    await db_session.commit()
    return turn


async def _started(db_session, child, helper) -> Task:
    """员工开始做这件子任务。"""
    (turn,) = await _queued(db_session, child)
    turn.status = "running"
    child.status, child.waiting_on = "in_progress", None
    await db_session.commit()
    return turn


async def _idle(db_session, *rows) -> None:
    """这几件事排着的、在跑的回合都结束了。"""
    for row in rows:
        await db_session.execute(
            update(WorkTaskRun).where(WorkTaskRun.work_task_id == row.id).values(status="waiting")
        )
        await db_session.execute(
            update(Task).where(Task.session_key == f"work:{row.code}").values(status="succeeded")
        )
    await db_session.commit()


async def _waiting(db_session, titles=("改测试库状态",), plan=PLAN):
    """调度员派出几件子任务、在等结果；第一件做之前请代表人批准。"""
    lead, helper, alice, root = await _setup(db_session)
    turn = await _lead_turn(db_session, root, lead)
    children = []
    for title in titles:
        made = await _use(db_session, root, lead, turn, "create_task", _subtask(helper, title))
        children.append(await _child(db_session, made))
    assert (await _use(db_session, root, lead, turn, "wait_for", {}))["ok"]
    await _idle(db_session, root)
    first = children[0]
    mine = await _started(db_session, first, helper)
    asked = await _use(db_session, first, helper, mine, "request_approval", plan)
    assert asked.get("ok"), asked
    await _ends(db_session, first, helper, mine, f"{first.code} 待确认：{plan['action']}")
    await _idle(db_session, first)
    await db_session.refresh(root)
    return SimpleNamespace(
        lead=lead, helper=helper, alice=alice, root=root, turn=turn, child=first, children=children
    )


async def _asked_ago(db_session, row, minutes: int) -> None:
    """批准卡是几分钟前发的，之前的事都更早。"""
    ago = timedelta(minutes=minutes)
    row.ask = {**row.ask, "created_at": (datetime.now(UTC) - ago).isoformat()}
    await db_session.execute(
        update(WorkTaskEvent).values(created_at=WorkTaskEvent.created_at - ago)
    )
    await db_session.commit()


async def _shown(db_session, root) -> OutboxItem:
    """群里那张进展卡，标成 5 分钟前已经发出去了。"""
    card = (await _progress_items(db_session, root))[-1]
    await _mark_sent(db_session, card, "om_card")
    card.sent_at = datetime.now(UTC) - timedelta(minutes=5)
    await db_session.commit()
    return card


# ---- 没人点 --------------------------------------------------------------------------------


async def test_an_approval_nobody_clicked_is_nudged_once(db_session):
    at = await _waiting(db_session)
    await _shown(db_session, at.root)
    assert await due.remind_asks(db_session, datetime.now(UTC)) == 0
    await _asked_ago(db_session, at.child, 11)
    assert await due.remind_asks(db_session, datetime.now(UTC)) == 1
    await db_session.commit()
    nudge = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("work-task:%:remind"))
    )
    assert nudge.target == {"chat_id": GROUP, "message_id": "om_card"}
    assert nudge.payload["_mention_user_id"] == "ou_alice"
    assert PLAN["action"] in nudge.payload["markdown"]
    assert await due.remind_asks(db_session, datetime.now(UTC) + timedelta(minutes=30)) == 0


async def test_an_approval_shows_up_in_the_persons_message_list(db_session):
    at = await _waiting(db_session)
    await _shown(db_session, at.root)
    assert await nudges.pending_tick(db_session, datetime.now(UTC)) == 1
    feed = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("pending-feed:%"))
    )
    assert feed.target == {"chat_id": GROUP, "user_id": "ou_alice"}
    assert PLAN["action"] in feed.payload["_pending_feed"]["question"]


async def test_the_dispatcher_is_told_once_about_an_approval_nobody_clicked(db_session):
    at = await _waiting(db_session)
    now = datetime.now(UTC)
    assert await patrol.judge(db_session, at.root, now) is None
    await _asked_ago(db_session, at.child, 11)
    assert await patrol.tick(db_session, now) == 1
    await db_session.commit()
    woken = (await _queued(db_session, at.root))[-1]
    note = woken.payload["work_note"]
    assert at.child.code in note and "等alice批准" in note and PLAN["action"] in note
    # 卡片还有效，子任务照旧等他点。
    await db_session.refresh(at.child)
    assert at.child.ask["kind"] == "approve"
    # 调度员看过、接着等：同一张卡不再叫第二次。
    await _use(db_session, at.root, at.lead, at.turn, "wait_for", {"codes": [at.child.code]})
    await _idle(db_session, at.root)
    assert await patrol.tick(db_session, now + timedelta(hours=48)) == 0
    # 改了方案换一张新卡：又没人点，再叫一次。
    at.child.ask = {**at.child.ask, "id": "again"}
    await db_session.commit()
    assert await patrol.tick(db_session, now + timedelta(hours=48)) == 1


async def test_a_paused_goal_does_not_wake_the_dispatcher_for_its_approvals(db_session):
    at = await _waiting(db_session)
    await _asked_ago(db_session, at.child, 60)
    at.root.waiting_on = {"kind": "paused", "human_text": "alice暂停了"}
    await db_session.commit()
    assert await patrol.tick(db_session, datetime.now(UTC)) == 0


async def test_other_results_do_not_wait_for_the_approval(db_session):
    at = await _waiting(db_session, ("改测试库状态", "查退货率"))
    other = at.children[1]
    assert flow.waiting_for_children(at.root)
    await _finish(db_session, other, "退货率 3%")
    (handed,) = await _queued(db_session, at.root)
    note = handed.payload["work_note"]
    assert handed.payload["work_trigger"] == "resume" and "退货率 3%" in note
    # 说明还有哪件在等谁点头，点了由平台交回员工。
    assert at.child.code in note and "等alice批准" in note
    await db_session.refresh(at.child)
    assert at.child.ask["kind"] == "approve"


async def test_asking_for_approval_last_hands_back_what_is_already_done(db_session):
    lead, helper, alice, root = await _setup(db_session)
    turn = await _lead_turn(db_session, root, lead)
    done, asking = [
        await _child(
            db_session,
            await _use(db_session, root, lead, turn, "create_task", _subtask(helper, title)),
        )
        for title in ("查退货率", "改测试库状态")
    ]
    await _use(db_session, root, lead, turn, "wait_for", {"wake_on": "all"})
    await _idle(db_session, root)
    await _finish(db_session, done, "退货率 3%")
    assert await _queued(db_session, root) == []
    mine = await _started(db_session, asking, helper)
    await _use(db_session, asking, helper, mine, "request_approval", PLAN)
    await _ends(db_session, asking, helper, mine, f"{asking.code} 待确认：改状态")
    (handed,) = await _queued(db_session, root)
    assert "退货率 3%" in handed.payload["work_note"]
    # 点了同意：照常交回员工，做完再交回调度员。
    await _answer(db_session, asking, alice, service.APPROVE)
    assert len(await _queued(db_session, asking)) == 1


# ---- 在群里打字说同意 ------------------------------------------------------------------------


async def test_saying_yes_in_the_group_points_to_the_card(db_session):
    at = await _waiting(db_session)
    note = await dispatch._waiting_notes(db_session, at.root, [str(at.alice.id)])
    assert at.child.code in note and "点卡片" in note
    assert "记成完成" not in note
    waiting = await execute.waiting_note(db_session, at.root, "alice说：同意。")
    assert "等alice批准" in waiting and "点卡片" in waiting
    for name, args in (
        ("resolve_task", {"result": "alice同意了"}),
        ("restart_task", {}),
    ):
        refused = await _use(
            db_session, at.root, at.lead, at.turn, name, {"code": at.child.code, **args}
        )
        assert refused["error"] == "invalid_arguments", refused
        assert "点卡片" in refused["message"] and "cancel_task" not in refused["message"]
    await db_session.refresh(at.child)
    assert at.child.ask["kind"] == "approve"


async def test_the_card_comes_back_to_the_bottom_when_the_person_only_talks(db_session):
    at = await _waiting(db_session)
    await _shown(db_session, at.root)
    before = len([i for i in await _progress_items(db_session, at.root) if i.kind == "send"])

    async def says(user: str, *, agreed: bool) -> bool:
        moved = await progress.bring_forward(
            db_session, at.root, [user], agreed=agreed, base_url=BASE
        )
        await db_session.commit()
        return moved

    async def sent(minutes_ago: int) -> OutboxItem:
        """最新那张卡发出去这么久了。"""
        card = [i for i in await _progress_items(db_session, at.root) if i.kind == "send"][-1]
        await _mark_sent(db_session, card, f"om_{card.id}")
        card.sent_at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
        await db_session.commit()
        return card

    alice = str(at.alice.id)
    card = await sent(3)
    # 说话的人不是在等的那位：不挪。说的是别的、卡片才发出几分钟：不跟着他每句话刷。
    assert not await says("someone", agreed=True) and not await says(alice, agreed=False)
    # 打字说了同意：不算数，马上挪到他说的话下面。
    assert await says(alice, agreed=True)
    sends = [i for i in await _progress_items(db_session, at.root) if i.kind == "send"]
    assert len(sends) == before + 1
    assert sends[-1].payload["_progress_previous"]["message_id"] == f"om_{card.id}"
    # 刚挪过、紧接着又说一句：不再发。
    await sent(0)
    assert not await says(alice, agreed=True)
    # 过了一阵他来问进度：卡已经被刷上去了，也挪。
    await sent(11)
    assert await says(alice, agreed=False)
    sends = [i for i in await _progress_items(db_session, at.root) if i.kind == "send"]
    assert len(sends) == before + 2


async def test_asking_how_it_goes_brings_an_ordinary_question_down_too(db_session):
    """不是只认点击的卡：说了「可以」多半就是答复，不急着挪；隔了一阵来催的挪。"""
    lead, _, alice, root = await _setup(db_session)
    turn = await _lead_turn(db_session, root, lead)
    question = {"question": "口径按哪个？", "options": ["A", "B"], "context": "背景"}
    made = await _use(db_session, root, lead, turn, "ask_human", {**question, "must": "only_he"})
    (card,) = [i for i in await _progress_items(db_session, root) if i.kind == "send"]
    await _mark_sent(db_session, card, "om_card")
    for minutes, agreed, moved in ((3, True, False), (11, False, True)):
        card.sent_at = datetime.now(UTC) - timedelta(minutes=minutes)
        await db_session.commit()
        assert moved == await progress.bring_forward(
            db_session, root, [str(alice.id)], agreed=agreed, base_url=BASE
        )
    note = await dispatch._waiting_notes(db_session, root, [str(alice.id)], moved=True)
    assert made["code"] in note and dispatch.ANSWERED_NOTE in note and dispatch.MOVED_NOTE in note
    note = await dispatch._waiting_notes(db_session, root, [str(alice.id)])
    assert dispatch.MOVED_NOTE not in note


async def test_the_dispatcher_can_take_back_an_approval_that_is_not_needed(db_session):
    at = await _waiting(db_session)
    await _shown(db_session, at.root)
    taken = await _use(
        db_session,
        at.root,
        at.lead,
        at.turn,
        "restart_task",
        {"code": at.child.code, "note": "测试库在目标范围内，不用批准，直接做"},
    )
    assert taken.get("ok"), taken
    await db_session.refresh(at.child)
    assert at.child.ask is None
    again = (await _queued(db_session, at.child))[-1]
    assert "测试库在目标范围内" in again.payload["work_note"]
    # 撤回不是批准：员工这一轮看得到没有人批准过。
    assert "没有人批准过" in again.payload["work_note"]
    assert await approval.note(db_session, at.child, at.alice.id) is None


# ---- 合并、发布只认合并卡、发布卡 ----------------------------------------------------------------


async def test_a_subtask_cannot_get_a_merge_approved_with_a_plain_card(db_session):
    lead, helper, alice, root = await _setup(db_session)
    turn = await _lead_turn(db_session, root, lead)
    made = await _use(db_session, root, lead, turn, "create_task", _subtask(helper, "修退货页"))
    await _use(db_session, root, lead, turn, "wait_for", {})
    await _idle(db_session, root)
    child = await _child(db_session, made)
    mine = await _started(db_session, child, helper)
    refused = await _use(db_session, child, helper, mine, "request_approval", MERGE)
    assert refused["error"] == "invalid_arguments" and "submit_result" in refused["message"]
    # 只在回复里写「待确认：合并 …」：也不出批准卡，当场交回调度员去发合并卡。
    await _ends(db_session, child, helper, mine, f"{child.code} 待确认：合并 PR #12 到默认分支")
    assert child.ask is None and child.status == "waiting"
    (handed,) = await _queued(db_session, root)
    assert "合并 PR #12" in handed.payload["work_note"]


async def test_the_dispatcher_cannot_propose_a_merge_to_a_person(db_session):
    lead, helper, alice, root = await _setup(db_session)
    turn = await _lead_turn(db_session, root, lead)
    proposal = MERGE | {"bot_id": str(helper.id)}
    refused = await _use(
        db_session,
        root,
        lead,
        turn,
        "create_task",
        {
            "title": "合并退货页改动",
            "brief": "检查都过了",
            "assignee": {"type": "human", "id": str(alice.id)},
            "proposal": proposal,
        },
    )
    assert refused["error"] == "invalid_arguments" and "ask_human" in refused["message"]
    later = await _use(
        db_session,
        root,
        lead,
        turn,
        "submit_result",
        {
            "result": "退货页改好了",
            "output": "全文",
            "digest": "记要",
            "aftercare": [
                {
                    "kind": "todo",
                    "to_id": str(alice.id),
                    "text": "发布退货页",
                    "proposal": proposal | {"action": "把退货页发布到正式环境"},
                }
            ],
        },
    )
    assert later["error"] == "invalid_arguments" and "ask_human" in later["message"]


async def test_work_given_straight_to_an_employee_cannot_merge_on_a_plain_card(db_session):
    """没有调度员牵头的也一样：普通批准卡不核对放行人，合并、发布要它自己发合并卡、发布卡。"""
    lead, helper, alice, root = await _setup(db_session, source="web")
    turn = await _lead_turn(db_session, root, lead)
    refused = await _use(db_session, root, lead, turn, "request_approval", MERGE)
    assert refused["error"] == "invalid_arguments"
    assert "ask_human" in refused["message"] and "pr_url" in refused["message"]
    note = await _note(db_session, root, lead, alice.id)
    assert "ask_human" in note and "release_repo" in note and "打字" in note


async def _note(db_session, row, bot, user_id) -> str:
    ctx = SimpleNamespace(
        task=SimpleNamespace(id=0, payload={"work_task_id": row.id}), public_base_url=BASE
    )
    intake = SimpleNamespace(
        session_key=f"work:{row.code}",
        chat_type="single",
        bot=bot,
        speaker=SimpleNamespace(user_id=user_id),
    )
    return await work.note(db_session, ctx, intake)


async def test_a_subtask_hands_a_merge_back_unless_the_card_was_already_approved(db_session):
    lead, helper, alice, root = await _setup(db_session)
    turn = await _lead_turn(db_session, root, lead)
    made = await _use(db_session, root, lead, turn, "create_task", _subtask(helper, "修退货页"))
    child = await _child(db_session, made)
    note = await _note(db_session, child, helper, alice.id)
    assert "合并卡" in note and "submit_result" in note and "已在合并卡上同意" not in note
    # 放行人点过合并卡、派它以他的身份去合并：平台写明已经同意了哪个提交，不用再请他批一次。
    asked = await _use(
        db_session,
        root,
        lead,
        turn,
        "ask_human",
        {
            "question": "退货页的列按哪个口径？",
            "options": ["按新口径", "按旧口径"],
            "context": "背景",
            "must": "only_he",
        },
    )
    question = await _child(db_session, asked)
    service.add_event(
        db_session,
        question,
        kind="answer",
        actor_type="human",
        actor_id=str(alice.id),
        human_text="alice：同意合并",
        detail={
            "chosen": "merge_ok",
            "merge": {"pr_url": "https://github.com/acme/web/pull/12", "head": "abcdef1234567"},
        },
    )
    await db_session.commit()
    note = await _note(db_session, child, helper, alice.id)
    assert "alice已在合并卡上同意" in note and "https://github.com/acme/web/pull/12" in note
    assert "abcdef1" in note
    # 别人的身份、或之后已经合并了：不再写。
    assert "已在合并卡上同意" not in await _note(db_session, child, helper, lead.created_by)
    root.delivery = {
        "stage": "merged",
        "history": [
            {
                "stage": "merged",
                "at": (datetime.now(UTC) + timedelta(seconds=5)).isoformat(),
                "url": "https://github.com/acme/web/pull/12",
            }
        ],
    }
    await db_session.commit()
    assert "已在合并卡上同意" not in await _note(db_session, child, helper, alice.id)


async def test_an_approval_never_covers_merging(db_session):
    at = await _waiting(db_session)
    await _answer(db_session, at.child, at.alice, service.APPROVE)
    note = await approval.note(db_session, at.child, at.alice.id)
    assert "只认合并卡" in note
    events = await db_session.scalars(
        select(WorkTaskEvent.kind).where(WorkTaskEvent.work_task_id == at.child.id)
    )
    assert approval.APPROVED in set(events)


@pytest.mark.parametrize(
    "action",
    [
        "合并 PR #12",
        "把 PR 合并到 master",
        "合并 https://github.com/acme/web/pull/12",
        "将 feature/refund 分支合入主干",
        "合并代码到默认分支",
        "merge PR 12 into main",
        "合并并发布这个 PR",
        "把退货页发布到正式环境",
        "发布 web 到生产",
        "部署 v1.2.3 到线上环境",
        "上线这个 PR",
        "把新镜像发到预发",
        "触发 web 的正式发布流程",
        "deploy web to production",
        "把 PR #12 合进 master",
        "把这个分支并入主干",
        "合 PR #12",
        "把退货修复上线",
        "发正式",
        "把退货页上到生产环境",
        "推生产",
        "退货页投产",
        "核对 PR #12 后合并",
        "检查通过后发布到正式环境",
    ],
)
def test_actions_that_merge_or_release_code(action: str):
    assert approval.ships_code(action)


@pytest.mark.parametrize(
    "action",
    [
        "合并两条重复的商品记录",
        "把 12 个订单合并发货",
        "在正式环境上架 12 件商品",
        "把商品上线到店铺",
        "改正式环境的开关配置",
        "把分支部署到测试环境",
        "部署到测试环境，不动正式环境",
        "部署到测试环境并核对线上数据",
        "给 3 位同事开通只读账号",
        "发布一篇公告",
        "删掉测试库 12 条记录",
        "重跑正式环境昨天失败的对账任务",
        "核对 PR #12 的发布结果",
        "核对线上发布结果",
        "解决 PR #12 的合并冲突",
        "盯发布",
        "盯 PR #12 发布到正式环境",
        "合并表格里的单元格",
        "把两个 PR 合并成一个",
        "写 PR #12 的发布说明",
        "在线上发布 12 件商品",
        "综合上个月的改动写周报",
    ],
)
def test_actions_that_do_not_ship_code(action: str):
    assert not approval.ships_code(action)
