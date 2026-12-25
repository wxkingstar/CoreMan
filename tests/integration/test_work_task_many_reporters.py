"""几个人在一个群里各自报问题，从头走到尾：各验各的、没验的只挡自己，放行人点一次同意合并同一个
仓库的几个修复，上线一批就交付一批，没做完的和新报的接着做下一批。"""

from __future__ import annotations

from typing import Any

import pytest

from coreman.core.db.models import RepoGate, Task, User, WorkTask
from coreman.core.work_tasks import service
from tests.fakes.github import HEAD, GitHub
from tests.integration.test_work_task_batches import DONE, _count, _get, _link, _reports, _turns
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_group_create import _person
from tests.integration.test_work_task_lead_turns import _turn_ends
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_ship import MERGE_CARD, _click
from tests.integration.test_work_task_ship_github import SAND, Case, _push, _stages
from tests.integration.test_work_task_ship_repos import WEB, _question, _repos, _tool, _writes

OPS = "https://github.com/o/ops/pull/7"
# o/web 里除了 #7 还有五个修复，各开各的 PR。
WEB_8, WEB_9, WEB_10, WEB_11, WEB_12 = (
    f"https://github.com/o/web/pull/{number}" for number in range(8, 13)
)
R_8 = "https://github.com/o/r/pull/8"


class Group:
    """一个任务群：alice、carol 登记成需求负责人，dave 只是报了一个问题；三个仓库都由 bob 放行。"""

    def __init__(self, case: Case, web: GitHub, ops: GitHub, carol: User, dave: User) -> None:
        self.case, self.web, self.ops = case, web, ops
        self.alice, self.bob, self.carol, self.dave = case.alice, case.bob, carol, dave
        # 每个人点了几次。
        self.clicks: dict[str, int] = {}

    async def use(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        case = self.case
        made = await _use(case.db, case.row, case.lead, case.turn, name, args)
        await case.db.commit()
        return made

    async def fixed(self, url: str, sha: str) -> None:
        """员工修好一个问题、开了 PR；合并后的提交是 `sha`，主干构建会过。"""
        repo = self.case.github.at(url)
        repo.open_pr(int(url.rsplit("/", 1)[1]), sha)
        repo.pushes = [_push(id=len(repo.pushes) + 1, head_sha=sha), *repo.pushes]
        assert (await self.use("record_stage", {"stage": "pr_open", "url": url}))["ok"]

    async def to_accept(self, person: User, *urls: str) -> WorkTask:
        """请他验收他报的这几个。"""
        made = await self.use(
            "ask_human",
            {
                "question": "你报的改好了，请验收",
                "context": "逐条打开看",
                "acceptance": True,
                "prs": list(urls),
                "to_user_id": str(person.id),
            },
        )
        return await _question(self.case, made)

    async def to_merge(self, *urls: str) -> dict[str, Any]:
        first, *more = [
            {"pr_url": url, "report_commit": HEAD, "touches_money": False} for url in urls
        ]
        return await _tool(self.case, {**MERGE_CARD, **first, "more": more})

    async def waits(self) -> None:
        """发完卡停下等，之前排的回合都跑完了。"""
        assert (await self.use("wait_for", {"wake_on": "any"}))["ok"]
        await _finish_runs(self.case.db, self.case.row)
        await self.case.db.commit()

    async def click(self, question: WorkTask, person: User, option: str = "accepted") -> None:
        await self.case.db.refresh(question)
        await _click(self.case.db, question, person, option)
        self.clicks[person.login_name] = self.clicks.get(person.login_name, 0) + 1

    async def said(self, person: User, text: str, code: str = "") -> tuple[str, Task]:
        """他在群里说了一句：群里回的话，和排给调度员的那一轮。"""
        line = await _reports(self.case, person, text, code=code)  # type: ignore[arg-type]
        self.case.row = await _latest(self.case)
        return line or "", (await _turns(self.case.db, self.case.row))[-1]

    async def delivered(self, rest: str) -> WorkTask:
        """按批交付、这一轮结束：返回交付了的那一批，之后都在新的一批上做。"""
        old = self.case.row
        made = await self.use("submit_result", {**DONE, "next_batch": rest})
        assert made["ok"], made
        await _turn_ends(self.case.db, old, self.case.lead, self.case.turn, f"{old.code} 完成")
        self.case.row = await _latest(self.case)
        return old


async def _latest(case: Case) -> WorkTask:
    row = await _get(case.db, case.row.code)
    while code := (row.delivery or {}).get("next"):
        row = await _get(case.db, code)
    return row


@pytest.fixture
async def group(db_session, monkeypatch: pytest.MonkeyPatch) -> Group:
    case, web = await _repos(db_session, monkeypatch, [SAND])
    ops = case.github.add("o/ops", "9" * 40)
    ops.pushes = [_push(head_sha=ops.merged)]
    db_session.add(
        RepoGate(repo="o/ops", kind="external", approvers=[case.bob.id], releases=[SAND])
    )
    carol, dave = await _person(db_session, "carol"), await _person(db_session, "dave")
    # 这件事从头开始：谁都还没验过。
    history = [h for h in case.row.delivery["history"] if h["stage"] != "accepted"]
    case.row.delivery = {**case.row.delivery, "history": history}
    await db_session.commit()
    made = Group(case, web, ops, carol, dave)
    owners = [str(case.alice.id), str(carol.id)]
    assert (await made.use("update_task", {"detail": "x", "requirement_owner_ids": owners}))["ok"]
    assert (await made.use("record_stage", {"stage": "pr_open", "url": OPS}))["ok"]
    for number, url in enumerate((WEB_8, WEB_9, WEB_10, WEB_11, WEB_12), start=8):
        await made.fixed(url, f"{number:02d}" * 20)
    return made


async def test_from_the_first_report_to_everything_live(group: Group):
    case, web, github = group.case, group.web, group.case.github
    first = case.row

    # 登记过的需求负责人说的，直接交给调度员派；没登记的先汇总成一句请负责人确认。
    _, turn = await group.said(group.carol, "carol：列表页的价格不对")
    assert turn.payload["work_triggered_by"]["act_as"] == str(group.carol.id)
    assert "work_mode" not in turn.payload
    _, turn = await group.said(group.dave, "dave：导出少一列")
    assert turn.payload["work_mode"] == "discussion"

    # 三个人各验各报的，三张卡一起发出去。
    cards = [
        await group.to_accept(group.alice, WEB, WEB_8, PR),
        await group.to_accept(group.carol, WEB_9, WEB_10, WEB_11, OPS),
        await group.to_accept(group.dave, WEB_12),
    ]
    await group.waits()
    await group.click(cards[0], group.alice)
    await group.click(cards[1], group.carol)

    # dave 还没看：只有他那个放不上合并卡，别的七个一张卡问完。
    ready = [WEB, WEB_8, WEB_9, WEB_10, WEB_11, PR, OPS]
    refused = await group.to_merge(*ready, WEB_12)
    assert refused["error"], refused
    assert "web#12" in refused["message"] and f"{cards[2].code}（等dave）" in refused["message"]
    assert not any(f"web#{number}" in refused["message"] for number in range(7, 12))
    question = await _question(case, await group.to_merge(*ready))
    await group.waits()
    await group.click(question, group.bob, "ship_ok")

    # 按顺序合并，一个仓库只发一次，后面没有再找人。
    await case.tick()
    assert _writes(github, "/merge") == ["o/web"] * 5 + ["o/r", "o/ops"]
    for repo in (web, github, group.ops):
        repo.finish(42)
        await case.tick(20)
    assert _writes(github, "/dispatches") == ["o/web", "o/r", "o/ops"]
    assert question.status == "done"
    note = await case.note()
    assert f"还有 {WEB_12} 没有：接着推进" in note and "带 next_batch 交付" in note
    assert "released" not in _stages(first)

    # 上线了的先交付；dave 那个、他手上的卡都到了下一批。
    assert await group.delivered("dave 报的导出少一列，等他验收") is first
    second = case.row
    assert first.status == "done" and second.title.endswith("（第 2 批）")
    await case.db.refresh(cards[2])
    assert (cards[2].root_id, cards[2].status) == (second.id, "todo")

    # 又有人报问题，说的还是旧的编号：记进正在做的这一批，仍以她的身份交给调度员。
    line, turn = await group.said(group.carol, "carol：订单页也有一处", code=first.code)
    assert line == f"收到，记进 {_link(second)} 了" and await _count(case.db) == 2
    assert turn.payload["work_triggered_by"]["act_as"] == str(group.carol.id)
    await group.fixed(R_8, "7" * 40)
    again = await group.to_accept(group.carol, R_8)
    await group.waits()
    await group.click(cards[2], group.dave)
    await group.click(again, group.carol)
    # 线上现在的版本不包含接下来要合并的。
    for repo in (web, github):
        repo.older.add(repo.tip)
    question = await _question(case, await group.to_merge(WEB_12, R_8))
    await group.waits()
    await group.click(question, group.bob, "ship_ok")
    await case.tick()
    for repo in (web, github):
        repo.finish(43)
        await case.tick(20)
    assert _writes(github, "/merge")[7:] == ["o/web", "o/r"]
    assert _writes(github, "/dispatches")[3:] == ["o/web", "o/r"]
    # 都上线了：平台记好，这一批照平常的办法交付。
    assert _stages(second)[-1] == "released"
    assert (await group.use("submit_result", DONE))["ok"]

    # 九个改动、三个仓库、两批：每个人只点自己的那几下。
    assert group.clicks == {"alice": 1, "carol": 2, "dave": 1, "bob": 2}
    assert {h["approver"] for h in first.delivery["history"] if h["stage"] == "accepted"} == {
        "alice",
        "carol",
    }


async def test_what_he_finds_wrong_holds_up_only_his_own(group: Group):
    """验收没过的那个改好再请他看；别人的已经在路上了，不跟着停。"""
    case, github = group.case, group.case.github
    mine = await group.to_accept(group.alice, WEB, PR)
    his = await group.to_accept(group.dave, WEB_12)
    await group.waits()
    await group.click(mine, group.alice)
    question = await _question(case, await group.to_merge(WEB, PR))
    await group.waits()
    await group.click(question, group.bob, "ship_ok")

    # 平台正在合并、发布的时候他说不对：不记验收，也不影响在发的。
    await case.db.refresh(his)
    await service.answer(
        case.db, his, group.dave, ask_id=his.ask["id"], option="other", text="少了表头"
    )
    await case.db.commit()
    await case.tick()
    for repo in (group.web, github):
        repo.finish(42)
        await case.tick(20)
    assert question.status == "done" and _writes(github, "/dispatches") == ["o/web", "o/r"]
    assert (await group.to_merge(WEB_12))["error"]

    # 改了代码、推了新提交：重新请他看这一个，通过了就能合并。
    group.web.more[12]["head"] = {"sha": "b" * 40}
    again = await group.to_accept(group.dave, WEB_12)
    await group.waits()
    await group.click(again, group.dave)
    args = {**MERGE_CARD, "pr_url": WEB_12, "report_commit": "b" * 40}
    assert (await _tool(case, args)).get("code")
