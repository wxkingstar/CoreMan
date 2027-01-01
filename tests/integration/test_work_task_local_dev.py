"""开发者把开发接到本地做：接手、改好了、交回；他的 PR 按任务编号自动关联，合并和部署只记着。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import GithubWebhookEvent, OutboxItem, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    delivery,
    github_hooks,
    local_dev,
    merge_review,
    nobody,
    patrol,
    progress,
    service,
    takeover,
    view,
)
from tests.integration.test_work_task_github_hooks import (
    HEAD,
    MERGE_SHA,
    PR,
    REPO,
    _event,
    _latest_turn,
    _run,
)
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_waits import _call, _child, _ends, _lead, _opens

CFG = github_hooks.Config(base_url=BASE, deploy={"*": {"sand": "ship"}})
PR8 = f"https://github.com/{REPO}/pull/8"


@pytest.fixture(autouse=True)
def _webhook_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github_hooks, "enabled", lambda: True)
    monkeypatch.setattr(github_hooks, "config", lambda: CFG)

    async def none(*_: Any, **__: Any) -> list[str]:
        return []

    monkeypatch.setattr(merge_review, "migrations", none)


@pytest.fixture
async def s(db_session, monkeypatch: pytest.MonkeyPatch):
    """牵头的员工在推进，已经有 PR #7；bob 是代表人，GitHub 用户名 bob-gh。"""
    s = await _lead(db_session, monkeypatch)
    s.bob.github_login = "Bob-GH"
    s.row.goal_kind = "development"
    await db_session.commit()
    return s


async def _pr(s, action: str, title: str, number: int = 8, **more: Any) -> str:
    """收到一条 PR 事件并处理，返回处理结果。"""
    branch = more.pop("branch", "fix-back")
    pull = {
        "number": number,
        "title": title,
        "state": "closed" if action == "closed" else "open",
        "merged": False,
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "head": {"sha": HEAD, "ref": branch},
        "user": {"login": "bob-gh"},
        **more,
    }
    event = await _event(s.db, "pull_request", {"action": action, "pull_request": pull})
    await s.db.commit()
    await github_hooks.tick(s.db, utcnow(), CFG)
    await s.db.commit()
    await s.db.refresh(s.row)
    return (await s.db.get(GithubWebhookEvent, event.id, populate_existing=True)).outcome


MERGED = {
    "state": "closed",
    "merged": True,
    "merge_commit_sha": MERGE_SHA,
    "merged_by": {"login": "bob-gh"},
}


def _stages(row: WorkTask) -> list[tuple[str, str]]:
    return [(h["stage"], h.get("url") or "") for h in row.delivery["history"] if h.get("url")]


async def _take(s, user=None) -> None:
    await takeover.take(s.db, s.row, user or s.bob, BASE)
    await s.db.commit()


async def _ready(s, text: str = "", prs=()) -> None:
    await takeover.ready(s.db, s.row, s.bob, text, list(prs))
    await s.db.commit()


async def _kinds(s) -> list[str]:
    return list(
        await s.db.scalars(
            select(WorkTaskEvent.kind)
            .where(WorkTaskEvent.work_task_id == s.row.id)
            .order_by(WorkTaskEvent.id)
        )
    )


async def _private(s) -> list[OutboxItem]:
    return list(
        await s.db.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{s.row.id}:local:%"))
        )
    )


# ---- 自动关联 ----


async def test_a_pr_with_the_code_is_linked_and_its_merge_is_recorded(s):
    await _take(s)
    await _pr(s, "opened", f"修复返回（{s.row.code}）")
    assert _stages(s.row)[-1] == ("pr_open", PR8)
    assert s.row.delivery["pr_url"] == PR8 and s.row.delivery["head_sha"] == HEAD
    # 任务页列出来：新的在前，带分支名。
    listed = delivery.prs(s.row)
    assert all(pr.pop("at") for pr in listed)
    assert listed == [
        {"name": "shop#8", "url": PR8, "branch": "fix-back", "state": "open"},
        {"name": "shop#7", "url": PR, "branch": "", "state": "open"},
    ]
    # 同一个 PR 再来事件不重复记。
    await _pr(s, "edited", f"修复返回 {s.row.code}")
    assert _stages(s.row).count(("pr_open", PR8)) == 1

    turn = await _latest_turn(s.db, s.row)
    assert await _pr(s, "closed", f"修复返回（{s.row.code}）", **MERGED) == "closed: 1 task(s)"
    assert _stages(s.row)[-1] == ("merged", PR8)
    assert s.row.delivery["history"][-1]["note"] == "bob本人在 GitHub 上合并"
    # 他在本地做：接手那句叫过一轮之后，开 PR、合并都不再叫。
    await _finish_runs(s.db, s.row)
    assert all(w.get("quiet") for w in s.row.delivery.get("github_wake") or [])
    assert (await _latest_turn(s.db, s.row)).id == turn.id


async def test_one_pr_links_every_task_it_names(s):
    other = WorkTask(
        title="另一件",
        status="in_progress",
        assignee_user_id=s.bob.id,
        requester_user_id=s.bob.id,
        principal_user_id=s.bob.id,
    )
    s.db.add(other)
    await s.db.flush()
    other.root_id = other.id
    await _take(s)
    branch = f"t{s.row.id:03d}-t{other.id:03d}-back" if s.row.id > 99 else "x"
    await _pr(s, "opened", f"{s.row.code} {other.code} 一起改", branch=branch)
    await s.db.refresh(other)
    assert other.delivery["pr_url"] == s.row.delivery["pr_url"] == PR8


async def test_a_subtask_code_links_the_whole_task(s):
    child = await _child(s, "查数据")
    child.status = "done"
    await s.db.commit()
    await _take(s)
    await _pr(s, "opened", f"{child.code} 改页面")
    assert s.row.delivery["pr_url"] == PR8


async def test_who_may_link(s):
    await _take(s)
    # 没有对应到成员的账号、没有权限推进这件事的成员、正文里才写编号的，都不关联。
    outcome = await _pr(s, "opened", s.row.code, user={"login": "someone"})
    assert outcome == "ignored: no task"
    eve = await _person(s.db, "eve")
    eve.github_login = "eve-gh"
    await s.db.commit()
    await _pr(s, "opened", s.row.code, user={"login": "eve-gh"})
    await _pr(s, "edited", "修复返回", body=s.row.code)
    # 关掉没合并的，之后改标题也不关联。
    await _pr(s, "edited", s.row.code, state="closed")
    assert ("pr_open", PR8) not in _stages(s.row)
    # 后来才在标题里补上编号的。
    await _pr(s, "edited", s.row.code)
    assert ("pr_open", PR8) in _stages(s.row)


async def test_an_agent_at_work_registers_its_own_pr(s):
    """AI 员工常用同事的 GitHub 账号开 PR：没人接手、有员工在做时，开着的不当成他本人的。"""
    child = await _child(s)
    child.status = "in_progress"
    await s.db.commit()
    await _pr(s, "opened", s.row.code)
    assert ("pr_open", PR8) not in _stages(s.row)
    # 合并了还没人登记的照样关联、当场记已合并；没人接手的照旧叫牵头的员工。
    await _pr(s, "closed", s.row.code, **MERGED)
    assert _stages(s.row)[-2:] == [("pr_open", PR8), ("merged", PR8)]
    wakes = json.dumps(s.row.delivery.get("github_wake") or [], ensure_ascii=False)
    note = (await _latest_turn(s.db, s.row)).payload.get("work_note") or ""
    assert "已经合并" in wakes + note


async def test_a_code_added_after_the_merge_counts_at_once(s):
    await _take(s)
    await _pr(s, "edited", s.row.code, **MERGED)
    assert _stages(s.row)[-2:] == [("pr_open", PR8), ("merged", PR8)]


async def test_a_pr_without_a_code_goes_to_the_only_task_he_holds(s):
    """没写编号的：手上只接着一件、仓库也对得上才关联；别的都不猜。"""
    url = PR8.replace("/8", "/{}")
    await _pr(s, "opened", "修复返回")  # 还没接手
    await _take(s)
    await _pr(s, "synchronize", "修复返回")  # 不是刚开的
    other_repo = {"html_url": "https://github.com/acme/other/pull/9"}
    await _pr(s, "opened", "别的仓库", number=9, **other_repo)
    assert len(delivery.prs(s.row)) == 1
    await _pr(s, "opened", "修复返回", number=10)
    assert ("pr_open", url.format(10)) in _stages(s.row)
    said = await s.db.scalar(
        select(WorkTaskEvent.human_text)
        .where(WorkTaskEvent.work_task_id == s.row.id, WorkTaskEvent.kind == "stage")
        .order_by(WorkTaskEvent.id.desc())
    )
    assert "没写任务编号" in said
    # 说明里写了仓库名的，还没有 PR 也认。
    assert not await takeover._about(s.db, s.row, "acme/other")
    s.row.brief = "改 acme/other 的列表"
    await s.db.flush()
    assert await takeover._about(s.db, s.row, "acme/other")
    assert not await takeover._about(s.db, s.row, "acme/othe")
    # 又接了一件：分不清是哪件。
    second = WorkTask(title="另一件", status="in_progress", brief="改 shop")
    s.db.add(second)
    await s.db.flush()
    second.root_id = second.id
    local_dev.put(second, local_dev.of(s.row))
    await s.db.commit()
    await _pr(s, "opened", "再修", number=11)
    assert ("pr_open", url.format(11)) not in _stages(s.row)


async def test_the_branch_of_a_pr_an_agent_registers(s):
    """员工登记 PR 时从先收到的事件里找分支名；子任务的页面只列它自己开的。"""
    child = await _child(s)
    await _pr(s, "opened", "改页面", branch="feat/page")
    assert ("pr_open", PR8) not in _stages(s.row)
    made = await _use(
        s.db, child, s.staff, s.turn, "record_stage", {"stage": "pr_open", "url": PR8}
    )
    assert made["ok"], made
    await s.db.refresh(s.row)
    mine = [{"name": "shop#8", "url": PR8, "branch": "feat/page", "state": "open"}]
    (own,) = (await view.detail(s.db, child, s.bob))["prs"]
    assert own.pop("at") and [own] == mine
    assert len((await view.detail(s.db, s.row, s.bob))["prs"]) == 2
    # 之前登记、没记分支的，下次有动静时补上；合并了的排到后面。
    await _pr(s, "synchronize", "返回", number=7, branch="old-branch")
    await _pr(s, "closed", "改页面", branch="feat/page", **MERGED)
    prs = delivery.prs(s.row)
    assert [(p["branch"], p["state"]) for p in prs] == [
        ("old-branch", "open"),
        ("feat/page", "merged"),
    ]


# ---- 接手 ----


async def test_taking_over_stops_the_coder_and_the_merge_card(s, monkeypatch):
    coder, tester = await _child(s, "改页面"), await _child(s, "查数据")
    for child in (coder, tester):
        child.status = "in_progress"
    card = WorkTask(
        title="问：合并？",
        status="todo",
        parent_id=s.row.id,
        root_id=s.row.id,
        requester_bot_id=s.lead.id,
        assignee_user_id=s.bob.id,
        ask={
            **service.make_ask(
                kind="decision",
                to_user_id=s.bob.id,
                question="合并？",
                options=[{"key": "merge", "label": "同意合并"}],
            ),
            "merge": {"prs": [PR]},
        },
    )
    s.db.add(card)
    await s.db.flush()

    async def maker(session, root, url):
        return coder if url == PR else None

    monkeypatch.setattr(takeover.pr_news, "maker", maker)
    s.row.status, s.row.waiting_on = "waiting", {"kind": "task", "codes": [coder.code]}
    await s.db.commit()
    await _take(s)
    for row in (s.row, coder, tester, card):
        await s.db.refresh(row)
    assert (coder.status, card.status, tester.status) == ("cancelled", "cancelled", "in_progress")
    # 等的那件停了、没有别的在等：不留在「等待」里。
    assert s.row.status == "in_progress" and s.row.waiting_on is None
    assert local_dev.working(s.row) and "local_take" in await _kinds(s)
    note = s.row.delivery["github_wake"][-1]["note"]
    assert coder.code in note and tester.code in note and "cancel_task" in note
    # 再接一次什么都不变；别人不能抢。
    before = await _kinds(s)
    await _take(s)
    assert await _kinds(s) == before
    s.row.requester_user_id = s.alice.id
    with pytest.raises(service.WorkTaskError, match="已经由bob在本地开发"):
        await takeover.take(s.db, s.row, s.alice, BASE)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"status": "done"}, "任务已结束"),
        ({"status": "review"}, "已经交付"),
        ({"status": "waiting", "waiting_on": {"kind": "paused"}}, "暂停着"),
        ({"assignee_bot_id": None}, "不是 AI 员工在做"),
    ],
)
async def test_what_cannot_be_taken_over(s, change, why):
    for key, value in change.items():
        setattr(s.row, key, value)
    with s.db.no_autoflush, pytest.raises(service.WorkTaskError, match=why):
        await takeover.take(s.db, s.row, s.bob, BASE)
    await s.db.rollback()


async def test_strangers_and_subtasks_are_refused(s):
    eve = await _person(s.db, "eve")
    child = await _child(s)
    with pytest.raises(service.WorkTaskError, match="只有能管这件事的人"):
        await takeover.take(s.db, s.row, eve, BASE)
    with pytest.raises(service.WorkTaskError, match="一件事里的一步"):
        await takeover.take(s.db, child, s.bob, BASE)
    with pytest.raises(service.WorkTaskError, match="没有人在本地开发"):
        await takeover.ready(s.db, s.row, s.bob, "", [])


async def test_no_merge_card_while_he_is_working(s):
    await _take(s)
    for ask in ({"pr_url": PR}, {"release_repo": REPO, "release_env": "prod"}):
        said = await _call(
            s, "ask_human", to_user_id=str(s.bob.id), question="可以吗？", context="改完了", **ask
        )
        assert "bob正在本地开发" in said["message"], said


async def test_the_lead_is_left_alone_while_he_works(s):
    """它手上没别的事就停着：不马上再叫一轮，巡检不催，也不算没人管；三天没动静才叫它问一句。"""
    await _take(s)
    await github_hooks.tick(s.db, utcnow(), CFG)
    await s.db.commit()
    turn = await _latest_turn(s.db, s.row)
    await _opens(s, turn)
    await _ends(s, turn, "知道了，他在本地做。")
    await s.db.refresh(s.row)
    assert s.row.status == "in_progress" and s.row.waiting_on is None
    assert (await _latest_turn(s.db, s.row)).id == turn.id
    later = utcnow() + timedelta(days=1)
    assert await patrol.judge(s.db, s.row, later) is None
    assert s.row.code not in {left.code for left in await nobody.find(s.db, later)}
    verdict = await patrol.judge(s.db, s.row, later + timedelta(days=3))
    assert verdict is not None and "bob在本地开发" in verdict.note
    # 说改好了就照常催。
    await _ready(s)
    s.row.delivery = {k: v for k, v in s.row.delivery.items() if k != "github_wake"}
    verdict = await patrol.judge(s.db, s.row, later)
    assert verdict is not None and "在本地开发" not in verdict.note


# ---- 部署 ----


async def _deploys(s, conclusion: str, run_id: int) -> None:
    run = _run(run_id, "ship", "completed", conclusion, MERGE_SHA)
    run["workflow_run"]["pull_requests"] = []
    await _event(s.db, "workflow_run", run)
    await s.db.commit()
    await github_hooks.tick(s.db, utcnow(), CFG)
    await s.db.commit()
    await s.db.refresh(s.row)


async def test_deploys_are_recorded_and_he_is_told_when_one_fails(s):
    await _take(s)
    await _pr(s, "closed", s.row.code, **MERGED)
    turn = await _latest_turn(s.db, s.row)
    await _deploys(s, "failure", 51)
    await _deploys(s, "success", 52)
    assert [d["conclusion"] for d in s.row.delivery["deployments"]] == ["failure", "success"]
    (told,) = await _private(s)
    assert told.target == {"user_id": "ou_bob"}
    assert "发布没成功" in json.dumps(told.payload, ensure_ascii=False)
    assert (await _latest_turn(s.db, s.row)).id == turn.id


async def test_he_is_asked_once_after_a_deploy(s):
    await _take(s)
    noon = datetime(2099, 12, 2, 4, 0, tzinfo=UTC)  # 北京时间 12 点

    def deployed(at: datetime) -> None:
        data = dict(s.row.delivery)
        data["deployments"] = [{"env": "sand", "conclusion": "success", "at": at.isoformat()}]
        s.row.delivery = data

    assert await takeover.tick(s.db, noon, BASE) == 0  # 还没部署
    deployed(noon - timedelta(hours=1))
    await s.db.commit()
    assert await takeover.tick(s.db, noon, BASE) == 0  # 刚部署
    assert await takeover.tick(s.db, noon + timedelta(hours=12), BASE) == 0  # 半夜
    assert await takeover.tick(s.db, noon + timedelta(hours=2), BASE) == 1
    assert await takeover.tick(s.db, noon + timedelta(hours=3), BASE) == 0  # 只问一次
    (told,) = await _private(s)
    assert f"coreman tasks ready {s.row.code}" in json.dumps(told.payload, ensure_ascii=False)


# ---- 改好了、交回 ----


async def test_ready_wakes_the_lead_with_what_the_platform_saw(s):
    await _take(s)
    await _finish_runs(s.db, s.row)
    pull = SimpleNamespace(
        head=HEAD,
        merged=True,
        state="closed",
        merge_commit=MERGE_SHA,
        merged_at=None,
        merged_by="bob-gh",
        branch="feat/back",
    )
    await _ready(s, "返回改好了，在 sand 测", [(PR8, pull)])
    # 没写编号的 PR 补上了，合并也记了。
    assert _stages(s.row)[-2:] == [("pr_open", PR8), ("merged", PR8)]
    assert local_dev.of(s.row)["state"] == local_dev.READY
    note = s.row.delivery["github_wake"][-1]["note"]
    assert "返回改好了，在 sand 测" in note and f"已合并：{PR8}，还没看到部署" in note
    assert f"没合并：{PR}" in note and "安排复测" in note
    s.row.delivery = {k: v for k, v in s.row.delivery.items() if k != "github_wake"}
    await s.db.commit()
    await _ready(s, "又改了一处")
    await github_hooks.tick(s.db, utcnow(), CFG)
    await s.db.commit()
    assert "又改了一处" in (await _latest_turn(s.db, s.row)).payload["work_note"]
    assert "安排复测和验收" in local_dev.rules(s.row)
    # 测出问题再接手，又回到正在改。
    await _take(s)
    assert local_dev.working(s.row)


async def test_giving_it_back_ends_local_development(s):
    await _take(s)
    await takeover.give_back(s.db, s.row, s.bob, "还差列表页")
    await s.db.commit()
    assert local_dev.of(s.row) == {} and local_dev.rules(s.row) == ""
    assert "还差列表页" in s.row.delivery["github_wake"][-1]["note"]
    assert (await _kinds(s))[-1] == "local_return"


async def test_bad_pr_links_are_refused():
    with pytest.raises(service.WorkTaskError, match="不是 GitHub PR 链接"):
        takeover.pr_urls(["https://example.com/pull/1"])
    assert takeover.pr_urls([PR, PR + "/files"]) == [PR + "/files"]


# ---- 看得到 ----


async def test_everyone_sees_who_has_it(s):
    await _child(s, "查数据")
    await _take(s)
    names = await view.names_of(s.db, *view.ids_of([s.row]))
    mine = view.task_out(s.row, names, s.bob)["local_dev"]
    assert mine["state"] == "working" and mine["name"] == "bob" and mine["can_act"]
    eve = await _person(s.db, "eve")
    assert not view.task_out(s.row, names, eve)["local_dev"]["can_act"]
    card = json.dumps((await progress.render(s.db, s.row, BASE)).card, ensure_ascii=False)
    assert "bob在本地开发" in card
    assert "不发合并卡" in local_dev.rules(s.row)


async def test_handing_the_task_to_someone_else_clears_it(s):
    await _take(s)
    await service.assign(s.db, s.row, s.bob, service.Assignee("human", s.alice.id))
    assert local_dev.of(s.row) == {}
