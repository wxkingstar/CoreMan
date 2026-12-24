"""换批时什么带过去、什么留下：没合并的 PR 和它的验收、没答的卡、依据的群消息跟着走；已经合并的、
关掉的、点过同意用掉了的不带。合并了还没上线的，不能算这一批做完。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select

from coreman.core.db.models import (
    GithubWebhookEvent,
    InboundEvent,
    InteractionState,
    OutboxItem,
    StoredObject,
    Task,
    User,
    WorkTask,
    WorkTaskAttachment,
    WorkTaskEvent,
)
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    agent_tools,
    attachments,
    cards,
    delivery,
    execute,
    flow,
    github_hooks,
    merge_review,
    progress,
    service,
    ship,
    sources,
)
from coreman.runtime.worker.chat import work
from coreman.runtime.worker.chat.models import Verdict
from tests.integration.test_work_task_acceptance import (  # noqa: F401  dev 是夹具
    FIRST,
    KEY,
    NEXT,
    WEB,
    WEB_KEY,
    Dev,
    dev,
)
from tests.integration.test_work_task_batches import (
    API,
    DONE,
    LEFT,
    _by_batch,
    _count,
    _get,
    _live,
    _refused,
    _reports,
    _sub,
    _turns,
)
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import _use as _use_group
from tests.integration.test_work_task_lead_turns import _idle, _turn_ends
from tests.integration.test_work_task_many_reporters import (  # noqa: F401  group 是夹具
    OPS,
    WEB_9,
    WEB_12,
    Group,
    group,
)
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_ship_repos import _question, _writes

API_KEY = merge_review.pr_key(API)
ASK = {"question": "这样改行吗？", "context": "看一眼", "must": "unsure"}


async def _github(db: Any, action: str, url: str, head: str, **state: Any) -> None:
    """GitHub 通知平台：这个 PR 关掉了、又打开了、合并了。"""
    repo, _, number = merge_review.pr_key(url).partition("#")
    pull = {
        "number": int(number),
        "html_url": url,
        "state": "closed" if action == "closed" else "open",
        "merged": False,
        "head": {"sha": head},
        **state,
    }
    payload = {
        "action": action,
        "repository": {"full_name": repo},
        "pull_request": pull,
        "sender": {"login": "someone"},
    }
    trimmed = github_hooks.trim("pull_request", payload)
    db.add(GithubWebhookEvent(delivery_id=uuid.uuid4().hex, **trimmed))
    await db.flush()
    await github_hooks.tick(db, utcnow(), github_hooks.Config())
    await db.commit()


def _opened(row: WorkTask) -> list[str]:
    """带过来的、还没合并的 PR。"""
    history = (row.delivery or {}).get("history") or []
    return [h["url"] for h in history if h["stage"] == "pr_open"]


# ---- 没合并的 PR -----------------------------------------------------------------------------


async def test_a_reopened_pr_goes_along_with_its_pass(dev: Dev):  # noqa: F811
    """关掉又打开了的、之后验过的：连同验收带到下一批，直接问合并。"""
    carol = await _person(dev.db, "carol")
    await dev.opened(WEB, head=NEXT)
    await _github(dev.db, "closed", WEB, NEXT)
    await dev.db.refresh(dev.row)
    assert delivery.closed(dev.row) == {WEB_KEY}
    await _github(dev.db, "reopened", WEB, NEXT)
    await dev.db.refresh(dev.row)
    assert delivery.closed(dev.row) == set()
    await dev.click(await dev.ask(prs=[WEB], to_user_id=str(carol.id)), carol)
    await _live(dev, PR)
    await _by_batch(dev)
    assert _opened(dev.row) == [WEB]
    assert (await dev.merge(WEB)).get("code")


@pytest.mark.parametrize("told", [True, False])
async def test_a_pr_given_up_stays_behind(dev: Dev, told: bool):  # noqa: F811
    """没合并就关掉的不带：不是最后开的那个也一样；GitHub 没通知到的，交付时现看一眼。"""
    await dev.opened(WEB, head=NEXT)
    await dev.opened(API, head=FIRST)
    dev.pulls[WEB_KEY] = {"head": NEXT, "closed": True}
    if told:
        await _github(dev.db, "closed", WEB, NEXT)
        await dev.db.refresh(dev.row)
    await _live(dev, PR, API)
    old = await _by_batch(dev)
    # 关掉的消息还没来得及告诉牵头的员工：跟着到这一批，和它的第一轮一起交。
    (turn,) = await _turns(dev.db, dev.row)
    assert ("被关掉了" in turn.payload["work_note"]) is told
    assert dev.row.delivery == {"earlier": [old.id]}
    assert "还没合并的 PR" not in dev.row.brief


async def test_a_pr_named_only_in_the_result_keeps_its_pass(dev: Dev):  # noqa: F811
    """员工只在产出里写了 PR、没记过开 PR，请人验过了：换批照样连同验收带过去。"""
    carol = await _person(dev.db, "carol")
    child = await _sub(dev)
    child.artifacts = [{"title": "PR", "url": WEB}]
    dev.pulls[WEB_KEY] = {"head": NEXT}
    await dev.db.commit()
    await dev.click(await dev.ask(prs=[WEB], to_user_id=str(carol.id)), carol)
    await _live(dev, PR)
    await _by_batch(dev)
    assert _opened(dev.row) == [WEB]
    assert (await dev.merge(WEB)).get("code")


async def test_a_waiver_before_any_pr_does_not_spread(dev: Dev):  # noqa: F811
    """一个 PR 都没开时的免验收只算第一个 PR 的：带过来的别的 PR 照样要验。"""
    dev.row.delivery = None
    await dev.db.commit()
    waived = {"stage": "accepted", "waived": True, "note": "第一步只改了配置"}
    assert (await dev.use("record_stage", waived))["ok"]
    await dev.opened(PR)
    await dev.opened(WEB, head=NEXT)
    await _live(dev, PR)
    await _by_batch(dev)
    assert dev.accepted() == []
    refused = await dev.merge(WEB)
    assert refused["error"] and "先请需求负责人在分支环境验收" in refused["message"]


async def test_a_card_left_from_the_last_batch_counts_only_what_is_open(
    dev: Dev,  # noqa: F811
):
    """一张验收卡上有上一批已经合并了的：在新的一批里点了，只算还开着的那个，不会又当成这一批
    合并过它；没有新的改动上线，这一批就不能交付。"""
    carol = await _person(dev.db, "carol")
    await dev.opened(WEB, head=NEXT)
    question = await dev.ask(prs=[PR, WEB], to_user_id=str(carol.id))
    await _live(dev, PR)
    await _by_batch(dev)
    await dev.db.refresh(question)
    assert question.ask["acceptance"] == {"heads": {KEY: "", WEB_KEY: NEXT}}
    await dev.click(question, carol)
    assert dev.accepted()[-1]["heads"] == {WEB_KEY: NEXT}
    assert set(delivery.open_prs(dev.row)) == {WEB_KEY} and not delivery.merged_prs(dev.row)
    assert (await dev.merge(WEB)).get("code")
    assert "还没有改动上线" in await _refused(dev)


async def test_a_pr_closed_then_accepted_and_opened_again_can_be_asked_about(
    dev: Dev,  # noqa: F811
):
    """关掉了、没带过来的 PR，他在旧卡上点过通过，之后又打开了：不用重新登记，直接能再请人验。"""
    carol = await _person(dev.db, "carol")
    await dev.opened(WEB, head=NEXT)
    await dev.opened(API, head=FIRST)
    question = await dev.ask(prs=[WEB, API], to_user_id=str(carol.id))
    dev.pulls[WEB_KEY] = {"head": NEXT, "closed": True}
    await _live(dev, PR)
    await _by_batch(dev)
    assert _opened(dev.row) == [API]
    await dev.click(question, carol)
    dev.pulls[WEB_KEY] = {"head": FIRST}
    again = await dev.ask(prs=[WEB], to_user_id=str(carol.id))
    assert again.ask["acceptance"] == {"heads": {WEB_KEY: FIRST}}
    assert set(delivery.open_prs(dev.row)) == {WEB_KEY, API_KEY}


@pytest.mark.parametrize("state", ["merged", "closed", "open"])
async def test_which_merge_cards_go_along(dev: Dev, state: str):  # noqa: F811
    """没点的合并卡：卡上的都合并了、有哪个关掉了的作废，点了也没有用；还能合并的照样带过去。"""
    await dev.opened(WEB, head=NEXT)
    await dev.opened(API, head=FIRST)
    await dev.click(await dev.ask(prs=[WEB, API]), dev.alice)
    question = await _get(dev.db, (await dev.merge(WEB, API))["code"])
    if state == "closed":
        dev.pulls[WEB_KEY] = {"head": NEXT, "closed": True}
    await _live(dev, PR, *([WEB, API] if state == "merged" else []))
    old = await _by_batch(dev)
    await dev.db.refresh(question)
    if state == "open":
        assert (question.root_id, question.status) == (dev.row.id, "todo")
    else:
        assert (question.root_id, question.status) == (old.id, "cancelled")


async def test_an_approval_already_used_does_not_come_back(group: Group):  # noqa: F811
    """上一批点过同意、已经合并上线的：换批后不能又写成「他同意过，可以直接合并」。"""
    case = group.case
    await _ships(group, PR)
    assert await ship.cleared(case.db, case.row, group.bob) == []
    await group.delivered("其余的接着做")
    assert await ship.cleared(case.db, case.row, group.bob) == []


async def test_an_approval_not_used_yet_goes_along(group: Group):  # noqa: F811
    """bob 点过同意、合并时有冲突，还没合并：换批后派员工去处理，照样写明他同意过，不用再批。"""
    case = group.case
    await _ships(group, PR)
    question = await _approves(group, WEB_9, "merge_ok")
    group.web.more[9]["mergeable_state"] = "dirty"
    await case.tick()
    assert question.status == "done" and "冲突" in question.summary
    await _goes_on(group)
    await group.delivered("解决 web#9 的冲突")
    (line,) = await ship.cleared(case.db, case.row, group.bob)
    assert f"已在合并卡上同意合并 {WEB_9}" in line


async def test_a_release_card_not_answered_stays_behind(dev: Dev):  # noqa: F811
    """发布卡他没点，有人自己发上去了：随上一批作废，不会带到下一批再发一次。"""
    card = {"release_repo": "https://github.com/o/r", "release_env": "prod"}
    asked = await dev.use("ask_human", {**ASK, **card, "to_user_id": str(dev.bob.id)})
    question = await _get(dev.db, asked["code"])
    assert question.ask["release"]["env"] == "prod"
    await _live(dev, PR)
    old = await _by_batch(dev)
    await dev.db.refresh(question)
    assert (question.root_id, question.status) == (old.id, "cancelled")


# ---- 合并了还没上线 --------------------------------------------------------------------------


async def _ships(group: Group, url: str) -> None:  # noqa: F811
    """这一个验收过、点了「合并并上线」、上线了；调度员接着做别的。"""
    case = group.case
    await _approves(group, url, "ship_ok")
    await case.tick()
    repo = case.github.at(url)
    repo.finish(max(repo.runs))
    await case.tick(20)
    await _goes_on(group)


async def _approves(group: Group, url: str, option: str) -> WorkTask:  # noqa: F811
    card = await group.to_accept(group.alice, url)
    await group.waits()
    await group.click(card, group.alice)
    question = await _question(group.case, await group.to_merge(url))
    await group.waits()
    await group.click(question, group.bob, option)
    return question


async def _goes_on(group: Group) -> None:  # noqa: F811
    """平台做完交回的那一轮开始了。"""
    case = group.case
    await _finish_runs(case.db, case.row)
    case.row.status, case.row.waiting_on = "in_progress", None
    await case.db.commit()


async def test_a_pass_given_during_the_merge_does_not_hide_it(group: Group):  # noqa: F811
    """bob 点了同意、平台还没合完，carol 验过了另一个：合并照样记上，没上线就不能按批交付。"""
    case = group.case
    await _ships(group, PR)
    hers = await group.to_accept(group.carol, OPS)
    question = await _approves(group, WEB_9, "merge_ok")
    await group.click(hers, group.carol)
    await case.tick()
    assert question.status == "done" and _writes(case.github, "/dispatches") == ["o/r"]
    assert merge_review.pr_key(WEB_9) in delivery.merged_prs(case.row)
    await _goes_on(group)
    refused = await group.use("submit_result", {**DONE, "next_batch": LEFT})
    assert refused["error"] and "还没确认上线的：o/web。" in refused["message"]


async def test_a_merge_after_the_delivery_holds_the_batch(group: Group):  # noqa: F811
    """交付之后、这一轮结束之前，bob 点了「只合并」、平台已经合完：这一批先不算完，上线了再交付。"""
    case = group.case
    await _ships(group, PR)
    card = await group.to_accept(group.alice, WEB_9)
    await group.waits()
    await group.click(card, group.alice)
    question = await _question(case, await group.to_merge(WEB_9))
    await _goes_on(group)
    old = case.row
    assert (await group.use("submit_result", {**DONE, "next_batch": LEFT}))["ok"]
    await group.click(question, group.bob, "merge_ok")
    await case.tick()
    assert question.status == "done" and _writes(case.github, "/merge") == ["o/r", "o/web"]
    await _turn_ends(case.db, old, case.lead, case.turn, f"{old.code} 完成")
    assert old.status != "done" and "next" not in old.delivery and await _count(case.db) == 1
    told = await case.db.scalar(
        select(WorkTaskEvent.human_text)
        .where(WorkTaskEvent.work_task_id == old.id, WorkTaskEvent.kind == "comment")
        .order_by(WorkTaskEvent.id.desc())
    )
    assert told == "交付之后又合并了 o/web#9，上线了再交付这一批"


@pytest.mark.parametrize("told", ["following", "another", ""])
async def test_someone_merging_on_github_holds_the_batch(group: Group, told: str):  # noqa: F811
    """有人自己在 GitHub 上合并了一个，还没上线：不管平台收没收到通知、是不是在跟的那个，都不能按批
    交付，更不能当成没合并带到下一批。"""
    case = group.case
    await _ships(group, PR)
    if told == "following":
        assert (await group.use("record_stage", {"stage": "pr_open", "url": WEB_9}))["ok"]
    state = {"merged": True, "merge_commit_sha": "d" * 40, "merged_at": utcnow().isoformat()}
    group.web.more[9].update(state="closed", **state)
    if told:
        await _github(case.db, "closed", WEB_9, FIRST, **state)
        await case.db.refresh(case.row)
        await _goes_on(group)
    noted = merge_review.pr_key(WEB_9) in delivery.merged_prs(case.row)
    assert noted == bool(told)
    refused = await group.use("submit_result", {**DONE, "next_batch": LEFT})
    assert refused["error"] and "还没确认上线的：o/web。" in refused["message"]


@pytest.mark.parametrize("by_platform", [False, True])
async def test_released_noted_by_hand_is_for_one_repo(dev: Dev, by_platform: bool):  # noqa: F811
    """两个仓库都合并了，员工记了其中一个的发布记录：另一个没上线，不能按批交付。平台是都上线了才
    记的，写的是最后那个仓库的发布记录：两个都算。"""
    await dev.opened(WEB, head=NEXT)
    for url in (PR, WEB):
        dev.pulls[merge_review.pr_key(url)] = {**dev.at(url), "merged": True}
        delivery.record_system(dev.db, dev.row, "merged", url=url)
    if by_platform:
        run = "https://github.com/o/web/actions/runs/11"
        delivery.record_system(dev.db, dev.row, "released", url=run)
        await dev.db.commit()
        await _by_batch(dev)
        return
    approved = {"stage": "release_approved", "at": utcnow().isoformat()}
    dev.row.delivery = {**dev.row.delivery, "history": [*dev.row.delivery["history"], approved]}
    await dev.db.commit()
    for repo, left in (("o/r", "o/web"), ("o/web", "")):
        run = f"https://github.com/{repo}/actions/runs/11"
        noted = {"stage": "released", "url": run, "version": "1.0.1"}
        assert (await dev.use("record_stage", noted))["ok"]
        if left:
            assert f"还没确认上线的：{left}。" in await _refused(dev)
    await _by_batch(dev)


# ---- 群里的卡、群消息 --------------------------------------------------------------------------


async def test_cards_stay_in_the_group(dev: Dev):  # noqa: F811
    """在群里没说过话的人：没答的卡画在新的进展卡上，这一批再问他也画在群里，不改成私信。"""
    carol = await _person(dev.db, "carol")
    await dev.opened(WEB, head=NEXT)
    waiting = await dev.ask(prs=[WEB], to_user_id=str(carol.id))
    await _live(dev, PR)
    await _by_batch(dev)
    assert await cards.group_mention(dev.db, dev.row, dev.lead.id, dev.bob.id) is not None
    asked = await _get(
        dev.db, (await dev.use("ask_human", {**ASK, "to_user_id": str(dev.bob.id)}))["code"]
    )
    rendered = await progress.render(dev.db, dev.row, BASE)
    assert rendered is not None
    for question in (waiting, asked):
        await dev.db.refresh(question)
        assert question.ask["id"] in str(rendered.card)
        sent = select(func.count()).where(OutboxItem.dedupe_key.like(f"work-task:{question.id}:%"))
        assert await dev.db.scalar(sent) == 0
    assert "已私信" not in str(rendered.card)


async def _message(dev: Dev, text: str, *, file: bool = False) -> InboundEvent:  # noqa: F811
    """alice 在群里说的一句（可以带一个文件），记成这件事的依据。"""
    mid = f"om_{uuid.uuid4().hex[:8]}"
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    if file:
        ref = {"message_id": mid, "file_key": "file_1"}
        parts.append({"type": "file", "filename": "名单.xlsx", "ref": ref})
    event = InboundEvent(
        bot_id=dev.lead.id,
        platform="feishu",
        platform_msg_id=mid,
        kind="message",
        chat_type="group",
        chat_id=dev.row.chat_id,
        sender_platform_user_id="ou_alice",
        sender_open_id="on_alice",
        payload={"parts": parts},
        reply_context={"chat_id": dev.row.chat_id, "message_id": mid},
        received_at=utcnow() - timedelta(minutes=3),
    )
    dev.db.add(event)
    await dev.db.flush()
    await sources.remember(dev.db, dev.row, event)
    await dev.db.commit()
    return event


async def _attached(dev: Dev, event: InboundEvent) -> WorkTaskAttachment:  # noqa: F811
    """这条消息带的文件，已经收进任务的附件。"""
    stored = StoredObject(
        id=uuid.uuid4(),
        backend="local",
        filename="名单.xlsx",
        content_type="application/x",
        size=1,
        sha256="x",
        expires_at=utcnow() + timedelta(days=30),
    )
    dev.db.add(stored)
    await dev.db.flush()
    row = WorkTaskAttachment(
        work_task_id=dev.row.id,
        object_id=stored.id,
        filename="名单.xlsx",
        content_type="application/x",
        size=1,
        sha256="x",
        source="feishu",
        message_id=event.platform_msg_id,
        file_key="file_1",
        added_by_user_id=dev.alice.id,
    )
    dev.db.add(row)
    await dev.db.commit()
    return row


@pytest.mark.parametrize("recalled", [True, False])
async def test_a_message_changed_later_reaches_the_new_batch(
    dev: Dev,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    recalled: bool,
):
    """依据的群消息换批之后才撤回、改过：停下的、去掉附件的、收到新说法的是正在做的这一批。"""
    event = await _message(dev, "导出少一列，名单在附件里", file=True)
    await _attached(dev, event)
    await _live(dev, PR)
    await _by_batch(dev)

    async def probe(
        bot: Any, cipher: Any, message_id: str, clients: Any = None
    ) -> sources.Probe | None:
        if message_id != event.platform_msg_id:
            return None
        return sources.Probe(recalled, not recalled, "" if recalled else "导出少两列，还有合计")

    monkeypatch.setattr(sources, "probe", probe)
    await sources.tick(dev.db, utcnow(), object(), "")
    await dev.db.commit()
    await dev.db.refresh(dev.row)
    if recalled:
        assert await attachments.listed(dev.db, dev.row.id) == []
        assert progress.is_paused(dev.row)
    else:
        notes = [str(turn.payload.get("work_note")) for turn in await _turns(dev.db, dev.row)]
        assert any("导出少两列" in note for note in notes)


async def test_a_file_taken_out_is_not_collected_again(dev: Dev):  # noqa: F811
    """群里发错的文件上一批删掉了：这一批不再收回来。"""
    file = await _attached(dev, await _message(dev, "名单发错了", file=True))
    await attachments.remove(dev.db, dev.row, file, dev.alice, utcnow())
    later = await _message(dev, "导出也不对")
    await _live(dev, PR)
    await _by_batch(dev)
    assert await attachments.pending(dev.db, dev.row, later) == []


async def test_what_was_settled_for_him_can_still_be_changed(dev: Dev):  # noqa: F811
    """调度员先定下、发给他看的：换批之后他才改，交给正在做的那一批照着改。"""
    settled = [{"question": "默认排序", "decision": "按时间倒序", "basis": "和别的页一样"}]
    made = await dev.use(
        "ask_human", {"question": "列表页先这样定了", "context": "看一眼", "settled": settled}
    )
    notice = await _get(dev.db, made["code"])
    await _live(dev, PR)
    await _by_batch(dev)
    await dev.db.refresh(notice)
    await execute.answer(
        dev.db,
        notice,
        dev.alice,
        ask_id=notice.ask["id"],
        option="items",
        text="改成按金额排",
        channel="web",
    )
    await dev.db.commit()
    notes = [str(turn.payload.get("work_note")) for turn in await _turns(dev.db, dev.row)]
    assert any("按金额排" in note for note in notes)


async def test_the_old_card_does_not_dissolve_the_group(
    dev: Dev,  # noqa: F811
):
    """上一批发的解散群确认卡没点：群接着用，那张卡作废。"""
    from coreman.core.crypto import Cipher
    from coreman.core.work_tasks import group_manage
    from tests.integration.worker_helpers import MASTER

    asked = await _use_group(
        dev.db, dev.row, dev.lead, Cipher(MASTER), dev.turn, "dissolve_group", {"reason": "做完了"}
    )
    assert asked["ok"], asked
    # 别的事的不动（编号开头一样的也不是它）。
    another = f"{dev.row.id}0:dissolve:x"
    dev.db.add(
        InteractionState(bot_id=dev.lead.id, kind=group_manage.DISSOLVE_KIND, scope_key=another)
    )
    await _live(dev, PR)
    await _by_batch(dev)
    found = await dev.db.execute(
        select(InteractionState.scope_key == another, InteractionState.status).where(
            InteractionState.kind == group_manage.DISSOLVE_KIND
        )
    )
    assert sorted(map(tuple, found)) == [(False, "expired"), (True, "open")]


# ---- 这件事本身 ------------------------------------------------------------------------------


@pytest.mark.parametrize(("days", "kept"), [(2, True), (-2, False)])
async def test_a_deadline_still_ahead_goes_along(
    dev: Dev,  # noqa: F811
    days: int,
    kept: bool,
):
    """没到的截止时间接着算；已经过了的催过了，不再催一遍。"""
    due: datetime = utcnow() + timedelta(days=days)
    dev.row.due_at = due
    await dev.db.commit()
    await _live(dev, PR)
    await _by_batch(dev)
    assert dev.row.due_at == (due if kept else None)


async def test_the_old_batch_is_not_reopened(dev: Dev):  # noqa: F811
    """已经接着开过一批的不能再重开，写明去哪件里改；正开着的那一批以后照样能重开。"""
    await _live(dev, PR)
    old = await _by_batch(dev)
    with pytest.raises(service.WorkTaskError, match=f"接着在 {dev.row.code} 里做") as refused:
        await service.reopen(dev.db, old, dev.bob, "接着做")
    assert refused.value.status == 409 and old.status == "done"
    dev.row.status, dev.row.closed_at = "done", utcnow()
    await service.reopen(dev.db, dev.row, dev.bob, "还差一处")
    assert dev.row.status != "done"


async def test_a_batch_that_needed_no_change_keeps_the_tech_owner(dev: Dev):  # noqa: F811
    """上一批核对下来不用改代码、改成操作类交付的：又有人报问题，新的一批仍由技术负责人拍板，
    别人说的话照旧先汇总。"""
    await _live(dev, PR)
    await _by_batch(dev)
    second = dev.row
    await _finish_runs(dev.db, second)
    await _idle(dev.db, second)
    change = {"detail": "核对过", "human_text": "都不用改", "goal_kind": "operation"}
    assert (await dev.use("update_task", change)).get("ok")
    second.status, second.closed_at = "done", utcnow()
    await dev.db.commit()
    assert not second.principal_pinned
    carol = await _person(dev.db, "carol")
    await _reports(dev, carol, "carol：导出又少一列", code=second.code)
    third = await _get(dev.db, second.delivery["next"])
    assert third.principal_pinned and third.principal_user_id == dev.bob.id
    (turn,) = await _turns(dev.db, third)
    assert turn.payload["work_mode"] == "discussion"


# ---- 谁说的话直接照做 --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "mode"),
    [
        (["alice"], None),
        # 需求负责人、技术负责人一起说的，都算数。
        (["alice", "bob"], None),
        # 有别人、有认不出来的：不能整批当成负责人交代的。
        (["alice", "carol"], "discussion"),
        (["alice", None], "discussion"),
    ],
)
async def test_everyone_in_the_round_counts(
    dev: Dev,  # noqa: F811
    who: list[str | None],
    mode: str | None,
):
    """任务群里一轮攒了几个人的话、最后说话的是负责人：里面有别人的要求，照旧先汇总请负责人确认。"""
    people = {"alice": dev.alice, "bob": dev.bob, "carol": await _person(dev.db, "carol")}
    said = [people[name].id if name else None for name in who]
    await _idle(dev.db, dev.row)
    await _reports(dev, dev.alice, "carol：上限也不限制\nalice：导出少一列", speakers=said)
    turn = (await _turns(dev.db, dev.row))[-1]
    assert turn.payload.get("work_mode") == mode
    if mode is None:
        assert turn.payload["work_triggered_by"]["act_as"] == str(dev.alice.id)


async def test_elsewhere_only_the_one_who_asked_counts(dev: Dev):  # noqa: F811
    """不是任务群：别人在聊别的，只看找调度员的那位是谁。"""
    carol = await _person(dev.db, "carol")
    dev.row.chat_id = "oc_team"
    await dev.db.commit()
    await _idle(dev.db, dev.row)
    await _reports(dev, dev.alice, "alice：导出少一列", speakers=[dev.alice.id, carol.id])
    turn = (await _turns(dev.db, dev.row))[-1]
    assert "work_mode" not in turn.payload


async def test_an_owner_who_has_left_is_not_acted_for(dev: Dev):  # noqa: F811
    """登记成需求负责人以后停用了的：不以他的身份做，他的话汇总了请负责人确认。"""
    carol = await _person(dev.db, "carol")
    owners = [str(dev.alice.id), str(carol.id)]
    made = await dev.use("update_task", {"detail": "x", "requirement_owner_ids": owners})
    assert made["ok"], made
    carol.status = "disabled"
    await dev.db.commit()
    await _idle(dev.db, dev.row)
    await _reports(dev, carol, "carol：导出少一列")
    turn = (await _turns(dev.db, dev.row))[-1]
    assert turn.payload["work_mode"] == "discussion"


# ---- 同时发生 --------------------------------------------------------------------------------


async def _ends(factory: Any, code: str, bot: Any, turn_id: int, text: str) -> None:
    """这件事的一轮结束了。"""
    async with factory() as session:
        ctx = SimpleNamespace(task=SimpleNamespace(id=turn_id, payload={}), public_base_url=BASE)
        intake = SimpleNamespace(session_key=f"work:{code}", bot=bot)
        verdict = Verdict("success", "succeeded", None, None, text)
        await work.final_transition(session, ctx, intake, verdict, "")  # type: ignore[arg-type]
        await session.commit()


async def _clicks(factory: Any, question_id: int, person_id: Any, ask_id: str) -> None:
    """在网页、单独的卡上点通过：先锁住问题那一行，再答。"""
    async with factory() as session:
        row = await session.get(WorkTask, question_id, with_for_update=True)
        user = await session.get(User, person_id)
        before_ask, before = row.ask, row.status
        await execute.answer(
            session, row, user, ask_id=ask_id, option="accepted", text="", channel="web"
        )
        await session.flush()
        await flow.settle(
            session,
            row,
            before_ask=before_ask,
            before_status=before,
            actor_id=user.id,
            base_url=BASE,
        )
        await session.commit()


@pytest.mark.parametrize("other", ["click", "child"])
async def test_delivering_while_something_comes_back(
    dev: Dev,  # noqa: F811
    db_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
    other: str,
):
    """换批要把子任务都搬走，这时正好有人点了验收、有员工交了结果：两边都做得成，不会互相等死。"""
    carol = await _person(dev.db, "carol")
    await dev.opened(WEB, head=NEXT)
    question = await dev.ask(prs=[WEB], to_user_id=str(carol.id))
    child = await _sub(dev)
    await _live(dev, PR)
    dev.row.status, dev.row.waiting_on = "in_progress", None
    worker = Task(
        bot_id=dev.staff[0].id,
        kind="chat",
        status="running",
        session_key=f"work:{child.code}",
        payload={"work_task_id": child.id},
    )
    dev.db.add(worker)
    await dev.db.commit()
    assert (await dev.use("submit_result", {**DONE, "next_batch": LEFT}))["ok"]
    made = await agent_tools.invoke(
        dev.db,
        child,
        dev.staff[0],
        "submit_result",
        {"result": "导出少的那列补上了", "output": "见 PR", "digest": "少一列"},
        chat_task_id=worker.id,
        base_url=BASE,
    )
    assert made["ok"], made
    await dev.db.commit()

    factory, holding = make_session_factory(db_engine), asyncio.Event()
    module, name = (delivery, "accept") if other == "click" else (flow, "resume_parent")
    real = getattr(module, name)

    async def slowly(*args: Any, **kwargs: Any) -> Any:
        # 已经锁住了自己那一行，还没锁到牵头的那件。
        holding.set()
        await asyncio.sleep(0.3)
        return await real(*args, **kwargs)

    monkeypatch.setattr(module, name, slowly)
    code = dev.row.code

    async def deliver() -> None:
        await asyncio.wait_for(holding.wait(), 20)
        await _ends(factory, code, dev.lead, dev.turn.id, f"{code} 完成")

    back = (
        _clicks(factory, question.id, carol.id, question.ask["id"])
        if other == "click"
        else _ends(factory, child.code, dev.staff[0], worker.id, f"{child.code} 完成：补上了")
    )
    await asyncio.gather(back, deliver())
    old = await _get(dev.db, code)
    assert old.status == "done" and old.delivery["next"]
    await dev.db.refresh(question if other == "click" else child)
    assert (question if other == "click" else child).status == "done"
