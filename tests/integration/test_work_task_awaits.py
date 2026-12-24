"""`wait_for` 的 events：等别的 PR 合并、别的任务有结果、某个环境发布，发生了平台叫醒，不用自己
隔一会儿回来看。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import Bot, RepoGate, WorkTask, WorkTaskEvent
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    awaits,
    github_hooks,
    live_check,
    patrol,
    progress,
    ship,
    waits,
)
from coreman.core.work_tasks.ship_steps import Record
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_github_hooks import HEAD, MERGE_SHA, PR, _event, _turns
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_waits import (
    MERGED,
    _call,
    _child,
    _ci,
    _employee_in_a_turn,
    _ends,
    _lead,
    _runs_a_turn,
    _speaks,
    _tick,
    _wait_ci,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)

WEB = "acme/web"
WEB_PR = f"https://github.com/{WEB}/pull/12"
WEB_SHA = "a" * 40
LIVE_SHA = "c" * 40
DEPLOY = {"*": {"prod": "release*", "test": "deploy-test*"}}
MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)
OPEN = {"state": "open", "merged": False, "html_url": WEB_PR, "head": {"sha": HEAD}}
WEB_MERGED = {**OPEN, "state": "closed", "merged": True, "merge_commit_sha": WEB_SHA}
WEB_CLOSED = {**OPEN, "state": "closed"}
WAIT_PR = {"pr_merged": WEB_PR}
WAIT_PROD = {"deployed": {"repo": WEB, "environment": "prod", "contains_pr": WEB_PR}}


class GitHub:
    """配了令牌的 GitHub：`pages` 是接口路径 → 内容，`Unreadable` 是没答上来。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **pages: Any) -> None:
        self.cfg = github_hooks.Config(token="t0ken", deploy=DEPLOY)
        self.pages: dict[str, Any] = {}
        self.calls: list[str] = []
        self.live: tuple[str, str] | None = None
        # 哪些提交包含这次合并。
        self.contains: set[str] = {WEB_SHA}
        monkeypatch.setattr(github_hooks, "config", lambda: self.cfg)
        monkeypatch.setattr(github_hooks, "_get", self._get)
        monkeypatch.setattr(github_hooks, "_contains", self._contains)
        monkeypatch.setattr(live_check, "_latest", self._latest)

    def pr(self, number: int, page: Any) -> None:
        self.pages[f"/repos/{WEB}/pulls/{number}"] = page

    async def _get(self, _client, _token, path: str) -> Any:
        self.calls.append(path)
        page = self.pages.get(path.partition("?")[0])
        if page is github_hooks.Unreadable:
            raise github_hooks.Unreadable("HTTP 502")
        return page

    async def _contains(self, _client, _token, _repo, base: str, head: str) -> bool:
        return base == head or head in self.contains

    async def _latest(self, repo: str, env: str, sha: str) -> tuple[str, str] | None:
        assert (repo, env) == (WEB, "prod")
        return self.live


async def _web(s, event: str, payload: dict[str, Any]) -> None:
    await _event(s.db, event, {"repository": {"full_name": WEB}, **payload})
    await s.db.commit()


async def _web_pr(s, action: str, page: dict[str, Any], number: int = 12) -> None:
    await _web(s, "pull_request", {"action": action, "pull_request": {"number": number, **page}})


async def _connected(s) -> None:
    """平台收到过这个仓库的事件。"""
    await _web_pr(s, "opened", OPEN)


async def _release(
    s, conclusion: str, *, name: str = "release-prod", head: str = WEB_SHA, **more
) -> None:
    run = {
        "id": 31,
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "head_sha": head,
        "html_url": f"https://github.com/{WEB}/actions/runs/31",
        **more,
    }
    await _web(s, "workflow_run", {"action": "completed", "workflow_run": run})


async def _wait(s, *events: dict[str, Any], **more: Any) -> dict[str, Any]:
    out = await _call(s, "wait_for", events=list(events), **more)
    await s.db.commit()
    return out


async def _other(s, code: str = "T-900", **fields: Any) -> WorkTask:
    """别人发起的、和这件事没有上下级关系的一件任务。"""
    values: dict[str, Any] = {
        "code": code,
        "title": "改结算接口",
        "status": "in_progress",
        "requester_user_id": s.alice.id,
        "principal_user_id": s.alice.id,
        "assignee_bot_id": s.staff.id,
    }
    row = WorkTask(**{**values, **fields})
    s.db.add(row)
    await s.db.flush()
    row.root_id = row.id
    await s.db.commit()
    return row


async def _note(s) -> str:
    (turn,) = await _turns(s.db, s.row)
    return str(turn.payload["work_note"])


def _waiting(s) -> list[str]:
    return [event["key"] for event in waits.events(s.row.waiting_on)]


async def _stopped(db_session, monkeypatch):
    """牵头的事，平台收得到 acme/web 的 GitHub 事件。"""
    s = await _lead(db_session, monkeypatch)
    await _connected(s)
    return s


# ---- 别的 PR 合并 ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("page", "told"), [(WEB_MERGED, "合并了（提交 aaaaaaa）"), (WEB_CLOSED, "被关掉了，没有合并")]
)
async def test_a_pr_that_is_already_over_is_told_at_once(db_session, monkeypatch, page, told):
    s = await _stopped(db_session, monkeypatch)
    GitHub(monkeypatch).pr(12, page)
    out = await _wait(s, WAIT_PR)
    assert out["ok"] and told in out["happened"][0] and "没有别的在等" in out["next"]
    assert (s.row.status, waits.current(s.row)) == ("in_progress", {})


@pytest.mark.parametrize(
    ("page", "told"), [(WEB_MERGED, "合并了（提交 aaaaaaa）"), (WEB_CLOSED, "被关掉了，没有合并")]
)
async def test_the_waiter_is_woken_when_the_pr_is_over(db_session, monkeypatch, page, told):
    s = await _stopped(db_session, monkeypatch)
    out = await _wait(s, WAIT_PR)
    assert out["ok"] and "happened" not in out
    # 旧进程认得的写法：和只约了时间的一样。
    assert (s.row.waiting_on["kind"], s.row.waiting_on["codes"]) == ("task", [])
    assert s.row.waiting_on["human_text"] == "等 PR acme/web#12 合并"
    assert await _tick(s) == 0

    await _web_pr(s, "closed", page)
    assert await _tick(s) == 1
    assert told in await _note(s)
    await _runs_a_turn(s)
    assert _waiting(s) == [] and "awaits" not in s.row.delivery
    assert not [t for t in await _turns(s.db, s.row) if t.payload["work_trigger"] == "resume"]


async def test_a_pr_nobody_can_see_is_refused(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    # 没接这个仓库的 webhook，也没有令牌。
    out = await _wait(s, WAIT_PR)
    assert out["error"] == "invalid_arguments" and "没有接 acme/web" in out["message"]
    # 有令牌，但没有这个 PR。
    GitHub(monkeypatch)
    out = await _wait(s, WAIT_PR)
    assert out["error"] == "invalid_arguments" and "没有" in out["message"]
    assert (s.row.status, s.row.waiting_on) == ("in_progress", None)


@pytest.mark.parametrize(("connected", "after"), [(True, 31), (False, 6)])
async def test_a_lost_event_is_made_up_by_checking(db_session, monkeypatch, connected, after):
    """合并的事件没送到：定时读 GitHub 看到；收得到这个仓库事件的隔得久。"""
    s = await _lead(db_session, monkeypatch)
    if connected:
        await _connected(s)
    hub = GitHub(monkeypatch)
    hub.pr(12, OPEN)
    assert (await _wait(s, WAIT_PR))["ok"]
    hub.pr(12, WEB_MERGED)
    hub.calls.clear()
    assert await _tick(s, (after - 2) * MINUTE, hub.cfg) == 0 and hub.calls == []
    assert await _tick(s, after * MINUTE, hub.cfg) == 1
    assert "合并了" in await _note(s)


async def test_one_unreadable_page_stops_the_round(db_session, monkeypatch):
    """GitHub 没答上来：这一轮不再读别的，过几分钟再来；读到了照常交。"""
    s = await _lead(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, OPEN)
    hub.pr(13, OPEN)
    other = {"pr_merged": f"https://github.com/{WEB}/pull/13"}
    assert (await _wait(s, WAIT_PR, other))["ok"]
    hub.pr(12, github_hooks.Unreadable)
    hub.pr(13, WEB_MERGED)
    hub.calls.clear()
    assert await _tick(s, 6 * MINUTE, hub.cfg) == 0
    assert await _tick(s, 7 * MINUTE, hub.cfg) == 0
    assert len(hub.calls) == 1
    hub.pr(12, OPEN)
    assert await _tick(s, 12 * MINUTE, hub.cfg) == 1
    assert _waiting(s) == ["pr:acme/web#12"]


async def test_github_down_while_registering_is_checked_later(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, github_hooks.Unreadable)
    assert (await _wait(s, WAIT_PR))["ok"] and _waiting(s) == ["pr:acme/web#12"]
    hub.pr(12, WEB_MERGED)
    assert await _tick(s, 6 * MINUTE, hub.cfg) == 1


# ---- 别的任务有结果 ----------------------------------------------------------------------

ENDINGS = [
    ({"status": "done", "summary": "接口上了"}, "完成了。结果：接口上了"),
    ({"status": "cancelled"}, "取消了"),
    ({"status": "review", "summary": "接口上了"}, "交付了，在等人验收"),
    (
        {"status": "waiting", "waiting_on": {"kind": "human", "human_text": "卡住：没权限"}},
        "停下来等人了（卡住：没权限）",
    ),
]


@pytest.mark.parametrize(("ending", "told"), ENDINGS)
async def test_a_task_that_is_over_is_told_at_once(db_session, monkeypatch, ending, told):
    s = await _lead(db_session, monkeypatch)
    await _other(s, **ending)
    out = await _wait(s, {"task_done": "T-900"})
    assert out["ok"] and told in out["happened"][0]
    assert waits.current(s.row) == {}


@pytest.mark.parametrize(("ending", "told"), ENDINGS)
async def test_the_waiter_is_woken_when_the_task_is_over(db_session, monkeypatch, ending, told):
    s = await _lead(db_session, monkeypatch)
    other = await _other(s)
    assert (await _wait(s, {"task_done": "t-900"}))["ok"]
    assert await _tick(s) == 0
    # 停下等平台重来的，还没有结果。
    other.status, other.waiting_on = "waiting", {"kind": "retry", "human_text": "等平台重来"}
    await s.db.commit()
    assert await _tick(s) == 0
    for key, value in {"waiting_on": None, **ending}.items():
        setattr(other, key, value)
    await s.db.commit()
    assert await _tick(s) == 1
    assert "T-900「改结算接口」" in await _note(s) and told in await _note(s)


async def test_only_tasks_it_can_read_may_be_waited_for(db_session, monkeypatch):
    """和 get_task 一样：别人的任务要这一轮有人叫它才看得到。"""
    s = await _lead(db_session, monkeypatch)
    await _other(s)
    s.turn.user_id = None
    out = await _wait(s, {"task_done": "T-900"})
    assert out["error"] == "invalid_arguments" and "不能看别人的任务" in out["message"]
    assert "没有 T-901" in (await _wait(s, {"task_done": "T-901"}))["message"]
    await _other(s, "T-902", requester_user_id=None, requester_bot_id=s.lead.id)
    assert (await _wait(s, {"task_done": "T-902"}))["ok"]


async def test_its_own_subtask_and_itself_are_refused(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    child = await _child(s)
    assert "是你的子任务" in (await _wait(s, {"task_done": child.code}))["message"]
    assert "不能等自己" in (await _wait(s, {"task_done": s.row.code}))["message"]


@pytest.mark.parametrize("how", ["direct", "child", "parent", "chain"])
async def test_waiting_in_a_circle_is_refused(db_session, monkeypatch, how):
    """它在等的那件反过来也在等这件（直接、经过它的子任务、经过上级、再经过一件）。"""
    s = await _lead(db_session, monkeypatch)
    back = {"kind": "task", "codes": [], "events": [{"key": f"task:{s.row.code}"}]}
    back["events"][0].update(task=s.row.code, what="", since=utcnow().isoformat())
    other = await _other(s)
    if how == "direct":
        # 收在 kept 里的（它正排着、跑着别的一轮）也算。
        other.status, other.waiting_on = "waiting", {"kind": "queue", "kept": back}
    elif how == "child":
        await _other(s, "T-901", parent_id=other.id, status="waiting", waiting_on=back)
    elif how == "chain":
        await _other(s, "T-901", status="waiting", waiting_on=back)
        then = {"key": "task:T-901", "task": "T-901", "what": "", "since": utcnow().isoformat()}
        other.status, other.waiting_on = "waiting", {**back, "events": [then]}
    else:
        s.row.parent_id = other.id  # 上级在等下面的子任务
    await s.db.commit()
    out = await _wait(s, {"task_done": "T-900"})
    assert out["error"] == "invalid_arguments" and "互相等" in out["message"], out
    assert _waiting(s) == []
    # 那边已经结束了的，不算在等。
    other.status, other.waiting_on = "done", None
    await s.db.commit()
    assert (await _wait(s, {"task_done": "T-900"}))["ok"]


async def test_two_tasks_starting_to_wait_for_each_other_at_once(
    db_session, monkeypatch, db_engine
):
    """两边同时登记等对方：后来的等先来的提交了再看，看得到就拒绝，不会都登记上。"""
    s = await _lead(db_session, monkeypatch)
    other = await _other(s)
    factory = make_session_factory(db_engine)

    async def register(session, row_id: int, code: str) -> awaits.Registered:
        row = await session.get(WorkTask, row_id)
        out = await awaits.register(
            session,
            row,
            [{"task_done": code}],
            bot=await session.get(Bot, s.lead.id),
            actor_id=s.alice.id,
            now=utcnow(),
        )
        waits.put_events(row, out.waiting)
        await session.flush()
        return out

    async with factory() as one, factory() as two:
        await register(one, s.row.id, "T-900")
        later = asyncio.create_task(register(two, other.id, s.row.code))
        await asyncio.sleep(0.3)
        assert not later.done()
        await one.commit()
        with pytest.raises(ValueError, match="互相等"):
            await later


# ---- 某个环境发布 ------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["run", "record", "version"])
async def test_a_release_that_is_already_live_is_told_at_once(db_session, monkeypatch, how):
    s = await _stopped(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, WEB_MERGED)
    if how == "run":
        hub.live = ("https://example.com/run/1", "cccccccccccc")
    else:

        async def running(release: dict[str, Any]) -> tuple[Record, bool]:
            wanted = "v1.2.0" if how == "version" else WEB_SHA
            assert (release["owner"], release["repo"], release["merge_sha"]) == (
                "acme",
                "web",
                wanted,
            )
            return Record(LIVE_SHA, "v1.2.0"), how == "record"

        monkeypatch.setattr(ship, "running", running)
    asked = (
        {"repo": WEB, "environment": "PROD", "version": "v1.2.0"}
        if how == "version"
        else WAIT_PROD["deployed"]
    )
    out = await _wait(s, {"deployed": asked})
    assert out["ok"] and "prod 环境已经跑上了包含" in out["happened"][0]
    assert waits.current(s.row) == {}


async def test_the_waiter_is_woken_when_the_release_is_live(db_session, monkeypatch):
    """登记时 PR 还没合并：别的发布不算，包含它的那次才算。"""
    s = await _stopped(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, OPEN)
    assert (await _wait(s, WAIT_PROD))["ok"]
    assert s.row.waiting_on["human_text"] == "等 acme/web 发布到 prod（PR #12）"
    await _release(s, "success", head="b" * 40)
    assert await _tick(s, cfg=hub.cfg) == 0
    hub.pr(12, WEB_MERGED)
    await _release(s, "success", head="b" * 40)
    await _release(s, "success", name="tests")
    await _release(s, "success", name="deploy-test")
    assert await _tick(s, cfg=hub.cfg) == 0
    await _release(s, "success")
    assert await _tick(s, cfg=hub.cfg) == 1
    assert "prod 环境已经跑上了包含 PR #12 的版本（版本 aaaaaaaaaaaa" in await _note(s)


async def test_without_a_token_only_the_very_commit_counts(db_session, monkeypatch):
    """没有令牌比较不了提交：发的正好是那次合并才算，登记前已经发了的也当场告诉它。"""
    s = await _stopped(db_session, monkeypatch)
    cfg = github_hooks.Config(deploy=DEPLOY)
    monkeypatch.setattr(github_hooks, "config", lambda: cfg)
    await _web_pr(s, "closed", WEB_MERGED)
    assert (await _wait(s, WAIT_PROD))["ok"]
    await _release(s, "success")
    assert await _tick(s, cfg=cfg) == 1
    assert "已经跑上了包含 PR #12 的版本" in await _note(s)
    await _runs_a_turn(s)
    assert "已经跑上了" in (await _wait(s, WAIT_PROD))["happened"][0]


@pytest.mark.parametrize("token", [True, False])
async def test_a_failed_release_wakes_the_waiter(db_session, monkeypatch, token):
    s = await _stopped(db_session, monkeypatch)
    if token:
        cfg = GitHub(monkeypatch).cfg
    else:
        cfg = github_hooks.Config(deploy=DEPLOY)
        monkeypatch.setattr(github_hooks, "config", lambda: cfg)
    await _web_pr(s, "closed", WEB_MERGED)
    assert (await _wait(s, WAIT_PROD))["ok"]
    await _release(s, "cancelled")  # 多半被更新的一次顶掉了，不算结果
    assert await _tick(s, cfg=cfg) == 0
    if token:
        await _release(s, "failure", head="b" * 40)  # 别人发的旧版本
        assert await _tick(s, cfg=cfg) == 0
    await _release(s, "failure")
    assert await _tick(s, cfg=cfg) == 1
    assert "prod 环境没发成（提交 aaaaaaa，运行记录" in await _note(s)
    # 再登记：提醒最近一次没发成，照样等之后的。
    await _runs_a_turn(s)
    out = await _wait(s, WAIT_PROD)
    assert out["ok"] and "最近一次发布没成功" in out["notice"][0]
    assert await _tick(s, cfg=cfg) == 0


async def test_a_release_of_an_unknown_version_is_handed_over_to_check(db_session, monkeypatch):
    s = await _stopped(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, WEB_MERGED)
    test = {"deployed": {"repo": WEB, "environment": "test", "contains_pr": WEB_PR}}
    monkeypatch.setattr(live_check, "_latest", _nothing)
    assert (await _wait(s, WAIT_PROD, test))["ok"]
    manual = {"event": "workflow_dispatch", "display_title": "release"}
    # 测试环境谁都可能手动发一次试自己的。
    await _release(s, "success", name="deploy-test", **manual)
    assert await _tick(s, cfg=hub.cfg) == 0
    await _release(s, "success", **manual)
    assert await _tick(s, cfg=hub.cfg) == 1
    assert "看不出发的是哪个版本" in await _note(s)
    assert _waiting(s) == ["deploy:acme/web:test:#12"]


async def test_a_release_that_was_replaced_does_not_count(db_session, monkeypatch):
    """包含它的那次刚发上去、又被别的版本换掉了：现在跑着的不包含它，接着等。"""
    s = await _stopped(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, WEB_MERGED)
    assert (await _wait(s, WAIT_PROD))["ok"]
    await _release(s, "success")
    await _release(s, "success", head="b" * 40)
    assert await _tick(s, cfg=hub.cfg) == 0
    await _release(s, "success")
    assert await _tick(s, cfg=hub.cfg) == 1


async def _nothing(*_args: Any) -> None:
    return None


@pytest.mark.parametrize("ending", ["live", "failure"])
async def test_a_lost_release_event_is_made_up_by_checking(db_session, monkeypatch, ending):
    s = await _stopped(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, WEB_MERGED)
    assert (await _wait(s, WAIT_PROD))["ok"]
    if ending == "live":
        hub.live = ("https://example.com/run/1", "cccccccccccc")
    else:
        run = {"id": 9, "name": "release-prod", "head_sha": WEB_SHA, "html_url": "https://e.com/9"}
        old = (utcnow() - HOUR).isoformat()
        hub.pages[f"/repos/{WEB}/actions/runs"] = {
            "workflow_runs": [
                {**run, "conclusion": "failure", "updated_at": (utcnow() + HOUR).isoformat()},
                {**run, "id": 8, "conclusion": "failure", "updated_at": old},
            ]
        }
    assert await _tick(s, 10 * MINUTE, hub.cfg) == 0
    assert await _tick(s, 31 * MINUTE, hub.cfg) == 1
    assert ("已经跑上了" if ending == "live" else "没发成") in await _note(s)


async def test_a_release_whose_pr_is_closed_will_never_come(db_session, monkeypatch):
    s = await _stopped(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, OPEN)
    assert (await _wait(s, WAIT_PROD))["ok"]
    hub.pr(12, WEB_CLOSED)
    assert await _tick(s, 31 * MINUTE, hub.cfg) == 1
    assert "等不到它了" in await _note(s)
    await _runs_a_turn(s)
    assert "等不到它了" in (await _wait(s, WAIT_PROD))["happened"][0]


@pytest.mark.parametrize(
    ("asked", "told"),
    [
        ({"environment": "nowhere", "version": "v1"}, "认得的有：prod、test、sand"),
        ({"environment": "prod"}, "写一个"),
        ({"environment": "prod", "version": "v1", "contains_pr": WEB_PR}, "写一个"),
        ({"environment": "prod", "contains_pr": PR}, "repo 那个仓库"),
        ({"environment": "prod", "version": "a...b"}, "version"),
    ],
)
async def test_a_release_that_cannot_be_followed_is_refused(db_session, monkeypatch, asked, told):
    s = await _stopped(db_session, monkeypatch)
    GitHub(monkeypatch)
    s.db.add(RepoGate(repo=WEB, kind="internal", releases=[{"env": "sand", "workflow": "x.yml"}]))
    out = await _wait(s, {"deployed": {"repo": WEB, **asked}})
    assert out["error"] == "invalid_arguments" and told in out["message"], out


# ---- 和别的一起等 ------------------------------------------------------------------------


async def test_each_event_is_ticked_off_on_its_own(db_session, monkeypatch):
    """两样事件、CI、约好的时间一起等：哪样先有结局只摘掉哪样，别的叫起来的一轮不冲掉。"""
    s = await _stopped(db_session, monkeypatch)
    other = await _other(s)
    at = (utcnow() + 2 * HOUR).isoformat()
    await _wait_ci(s)
    assert (await _wait(s, WAIT_PR, {"task_done": "T-900"}, wake_at=at))["ok"]
    assert s.row.waiting_on["human_text"].startswith(
        "等 PR #7 的 CI 结果；也在等 PR acme/web#12 合并、T-900 有结果，"
    )
    await _finish_runs(s.db, s.row)

    await _speaks(s, "按钮改成蓝色")
    await _web_pr(s, "closed", WEB_MERGED)
    assert await _tick(s) == 0  # 有一轮排着：不打断，也不丢
    told = await _runs_a_turn(s, "好的。")
    assert "PR acme/web#12 合并" in told
    assert await _tick(s) == 1
    await _runs_a_turn(s)
    assert _waiting(s) == ["task:T-900"]
    assert s.row.waiting_on["ci"]["pr_url"] == PR and s.row.waiting_on["wake_at"] == at

    await _ci(s)
    assert await _tick(s) == 1
    await _runs_a_turn(s)
    assert _waiting(s) == ["task:T-900"] and "ci" not in s.row.waiting_on

    other.status = "done"
    await s.db.commit()
    assert await _tick(s) == 1
    await _runs_a_turn(s)
    assert "events" not in s.row.waiting_on and s.row.waiting_on["wake_at"] == at


async def test_two_things_at_once_are_told_in_one_turn(db_session, monkeypatch):
    s = await _stopped(db_session, monkeypatch)
    other = await _other(s)
    assert (await _wait(s, WAIT_PR, {"task_done": "T-900"}))["ok"]
    other.status = "cancelled"
    await _web_pr(s, "closed", WEB_MERGED)
    assert await _tick(s) == 1
    assert "合并了" in await _note(s) and "取消了" in await _note(s)


async def test_its_own_pr_is_told_once(db_session, monkeypatch):
    """在等的正好是这件事自己的 PR：平台本来就要告诉它，两句一起交，不叫两轮。"""
    s = await _lead(db_session, monkeypatch)
    page = {"number": 7, "state": "open", "html_url": PR, "head": {"sha": HEAD}}
    await _event(s.db, "pull_request", {"action": "opened", "pull_request": page})
    assert (await _wait(s, {"pr_merged": PR}))["ok"]
    await _event(s.db, "pull_request", MERGED)
    await s.db.commit()
    assert await _tick(s) == 1
    assert "按流程接着推进合并后的验证和上线" in await _note(s)
    assert "github_wake" not in s.row.delivery
    assert s.row.delivery["merge_sha"] == MERGE_SHA


async def test_events_are_added_kept_and_cleared(db_session, monkeypatch):
    s = await _stopped(db_session, monkeypatch)
    child = await _child(s)
    await _other(s)
    await _wait(s, WAIT_PR)
    assert s.row.waiting_on["human_text"] == f"等 {child.code} 的结果；也在等 PR acme/web#12 合并"
    await _wait(s, {"task_done": "T-900"})
    assert (await _call(s, "wait_for"))["ok"]  # 没写 events：照旧等
    assert _waiting(s) == ["pr:acme/web#12", "task:T-900"]
    assert (await _wait(s))["ok"]
    assert _waiting(s) == [] and s.row.waiting_on["codes"] == [child.code]


async def test_dropping_the_last_event_leaves_nothing_to_wait_for(db_session, monkeypatch):
    s = await _stopped(db_session, monkeypatch)
    await _wait(s, WAIT_PR)
    assert (await _wait(s))["error"] == "nothing_to_wait"
    assert not waits.current(s.row)


@pytest.mark.parametrize("raw", ["T-9", ["T-9"], [{"task_done": "9"}], [{"x": 1}], [{}]])
async def test_events_it_cannot_understand_are_refused(db_session, monkeypatch, raw):
    s = await _lead(db_session, monkeypatch)
    assert (await _call(s, "wait_for", events=raw))["error"] == "invalid_arguments"
    assert s.row.waiting_on is None


async def test_an_employee_that_only_answered_goes_on_waiting(db_session, monkeypatch):
    """不是牵头的员工一样能等；等着时回了一句话，不算做完。"""
    s = await _stopped(db_session, monkeypatch)
    turn = await _employee_in_a_turn(s)
    assert (await _wait(s, WAIT_PR, drop_ci=True))["ok"]
    await _ends(s, turn, "等那个 PR 合并。")
    assert s.row.status == "waiting" and _waiting(s) == ["pr:acme/web#12"]
    await _web_pr(s, "closed", WEB_MERGED)
    assert await _tick(s) == 1
    assert (await _runs_a_turn(s, "接着做。")) and "合并了" in (await _last_note(s))


async def _last_note(s) -> str:
    return str(
        await s.db.scalar(
            select(WorkTaskEvent.human_text)
            .where(WorkTaskEvent.work_task_id == s.row.id, WorkTaskEvent.kind == "comment")
            .order_by(WorkTaskEvent.id.desc())
            .limit(1)
        )
    )


# ---- 暂停 --------------------------------------------------------------------------------


@pytest.mark.parametrize("fails_first", [False, True])
async def test_what_happened_while_paused_comes_with_the_resumed_turn(
    db_session, monkeypatch, fails_first
):
    s = await _stopped(db_session, monkeypatch)
    other = await _other(s)
    assert (await _wait(s, WAIT_PR, {"task_done": "T-900"}))["ok"]
    click = (s.db, s.lead, s.cipher, s.row, "alice")
    assert await _click(*click, "pause") == "work_task_paused"
    paused = dict(s.row.waiting_on)
    await _web_pr(s, "closed", WEB_MERGED)
    for _ in range(3):
        assert await _tick(s) == 0
    # 暂停着：不开轮、不动在等的，只攒一次。
    assert s.row.waiting_on == paused and await _turns(s.db, s.row) == []
    assert len(s.row.delivery["github_wake"]) == 1

    if fails_first:
        s.bob.status = "disabled"
        await s.db.commit()
        assert await _click(*click, "resume") == "work_task_resume_failed"
        await s.db.refresh(s.row)
        assert progress.is_paused(s.row) and len(_waiting(s)) == 2
        assert await _tick(s) == 0 and len(s.row.delivery["github_wake"]) == 1
        s.bob.status = "active"
        await s.db.commit()
    assert await _click(*click, "resume") == "work_task_resumed"
    assert "PR https://github.com/acme/web/pull/12 合并了" in await _note(s)
    await _runs_a_turn(s)
    assert _waiting(s) == ["task:T-900"]
    assert await _tick(s) == 0 and await _turns(s.db, s.row) == []
    other.status = "done"
    await s.db.commit()
    assert await _tick(s) == 1


async def test_a_paused_task_is_not_reminded(db_session, monkeypatch):
    s = await _stopped(db_session, monkeypatch)
    await _wait(s, WAIT_PR)
    await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause")
    assert await _tick(s, 25 * HOUR) == 0
    assert progress.is_paused(s.row) and "github_wake" not in s.row.delivery


# ---- 一直没动静、叫不起来 ----------------------------------------------------------------


async def test_a_day_without_news_wakes_it_once_and_goes_on(db_session, monkeypatch):
    s = await _stopped(db_session, monkeypatch)
    await _wait(s, WAIT_PR)
    # 只在等别的事：巡检不当成「子任务都有结果了没交回」。
    assert await patrol.tick(s.db, utcnow() + 3 * HOUR) == 0
    assert await _tick(s, 23 * HOUR) == 0
    assert await _tick(s, 25 * HOUR) == 1
    note = await _note(s)
    assert "等 PR" not in note and "「PR acme/web#12 合并」，25 小时了还没发生" in note
    await _runs_a_turn(s, "再等等。")
    assert _waiting(s) == ["pr:acme/web#12"]
    assert await _tick(s, 26 * HOUR) == 0
    assert await _tick(s, 50 * HOUR) == 1


async def test_news_that_cannot_be_handed_back_is_kept(db_session, monkeypatch):
    """员工停用了：写明原因，不重复记；恢复后交一次。"""
    s = await _stopped(db_session, monkeypatch)
    await _wait(s, WAIT_PR)
    s.lead.enabled = False
    await _web_pr(s, "closed", WEB_MERGED)
    assert await _tick(s) == 0 and await _tick(s) == 0
    assert _waiting(s) == [] and s.row.status == "in_progress"
    assert "没能交回执行员工" in str(
        await s.db.scalar(
            select(WorkTaskEvent.human_text)
            .where(WorkTaskEvent.work_task_id == s.row.id, WorkTaskEvent.kind == "github")
            .order_by(WorkTaskEvent.id.desc())
            .limit(1)
        )
    )
    s.lead.enabled = True
    await s.db.commit()
    assert await _tick(s, 5 * MINUTE) == 1
    assert "合并了" in await _note(s)


def test_the_names_in_the_schema_are_the_ones_understood():
    from coreman.core.work_tasks import agent_tools

    items = agent_tools.SCHEMAS["wait_for"]["properties"]["events"]["items"]
    assert tuple(items["properties"]) == awaits._KINDS
