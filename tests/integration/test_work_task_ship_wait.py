"""发布被别人的确认拦住、放行人没填令牌：群里写清在等什么、等谁，每天的「等你处理」也列。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import OutboxItem, WorkTask
from coreman.core.work_tasks import progress, ship, ship_steps, ship_wait, waiting_digest
from tests.fakes.github import RUN_URL
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_ship import MERGE_CARD
from tests.integration.test_work_task_ship_github import SAND, Case, _case, _config, _pause, _push

GATE = "waiting for approval: 发布清单里有没确认的改动"


async def _blocked(
    db_session, monkeypatch: pytest.MonkeyPatch, *, notice: str = ""
) -> tuple[Case, WorkTask]:
    """点了合并并上线，发布流程因为在等别人确认没成。"""
    case = await _case(db_session, monkeypatch, [SAND])
    _config(monkeypatch, ship.Config(retry_on=("waiting for approval",)))
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(42, "Gate", GATE)
    case.github.notices[420] = [notice] if notice else []
    await case.tick(10)
    return case, question


async def _told(case: Case) -> list[OutboxItem]:
    return list(
        await case.db.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like("%:ship-wait:blocked:%"))
        )
    )


async def _digest(case: Case, now: datetime) -> dict[str, waiting_digest.Item]:
    """这次汇总里，每个人名下来自这件发布的那一条。"""
    out = {}
    for (_, user_id), items in (await waiting_digest.collect(case.db, now)).items():
        for item in items:
            if progress.shipping(item.row):
                name = next(
                    (u.login_name for u in (case.bob, case.alice) if u.id == user_id), str(user_id)
                )
                out[name] = item
    return out


async def test_group_is_told_once_what_and_whom_it_waits_for(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    notice = "请 @carol 到发布清单页面确认"
    case, question = await _blocked(db_session, monkeypatch, notice=notice)
    carol = await _person(db_session, "carol")
    await db_session.commit()
    text = question.waiting_on["human_text"]
    assert GATE in text and notice in text and f"{RUN_URL}/42" in text
    assert "平台 3 分钟后再发一次" in text
    # 群里的进展卡：算在等人，写原文和运行链接。
    shown = await progress.render(db_session, case.row, BASE)
    card = str(shown.card)
    assert "🟡 bob 同意了" in card and "发布在等：" in card and "carol" in card
    assert f"[运行记录]({RUN_URL}/42)" in card
    # 第一次被拦住时在群里说一次，之后再被拦不重复说。
    [told] = await _told(case)
    assert told.target.get("chat_id") == case.row.chat_id
    assert "发布被拦住了" in told.payload["markdown"] and "carol" in told.payload["markdown"]
    await case.tick(180)
    case.github.fail(43, "Gate", GATE)
    case.github.notices[430] = [notice]
    await case.tick(10)
    assert "平台 10 分钟后再发一次" in question.waiting_on["human_text"]
    assert len(await _told(case)) == 1

    # 汇总：对得上平台用户的列给他，不再列给放行人；没满两小时不列。
    now = datetime.now(UTC)
    assert await _digest(case, now + timedelta(hours=1)) == {}
    found = await _digest(case, now + timedelta(hours=3))
    assert set(found) == {str(carol.id)}
    item = found[str(carol.id)]
    assert item.verb == "等你确认" and notice in item.text
    sent = str(waiting_digest.card([item], carol, BASE, now + timedelta(hours=3)))
    assert f"{RUN_URL}/43" in sent and "已完成" not in sent


async def test_unknown_names_go_to_the_approver(db_session, monkeypatch: pytest.MonkeyPatch):
    """原文里的人对不上平台用户：给放行人列，请他找人。发成了就不再列。"""
    case, question = await _blocked(db_session, monkeypatch, notice="needs planner-x to confirm")
    # 名字只是一个词里的一段，不算点到他。
    ann = await _person(db_session, "planner")
    await db_session.commit()
    now = datetime.now(UTC)
    found = await _digest(case, now + timedelta(hours=3))
    assert set(found) == {"bob"} and found["bob"].verb == "请找人确认"
    assert "planner-x" in found["bob"].text and str(ann.id) not in found

    await _pause(case, True)
    assert await _digest(case, now + timedelta(hours=3)) == {}
    await _pause(case, False)
    await case.tick(200)
    # 正在再发一次：不算在等人。
    assert "run" in question.waiting_on["memo"] and progress.step_kind(question, []) == "running"
    case.github.finish(43)
    await case.tick(20)
    assert question.status == "done"
    assert await _digest(case, now + timedelta(hours=3)) == {}


async def test_missing_token_is_in_the_digest(db_session, monkeypatch: pytest.MonkeyPatch):
    case = await _case(db_session, monkeypatch, [SAND], token=None)
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert question.waiting_on["state"] == "token"
    found = await _digest(case, datetime.now(UTC) + timedelta(hours=3))
    assert set(found) == {"bob"} and found["bob"].verb == "等你填 GitHub 令牌"


async def test_waiting_for_his_confirmation_is_in_the_digest(db_session, monkeypatch):
    """放行人要到发布服务那边再确认一次、还没去的。以前停下的（没有新字段的）也照样列。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "ship_ok")
    at = datetime.now(UTC)
    waiting = dict(question.waiting_on)
    waiting["memo"] = {"confirm_at": at.isoformat()}
    question.waiting_on = waiting
    await db_session.commit()
    found = await _digest(case, at + timedelta(hours=3))
    assert set(found) == {"bob"} and found["bob"].verb == "等你去发布服务确认"
    waiting["memo"] = {}
    question.waiting_on = dict(waiting)
    await db_session.commit()
    assert await ship_wait.waits(db_session, question) == []


async def test_runner_warnings_are_not_what_it_waits_for(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """GitHub 自己加的弃用提示每次运行都有，和在等谁无关。"""
    old = "Node.js 20 actions are deprecated. The following actions are running on Node.js 20"
    case, question = await _blocked(db_session, monkeypatch, notice=old)
    assert GATE in question.waiting_on["human_text"]
    assert "deprecated" not in question.waiting_on["human_text"]


def test_retries_are_never_more_than_fifteen_minutes_apart():
    assert max(ship_steps.RETRY_MINUTES) == 15


async def test_names_are_matched_whole_and_only_when_unique(db_session):
    dan = await _person(db_session, "dan")
    dan.github_login = "dan-gh"
    for login in ("eve1", "eve2"):
        (await _person(db_session, login)).display_name = "李雷"
    await db_session.flush()

    async def named(text: str) -> list[Any]:
        return await ship_wait.named(db_session, text)

    assert await named("等 @dan-gh 确认") == [dan.id]
    assert await named("等 DAN 确认") == [dan.id]
    assert await named("abundant dandelion") == []
    # 同名的有两个人：说不准是谁。
    assert await named("等李雷确认") == []
