"""验收卡（ask_human 带 acceptance）：问需求负责人或报问题的人，点一下通过平台就记好验收；
牵头的事里请人验收不再派任务（先问接不接、看完还要回来点完成）。"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.chat.dispatch import is_lead
from coreman.core.db.models import OutboxItem, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    agent_tools,
    cards,
    delivery,
    merge_review,
    progress,
    service,
    view,
    waiting_digest,
)
from tests.integration.test_work_task_delivery import PR, PREVIEW, REVIEW, _ask_and_answer
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_progress import _setup, _subtask, _tool
from tests.integration.test_work_task_ship import _click, _resumed

FIRST, NEXT = "a" * 40, "b" * 40
KEY = merge_review.pr_key(PR)
# 同一件事里的另一个 PR：另一个人报的问题。
WEB = "https://github.com/o/web/pull/3"
WEB_KEY = merge_review.pr_key(WEB)
STEPS = "这次改了退货页，要你看三处：\n" + "\n".join(
    f"{n}. 打开 https://r-session-1.dev.example.com/return?step={n} ，应该看到第 {n} 步的说明和按钮"
    for n in range(1, 16)
)
CARD = {"question": "退货页改好了，请验收", "context": STEPS, "acceptance": True}


class Dev:
    """一件开发类的事：调度员牵头，alice 提的需求，bob 是技术负责人，PR 已经开了。"""

    def __init__(self, db: Any, group: tuple[Any, ...], pull: dict[str, Any]) -> None:
        # pull：PR 现在的样子；pulls：和它不一样的那几个（按 PR 记号）。
        self.db, self.pull = db, pull
        self.pulls: dict[str, dict[str, Any]] = {}
        self.lead, _, self.alice, self.bob, self.staff, self.turn, _, self.row = group

    async def use(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        made = await _use(self.db, self.row, self.lead, self.turn, name, args)
        await self.db.commit()
        return made

    async def ask(self, **extra: Any) -> WorkTask:
        """发一张验收卡，停下等，有一张答了就交回。"""
        made = await self.use("ask_human", {**CARD, **extra})
        assert "平台已经记好 accepted" in made.get("next", ""), made
        assert (await self.use("wait_for", {"wake_on": "any"}))["ok"]
        await _finish_runs(self.db, self.row)
        await self.db.commit()
        question = await self.db.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
        assert question is not None
        return question

    async def click(self, question: WorkTask, person: Any, option: str = "accepted") -> None:
        await _click(self.db, question, person, option)

    async def merge(self, *urls: str) -> dict[str, Any]:
        """问合并，几个 PR 的放一张卡。"""
        first, *more = [
            {"pr_url": url, "report_commit": self.at(url)["head"], "touches_money": False}
            for url in urls or (PR,)
        ]
        return await self.use(
            "ask_human",
            {
                "question": "同意合并吗？",
                "context": "看过再定",
                "to_user_id": str(self.bob.id),
                "preview_url": PREVIEW,
                **{**REVIEW, **first},
                **({"more": more} if more else {}),
            },
        )

    def at(self, url: str) -> dict[str, Any]:
        return {**self.pull, **self.pulls.get(merge_review.pr_key(url), {})}

    async def opened(self, url: str, **state: Any) -> None:
        """又开了一个 PR。"""
        self.pulls[merge_review.pr_key(url)] = state
        assert (await self.use("record_stage", {"stage": "pr_open", "url": url}))["ok"]

    def accepted(self) -> list[dict[str, Any]]:
        history = (self.row.delivery or {}).get("history") or []
        return [h for h in history if h["stage"] == "accepted"]

    async def note(self) -> str:
        """交回调度员的那一轮写的话。"""
        task = await _resumed(self.db, self.row)
        return str(task.payload["work_note"]) if task else ""


@pytest.fixture
async def dev(db_session, monkeypatch: pytest.MonkeyPatch) -> Dev:
    case = Dev(
        db_session,
        await _group(db_session, monkeypatch),
        {"head": FIRST, "merged": False},
    )

    async def read(url: str, *, http: Any = None) -> merge_review.PullRequest:
        pull = case.at(url)
        state = "closed" if pull["merged"] or pull.get("closed") else "open"
        return merge_review.PullRequest("t", pull["head"], state, pull["merged"], base="main")

    monkeypatch.setattr(merge_review, "read", read)
    assert (await case.use("record_stage", {"stage": "pr_open", "url": PR}))["ok"]
    return case


def _panel(question: WorkTask) -> dict[str, Any]:
    """卡上「要你看的」。"""
    elements = cards.ask_elements(question, question.ask)
    (panel,) = [e for e in elements if e["tag"] == "collapsible_panel"]
    return panel


async def test_the_card_shows_what_to_look_at_and_asks_the_requester(dev: Dev):
    question = await dev.ask()
    # 没写问谁：问需求负责人。
    assert question.assignee_user_id == dev.alice.id
    assert [o["label"] for o in question.ask["options"]] == ["验收通过", "该问别人"]
    # 要看的场景整段展开，不截断也不用先点开。
    panel, form = _panel(question), cards.ask_elements(question, question.ask)[-1]
    assert panel["expanded"] is True
    assert panel["header"]["title"]["content"] == "**要你看的**"
    shown = panel["elements"][0]["content"]
    assert shown == re.sub(r"(https://\S+)", r"[#链接](\1)", STEPS)
    # 不通过的写哪里不对。
    entry, submit = [column["elements"][0] for column in form["elements"][-1]["columns"]]
    assert entry["placeholder"]["content"] == "哪里不对"
    assert submit["text"]["content"] == "有问题"
    # 群里和任务页都写在等他验收。
    rendered = await progress.render(dev.db, dev.row, BASE)
    assert rendered is not None and "退货页改好了，请验收" in str(rendered.card)
    seen = await view.detail(dev.db, dev.row, dev.alice)
    (ask,) = seen["overview"]["asks"]
    assert ask["acceptance"] and ask["can_answer"]
    assert (await view.detail(dev.db, question, dev.alice))["now"] == (
        "等alice验收：退货页改好了，请验收"
    )
    asked = {**question.ask, "created_at": (utcnow() - timedelta(days=1)).isoformat()}
    question.ask = asked
    await dev.db.commit()
    ((_, items),) = (await waiting_digest.collect(dev.db, utcnow())).items()
    assert [item.verb for item in items] == ["等你验收"]


async def test_one_click_records_the_version_he_looked_at(dev: Dev):
    question = await dev.ask()
    # 他还没点，员工又推了一版：他看的是发卡时那一版。
    dev.pull["head"] = NEXT
    await dev.click(question, dev.alice)
    assert question.status == "done" and question.summary == "验收通过"
    (entry,) = dev.accepted()
    assert (entry["approver_id"], entry["by"]) == (str(dev.alice.id), "平台")
    assert (entry["heads"], entry["head"]) == ({KEY: FIRST}, FIRST)
    assert dev.row.delivery["stage"] == "accepted"
    assert dev.row.delivery["accepted_by"] == str(dev.alice.id)
    said = await dev.db.scalar(
        select(WorkTaskEvent.human_text).where(
            WorkTaskEvent.work_task_id == dev.row.id,
            WorkTaskEvent.kind == "stage",
            WorkTaskEvent.actor_type == "system",
        )
    )
    assert said == "阶段：需求方验收（alice在验收卡上点了通过）"
    # 交回调度员：不用再记，接着问合并。
    note = await dev.note()
    assert "平台已经记好需求方验收" in note and "接着问合并" in note
    # 新的那一版他没看过：问合并前要复验。
    refused = await dev.merge()
    assert refused["error"] and "按当前提交复验" in refused["message"]
    dev.pull["head"] = FIRST
    assert (await dev.merge()).get("code")


async def test_whoever_reported_it_can_accept(dev: Dev):
    """修的是别人报的问题：问报的那个人，他不是负责人，点了通过一样算数。"""
    carol, dave = await _person(dev.db, "carol"), await _person(dev.db, "dave")
    question = await dev.ask(to_user_id=str(carol.id))
    await dev.click(question, carol)
    assert [h["approver"] for h in dev.accepted()] == ["carol"]
    assert (await dev.merge()).get("code")
    # 他在群里说通过、调度员记成完成的，也能照他的名字记；没用验收卡问过的人不行。
    again = await dev.ask(to_user_id=str(carol.id))
    done = await dev.use("resolve_task", {"code": again.code, "result": "群里说可以了"})
    assert done["ok"], done
    stage = {"stage": "accepted", "approver_id": str(carol.id)}
    assert (await dev.use("record_stage", stage))["ok"]
    await _ask_and_answer(dev.db, dev.row, dev.lead, dev.turn, dave)
    refused = await dev.use("record_stage", {**stage, "approver_id": str(dave.id)})
    assert refused["error"] and "验收卡" in refused["message"]


async def test_any_registered_requirement_owner_can_accept(dev: Dev):
    """需求负责人登记了几位：没写问谁时问主的，另一位点通过也算；口头说通过的照样记得上。"""
    carol = await _person(dev.db, "carol")
    await dev.db.commit()
    names = [str(dev.alice.id), str(carol.id)]
    assert (await dev.use("update_task", {"detail": "x", "requirement_owner_ids": names}))["ok"]
    question = await dev.ask()
    assert question.assignee_user_id == dev.alice.id
    await dev.click(question, carol)
    assert dev.accepted()[-1]["approver_id"] == str(carol.id)
    assert (await dev.merge()).get("code")

    # 没有请她验过的 PR：她是负责人，直接按她说的记。
    await dev.opened(WEB)
    noted = {"stage": "accepted", "url": WEB, "approver_id": str(carol.id)}
    assert (await dev.use("record_stage", noted))["ok"]
    assert (await dev.merge(WEB)).get("code")


async def test_what_is_wrong_goes_back_without_being_recorded(dev: Dev):
    question = await dev.ask()
    before_ask = question.ask
    await service.answer(
        dev.db,
        question,
        dev.alice,
        ask_id=before_ask["id"],
        option="other",
        text="第二步按钮点不动",
    )
    from coreman.core.work_tasks import flow

    await flow.settle(
        dev.db,
        question,
        before_ask=before_ask,
        before_status="todo",
        actor_id=dev.alice.id,
        base_url=BASE,
    )
    await dev.db.commit()
    assert question.summary == "有问题：第二步按钮点不动"
    assert dev.accepted() == [] and dev.row.delivery["stage"] == "pr_open"
    note = await dev.note()
    assert "第二步按钮点不动" in note and "平台已经记好" not in note


async def test_merging_waits_for_everyone_who_was_asked(dev: Dev):
    """一个 PR 请了几个人验：一个人通过不算别人也通过。"""
    carol = await _person(dev.db, "carol")
    first, second = await dev.ask(), await dev.ask(to_user_id=str(carol.id))
    # 一张都没答时，说的是等哪几张，不是叫它再发一张。
    refused = await dev.merge()
    assert refused["error"], refused
    assert f"{first.code}（等alice）、{second.code}（等carol）" in refused["message"]
    await dev.click(first, dev.alice)
    note = await dev.note()
    assert f"还有验收卡没答：{second.code}（等carol）" in note and "接着问合并" not in note
    refused = await dev.merge()
    assert refused["error"] and f"还有验收卡没答：{second.code}（等carol）" in refused["message"]
    # 不用他看了的取消掉，就不再等。
    assert (await dev.use("cancel_task", {"code": second.code, "reason": "同一处问题"}))["ok"]
    assert (await dev.merge()).get("code")


async def test_each_pr_is_accepted_on_its_own(dev: Dev):
    """几个人报的问题各开各的 PR、各验各的：谁的过了先合谁的，没验完的只挡自己。"""
    carol = await _person(dev.db, "carol")
    await dev.opened(WEB, head=NEXT)
    # 开着几个时要写明请他验哪几个。
    refused = await dev.use("ask_human", CARD)
    assert refused["error"], refused
    assert f"开着 2 个 PR（{WEB}、{PR}）" in refused["message"] and "prs" in refused["message"]
    first = await dev.ask(prs=[PR])
    second = await dev.ask(prs=[WEB], to_user_id=str(carol.id))
    assert (first.ask["acceptance"], second.ask["acceptance"]) == (
        {"heads": {KEY: FIRST}},
        {"heads": {WEB_KEY: NEXT}},
    )
    await dev.click(first, dev.alice)
    (entry,) = dev.accepted()
    assert entry["heads"] == {KEY: FIRST}
    # 交回时说清验的是哪个、接着做什么：不提别人那张没答的卡。
    note = await dev.note()
    assert "（验的是 r#7），接着问合并：别的 PR 没验完的不用等" in note
    assert "还有验收卡没答" not in note
    # 两个放一张卡问：只有没验完的那个被挡下，说明其余的可以先问。
    refused = await dev.merge(PR, WEB)
    assert refused["error"], refused
    assert f"web：还有验收卡没答：{second.code}（等carol）" in refused["message"]
    assert "其余的可以先问合并" in refused["message"]
    assert (await dev.merge()).get("code")
    refused = await dev.merge(WEB)
    assert refused["error"] and "其余的可以先问合并" not in refused["message"]
    await dev.click(second, carol)
    assert (await dev.merge(PR, WEB)).get("code")


async def test_one_card_can_cover_several_prs(dev: Dev):
    """一个人要看的几个 PR 放一张卡，点一次都算；之后哪个改了代码只重验哪个。"""
    await dev.opened(WEB, head=FIRST)
    question = await dev.ask(prs=[PR, WEB])
    await dev.click(question, dev.alice)
    assert dev.accepted()[-1]["heads"] == {KEY: FIRST, WEB_KEY: FIRST}
    assert "（验的是 r#7、web#3），接着问合并" in await dev.note()
    dev.pulls[WEB_KEY] = {"head": NEXT}
    refused = await dev.merge(PR, WEB)
    assert refused["error"], refused
    assert "web：需求方验收的是提交 aaaaaaa" in refused["message"]
    assert "\nr：" not in refused["message"] and not refused["message"].startswith("r：")
    assert (await dev.merge()).get("code")


@pytest.mark.parametrize(
    ("args", "why"),
    [
        ({"prs": ["https://github.com/o/r/issues/7"]}, "要填 GitHub 的 PR 链接"),
        ({"prs": [PR, WEB]}, f"{WEB} 没记在这件事上"),
        ({"prs": PR}, "prs 要是 PR 链接的列表"),
        ({"prs": [PR], "acceptance": False}, "prs 只和 acceptance=true 一起用"),
    ],
)
async def test_the_prs_have_to_be_of_this_task(dev: Dev, args: dict[str, Any], why: str):
    refused = await dev.use("ask_human", {**CARD, **args})
    assert refused["error"] and why in refused["message"], refused


async def test_a_pass_noted_by_hand_counts_for_the_pr_he_was_asked_about(dev: Dev):
    """他在群里说可以了、由调度员记的：算在请他验的那个 PR 上，不顺带算上别人报的。"""
    carol = await _person(dev.db, "carol")
    await dev.opened(WEB, head=NEXT)
    question = await dev.ask(prs=[WEB], to_user_id=str(carol.id))
    done = await dev.use("resolve_task", {"code": question.code, "result": "群里说可以了"})
    assert done["ok"], done
    stage = {"stage": "accepted", "approver_id": str(carol.id)}
    # 没请他验过的不能算在他头上。
    refused = await dev.use("record_stage", {**stage, "url": PR})
    assert refused["error"] and "没有用验收卡请他验过 r#7" in refused["message"]
    assert (await dev.use("record_stage", stage))["ok"]
    assert dev.accepted()[-1]["heads"] == {WEB_KEY: NEXT}
    # 需求负责人没用验收卡问过：开着几个时要写明是哪个。
    await _ask_and_answer(dev.db, dev.row, dev.lead, dev.turn, dev.alice)
    stage = {"stage": "accepted", "approver_id": str(dev.alice.id)}
    refused = await dev.use("record_stage", stage)
    assert refused["error"] and "记阶段写在 url 里" in refused["message"]
    assert (await dev.use("record_stage", {**stage, "url": PR}))["ok"]
    assert dev.accepted()[-1]["heads"] == {KEY: FIRST}


async def test_waiving_is_for_one_pr(dev: Dev):
    """没东西可看的免验收：只免写明的那个 PR，别的照样要验。"""
    await dev.opened(WEB, head=NEXT)
    stage = {"stage": "accepted", "waived": True, "note": "只改了日志"}
    refused = await dev.use("record_stage", stage)
    assert refused["error"] and "开着 2 个 PR" in refused["message"]
    assert (await dev.use("record_stage", {**stage, "url": WEB}))["ok"]
    assert (dev.accepted()[-1]["heads"], dev.accepted()[-1]["waived"]) == ({WEB_KEY: NEXT}, True)
    assert (await dev.merge(WEB)).get("code")
    refused = await dev.merge()
    assert refused["error"] and "还没有记到这个 PR" in refused["message"]


async def test_the_light_lane_does_not_wait_for_acceptance_cards(
    dev: Dev, monkeypatch: pytest.MonkeyPatch
):
    """轻量通道由技术负责人看 diff 一人拍板：有验收卡没答也问得了。"""

    async def get(path: str, *, http: Any = None) -> Any:
        patch = "@@ -1 +1 @@\n-旧\n+新"
        file = {"filename": "zh.ts", "status": "modified", "additions": 1, "deletions": 1}
        return [{**file, "patch": patch}] if path.endswith("files?per_page=4") else None

    monkeypatch.setattr(merge_review, "_get", get)
    await dev.ask()
    assert (await dev.merge())["error"]
    light = {"to_user_id": str(dev.bob.id), "pr_url": PR, "light": True, "touches_money": False}
    asked = {"question": "同意合并吗？", "context": "改文案", **light}
    assert (await dev.use("ask_human", asked)).get("code")


async def test_a_late_click_does_not_move_a_released_task_back(dev: Dev):
    """上线后才请他看一眼的、或者他点晚了：记下验收，阶段还是已上线，照样能交付。"""
    late = await dev.ask()
    history = [*dev.row.delivery["history"], {"stage": "merged", "url": PR}, {"stage": "released"}]
    dev.row.delivery = {**dev.row.delivery, "stage": "released", "history": history}
    dev.pull["merged"] = True
    await dev.db.commit()
    after = await dev.ask(question="已经上线了，请看一眼", to_user_id=str(dev.bob.id))
    assert after.ask["acceptance"] == {"heads": {KEY: ""}}
    await dev.click(late, dev.alice)
    await dev.click(after, dev.bob)
    assert len(dev.accepted()) == 2 and delivery.released(dev.row)
    assert "接着问合并" not in await dev.note()
    # 上线后看的这一眼不算验过之后才开的 PR。
    await dev.opened(WEB, merged=False)
    refused = await dev.merge(WEB)
    assert refused["error"] and "还没有记到这个 PR" in refused["message"]


async def test_another_open_pr_still_moves_the_stage(dev: Dev):
    """前一个仓库已经合并，又请他验收下一个仓库的：阶段照常走到验收。"""
    history = [*dev.row.delivery["history"], {"stage": "merged", "url": PR}]
    dev.row.delivery = {**dev.row.delivery, "stage": "merged", "history": history}
    await dev.db.commit()
    await dev.opened(WEB)
    question = await dev.ask(prs=[WEB])
    dev.row.delivery = {**dev.row.delivery, "stage": "merged"}
    await dev.db.commit()
    await dev.click(question, dev.alice)
    assert dev.row.delivery["stage"] == "accepted"


@pytest.mark.parametrize(
    "extra",
    [
        {"options": ["通过"]},
        {"items": [{"question": "一", "options": ["是"]}]},
        {"settled": [{"question": "一", "decision": "A", "basis": "推荐"}]},
        {"pr_url": PR},
        {"preview_url": PREVIEW},
        {"report_url": "https://files.example.com/r.html"},
        {"release_repo": "https://github.com/o/r"},
        {"more": [{"pr_url": PR}]},
    ],
)
async def test_the_card_has_a_fixed_shape(dev: Dev, extra: dict[str, Any]):
    (key,) = extra
    refused = await dev.use("ask_human", {**CARD, **extra})
    assert refused["error"] and f"验收卡不带 {key}" in refused["message"], refused


async def test_acceptance_is_not_counted_against_the_limit(
    dev: Dev, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(agent_tools, "MAX_ASKS_PER_LEAD_CHAIN", 1)
    first = await dev.ask()
    assert (await dev.use("cancel_task", {"code": first.code, "reason": "换一版"}))["ok"]
    plain = {"question": "口径？", "options": ["A"], "context": "背景", "must": "only_he"}
    assert (await dev.use("ask_human", plain)).get("code")
    assert (await dev.use("ask_human", plain))["error"]
    await dev.ask()


async def test_only_the_lead_of_a_development_task_sends_it(db_session, dev: Dev):
    made = await dev.use("create_task", _subtask(dev.staff[0], "改退货页"))
    task = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    refused = await _use(db_session, task, dev.staff[0], dev.turn, "ask_human", CARD)
    assert refused["error"] and "写进结果交回" in refused["message"]


async def test_it_still_works_after_the_task_goes_to_another_employee(db_session, dev: Dev):
    """牵头的开发任务转交给普通员工：平台照样要他先请人验收，验收卡就由他发，不算问人的次数。"""
    dev.row.assignee_bot_id = dev.staff[0].id
    await db_session.commit()
    assert not is_lead(dev.row)

    async def use(name: str, args: dict[str, Any]) -> dict[str, Any]:
        made = await _use(db_session, dev.row, dev.staff[0], dev.turn, name, args)
        await db_session.commit()
        return made

    dev.use = use  # type: ignore[method-assign]
    refused = await dev.merge()
    assert refused["error"] and "acceptance=true" in refused["message"]
    for _ in range(agent_tools.MAX_ASKS_PER_CHAIN + 1):
        made = await use("ask_human", CARD)
        assert made.get("code"), made
        question = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
        await dev.click(question, dev.alice)
    assert dev.accepted() and (await dev.merge()).get("code")


async def test_other_kinds_of_tasks_ask_as_usual(db_session):
    lead, _, alice, root = await _setup(db_session)
    refused = await _tool(db_session, root, lead, "ask_human", CARD)
    assert refused["error"] and "照常用 question、options 问" in refused["message"]
    # 请人验收也不派任务：直接问他。
    person = {"type": "human", "id": str(alice.id)}
    task = {"title": "验收周报", "brief": "看一眼对不对", "assignee": person}
    refused = await _tool(db_session, root, lead, "create_task", task)
    assert refused["error"] and "must=only_he" in refused["message"]


async def test_asking_someone_to_accept_is_not_a_task(db_session, dev: Dev):
    person = {"type": "human", "id": str(dev.alice.id)}
    task = {"title": "复验退货页", "brief": "看一眼对不对", "assignee": person}
    refused = await dev.use("create_task", task)
    assert refused["error"] and "acceptance=true 发验收卡" in refused["message"]
    # 派给 AI 员工的、不是请人验收的，照常派。
    assert (await dev.use("create_task", _subtask(dev.staff[0], "准备验收数据"))).get("code")
    other = {**task, "title": "准备测试账号", "human_only": "账号只有他开得了"}
    other["human_reason"] = "account"
    assert (await dev.use("create_task", other)).get("code")
    # 接子任务的员工交回去，由牵头的调度员发卡。
    made = await dev.use("create_task", _subtask(dev.staff[1], "改退货页"))
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    refused = await _use(db_session, child, dev.staff[1], dev.turn, "create_task", task)
    assert refused["error"] and "由牵头的调度员发验收卡" in refused["message"]


async def test_without_a_lead_it_is_handed_out_as_usual(db_session):
    """没有调度员牵头的事发不了验收卡：请人验收照常派给他。"""
    _, helper, alice, root = await _setup(db_session, source="web")
    root.assignee_bot_id = helper.id
    await db_session.commit()
    task = {
        "title": "验收周报",
        "brief": "看一眼对不对",
        "assignee": {"type": "human", "id": str(alice.id)},
        "human_only": "要他本人看",
        "human_reason": "account",
    }
    assert (await _tool(db_session, root, helper, "create_task", task)).get("code")


@pytest.mark.parametrize(("owners", "asked"), [(["tech"], "bob"), ([], "carol")])
async def test_who_is_asked_when_nobody_is_named(dev: Dev, owners: list[str], asked: str):
    """没有需求负责人的问技术负责人，都没有的问代表人。"""
    carol = await _person(dev.db, "carol")
    dev.row.owners = {role: dev.row.owners[role] for role in owners} or None
    dev.row.principal_user_id = carol.id
    await dev.db.commit()
    question = await dev.ask()
    assert question.assignee_user_id == {"bob": dev.bob.id, "carol": carol.id}[asked]


async def test_a_long_list_says_where_the_rest_is(dev: Dev):
    question = await dev.ask(context=STEPS + "\n" + "例" * 3000)
    panel = _panel(question)
    assert "全文见任务页" in panel["header"]["title"]["content"]
    shown = re.sub(r"\[#链接\]\((.*?)\)", r"\1", panel["elements"][0]["content"]).replace(
        "<br>", "\n"
    )
    assert len(shown) <= 3001 and panel["expanded"]


async def test_the_progress_card_says_who_is_checking_it(db_session):
    """被请的人不在群里、卡私信给他的：群里的进展卡上写在等他验收，不写成等他回答。"""
    lead, _, _, root = await _setup(db_session)
    root.goal_kind = "development"
    carol = await _person(db_session, "carol")
    made = await _tool(db_session, root, lead, "ask_human", {**CARD, "to_user_id": str(carol.id)})
    assert made.get("code"), made
    rendered = await progress.render(db_session, root, BASE)
    assert rendered is not None
    assert "等 **carol** 验收（已私信）：退货页改好了，请验收" in str(rendered.card)


async def test_nothing_is_sent_twice(dev: Dev):
    """画在群里的进展卡上：不另发一张，也不私信。"""
    question = await dev.ask()
    keys = set(await dev.db.scalars(select(OutboxItem.dedupe_key)))
    assert not [k for k in keys if k.startswith(f"work-task:{question.id}:")]


async def test_one_card_at_a_time_for_the_same_pr(dev: Dev):
    """同样的 PR 他手上还有没答的验收卡：不再发第二张；请别人看、看别的 PR 的照发。"""
    first = await dev.ask()
    out = await dev.use("ask_human", CARD)
    assert out["error"] == "invalid_arguments" and first.code in out["message"], out
    assert (await dev.use("ask_human", {**CARD, "to_user_id": str(dev.bob.id)})).get("code")
    await dev.opened(WEB)
    assert (await dev.use("ask_human", {**CARD, "prs": [WEB]})).get("code")
    out = await dev.use("ask_human", {**CARD, "prs": [WEB, PR]})
    assert out["error"] == "invalid_arguments"


async def test_looking_again_only_at_what_changed(dev: Dev):
    """看过一次的再请他看：卡片开头写明只看变了的；没写变了什么的提醒员工。"""
    first = await dev.ask()
    await dev.click(first, dev.alice)
    changed = {"changes": "只改了第 3 步的按钮文案", "untested": "没有"}
    again = await dev.ask(**changed)
    assert again.ask["again"] == first.code
    shown = str(cards.ask_elements(again, again.ask))
    assert f"你在 {first.code} 看过，这次只看变了的" in shown
    await dev.click(again, dev.alice)
    out = await dev.use("ask_human", CARD)
    assert again.code in out["note"] and "changes" in out["note"]
    # 没看过的人，照常从头看。
    out = await dev.use("ask_human", {**CARD, "to_user_id": str(dev.bob.id)})
    assert "note" not in out
