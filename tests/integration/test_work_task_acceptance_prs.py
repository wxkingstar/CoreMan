"""验收按 PR 分开算的细处：新旧两张卡倒着点、说有问题的要复验、请人看一眼已经合并的、平台读不到
提交、员工照他说的话手工记的。没验过的不能放过去，验过的也不能白验一遍。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import RepoGate, User, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    cards,
    delivery,
    flow,
    handover,
    merge_review,
    progress,
    service,
    ship,
)
from tests.integration.test_work_task_acceptance import (  # noqa: F401  dev 是夹具
    CARD,
    FIRST,
    KEY,
    NEXT,
    WEB,
    WEB_KEY,
    Dev,
    dev,
)
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_ship import _compare, _fake_github, _patch

LAST = "c" * 40


async def _wrong(dev: Dev, question: WorkTask, person: User, text: str) -> None:  # noqa: F811
    """他在验收卡上写了哪里不对。"""
    before = question.ask
    await service.answer(dev.db, question, person, ask_id=before["id"], option="other", text=text)
    await flow.settle(
        dev.db,
        question,
        before_ask=before,
        before_status="todo",
        actor_id=person.id,
        base_url=BASE,
    )
    await dev.db.commit()


def _unreadable(monkeypatch: pytest.MonkeyPatch, *urls: str) -> None:
    """GitHub 一时读不到这几个 PR；不写是哪几个，就是一个都读不到（没配只读令牌）。"""
    real, hidden = merge_review.read, {merge_review.pr_key(url) for url in urls}

    async def read(url: str, *, http: Any = None) -> merge_review.PullRequest | None:
        if not hidden or merge_review.pr_key(url) in hidden:
            return None
        return await real(url, http=http)

    monkeypatch.setattr(merge_review, "read", read)


# ---- 验的是哪一版 ----------------------------------------------------------------------------


async def test_clicking_the_older_card_last_keeps_the_newer_pass(
    dev: Dev,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    """先后请两位验了两版：新的那版通过了，再点旧卡不把它盖掉；之后只同步了主干的照样沿用。"""
    first = await dev.ask()
    dev.pull["head"] = NEXT
    second = await dev.ask(to_user_id=str(dev.bob.id))
    await dev.click(second, dev.bob)
    await dev.click(first, dev.alice)
    assert [h["heads"] for h in dev.accepted()] == [{KEY: NEXT}, {KEY: FIRST}]
    assert (await dev.merge()).get("code")

    own, draft = _patch("app/x.py", "+fix"), _patch("app/x.py", "+draft")
    await _fake_github(
        monkeypatch,
        {
            f"{NEXT}...{LAST}": _compare([_patch("app/other.py", "+main")]),
            f"{FIRST}...{LAST}": _compare([own]),
            f"main...{FIRST}": _compare([draft]),
            f"main...{NEXT}": _compare([own]),
            f"main...{LAST}": _compare([own]),
        },
    )
    dev.pull["head"] = LAST
    assert (await dev.merge()).get("code")
    kept = dev.accepted()[-1]
    assert (kept["heads"], kept["approver"], kept["by"]) == ({KEY: LAST}, "bob", "平台")
    assert f"沿用提交 {NEXT[:7]} 的验收" in kept["note"]


async def test_an_old_pass_without_a_commit_does_not_cover_new_code(dev: Dev):  # noqa: F811
    """以前没写提交的那次验收，不能让后来改过的代码混过去：按写了提交的那次算。"""
    old = {"stage": "accepted", "at": utcnow().isoformat(), "approver_id": str(dev.alice.id)}
    dev.row.delivery = {**dev.row.delivery, "history": [*dev.row.delivery["history"], old]}
    await dev.db.commit()
    await dev.click(await dev.ask(), dev.alice)
    dev.pull["head"] = NEXT
    refused = await dev.merge()
    assert refused["error"] and "按当前提交复验" in refused["message"]


@pytest.mark.parametrize("waived", [False, True])
async def test_what_was_accepted_before_any_pr_covers_only_the_first(
    dev: Dev,  # noqa: F811
    waived: bool,
):
    """一个 PR 都没记过时的验收、免验收：算在之后开的第一个上，别的照样要验。"""
    dev.row.delivery = None
    await dev.db.commit()
    if waived:
        stage = {"stage": "accepted", "waived": True, "note": "第一步只改了配置"}
        assert (await dev.use("record_stage", stage))["ok"]
    else:
        question = await dev.ask()
        assert question.ask["acceptance"] == {}
        await dev.click(question, dev.alice)
    await dev.opened(PR)
    await dev.opened(WEB, head=NEXT)
    assert (await dev.merge()).get("code")
    refused = await dev.merge(WEB)
    assert refused["error"] and "还没有记到这个 PR" in refused["message"]


@pytest.mark.parametrize("hidden", [(WEB,), ()])
async def test_a_pr_that_cannot_be_read_is_not_waved_through(
    dev: Dev,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    hidden: tuple[str, ...],
):
    """一时读不到这个 PR、或整个平台都读不到：没人验过它，照样不能问合并。"""
    await dev.opened(WEB, head=NEXT)
    await dev.click(await dev.ask(prs=[PR]), dev.alice)
    _unreadable(monkeypatch, *hidden)
    refused = await dev.merge(WEB)
    assert refused["error"] and "还没有记到这个 PR" in refused["message"]
    assert (await dev.merge()).get("code")


async def test_a_card_sent_without_a_commit_takes_the_one_at_the_click(
    dev: Dev,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    """发验收卡时读不到提交：他点的时候再读一次记上，之后又改了代码照样要复验。"""
    await dev.opened(WEB, head=NEXT)
    with monkeypatch.context() as patch:
        _unreadable(patch, WEB)
        question = await dev.ask(prs=[WEB])
    assert question.ask["acceptance"] == {"heads": {WEB_KEY: ""}}
    await dev.click(question, dev.alice)
    assert dev.accepted()[-1]["heads"] == {WEB_KEY: NEXT}
    dev.pulls[WEB_KEY] = {"head": LAST}
    refused = await dev.merge(WEB)
    assert refused["error"] and "按当前提交复验" in refused["message"]


# ---- 说有问题的 ------------------------------------------------------------------------------


@pytest.mark.parametrize("settled", ["again", "owner", "noted", "waived"])
async def test_what_someone_found_wrong_has_to_be_settled(
    dev: Dev,  # noqa: F811
    settled: str,
):
    """请了几个人验，一个说有问题：别人通过了不算他也通过。他复验过、负责人在卡上点了通过、附了他的
    原话，才能问合并；员工不能自己记免验收绕过去，要负责人看过。"""
    carol, dave = await _person(dev.db, "carol"), await _person(dev.db, "dave")
    mine, hers = await dev.ask(), await dev.ask(to_user_id=str(carol.id))
    await dev.click(mine, dev.alice)
    await _wrong(dev, hers, carol, "导出还是少一列")
    said = f"carol在 {hers.code} 里写的「导出还是少一列」"
    refused = await dev.merge()
    assert refused["error"] and said in refused["message"], refused
    await dev.click(await dev.ask(to_user_id=str(dave.id)), dave)
    refused = await dev.merge()
    assert refused["error"] and said in refused["message"], refused

    if settled == "again":
        await dev.click(await dev.ask(to_user_id=str(carol.id)), carol)
    elif settled == "owner":
        await dev.click(await dev.ask(), dev.alice)
    elif settled == "noted":
        by = {"approver_id": str(carol.id), "note": "carol：我看错了，这一版没问题"}
        noted = await dev.use("record_stage", {"stage": "accepted", "url": PR, **by})
        assert noted.get("ok"), noted
    else:
        by = {"waived": True, "note": "少的那列另开 PR 做"}
        noted = await dev.use("record_stage", {"stage": "accepted", "url": PR, **by})
        assert noted["error"] and said in noted["message"] and "负责人" in noted["message"]
        assert (await dev.merge())["error"]
        # 技术负责人在验收卡上点通过，同样算数。
        await dev.click(await dev.ask(to_user_id=str(dev.bob.id)), dev.bob)
    assert (await dev.merge()).get("code")


async def test_only_what_he_said_last_has_to_be_settled(dev: Dev):  # noqa: F811
    """同一个人先后说了两次：只写他最近说的那次，前面的改好了，不再提。"""
    carol = await _person(dev.db, "carol")
    await dev.click(await dev.ask(), dev.alice)
    for text in ("导出还是少一列", "列齐了，顺序不对"):
        await _wrong(dev, await dev.ask(to_user_id=str(carol.id)), carol, text)
    refused = await dev.merge()
    assert refused["error"] and "列齐了，顺序不对" in refused["message"]
    assert "少一列" not in refused["message"]


async def test_what_was_wrong_before_any_pr_holds_up_only_the_first(dev: Dev):  # noqa: F811
    """一个 PR 都没记过时他说有问题：算在之后开的第一个上，别的 PR 不用等他。"""
    carol, dave = await _person(dev.db, "carol"), await _person(dev.db, "dave")
    dev.row.delivery = None
    await dev.db.commit()
    await _wrong(dev, await dev.ask(to_user_id=str(carol.id)), carol, "导出还是少一列")
    await dev.opened(PR)
    await dev.opened(WEB, head=NEXT)
    await dev.click(await dev.ask(prs=[PR, WEB], to_user_id=str(dave.id)), dave)
    refused = await dev.merge()
    assert refused["error"] and "导出还是少一列" in refused["message"]
    assert (await dev.merge(WEB)).get("code")


async def test_the_owner_who_is_asked_to_merge_settles_it(
    dev: Dev,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    """合并问的就是需求负责人：别人说过的问题由他定，直接问。改问别人时照样要先复验：平台把他以前的
    通过沿用到新提交上，不等于他后来又看过。"""
    carol = await _person(dev.db, "carol")
    found = RepoGate(repo="o/r", kind="external", approvers=[dev.alice.id])
    dev.db.add(found)
    await dev.click(await dev.ask(), dev.alice)
    await _wrong(dev, await dev.ask(to_user_id=str(carol.id)), carol, "导出还是少一列")
    own = _compare([_patch("app/x.py", "+fix")])
    synced = _compare([_patch("app/other.py", "+main")])
    await _fake_github(
        monkeypatch,
        {f"{FIRST}...{NEXT}": synced, f"main...{FIRST}": own, f"main...{NEXT}": own},
    )
    dev.pull["head"] = NEXT
    asked = await dev.merge()
    assert asked.get("code") and dev.accepted()[-1]["heads"] == {KEY: NEXT}, asked
    assert (await dev.use("cancel_task", {"code": asked["code"], "reason": "换个人问"}))["ok"]
    found.approvers = [dev.bob.id]
    await dev.db.commit()
    refused = await dev.merge()
    assert refused["error"] and "导出还是少一列" in refused["message"], refused


async def _on_the_list(dev: Dev, *people: User) -> None:  # noqa: F811
    """这个仓库登记的放行人。"""
    dev.db.add(RepoGate(repo="o/r", kind="internal", approvers=[one.id for one in people]))
    await dev.db.commit()


async def _merge_card(dev: Dev) -> WorkTask:  # noqa: F811
    asked = await dev.merge()
    assert asked.get("code"), asked
    question = await dev.db.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    assert question is not None
    return question


async def test_someone_else_on_the_list_cannot_settle_what_was_wrong(
    dev: Dev,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    """卡是问需求负责人的，有人说过有问题由他定；名单里另一位点了不算，卡上写明是谁说的。"""
    carol, dave = await _person(dev.db, "carol"), await _person(dev.db, "dave")
    await _on_the_list(dev, dev.alice, dave, dev.bob)
    await dev.click(await dev.ask(), dev.alice)
    await _wrong(dev, await dev.ask(to_user_id=str(carol.id)), carol, "导出还是少一列")
    question = await _merge_card(dev)
    assert question.assignee_user_id == dev.alice.id
    shown = str(cards.ask_elements(question, question.ask))
    assert "有人验收时说有问题" in shown and "导出还是少一列" in shown

    async def able(*_: Any) -> bool:
        return True

    monkeypatch.setattr(ship, "able", able)
    with pytest.raises(service.WorkTaskError) as exc:
        await dev.click(question, dave, merge_review.APPROVE["key"])
    assert "carol在" in exc.value.message and "导出还是少一列" in exc.value.message
    # 换成他点也不行；技术负责人、需求负责人能定。
    with pytest.raises(service.WorkTaskError, match="导出还是少一列"):
        await handover.hand_over(
            dev.db, question, dev.alice, service.Assignee("human", dave.id), base_url=BASE
        )
    await dev.click(question, dev.bob, merge_review.APPROVE["key"])
    assert progress.shipping(question)


@pytest.mark.parametrize("checked", [False, True])
async def test_a_merge_card_that_stands_in_for_acceptance_is_not_passed_on(
    dev: Dev,  # noqa: F811
    checked: bool,
):
    """合并卡问的是需求负责人、还没有单独验收过：他点同意同时算验收。换给名单里别的人，那个人点不了，
    换的时候就说明先请他验收；已经验收过的照常换。"""
    dave = await _person(dev.db, "dave")
    await _on_the_list(dev, dev.alice, dave)
    if checked:
        await dev.click(await dev.ask(), dev.alice)
    question = await _merge_card(dev)
    to = service.Assignee("human", dave.id)
    if not checked:
        with pytest.raises(service.WorkTaskError) as exc:
            await handover.hand_over(dev.db, dev.row, dev.alice, to, base_url=BASE)
        assert "不能换成dave" in exc.value.message and "请他先验收" in exc.value.message
        assert question.ask["to_user_id"] == str(dev.alice.id)
        return
    await handover.hand_over(dev.db, dev.row, dev.alice, to, base_url=BASE)
    await dev.db.commit()
    await dev.click(question, dave, merge_review.APPROVE["key"])
    assert question.status == "done"


@pytest.mark.parametrize("why", ["wrong", "older"])
async def test_a_pass_noted_by_hand_has_to_match_what_he_answered(
    dev: Dev,  # noqa: F811
    why: str,
):
    """他最近说有问题、或者看的是旧的那一版：员工附上他后来的原话，才能记成他验收通过。"""
    carol = await _person(dev.db, "carol")
    question = await dev.ask(to_user_id=str(carol.id))
    if why == "wrong":
        await _wrong(dev, question, carol, "导出还是少一列")
        said = f"他在 {question.code} 里没有点通过（导出还是少一列）"
    else:
        await dev.click(question, carol)
        dev.pull["head"] = NEXT
        said = f"他在 {question.code} 里验的是提交 aaaaaaa，PR 现在是 bbbbbbb"
    stage = {"stage": "accepted", "approver_id": str(carol.id)}
    refused = await dev.use("record_stage", stage)
    assert refused["error"] and said in refused["message"], refused
    assert "note 附他的原话再记" in refused["message"]
    assert (await dev.merge())["error"]
    assert (await dev.use("record_stage", {**stage, "note": "carol：现在可以了"}))["ok"]
    assert (await dev.merge()).get("code")


async def test_a_pass_noted_by_hand_is_checked_against_the_card_for_that_pr(
    dev: Dev,  # noqa: F811
):
    """两个 PR 各请他验了一张：记哪个就看他在哪张上怎么答的，不拿他最近答的那张来比。"""
    carol = await _person(dev.db, "carol")
    await dev.opened(WEB, head=NEXT)
    await _wrong(dev, await dev.ask(prs=[PR], to_user_id=str(carol.id)), carol, "导出还是少一列")
    await dev.click(await dev.ask(prs=[WEB], to_user_id=str(carol.id)), carol)
    stage = {"stage": "accepted", "url": PR, "approver_id": str(carol.id)}
    refused = await dev.use("record_stage", stage)
    assert refused["error"] and "没有点通过（导出还是少一列）" in refused["message"], refused


# ---- 请人看一眼已经合并的 --------------------------------------------------------------------


@pytest.mark.parametrize("said", ["nothing", "passed", "wrong"])
async def test_a_look_at_what_is_merged_counts_for_no_other_pr(
    dev: Dev,  # noqa: F811
    said: str,
):
    """上线后请他看一眼：没答不挡别的 PR 合并；点了通过、说了有问题，都不算在还开着的 PR 头上。"""
    await dev.opened(WEB, merged=True)
    delivery.record_system(dev.db, dev.row, "merged", url=WEB)
    await dev.db.commit()
    look = await dev.ask(question="已经上线了，请看一眼", prs=[WEB])
    assert look.ask["acceptance"] == {"heads": {WEB_KEY: ""}}
    if said == "passed":
        await dev.click(look, dev.alice)
        assert dev.accepted()[-1]["heads"] == {} and dev.row.delivery["stage"] == "merged"
        assert "接着问合并" not in await dev.note()
        refused = await dev.merge()
        assert refused["error"] and "还没有记到这个 PR" in refused["message"]
    elif said == "wrong":
        await _wrong(dev, look, dev.alice, "价格不对")
    carol = await _person(dev.db, "carol")
    await dev.click(await dev.ask(prs=[PR], to_user_id=str(carol.id)), carol)
    assert (await dev.merge()).get("code")


async def test_one_card_for_what_is_open_and_what_is_merged(dev: Dev):  # noqa: F811
    """一张卡上既有还开着的、也有已经合并的：点通过只算验过还开着的那个。"""
    await dev.opened(WEB, merged=True)
    question = await dev.ask(prs=[WEB, PR])
    assert question.ask["acceptance"] == {"heads": {WEB_KEY: "", KEY: FIRST}}
    await dev.click(question, dev.alice)
    assert dev.accepted()[-1]["heads"] == {KEY: FIRST}
    assert "（验的是 r#7），接着问合并" in await dev.note()


# ---- 员工手工记的、升级前发出去的 --------------------------------------------------------------


async def test_a_merge_noted_by_hand_says_which_pr(dev: Dev):  # noqa: F811
    """开着几个 PR 时记「已合并」要写明是哪个，不然看不出谁还没合并、哪个仓库还没上线。"""
    await dev.click(await dev.ask(), dev.alice)
    approved = {"stage": "merge_approved", "at": utcnow().isoformat()}
    dev.row.delivery = {**dev.row.delivery, "history": [*dev.row.delivery["history"], approved]}
    await dev.opened(WEB, head=NEXT)
    refused = await dev.use("record_stage", {"stage": "merged"})
    assert refused["error"] and "开着 2 个 PR（r#7、web#3）" in refused["message"], refused
    assert (await dev.use("record_stage", {"stage": "merged", "url": WEB}))["ok"]
    assert set(delivery.open_prs(dev.row)) == {KEY}
    # 只剩一个开着：不写也知道是它。
    assert (await dev.use("record_stage", {"stage": "merged"}))["ok"]
    assert delivery.merged_prs(dev.row) == {KEY, WEB_KEY} and not delivery.open_prs(dev.row)


@pytest.mark.parametrize("clicked", [True, False])
async def test_a_card_sent_before_the_upgrade_still_counts(
    dev: Dev,  # noqa: F811
    clicked: bool,
):
    """升级前发出去的验收卡，记录里只写了是验收卡：他点通过、或员工照他说的记，都照常算。"""
    carol = await _person(dev.db, "carol")
    question = await dev.ask(to_user_id=str(carol.id))
    asked = await dev.db.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == question.id, WorkTaskEvent.kind == "asked"
        )
    )
    asked.agent_detail = {**asked.agent_detail, "acceptance": True}
    question.ask = {**question.ask, "acceptance": {"heads": {}}}
    await dev.db.commit()
    if clicked:
        await dev.click(question, carol)
    else:
        done = await dev.use("resolve_task", {"code": question.code, "result": "群里说可以了"})
        assert done["ok"], done
        stage = {"stage": "accepted", "approver_id": str(carol.id)}
        assert (await dev.use("record_stage", stage))["ok"]
    assert dev.accepted()[-1]["approver"] == "carol"
    assert (await dev.merge()).get("code")


async def test_cards_that_move_it_on_do_not_use_up_the_limit(dev: Dev):  # noqa: F811
    """同时等人的问题最多 5 个，只算普通的：几个人各验各的，第 6 张验收卡照发，合并卡也照发。"""
    urls = [f"https://github.com/o/web/pull/{number}" for number in range(10, 16)]
    for url in urls:
        await dev.opened(url)
        assert (await dev.use("ask_human", {**CARD, "prs": [url]})).get("code")
    plain = {"question": "导出要不要带时间？", "context": "两种都行", "must": "unsure"}
    for _ in range(5):
        assert (await dev.use("ask_human", plain)).get("code")
    refused = await dev.use("ask_human", plain)
    assert refused["error"] and "同时在等人的问题和任务最多 5 个" in refused["message"]
    await dev.click(await dev.ask(prs=[PR]), dev.alice)
    assert (await dev.merge()).get("code")
