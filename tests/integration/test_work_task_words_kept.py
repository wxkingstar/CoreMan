"""他说的话、改的内容、填的凭证交不出去，或带着它们的那一轮又断了：都留着，之后一起交，不用他再说一遍。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from coreman.core.chat import dispatch
from coreman.core.db.models import (
    CredentialRequest,
    InboundEvent,
    RuntimeNode,
    Task,
    User,
    UserIdentity,
    WorkTaskEvent,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import execute, recover, service, turns, wakeups
from tests.integration import test_work_task_notice as notice
from tests.integration.test_work_task_approval import _answer
from tests.integration.test_work_task_github_hooks import _turns
from tests.integration.test_work_task_people import (
    DELIVERED,
    _comment,
    _employee,
    _ends,
    _events,
    _only,
    _opens,
    _tool,
)
from tests.integration.test_work_task_recover import (
    BASE,
    _asked,
    _begin,
    _continue,
    _lead_waits,
    _reap,
)
from tests.integration.test_work_task_results import WORDS, _ready
from tests.integration.test_work_task_stuck import _fresh, _queued, _started
from tests.integration.test_work_task_wakeups import _settle

SAID = "接口地址改成 api.example.com"


# ---- 此刻交不出去 ---------------------


async def test_words_on_a_subtask_are_kept_when_the_lead_cannot_take_them(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    child, before = s.children[0], s.row.principal_user_id
    child.reviewer_user_id = s.alice.id
    s.row.principal_pinned = False  # 说话的人能管整件事：本来以他的身份接着做
    s.lead.enabled = False
    await s.db.commit()
    assert s.alice.id != before and service.can_manage(s.row, s.alice)
    assert not await execute.tell_parent(s.db, child, s.alice, WORDS)
    await s.db.commit()
    await s.db.refresh(s.row)
    assert await _turns(s.db, s.row) == [] and s.row.principal_user_id == before
    (failed,) = await _events(s, "resume_failed")
    assert "alice在子任务上补充的，没能交回" in failed.human_text and "已停用" in failed.human_text
    assert WORDS in failed.agent_detail["note"]

    # 员工恢复之后，下一次叫起来的那一轮做完就交给它，只交一次。
    s.lead.enabled = True
    await execute.start(
        s.db, s.row, bot=s.lead, trigger="patrol", triggered_by={}, note="看一下", silent=True
    )
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await _ends(s, turn, "看过了。")
    (told,) = await _turns(s.db, s.row)
    assert (told.payload["work_trigger"], told.user_id) == ("child_comment", s.alice.id)
    assert told.payload["work_note"].count(WORDS) == 1
    assert child.code in told.payload["work_note"]
    await _opens(s, told, s.alice)
    await _ends(s, told, "知道了。")
    assert all(WORDS not in turn.payload["work_note"] for turn in await _turns(s.db, s.row))


async def test_a_change_to_a_settled_point_is_written_down_when_it_cannot_be_handed_over(
    db_session,
):
    """他点「提交修改」照样成功：改的内容记在整件事的经过里，也写明为什么员工还没收到。"""
    lead, _, _, root = await notice._setup(db_session)
    child, item = await notice._notice(db_session, root, lead)
    lead.enabled = False
    await db_session.commit()
    assert await notice._submit(db_session, lead, item, picks={"q1": "b"}) == "answered"
    assert (child.status, child.ask, child.summary) == ("done", None, "改了 1 条")
    assert await notice._resumed(db_session, root) == [] and root.status == "in_progress"
    (said,) = await notice._said(db_session, root)
    assert "改成「按创建时间倒序」" in said.agent_detail["text"]
    failed = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == root.id, WorkTaskEvent.kind == "resume_failed"
        )
    )
    assert child.code in failed.human_text and "没能交回" in failed.human_text
    assert "已停用" in failed.human_text and "按创建时间倒序" in failed.agent_detail["note"]


# ---- 说话的人自己用不了这位员工 ---------------------


async def _cannot_use(s, bot, user: User, why: str) -> str:
    """他不能以自己的身份叫这位员工；返回说明里该写的原因。"""
    if why == "list":
        await _only(s, bot, await s.db.get(User, s.row.principal_user_id))
        return "可用名单里"
    await s.db.delete(
        await s.db.scalar(select(UserIdentity).where(UserIdentity.user_id == user.id))
    )
    await s.db.commit()
    return "没有飞书身份"


@pytest.mark.parametrize("why", ["list", "identity"])
async def test_a_rejection_is_redone_as_the_principal(db_session, monkeypatch, why):
    s = await _employee(db_session, monkeypatch)
    s.row.review_required, s.row.reviewer_user_id = True, s.bob.id
    await _tool(s, s.turn, "submit_result", DELIVERED)
    await _ends(s, s.turn, "交了。")
    assert s.row.status == "review" and s.row.principal_user_id == s.alice.id
    reason = await _cannot_use(s, s.lead, s.bob, why)
    await _answer(s.db, s.row, s.bob, "reject", "少了两家店")
    (turn,) = await _turns(s.db, s.row)
    assert turn.payload["work_trigger"] == "rerun" and turn.user_id == s.alice.id
    note = turn.payload["work_note"]
    assert "少了两家店" in note and "这次是bob答的" in note and reason in note
    assert "不是代表人说的" in note
    assert s.row.principal_user_id == s.alice.id and s.row.status == "waiting"


@pytest.mark.parametrize("why", ["list", "identity"])
async def test_words_on_a_subtask_are_passed_up_as_the_principal(db_session, monkeypatch, why):
    s = await _ready(db_session, monkeypatch)
    s.row.principal_pinned, s.children[0].reviewer_user_id = False, s.alice.id
    principal = s.row.principal_user_id
    assert principal == s.bob.id and service.can_manage(s.row, s.alice)
    reason = await _cannot_use(s, s.lead, s.alice, why)
    assert await execute.tell_parent(s.db, s.children[0], s.alice, WORDS)
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    assert turn.payload["work_trigger"] == "child_comment" and turn.user_id == principal
    note = turn.payload["work_note"]
    assert WORDS in note and "这次是alice答的" in note and reason in note
    assert "不是代表人说的" in note and s.row.principal_user_id == principal


# ---- 带着它们的那一轮断了 ---------------------


async def test_what_the_platform_put_first_survives_another_loss(db_session, monkeypatch):
    """自动重来的话排着时，前一轮又交付过：写在最前面的那段，这一轮再断一次也还在。"""
    s = await _employee(db_session, monkeypatch)
    for node in await s.db.scalars(select(RuntimeNode)):
        node.heartbeat_at = utcnow() + timedelta(days=30)
    s.row.reviewer_user_id = s.bob.id
    first = s.turn  # 派给它的那一轮以 bob 的身份做
    first.payload = {**first.payload, "work_note": SAID}
    # 两个人各补了一句，各排一轮；正在跑的断了，它要办的事并进同一个人的那一轮。
    assert await _comment(s, "标题也改")
    assert await _comment(s, "字号大一点", s.bob)
    await _ends(s, first, "断了", log_status="error", error_code="run_interrupted")
    hers, his = await _turns(s.db, s.row)
    assert (hers.user_id, his.user_id) == (s.alice.id, first.user_id)
    assert SAID in his.payload["work_note"] and SAID not in hers.payload["work_note"]
    await _opens(s, hers, s.alice)
    assert await _comment(s, "间距也大一点", s.bob)
    await _tool(s, hers, "submit_result", DELIVERED)
    await _ends(s, hers, "交了。")
    (his,) = await _turns(s.db, s.row)
    head = f"你上一轮刚交付过：{DELIVERED['result']}"
    assert his.payload["work_note"].startswith(head)

    await _opens(s, his, s.bob)
    await _ends(s, his, "断了", log_status="error", error_code="run_interrupted")
    assert await wakeups.tick(s.db, utcnow() + timedelta(minutes=5)) == 1
    (again,) = await _turns(s.db, s.row)
    note = again.payload["work_note"]
    assert [note.count(x) for x in (head, SAID, "字号大一点", "间距也大一点")] == [1, 1, 1, 1]
    assert note.index(head) < note.index(SAID)


async def _filled_in(db_session, origin: Task, user: User, pid: str, **form: Any) -> Task:
    """他填好了这一轮发的凭证表单，平台续接一轮。"""
    row = CredentialRequest(
        bot_id=origin.bot_id,
        user_id=user.id,
        origin_kind="chat",
        origin_task_id=origin.id,
        origin_chat_id="oc_g",
        origin_chat_type="group",
        status="submitted",
        expires_at=utcnow() + timedelta(minutes=30),
        **form,
    )
    db_session.add(row)
    await db_session.flush()
    payload = {"credential_request_id": str(row.id), "platform_user_id": pid}
    return await _continue(db_session, origin, "credential_resume", user, **payload)


@pytest.mark.parametrize(
    ("outcome", "said"),
    [
        ({"ok": True, "status": 200}, "HTTP 200，成功"),
        ({"ok": False, "error": "timeout", "maybe_sent": True}, "先用读操作核对，不要重做"),
    ],
    ids=["delivered", "unknown"],
)
async def test_a_password_already_delivered_is_not_asked_for_again(db_session, outcome, said):
    """填的值直接送给了业务系统，员工看不到：断了重来时写明送到哪、成没成，不让人再填一遍。"""
    _, row, first, _, bob, _ = await _started(db_session)
    await _filled_in(
        db_session,
        first,
        bob,
        "ou_b",
        fields=[{"key": "NEW_PASSWORD"}],
        save=False,
        deliver={"system": "demo", "operation_id": "accounts.create", "outcome": outcome},
    )
    now = await _reap(db_session, await _begin(db_session, row))
    assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1
    (again,) = await _queued(db_session, row)
    note = again.payload["work_note"]
    assert "demo.accounts.create" in note and said in note
    assert "重新请他填" not in note and again.payload["platform_user_id"] == "ou_b"


async def test_lost_turns_of_one_person_come_back_as_one(db_session):
    """他说的一轮、之后填好表单续接的两轮都断了：并成一轮重来，几件事都在、先后不变。"""
    _, row, first, alice, _, _ = await _started(db_session)
    news = "PR #7 有新评论"
    first.payload = {**first.payload, "work_note": SAID, turns.SAID_KEY: turns.news(news)}
    now = await _reap(db_session, await _begin(db_session, row))
    lost, keys = [first.id], ("FIRST_KEY", "SECOND_KEY")
    for key in keys:
        # 工作进程认领了还没开始就没了。
        turn = await _filled_in(db_session, first, alice, "ou_a", fields=[{"key": key}], save=True)
        now = await _reap(db_session, turn)
        lost.append(turn.id)
        # 隔了很久才又断：不算一小时内连着断。
        parked = update(WorkTaskEvent).where(WorkTaskEvent.kind == wakeups.PARKED)
        await db_session.execute(parked.values(created_at=utcnow() - timedelta(hours=2)))
        await db_session.commit()
    row = await _fresh(db_session, row)
    assert (row.waiting_on["kind"], row.waiting_on["turns"]) == ("retry", lost)
    assert await wakeups.tick(db_session, now + timedelta(minutes=5)) == 1
    await db_session.commit()
    (again,) = await _queued(db_session, row)
    note = again.payload["work_note"]
    assert [note.count(text) for text in (SAID, *keys)] == [1, 1, 1]
    assert note.index(SAID) < note.index(keys[0]) < note.index(keys[1])
    assert again.payload["platform_user_id"] == "ou_a"

    # 并成的这一轮被人停掉：平台只告诉过一次的动静放回来，下一轮带上。
    again.status, again.cancel_requested_at = "cancelled", utcnow()
    await recover.lost(
        db_session, again, error_code=None, reason="停了", now=utcnow(), base_url=BASE
    )
    await db_session.commit()
    asked = await _asked(db_session, await _fresh(db_session, row), alice, "接着做")
    assert asked.payload["work_note"].count(news) == 1


async def test_lost_turns_of_two_people_come_back_separately(db_session):
    """两个人的话各按各的权限办：一起断掉也不并成一轮。"""
    _, row, first, alice, bob, _ = await _started(db_session)
    first.payload = {**first.payload, "work_note": SAID}
    now = await _reap(db_session, await _begin(db_session, row))
    turn = await _filled_in(db_session, first, bob, "ou_b", fields=[{"key": "HIS_KEY"}], save=True)
    now = await _reap(db_session, turn)
    row = await _fresh(db_session, row)
    assert row.waiting_on["turns"] == [first.id, turn.id]
    assert await wakeups.tick(db_session, now + timedelta(minutes=5)) == 1
    await db_session.commit()
    back = {t.payload["platform_user_id"]: t for t in await _queued(db_session, row)}
    assert {pid: t.user_id for pid, t in back.items()} == {"ou_a": alice.id, "ou_b": bob.id}
    hers, his = back["ou_a"].payload["work_note"], back["ou_b"].payload["work_note"]
    assert SAID in hers and "HIS_KEY" not in hers
    assert "HIS_KEY" in his and SAID not in his


async def test_a_postponed_picture_is_not_overtaken_by_what_he_says_next(db_session, monkeypatch):
    """他发的图片那一轮断在额度上、三天后才重来：他又说话时图片那一轮也提前，不然答话时看不到图。"""
    lead, _, alice, bob, row, _ = await _lead_waits(db_session, monkeypatch)
    row.principal_pinned, row.reviewer_user_id = False, bob.id
    event = InboundEvent(
        bot_id=lead.id,
        platform="feishu",
        platform_msg_id="om_picture",
        kind="message",
        chat_type="group",
        chat_id="oc_g",
        sender_platform_user_id="ou_bob",
        payload={"parts": [{"type": "image", "ref": {"file_key": "img_1"}}]},
        reply_context={"chat_id": "oc_g"},
    )
    db_session.add(event)
    await db_session.flush()
    await dispatch.hand_off(db_session, row, event_id=event.id, requester_pid="ou_bob", note=SAID)
    await db_session.commit()
    turn = await _begin(db_session, row, keep=True)
    turn.status = "failed"
    await _settle(db_session, row, lead, turn, "try again in 3 days", code="rate_limited")
    (picture,) = await _queued(db_session, row)
    assert picture.inbound_event_id == event.id
    assert picture.run_after > utcnow() + timedelta(days=2)

    # 别人说话不动它。
    await _asked(db_session, row, alice, "标题也改")
    await db_session.refresh(picture)
    assert picture.run_after > utcnow() + timedelta(days=2)

    await _asked(db_session, row, bob, "按这张图改")
    first, *others = await _queued(db_session, row)
    assert first.id == picture.id and first.run_after <= utcnow()
    # 图片只挂在原来那条消息上：不并进后说的，照原样先做。
    assert first.inbound_event_id == event.id
    assert "按这张图改" in others[-1].payload["work_note"]
