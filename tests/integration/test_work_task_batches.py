"""按批收尾：这一批都上线了就交付，没做完的和新报的接着开下一批；已经交付的又有人报问题也一样。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select

from coreman.core.chat import dispatch
from coreman.core.db.models import (
    InboundEvent,
    OutboxItem,
    StoredObject,
    Task,
    User,
    WorkTask,
    WorkTaskAttachment,
    WorkTaskEvent,
    WorkTaskFeishuGrant,
)
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    agent_tools,
    batches,
    cards,
    delivery,
    feishu_access,
    group_manage,
    live_check,
    merge_review,
    progress,
    service,
    view,
)
from coreman.runtime.worker.chat import work
from coreman.runtime.worker.chat.models import Verdict
from tests.integration.test_work_task_acceptance import (  # noqa: F401  dev 是夹具
    FIRST,
    NEXT,
    WEB,
    WEB_KEY,
    Dev,
    dev,
)
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import GROUP
from tests.integration.test_work_task_group_manage import _use as _use_group
from tests.integration.test_work_task_lead_turns import _turn_ends
from tests.integration.test_work_task_patrol import _finish_runs

API = "https://github.com/o/api/pull/5"
LEFT = f"验列表页、修导出\n- carol 报的列表页：{WEB}，等她验收\n- dave 报的导出：还在排查"
DONE = {
    "result": "退货改成两步提交，已经上线",
    "output": "o/r#7 已上线",
    "digest": "两步提交",
    "report": "退货改成两步提交，已经上线；列表页和导出是后来报的，接着做",
}


async def _live(dev: Dev, *urls: str) -> None:  # noqa: F811
    """这些 PR 合并了、都发到最后一个环境了，平台记好了；之前排的回合都跑完了。"""
    for url in urls:
        dev.pulls[merge_review.pr_key(url)] = {**dev.at(url), "merged": True}
        delivery.record_system(dev.db, dev.row, "merged", url=url)
    delivery.record_system(dev.db, dev.row, "released")
    await _finish_runs(dev.db, dev.row)
    await dev.db.commit()


async def _refused(dev: Dev, **extra: Any) -> str:  # noqa: F811
    """按批交付被拒的理由。"""
    refused = await dev.use("submit_result", {**DONE, "next_batch": LEFT, **extra})
    assert refused["error"] == "invalid_arguments", refused
    await dev.db.refresh(dev.row)
    return str(refused["message"])


async def _by_batch(dev: Dev, text: str = LEFT, said: str = "") -> WorkTask:  # noqa: F811
    """按批交付、这一轮结束（回复是 `said`）：返回交付了的那一批，`dev.row` 换成接着开的。"""
    old = dev.row
    made = await dev.use("submit_result", {**DONE, "next_batch": text})
    assert "接着开下一批" in made.get("next", ""), made
    await _turn_ends(dev.db, old, dev.lead, dev.turn, said or f"{old.code} 完成：已经上线")
    assert old.status == "done", old.waiting_on
    dev.row = await _get(dev.db, old.delivery["next"])
    return old


async def _get(db: Any, code: str) -> WorkTask:
    found = await db.scalar(
        select(WorkTask).where(WorkTask.code == code).execution_options(populate_existing=True)
    )
    assert found is not None
    return found


async def _sub(dev: Dev, title: str = "排查导出") -> WorkTask:  # noqa: F811
    """派给 AI 员工、正在做的一件子任务。"""
    args = {
        "title": title,
        "brief": "导出少一列",
        "assignee": {"type": "bot", "id": str(dev.staff[0].id)},
    }
    row = await _get(dev.db, (await dev.use("create_task", args))["code"])
    row.status, row.waiting_on = "in_progress", None
    await dev.db.commit()
    return row


def _link(row: WorkTask) -> str:
    return f"[{row.code}]({cards.task_url(BASE, row.code)})"


async def _turns(db: Any, row: WorkTask) -> list[Task]:
    """这件事的会话里排着的回合，按先后。"""
    found = await db.scalars(
        select(Task)
        .where(Task.session_key == f"work:{row.code}", Task.status == "queued")
        .order_by(Task.id)
        .execution_options(populate_existing=True)
    )
    return list(found)


async def _said(db: Any, row: WorkTask, kind: str) -> list[str]:
    found = await db.scalars(
        select(WorkTaskEvent.human_text)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == kind)
        .order_by(WorkTaskEvent.id)
    )
    return [text or "" for text in found]


async def _reports(  # noqa: F811
    dev: Dev,  # noqa: F811
    person: User,
    text: str,
    *,
    code: str = "",
    live: bool = True,
    db: Any = None,
    speakers: list[Any] | None = None,
) -> str | None:
    """他在群里说了一句，调度员判断是补充给 `code` 那件：返回群里回的话。`speakers`：这一轮攒的话
    都是谁说的，不给就是他一个人。"""
    session = db or dev.db
    said = InboundEvent(
        bot_id=dev.lead.id,
        platform="feishu",
        platform_msg_id=f"om_{uuid.uuid4().hex}",
        kind="message",
        chat_type="group",
        chat_id=dev.row.chat_id,
        sender_platform_user_id=f"ou_{person.login_name}",
        payload={},
        reply_context={"chat_id": dev.row.chat_id},
    )
    session.add(said)
    await session.flush()
    _, line = await dispatch.record(
        session,
        plan=dispatch.Plan(action="append", task_code=code or dev.row.code, note=text),
        dispatcher=dev.lead,
        chat_id=dev.row.chat_id,
        event_id=said.id,
        requester_id=person.id,
        requester_name=person.login_name,
        staff=[],
        decision_id=None,
        chat_task_id=dev.turn.id,
        live=live,
        requester_pid=f"ou_{person.login_name}",
        base_url=BASE,
        speakers=speakers,
    )
    await session.commit()
    return line


async def _count(db: Any) -> int:
    """群里一共几件顶层任务。"""
    found = await db.scalar(
        select(func.count()).select_from(WorkTask).where(WorkTask.parent_id.is_(None))
    )
    return int(found or 0)


# ---- 交付这一批 ------------------------------------------------------------------------------


async def test_what_is_live_is_delivered_and_the_rest_goes_on(dev: Dev):  # noqa: F811
    """上线了的这一批直接完成；还开着的子任务、没答的卡、没合并的 PR 原样带到下一批。"""
    carol = await _person(dev.db, "carol")
    await dev.opened(WEB, head=NEXT)
    question = await dev.ask(prs=[WEB], to_user_id=str(carol.id))
    child = await _sub(dev)
    await _live(dev, PR)
    # 要验收人确认的事，按批交付时不再请他验一遍：每个改动都各自验过了。
    dev.row.review_required, dev.row.reviewer_user_id = True, dev.alice.id
    await dev.db.commit()
    assert (await dev.use("wait_for", {"wake_on": "any"}))["ok"]
    assert dev.row.status == "waiting"
    old = await _by_batch(dev)
    new = dev.row

    assert (old.summary, old.ask, old.waiting_on) == (DONE["result"], None, None)
    assert old.closed_at is not None and old.report == DONE["report"]
    assert (new.title, new.summary) == (
        "上线退货新流程（第 2 批）",
        f"接着 {old.code} 做：验列表页、修导出",
    )
    assert new.parent_id is None and new.root_id == new.id and new.goal_kind == "development"
    same = ("chat_id", "owners", "principal_user_id", "requester_user_id", "assignee_bot_id")
    assert all(getattr(new, field) == getattr(old, field) for field in same)
    assert new.principal_pinned and dispatch.is_lead(new)
    assert (old.related_codes, new.related_codes) == ([new.code], [old.code])

    # 要求沿用原来的，写明接着做什么、带过来了什么。
    assert new.brief.startswith(old.brief) and LEFT in new.brief
    assert f"上一批 {old.code} 已经上线交付：{DONE['result']}" in new.brief
    assert f"{question.code}「{question.title}」、{child.code}「排查导出」" in new.brief
    assert f"还没合并的 PR（记过的验收一起带过来了）：{WEB}" in new.brief

    # 员工接着做、卡照样能点；都没被取消。
    for row, status in ((question, "todo"), (child, "in_progress")):
        await dev.db.refresh(row)
        assert (row.parent_id, row.root_id, row.status) == (new.id, new.id, status)
    assert (await _said(dev.db, old, "comment"))[-1] == f"没做完的和后来报的接着在 {new.code} 里做"
    assert (await _said(dev.db, new, "created")) == [f"{old.code} 已经上线交付，接着开第 2 批"]

    # 第一轮排好了，仍由它牵头。
    (first,) = await _turns(dev.db, new)
    assert first.bot_id == dev.lead.id and first.payload["work_trigger"] == batches.TRIGGER
    assert "接着做的" in first.payload["work_note"] and first.payload["work_silent"] is True
    assert (await _said(dev.db, new, "claimed")) == [f"接着上一批，{dev.lead.name}开始这一批"]
    assert await _turns(dev.db, old) == []
    # 群里有它自己的进展卡，带过来的问题在上面。
    card = await dev.db.scalar(
        select(OutboxItem)
        .where(OutboxItem.dedupe_key.like(f"work-task:{new.id}:progress%"))
        .order_by(OutboxItem.id.desc())
    )
    assert card is not None and "退货页改好了，请验收" in str(card.payload["card"])


async def test_an_answer_and_a_result_come_back_to_the_new_batch(dev: Dev):  # noqa: F811
    """上一批发出去的验收卡，点了记在新的一批上、交回新的一批；子任务做完也一样。"""
    carol = await _person(dev.db, "carol")
    await dev.opened(WEB, head=NEXT)
    question = await dev.ask(prs=[WEB], to_user_id=str(carol.id))
    child = await _sub(dev)
    await _live(dev, PR)
    old = await _by_batch(dev)
    dev.row.status, dev.row.waiting_on = "in_progress", None
    await dev.db.commit()
    assert (await dev.use("wait_for", {"wake_on": "any"}))["ok"]
    await _finish_runs(dev.db, dev.row)

    await dev.click(question, carol)
    (entry,) = dev.accepted()
    assert (entry["approver_id"], entry["heads"]) == (str(carol.id), {WEB_KEY: NEXT})
    assert not [h for h in old.delivery["history"] if h["stage"] == "accepted"]
    assert "（验的是 web#3），接着问合并" in await dev.note()
    assert (await dev.merge(WEB)).get("code")

    await _finish_runs(dev.db, dev.row)
    assert (await dev.use("wait_for", {"wake_on": "any"}))["ok"]
    args = {"result": "导出少的那列补上了", "output": "见 PR", "digest": "少一列"}
    made = await agent_tools.invoke(
        dev.db,
        child,
        dev.staff[0],
        "submit_result",
        args,
        chat_task_id=dev.turn.id,
        base_url=BASE,
    )
    assert made["ok"], made
    await _turn_ends(dev.db, child, dev.staff[0], dev.turn, f"{child.code} 完成：补上了")
    assert child.status == "done"
    assert "导出少的那列补上了" in await dev.note()
    await dev.db.refresh(old)
    assert old.status == "done"


async def test_a_pr_accepted_before_goes_straight_to_merging(dev: Dev):  # noqa: F811
    """上一批里验过、还没合并的 PR：验收带过来接着算；合并了的、关掉的不带。"""
    carol = await _person(dev.db, "carol")
    await dev.opened(WEB, head=NEXT)
    await dev.opened(API, head=FIRST)
    question = await dev.ask(prs=[WEB, PR], to_user_id=str(carol.id))
    await dev.click(question, carol)
    await _live(dev, PR)
    old = await _by_batch(dev)
    new = dev.row.delivery
    assert new["earlier"] == [old.id]
    history = [(h["stage"], h.get("url", ""), h.get("heads")) for h in new["history"]]
    # 一张卡验了两个：只带还没合并的那个。
    assert history == [
        ("pr_open", WEB, None),
        ("pr_open", API, None),
        ("accepted", "", {WEB_KEY: NEXT}),
    ]
    assert (new["stage"], new["pr_url"]) == ("accepted", API)
    assert (await dev.merge(WEB)).get("code")
    refused = await dev.merge(API)
    assert refused["error"] and "还没有记到这个 PR" in refused["message"]
    # 她在上一批里答过问题：这一批她在群里说通过的，照样记得上。
    stage = {"stage": "accepted", "url": API, "approver_id": str(carol.id)}
    refused = await dev.use("record_stage", stage)
    assert "没有用验收卡请他验过 api#5" in refused["message"]
    assert await delivery.approver(dev.db, dev.row, str(carol.id)) is not None


async def test_a_batch_with_nothing_open_carries_no_pr(dev: Dev):  # noqa: F811
    """合并了的、没合并就关掉的都不带；回复里写了「还缺」也照样交付，缺什么已经写给下一批。"""
    await _live(dev, PR)
    await dev.opened(WEB, head=NEXT, closed=True)
    dev.row.title = "退" * service.TITLE_MAX
    await dev.db.commit()
    old = await _by_batch(dev, "修导出", said="还缺：导出的样本")
    assert dev.row.title.endswith("退…（第 2 批）") and len(dev.row.title) == service.TITLE_MAX
    assert dev.row.delivery == {"earlier": [old.id]}
    assert "从上一批带过来" not in dev.row.brief and "还没合并的 PR" not in dev.row.brief
    assert delivery.line(dev.row) == delivery.line(WorkTask(goal_kind="development"))


async def test_files_watchers_and_github_news_go_along(dev: Dev):  # noqa: F811
    stored = StoredObject(
        id=uuid.uuid4(),
        backend="local",
        filename="a.png",
        content_type="image/png",
        size=1,
        sha256="x",
        expires_at=utcnow() + timedelta(days=30),
    )
    dev.db.add(stored)
    await dev.db.flush()
    file = WorkTaskAttachment(
        work_task_id=dev.row.id,
        object_id=stored.id,
        filename="a.png",
        content_type="image/png",
        size=1,
        sha256="x",
        source="feishu",
    )
    dev.db.add(file)
    carol = await _person(dev.db, "carol")
    await service.watch(dev.db, dev.row, carol, True)
    await _live(dev, PR)
    wake = [{"at": utcnow().isoformat(), "note": "web#3 的检查没过"}]
    dev.row.delivery = {**dev.row.delivery, "github_wake": wake}
    await dev.db.commit()
    old = await _by_batch(dev)
    await dev.db.refresh(file)
    assert file.work_task_id == dev.row.id
    # 关注的人接着收得到：两批都算他关注的。
    for row in (old, dev.row):
        assert (await view.detail(dev.db, row, carol))["watching"]
    # 还没说的 GitHub 动静和新一批的第一轮一起交。
    (turn,) = await _turns(dev.db, dev.row)
    assert turn.payload["work_note"].count("web#3 的检查没过") == 1
    assert "github_wake" not in dev.row.delivery and "github_wake" not in old.delivery


async def test_the_third_batch_reads_like_the_second(dev: Dev):  # noqa: F811
    """标题只写第几批；要求里只有这一批的那段；前面各批答过的都算数。"""
    await _live(dev, PR)
    first = await _by_batch(dev, "修导出")
    second = dev.row
    await dev.opened(WEB, head=NEXT)
    await _live(dev, WEB)
    await _by_batch(dev, "改列表页的文案")
    third = dev.row
    assert third.title == "上线退货新流程（第 3 批）"
    assert third.delivery["earlier"] == [second.id, first.id]
    assert third.brief.count("【接着做的") == 1 and "修导出" not in third.brief
    assert f"上一批 {second.code} 已经上线交付" in third.brief
    assert third.brief.startswith(first.brief)
    for row in (first, second, third):
        assert (await batches.latest(dev.db, row)).code == third.code
    # 群里「任务页」一直指向第一批的页面：从那里直接跳到正在做的。
    seen = await view.detail(dev.db, first, dev.alice)
    assert seen["continued_in"] == third.code
    assert seen["linked"][third.code] == {"title": third.title, "status": third.status}


# ---- 什么时候不能按批交付 --------------------------------------------------------------------


async def test_only_what_is_live_makes_a_batch(dev: Dev):  # noqa: F811
    assert "还没有改动上线" in await _refused(dev)
    # 一个上线了、后来合并的还没发：说清是哪个仓库。
    await _live(dev, PR)
    await dev.opened(WEB, head=NEXT)
    delivery.record_system(dev.db, dev.row, "merged", url=WEB)
    await dev.db.commit()
    why = await _refused(dev)
    assert "已经合并、还没确认上线的：o/web。" in why
    # 没到上线、也没写 next_batch 的：告诉它还有按批交付这条路。
    refused = await dev.use("submit_result", DONE)
    assert refused["error"] and "带 next_batch 按批交付" in refused["message"]
    assert await _count(dev.db) == 1


async def test_a_repo_with_release_steps_is_checked_online(
    dev: Dev,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    """登记了发布步骤的仓库：最后一个环境已经包含这次合并就算上线，不用再记一次。"""
    from coreman.core.db.models import RepoGate

    steps = [{"env": "sand", "workflow": "a.yml"}, {"env": "prod", "workflow": "b.yml"}]
    dev.db.add(RepoGate(repo="o/r", kind="external", approvers=[dev.bob.id], releases=steps))
    delivery.record_system(dev.db, dev.row, "merged", url=PR)
    await dev.db.commit()
    asked, there = [], [None, live_check.Online("https://x/1", "v1", PR, FIRST)]

    async def online(root: Any, release: dict[str, Any]) -> Any:
        asked.append(release)
        return there[len(asked) - 1]

    monkeypatch.setattr(live_check, "online", online)
    assert "还没确认上线的：o/r。" in await _refused(dev)
    old = await _by_batch(dev)
    assert asked == [{"repo_url": "o/r", "env": "prod"}] * 2
    assert old.status == "done"


async def test_it_waits_for_the_platform_to_finish_shipping(dev: Dev):  # noqa: F811
    """有一张卡刚点了同意、平台正在合并：等它有结果，不然做到一半换了牵头的事。"""
    question = await dev.ask()
    await _live(dev, PR)
    assert (await dev.use("submit_result", {**DONE, "next_batch": LEFT}))["ok"]
    question.status, question.ask = "waiting", None
    question.waiting_on = {"kind": "ship", "human_text": "平台正在合并"}
    await dev.db.commit()
    # 交付之后、这一轮结束之前才点的：这次先不算，有了结果交回它再交付。
    await _turn_ends(dev.db, dev.row, dev.lead, dev.turn, f"{dev.row.code} 完成：已经上线")
    assert dev.row.waiting_on == {"kind": "task", "codes": [question.code], "wake_on": "any"}
    assert "next" not in dev.row.delivery and await _count(dev.db) == 1
    told = (await _said(dev.db, dev.row, "comment"))[-1]
    assert told == f"平台正在合并或发布（{question.code}），等它有结果再交付这一批"
    # 还在做的时候交付，直接说明原因。
    assert f"平台正在合并或发布（{question.code}）" in await _refused(dev)


@pytest.mark.parametrize(
    ("extra", "why"),
    [
        ({"missing": "两份样本"}, "next_batch 和 missing 不能一起用"),
        ({"aftercare": "check"}, "按批交付时 aftercare 不写 check、decide"),
    ],
)
async def test_what_needs_people_goes_into_the_next_batch(  # noqa: F811
    dev: Dev,  # noqa: F811
    extra: dict[str, Any],
    why: str,
):
    await _live(dev, PR)
    if "aftercare" in extra:
        item = {"kind": "check", "text": "看一眼线上", "to_id": str(dev.alice.id)}
        extra = {"aftercare": [item]}
    assert why in await _refused(dev, **extra)


async def test_only_the_lead_of_a_development_task_delivers_by_batch(dev: Dev):  # noqa: F811
    child = await _sub(dev)
    refused = await agent_tools.invoke(
        dev.db,
        child,
        dev.staff[0],
        "submit_result",
        {**DONE, "next_batch": LEFT},
        chat_task_id=dev.turn.id,
        base_url=BASE,
    )
    assert "只用在你牵头的开发类任务上" in refused["message"]
    dev.row.goal_kind = "operation"
    await dev.db.commit()
    assert "只用在你牵头的开发类任务上" in await _refused(dev)


async def test_a_broken_turn_delivers_nothing(dev: Dev):  # noqa: F811
    """交付的那一轮中断了：不算数，照旧等子任务，不会先开出下一批来。"""
    child = await _sub(dev)
    await _live(dev, PR)
    assert (await dev.use("wait_for", {}))["ok"]
    assert (await dev.use("submit_result", {**DONE, "next_batch": LEFT}))["ok"]
    ctx = SimpleNamespace(task=SimpleNamespace(id=dev.turn.id, payload={}), public_base_url=BASE)
    intake = SimpleNamespace(session_key=f"work:{dev.row.code}", bot=dev.lead)
    broken = Verdict("error", "failed", "relay_error", "连接断了", "")
    await work.final_transition(dev.db, ctx, intake, broken, "")  # type: ignore[arg-type]
    await dev.db.commit()
    await dev.db.refresh(dev.row)
    assert dev.row.waiting_on["codes"] == [child.code] and await _count(dev.db) == 1


async def test_an_ordinary_delivery_still_waits_for_everything(dev: Dev):  # noqa: F811
    """没写 next_batch 的照旧：还有子任务没结束、问题没人答就交付不了，也不会接着开一批。"""
    child = await _sub(dev)
    await _live(dev, PR)
    refused = await dev.use("submit_result", DONE)
    assert refused["error"] and f"还有 1 件子任务没结束（{child.code}）" in refused["message"]
    assert (await dev.use("cancel_task", {"code": child.code, "reason": "不用了"}))["ok"]
    assert (await dev.use("submit_result", DONE))["ok"]
    dev.row.status, dev.row.waiting_on = "in_progress", None
    await _turn_ends(dev.db, dev.row, dev.lead, dev.turn, f"{dev.row.code} 完成：已经上线")
    # 要人验收的照旧等他验收。
    assert dev.row.status == "review" and "next" not in dev.row.delivery
    assert await _count(dev.db) == 1


# ---- 交付时正好有人说话、在等授权 --------------------------------------------------------------


async def test_what_was_said_meanwhile_goes_to_the_new_batch(dev: Dev):  # noqa: F811
    """它交付的那一轮还没结束，群里又有人报了问题：由新的一批接着看，交付了的不再被叫起来。"""
    await _live(dev, PR)
    made = await dev.use("submit_result", {**DONE, "next_batch": LEFT})
    assert made["ok"]
    old = dev.row
    line = await _reports(dev, dev.alice, "alice：打印页也有问题")
    assert line == f"收到，记进 {_link(old)} 了"
    (queued,) = await _turns(dev.db, old)
    await _turn_ends(dev.db, old, dev.lead, dev.turn, f"{old.code} 完成：已经上线")
    new = await _get(dev.db, old.delivery["next"])
    assert old.status == "done" and await _turns(dev.db, old) == []
    moved, first = await _turns(dev.db, new)
    assert moved.id == queued.id and moved.payload["work_task_id"] == new.id
    assert "打印页也有问题" in moved.payload["work_note"]
    assert first.payload["work_trigger"] == batches.TRIGGER
    # 开轮时认得出是新的一批。
    ctx = SimpleNamespace(task=moved, turn_notes=[])
    resolved = await work.resolve(dev.db, ctx)
    assert resolved is not None and resolved[0].session_key == f"work:{new.code}"


async def test_an_unclicked_feishu_card_is_asked_again(dev: Dev):  # noqa: F811
    """授权卡上写的是「在旧编号结束前」：没点的作废，员工按新的编号重新请。"""
    child = await _sub(dev)
    grant = WorkTaskFeishuGrant(
        root_id=dev.row.id,
        work_task_id=child.id,
        bot_id=dev.staff[0].id,
        user_id=dev.bob.id,
        chat_id="oc_task_group",
        purpose="建一张填写表",
        status="asked",
        expires_at=utcnow() + timedelta(hours=1),
    )
    dev.db.add(grant)
    await dev.db.flush()
    await _finish_runs(dev.db, child)
    feishu_access.park(child, grant, dev.bob)
    await _live(dev, PR)
    old = await _by_batch(dev)
    await dev.db.refresh(grant)
    assert (grant.status, grant.reason) == ("expired", f"{old.code} 已经交付")
    (again,) = [t for t in await _turns(dev.db, child) if t.payload["work_trigger"] == "feishu"]
    assert f"换到 {dev.row.code} 接着做" in again.payload["work_note"]
    assert "request_feishu_access" in again.payload["work_note"]


async def test_nobody_to_act_for_stops_the_new_batch(dev: Dev):  # noqa: F811
    """代表人停用了：上一批照样交付，新的一批停下写明原因，不丢没做完的。"""
    child = await _sub(dev)
    await _live(dev, PR)
    dev.bob.status = "disabled"
    await dev.db.commit()
    await _by_batch(dev)
    assert dev.row.status == "waiting" and dev.row.waiting_on["kind"] == "human"
    assert "没能接着交给" in dev.row.waiting_on["human_text"]
    assert "代表人已停用" in (await _said(dev.db, dev.row, "resume_failed"))[-1]
    await dev.db.refresh(child)
    assert (child.root_id, child.status) == (dev.row.id, "in_progress")


# ---- 已经交付了，又有人报问题 ------------------------------------------------------------------


async def _delivered(dev: Dev) -> WorkTask:  # noqa: F811
    """都上线了、整件交付了。"""
    await _live(dev, PR)
    dev.row.status, dev.row.closed_at, dev.row.waiting_on = "done", utcnow(), None
    dev.row.summary = DONE["result"]
    await dev.db.commit()
    await _finish_runs(dev.db, dev.row)
    return dev.row


async def test_a_new_report_on_a_delivered_task_opens_the_next_batch(dev: Dev):  # noqa: F811
    old = await _delivered(dev)
    line = await _reports(dev, dev.alice, "alice：导出少一列\n截图见上")
    new = await _get(dev.db, old.delivery["next"])
    assert line == f"收到，上一批已经交付，接着开了 {_link(new)}"
    assert old.status == "done" and old.closed_at is not None
    assert new.summary == f"接着 {old.code} 做：alice：导出少一列" and "截图见上" in new.brief
    # 需求负责人说的：以他的身份交给调度员，不走讨论汇总。
    (turn,) = await _turns(dev.db, new)
    assert "导出少一列" in turn.payload["work_note"] and "work_mode" not in turn.payload
    assert turn.payload["work_triggered_by"]["act_as"] == str(dev.alice.id)
    assert (new.status, new.waiting_on["kind"]) == ("waiting", "queue")

    # 另一位接着报、说的还是旧的编号：记进正开着的这一批，不再开一件。
    carol = await _person(dev.db, "carol")
    line = await _reports(dev, carol, "carol：打印也不对", code=old.code)
    assert line == f"收到，记进 {_link(new)} 了"
    assert await _count(dev.db) == 2
    said = (await _turns(dev.db, new))[-1]
    # 她不是需求负责人：照旧先汇总成一句，请负责人确认。
    assert said.payload["work_mode"] == "discussion"


async def test_people_reporting_at_once_share_one_new_batch(dev: Dev, db_engine: Any):  # noqa: F811
    old = await _delivered(dev)
    carol = await _person(dev.db, "carol")
    await dev.db.commit()
    code, factory = old.code, make_session_factory(db_engine)

    async def report(person: User) -> None:
        async with factory() as session:
            await _reports(dev, person, f"{person.login_name} 报的", code=code, db=session)

    await asyncio.gather(report(dev.alice), report(carol))
    assert await _count(dev.db) == 2
    new = await _get(dev.db, (await _get(dev.db, code)).delivery["next"])
    notes = " ".join(str(turn.payload["work_note"]) for turn in await _turns(dev.db, new))
    assert "alice 报的" in notes and "carol 报的" in notes


@pytest.mark.parametrize(
    ("state", "count"),
    [
        ({"status": "cancelled"}, 1),
        ({"goal_kind": "operation"}, 1),
        ({"goal_kind": None}, 1),
        # 按批开的、核对下来不用改代码的那一批：又有人报就接着开。
        ({"goal_kind": "operation", "delivery": {"earlier": [1]}}, 2),
    ],
)
async def test_which_finished_tasks_go_on(dev: Dev, state: dict[str, Any], count: int):  # noqa: F811
    old = await _delivered(dev)
    for field, value in state.items():
        setattr(old, field, value)
    await dev.db.commit()
    line = await _reports(dev, dev.alice, "alice：导出少一列")
    assert await _count(dev.db) == count
    if count == 1:
        assert line is not None and "已结束，补充先记下了，不再推进" in line
        assert await _turns(dev.db, old) == []


async def test_a_trial_run_opens_nothing(dev: Dev):  # noqa: F811
    old = await _delivered(dev)
    assert await _reports(dev, dev.alice, "alice：导出少一列", live=False) is None
    assert await _count(dev.db) == 1 and "next" not in old.delivery


# ---- 群里和任务页都指向正在做的那一批 ----------------------------------------------------------


async def test_the_group_and_the_old_page_point_to_the_new_batch(
    db_session,
    monkeypatch: pytest.MonkeyPatch,
    dev: Dev,  # noqa: F811
):
    """群名换成新的编号；旧的进展卡、任务页、任务状态都写明接着在哪件里做；群照样归它管。"""
    from coreman.core.crypto import Cipher
    from tests.integration.worker_helpers import MASTER

    cipher = Cipher(MASTER)
    settings = SimpleNamespace(build_cipher=lambda: cipher)
    monkeypatch.setattr(group_manage, "get_settings", lambda: settings)
    names: list[str] = []

    class Client:
        async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
            if method == "PUT" and path == GROUP:
                names.append(kwargs["json"]["name"])
            name = names[-1] if names else f"🚀 已上线｜{old.code} 退货新流程"
            return {"code": 0, "data": {"name": name}}

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(group_manage, "_client", lambda *_: Client())
    made = await _sub(dev, "改退货页")
    made.status, made.closed_at, made.summary = "done", utcnow(), "改好了"
    await _live(dev, PR)
    old = dev.row
    await _by_batch(dev)
    new = dev.row
    # 不先标成「已完成」再改回来。
    assert names == [f"🛠 开发中｜{new.code} 退货新流程"]
    assert await group_manage.own_group(db_session, new, dev.lead)
    result = await _use_group(
        db_session, new, dev.lead, cipher, dev.turn, "update_group", {"name": "退货"}
    )
    assert result["ok"], result

    shown = await progress.render(db_session, old, BASE)
    assert shown is not None
    assert f"没做完的和后来报的，接着在 {_link(new)} 里做。" in str(shown.card)
    assert await work.state_line(db_session, old) == f"✅ 已完成，没做完的接着在 {new.code} 里做"
    seen = await view.detail(db_session, old, dev.alice)
    assert seen["continued_in"] == new.code
    assert seen["linked"][new.code]["title"] == new.title
    current = await view.detail(db_session, new, dev.alice)
    assert current["continued_in"] is None and new.code not in current["linked"]


async def test_replying_to_an_old_message_reaches_the_new_batch(dev: Dev):  # noqa: F811
    """提到旧编号、或接着旧一批说的，都续进正开着的那一批。"""
    await _live(dev, PR)
    old = await _by_batch(dev)
    expected = f"work:{dev.row.code}"
    # 最后一句没写编号：两小时内在这个群找它办过事的，就是接着问。
    for text, quoted in (
        (f"{old.code} 打印也不对", None),
        ("打印也不对", f"{old.code} 完成：上线了"),
        ("打印也不对", None),
    ):
        found = await work.continued(
            dev.db, dev.lead, "oc_task_group", text, quoted, speaker_id=dev.bob.id
        )
        assert found == expected
