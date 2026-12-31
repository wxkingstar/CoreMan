"""同一个人缺 GitHub 令牌挡住的几件只算一件；存的令牌对某个仓库没权限的另算。"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta

import pytest

from coreman.core.chat.liveness import escape_markdown
from coreman.core.db.models import WorkTask
from coreman.core.work_tasks import ship, waiting_digest, whose
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_ship import MERGE_CARD
from tests.integration.test_work_task_ship_github import SAND, Case, _case, _config

LATER = timedelta(hours=3)


async def _copy(case: Case, question: WorkTask, repo: str) -> WorkTask:
    """另一件事里 bob 也点了同意，要合并的是 `repo` 的 PR。"""

    def twin(row: WorkTask, **changes: object) -> WorkTask:
        skip = {"id", "code", "root_id", "parent_id", "created_at", "updated_at"}
        values = {
            c.key: copy.deepcopy(getattr(row, c.key))
            for c in WorkTask.__table__.columns
            if c.key not in skip
        }
        return WorkTask(**{**values, **changes})

    root = twin(case.row, title=f"改 {repo}")
    case.db.add(root)
    await case.db.flush()
    root.root_id = root.id
    waiting = json.loads(json.dumps(question.waiting_on).replace("o/r", repo))
    other = twin(question, root_id=root.id, parent_id=root.id, waiting_on=waiting)
    case.db.add(other)
    await case.db.commit()
    return other


async def _two(db_session, monkeypatch, repo: str, *, token: str | None) -> tuple[Case, list]:
    case = await _case(db_session, monkeypatch, [SAND], token=token)
    _config(monkeypatch, ship.Config())
    question = await case.approve(MERGE_CARD, "ship_ok")
    if repo != "o/r":
        case.github.add(repo, "d" * 40)
    return case, [question, await _copy(case, question, repo)]


async def _card(case: Case, now: datetime) -> str:
    """bob 那张汇总卡；没有是空。"""
    found = await waiting_digest.collect(case.db, now)
    items = next((items for (_, user), items in found.items() if user == case.bob.id), [])
    if not items:
        return ""
    shown = waiting_digest.card(items, case.bob, BASE, now)
    return json.dumps(shown, ensure_ascii=False)


async def _badge(case: Case) -> list[list[int]]:
    held, _ = await whose.held(case.db, case.bob.id)
    return [[one.row.id for one in g] for g in whose.matters(held, lambda one: one.cause)]


async def test_one_token_holds_several_tasks_and_filling_it_once_moves_them_all(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, both = await _two(db_session, monkeypatch, "o/b", token=None)
    await case.tick()
    assert [q.waiting_on["state"] for q in both] == ["token", "token"]
    assert await _badge(case) == [[q.id for q in both]]
    now = datetime.now(UTC)
    assert await _card(case, now) == ""  # 刚问过，有即时提醒
    text = await _card(case, now + LATER)
    assert "有 1 件事在等你处理" in text and "填一次 GitHub 令牌，下面 2 件接着走" in text
    for one, repo in zip(both, ("o/r", "o/b"), strict=True):
        assert f"/work-tasks/{one.code}" in text and escape_markdown(repo) in text
    assert f"{BASE}/my-credentials" in text and "先放着" not in text
    # 有一件满了两小时，刚停下的那件也一起列：填一次两件都走。
    early = dict(both[0].waiting_on)
    both[0].waiting_on = {**early, "token_from": (now - LATER).isoformat()}
    await db_session.commit()
    assert "下面 2 件接着走" in await _card(case, now)

    await case.token()
    # 填好了、平台还没来得及接着做：已经不等他了。
    assert await _badge(case) == [] and await _card(case, now + LATER) == ""
    await case.tick(20)
    for one in both:
        await db_session.refresh(one)
        assert (one.waiting_on or {}).get("state") != "token"
    assert {path.split("/pulls")[0] for _, path, _ in case.github.writes} == {
        "/repos/o/r",
        "/repos/o/b",
    }


async def test_a_token_that_cannot_use_one_repo_is_listed_on_its_own(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """填了令牌，一个仓库能用、另一个没权限：能用的接着走，不能用的单独列，写明是哪个仓库。"""
    case, both = await _two(db_session, monkeypatch, "o/b", token=None)
    case.github.others["o/b"].readonly = {"tok-bob"}
    third = await _copy(case, both[1], "o/b")
    await case.tick()
    await case.token()
    await case.tick(20)
    for one in (*both, third):
        await db_session.refresh(one)
    assert (both[0].waiting_on or {}).get("state") != "token"
    assert await _badge(case) == [[both[1].id, third.id]]
    now = datetime.now(UTC)
    # 平台隔一会儿用原来的令牌再试，等了多久不能从最近一次试算起。
    first = both[1].waiting_on["token_from"]
    for _ in range(3):
        await case.tick(150)
    await db_session.refresh(both[1])
    assert both[1].waiting_on["token_since"] > first == both[1].waiting_on["token_from"]
    text = await _card(case, now + LATER)
    assert "给 GitHub 令牌补上 o/b 的权限，下面 2 件接着走" in text
    assert both[0].code not in text


async def test_expired_token_is_the_same_cause_everywhere(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """存的令牌整个失效了：不是缺哪个仓库的权限，几个仓库的合成一件。"""
    case, both = await _two(db_session, monkeypatch, "o/b", token="tok-stale")
    await case.tick(5)
    for one in both:
        await db_session.refresh(one)
        assert one.waiting_on["state"] == "token" and one.waiting_on["token_expired"] is True
    assert await _badge(case) == [[q.id for q in both]]
    assert "填一次 GitHub 令牌，下面 2 件接着走" in await _card(case, datetime.now(UTC) + LATER)


async def test_paused_and_unstarted_tasks_agree_between_page_and_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """暂停的两边都不算；没人指派的只在网页上列，不每天催。"""
    case, both = await _two(db_session, monkeypatch, "o/b", token=None)
    await case.tick()
    root = await db_session.get(WorkTask, both[1].root_id)
    root.status, root.waiting_on = "waiting", {"kind": "paused"}
    idle = WorkTask(title="还没指派", status="todo", requester_user_id=case.bob.id)
    db_session.add(idle)
    await db_session.commit()
    assert await _badge(case) == [[both[0].id], [idle.id]]
    text = await _card(case, datetime.now(UTC) + LATER)
    assert "有 1 件事在等你处理" in text and "还没指派" not in text
