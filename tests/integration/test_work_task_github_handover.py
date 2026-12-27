"""GitHub 上的结果怎么交回员工：读接口的几秒里它开了一轮、接口读不到、没配令牌只有通知、
一直叫不起来，都不能让结果丢了、弄错了，也不能说两遍。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.db.models import Bot, OutboxItem, User, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import github_hooks, service, waits
from tests.integration.test_work_task_awaits import (
    WAIT_PR,
    WEB_MERGED,
    _stopped,
    _wait,
    _waiting,
    _web_pr,
)
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_github_hooks import (
    HEAD,
    PR,
    _event,
    _handed_to_staff,
    _run,
    _turns,
)
from tests.integration.test_work_task_group_create import _person
from tests.integration.test_work_task_pr_news import Hub, check, ci
from tests.integration.test_work_task_waits import (
    MERGED,
    _call,
    _child,
    _lead,
    _runs_a_turn,
    _speaks,
    _tick,
    _wait_ci,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)

MINUTE = timedelta(minutes=1)
DEPLOY = {"*": {"prod": "ship"}}
CLOSED = {
    "action": "closed",
    "pull_request": {"number": 7, "merged": False, "state": "closed", "html_url": PR},
}


async def _note(s) -> str:
    """牵头的员工正排着的那一轮的说明；没有、有几轮的都算错。"""
    (turn,) = await _turns(s.db, s.row)
    return str(turn.payload["work_note"])


# ---- 等 CI -------------------------------------------------------------------------------------


@pytest.mark.parametrize("children_too", [True, False])
async def test_a_turn_that_starts_while_github_is_read_does_not_lose_the_result(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch, children_too: bool
):
    """平台正在读检查明细，有人在群里补了一句、它先开了一轮：这次不交，接着替它等，那一轮完了再交。"""
    s = await _lead(db_session, monkeypatch)
    hub = Hub(monkeypatch)
    hub.checks[HEAD] = [check("unit", None)]
    if children_too:
        await _child(s)
    waited = await github_hooks.wait_ci(s.db, s.row, s.lead.id, PR, [], utcnow(), hub.http)
    assert waited["ok"] and not waited.get("done")
    if children_too:
        assert (await _call(s, "wait_for", wake_on="any"))["ok"]
    hub.checks[HEAD] = [check("unit", "failure")]
    await ci(s)
    await s.db.commit()
    row_id, lead_id, spoken = s.row.id, s.lead.id, False
    codes = waits.current(s.row).get("codes") or []
    assert bool(codes) is children_too

    async def reply(request: httpx.Request) -> httpx.Response:
        nonlocal spoken
        if request.url.path.endswith("/check-runs") and not spoken:
            spoken = True
            async with make_session_factory(db_engine)() as other:
                row = await other.get(WorkTask, row_id, with_for_update=True)
                lead = await other.get(Bot, lead_id)
                await _speaks(SimpleNamespace(db=other, row=row, lead=lead), "顺便改个标题")
        return hub._reply(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        assert await _tick(s, cfg=hub.cfg, http=http) == 0
    assert spoken
    # 在等的都留着，一起等的子任务也没丢。
    left = waits.current(s.row)
    assert [each["pr_url"] for each in waits.cis(left)] == [PR]
    assert (left.get("codes") or []) == codes
    told = await _note(s)
    assert "顺便改个标题" in told and "没通过" not in told

    await _runs_a_turn(s, "改好了标题。")
    assert await _tick(s, 4 * MINUTE, hub.cfg, hub.http) == 1
    told = await _note(s)
    assert PR in told and "没通过" in told and "unit" in told
    assert not waits.cis(waits.current(s.row))


async def test_waiting_for_ci_can_be_registered_while_github_is_down(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """登记那一刻 GitHub 答不上来：按收到过的通知里的提交等，不把错误丢给员工。"""
    s = await _lead(db_session, monkeypatch)
    # 它先前的提交、别的 PR 后来的提交都不是要等的。
    for number, head in ((7, "d" * 40), (7, HEAD), (8, "e" * 40)):
        pushed = {"number": number, "head": {"sha": head}, "state": "open"}
        await _event(s.db, "pull_request", {"action": "synchronize", "pull_request": pushed})
    hub = Hub(monkeypatch)
    hub.down = True
    waited = await github_hooks.wait_ci(s.db, s.row, s.lead.id, PR, [], utcnow(), hub.http)
    assert hub.asked and waited["ok"] and not waited.get("done")
    await s.db.commit()
    (waiting,) = waits.cis(s.row.waiting_on)
    assert (waiting["pr_url"], waiting["head_sha"]) == (PR, HEAD)
    assert s.row.status == "waiting"

    hub.down = False
    hub.checks[HEAD] = [check("unit", "failure")]
    await ci(s)
    assert await _tick(s, cfg=hub.cfg, http=hub.http) == 1
    assert "没通过" in await _note(s)


APPS = {"acme-ci": "Acme CI", "acme-lint": "Acme Lint", "github-actions": "GitHub Actions"}


async def _suite(s, suite_id: int, conclusion: str | None, *, slug: str = "acme-ci") -> None:
    suite = {
        "id": suite_id,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "head_sha": HEAD,
        "app": {"slug": slug, "name": APPS[slug]},
        "pull_requests": [{"number": 7}],
    }
    action = "completed" if conclusion else "requested"
    await _event(s.db, "check_suite", {"action": action, "check_suite": suite})


@pytest.mark.parametrize(("conclusion", "told"), [("failure", "没通过"), ("success", "全部通过")])
async def test_third_party_checks_alone_are_enough_without_a_token(
    db_session, monkeypatch: pytest.MonkeyPatch, conclusion: str, told: str
):
    """没配令牌、CI 不在 Actions 上：只有检查套件的通知，照它的结论交回。"""
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    await _suite(s, 3, None)
    await _suite(s, 4, "success", slug="acme-lint")
    assert await _tick(s) == 0 and waits.cis(s.row.waiting_on)  # 有一项还在跑
    await _suite(s, 3, conclusion)
    assert await _tick(s) == 1
    note = await _note(s)
    assert told in note and ("Acme CI" in note) is (conclusion == "failure")
    assert "Acme Lint" not in note


async def test_every_suite_on_the_commit_counts_without_a_token(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """同一家 CI 在一个提交上可以有几个套件，分不清谁顶替谁：后一个通过，盖不住前一个没过。"""
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    await _suite(s, 3, "failure")
    await _suite(s, 4, "success")
    assert await _tick(s) == 1
    note = await _note(s)
    assert "没通过" in note and "Acme CI" in note


async def test_the_actions_suite_counts_when_no_workflow_is_reported(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """webhook 没勾选 workflow 的通知：只有 Actions 自带的套件，就照它的结论，不干等。"""
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    await _suite(s, 3, "failure", slug="github-actions")
    assert await _tick(s) == 1
    note = await _note(s)
    assert "没通过" in note and "GitHub Actions" in note


@pytest.mark.parametrize("extra", ["actions_suite", "release_failed", "release_running"])
async def test_what_is_not_a_check_of_the_pr_does_not_count_without_a_token(
    db_session, monkeypatch: pytest.MonkeyPatch, extra: str
):
    """Actions 自带的套件和它的 workflow 是一回事；发布流程的成败不是这个 PR 的检查。"""
    s = await _lead(db_session, monkeypatch)
    await _wait_ci(s)
    if extra == "actions_suite":
        await _suite(s, 3, "failure", slug="github-actions")
    else:
        failed = extra == "release_failed"
        status, conclusion = ("completed", "failure") if failed else ("in_progress", None)
        await _event(s.db, "workflow_run", _run(9, "ship", status, conclusion))
    await _event(s.db, "workflow_run", _run(1, "tests", "completed", "success"))
    assert await _tick(s, cfg=github_hooks.Config(deploy=DEPLOY)) == 1
    note = await _note(s)
    assert "1 项检查" in note and "全部通过" in note


# ---- 等到了的事 ----------------------------------------------------------------------------------


async def test_what_it_waited_for_is_told_once_even_with_other_news(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """等着别的 PR 合并、又停着等人批准时暂停了：期间等到的先留着，继续后和自己 PR 的新动静一轮
    交给它，交了就不再等、不再说一遍；还没等到的照旧等。"""
    s = await _stopped(db_session, monkeypatch)
    later = {"pr_merged": "https://github.com/acme/web/pull/13"}
    assert (await _wait(s, WAIT_PR, later))["ok"]
    service.ask_approve(s.row, s.alice.id, "把测试库 12 条记录改成已完成")
    await s.db.commit()
    click = (s.db, s.lead, s.cipher, s.row, "alice")
    assert await _click(*click, "pause") == "work_task_paused"
    await _web_pr(s, "closed", WEB_MERGED)
    assert await _tick(s) == 0
    assert await _click(*click, "resume") == "work_task_resumed"
    assert await _tick(s) == 0 and await _turns(s.db, s.row) == []
    assert _waiting(s) == ["pr:acme/web#12", "pr:acme/web#13"]

    await _event(s.db, "pull_request", MERGED)
    assert await _tick(s) == 1
    note = await _note(s)
    assert note.count("https://github.com/acme/web/pull/12 合并了") == 1
    assert f"{PR} 已经合并" in note
    assert _waiting(s) == ["pr:acme/web#13"]
    await _runs_a_turn(s)
    assert await _tick(s, 5 * MINUTE) == 0 and await _turns(s.db, s.row) == []


# ---- 叫不起来 ------------------------------------------------------------------------------------


async def _nobody_on_feishu(s, name: str) -> User:
    user = User(login_name=name, display_name=name)
    s.db.add(user)
    await s.db.flush()
    return user


@pytest.mark.parametrize(
    ("tech", "principal", "told"),
    [
        ("left", "bob", "ou_bob"),
        ("unreachable", "bob", "ou_bob"),
        ("left", "unreachable", "ou_alice"),
        ("unreachable", "left", "ou_alice"),
    ],
)
async def test_someone_who_can_be_reached_hears_that_it_cannot_be_woken(
    db_session, monkeypatch: pytest.MonkeyPatch, tech: str, principal: str, told: str
):
    """员工一直叫不起来：技术负责人离职了、没有飞书账号，就告诉代表人，再不行告诉发起人。"""
    s = await _lead(db_session, monkeypatch)
    await _handed_to_staff(s.db, s.row, s.lead, [s.staff])
    left = await _person(s.db, "dana")
    left.status = "disabled"
    people = {"left": left, "unreachable": await _nobody_on_feishu(s, "erin"), "bob": s.bob}
    owner = people[tech]
    s.row.owners = {**s.row.owners, "tech": {"id": str(owner.id), "name": owner.login_name}}
    s.row.principal_user_id = people[principal].id
    s.staff.enabled = False
    await _event(s.db, "pull_request", CLOSED)
    await s.db.commit()
    for minutes in (0, 1.1, 6.2, 21.5, 60):
        assert await _tick(s, minutes * MINUTE) == 0
    cards = await s.db.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{s.row.id}:github:%"))
    )
    sent: list[tuple[Any, str]] = [(card.target, str(card.payload["card"])) for card in cards]
    assert [target for target, _ in sent] == [{"user_id": told}]
    assert "执行员工已停用" in sent[0][1]
