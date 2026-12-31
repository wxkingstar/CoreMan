"""几个 PR（几个仓库的，或同一个仓库的几个修复）一张卡问完，点一次同意，平台按顺序全部合并、
再依次发布，同一个仓库的合完只发一次。"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import (
    CredentialRequest,
    GithubWebhookEvent,
    RepoGate,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.feishu_cards.sanitize import MAX_BYTES
from coreman.core.systems_catalog import mcp_client
from coreman.core.work_tasks import (
    agent_tools,
    cards,
    delivery,
    github_hooks,
    merge_review,
    repo_card,
    service,
    ship,
    ship_steps,
    todo,
)
from coreman.core.work_tasks.service import WorkTaskError
from tests.fakes.github import HEAD, MERGED, TAG, GitHub
from tests.integration.test_work_task_delivery import PR, PREVIEW, REPORT
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_patrol import _use
from tests.integration.test_work_task_ship import (
    CONFIG,
    MERGE_CARD,
    _click,
    _compare,
    _fake_github,
)
from tests.integration.test_work_task_ship_github import (
    DECLINED,
    ISSUANCE,
    NO_GRANT,
    PROD,
    SAND,
    SHIP_KEY,
    Case,
    _agreed,
    _case,
    _config,
    _gateway_case,
    _push,
    _reader,
    _stages,
)

WEB_REPO, WEB = "https://github.com/o/web", "https://github.com/o/web/pull/7"
NEXT = "b" * 40
WEB_ITEM = {"pr_url": WEB, "report_commit": HEAD, "touches_money": False}
BOTH = {**MERGE_CARD, "more": [WEB_ITEM]}
SHIP_BOTH = {"release_repo": "https://github.com/o/r", "more": [{"release_repo": WEB_REPO}]}
MORE = f"release_repo 是 {WEB_REPO}"
OTHER_REPORT = "https://files.example.com/review-8.html"


async def _repos(
    db_session,
    monkeypatch: pytest.MonkeyPatch,
    releases: list[dict[str, Any]],
    web_releases: list[dict[str, Any]] | None = None,
    **options: Any,
) -> tuple[Case, GitHub]:
    """这件事改了 o/r 和 o/web 两个仓库，各有一个 PR；`web_releases` 不给时和 o/r 登记得一样。"""
    case = await _case(db_session, monkeypatch, releases, **options)
    web = case.github.add("o/web", "d" * 40)
    steps = releases if web_releases is None else web_releases
    kind = options.get("kind", "external")
    db_session.add(RepoGate(repo="o/web", kind=kind, approvers=[case.bob.id], releases=steps))
    for name in (case.github, web):
        name.pushes = [_push(head_sha=name.merged)]

    async def read(url: str, **_: Any) -> merge_review.PullRequest:
        return merge_review.pull_request(case.github.pull(url))

    monkeypatch.setattr(merge_review, "read", read)
    opened = {"stage": "pr_open", "url": WEB}
    assert (await _use(db_session, case.row, case.lead, case.turn, "record_stage", opened))["ok"]
    await db_session.commit()
    return case, web


async def _tool(case: Case, args: dict[str, Any]) -> dict[str, Any]:
    """调度员问一次，返回工具的答复。"""
    return await agent_tools.invoke(
        case.db,
        case.row,
        case.lead,
        "ask_human",
        {"question": "同意吗？", "context": "看过再定", "to_user_id": str(case.bob.id), **args},
        chat_task_id=case.turn.id,
        base_url=BASE,
        issuance=ISSUANCE,
    )


async def _question(case: Case, out: dict[str, Any]) -> WorkTask:
    assert out.get("code"), out
    found = await case.db.scalar(select(WorkTask).where(WorkTask.code == out["code"]))
    assert found is not None
    return found


async def _told(case: Case, kind: str) -> list[str]:
    """这件事的经过里这一类的话，按先后。"""
    found = await case.db.scalars(
        select(WorkTaskEvent.human_text)
        .where(WorkTaskEvent.work_task_id == case.row.id, WorkTaskEvent.kind == kind)
        .order_by(WorkTaskEvent.id)
    )
    return [text or "" for text in found]


def _writes(github: GitHub, part: str) -> list[str]:
    """写操作按先后落在哪些仓库上。"""
    return ["/".join(path.split("/")[2:4]) for _, path, _ in github.writes if part in path]


# ---- 一次同意，做完几个仓库 ------------------------------------------------------------------


async def test_one_approval_merges_all_then_ships_in_order(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, web = await _repos(db_session, monkeypatch, [SAND])
    closed: list[str] = []

    async def close(session, row, ask_id, text, base_url, *, step=""):
        closed.append(text)

    question = await case.ask(BOTH)
    merge = question.ask["merge"]
    # 预览、报告没另写的用第一个仓库的；登记的发布步骤各带各的。
    (second,) = merge["more"]
    assert (second["pr_url"], second["preview_url"]) == (WEB, PREVIEW)
    assert second["report_url"] == REPORT and second["release"]["repo"] == "web"
    assert question.ask["options"][0]["label"] == "同意，合并并上线（正式环境）"
    monkeypatch.setattr(cards, "close_ask", close)

    # web 的检查还没跑完：两个都不合并。
    web.pr["mergeable_state"] = "blocked"
    web.checks[HEAD] = [{"name": "e2e", "status": "in_progress"}]
    await service.answer(
        db_session, question, case.bob, ask_id=question.ask["id"], option="ship_ok"
    )
    await db_session.commit()
    doing = "平台正在以bob的身份合并 2 个 PR，合并后接着发布到 sand"
    assert question.waiting_on["human_text"] == doing
    await case.tick()
    assert case.github.writes == []
    assert question.waiting_on["human_text"] == "web：等 PR 的检查跑完，过了就合并"

    # 都能合并了：按卡上的顺序全部合并，再一个一个发布。
    web.pr["mergeable_state"] = "clean"
    await case.tick(20)
    assert _writes(case.github, "/merge") == ["o/r", "o/web"]
    assert _writes(case.github, "/dispatches") == ["o/r"]
    assert question.waiting_on["human_text"].startswith("r：平台正在把 r 发布到 sand")
    case.github.finish(42)
    await case.tick(10)
    assert _writes(case.github, "/dispatches") == ["o/r", "o/web"]
    assert question.status == "waiting" and case.row.delivery["stage"] == "release_approved"
    web.finish(42)
    await case.tick(10)

    assert question.status == "done"
    assert question.summary.endswith("2 个 PR 都已合并，r、web 已发布到 sand")
    assert closed[-1].split("\n") == [
        "r：平台已以bob的身份合并（提交 ccccccc）",
        "web：平台已以bob的身份合并（提交 ddddddd）",
        f"r：平台已以bob的身份发布到 sand（版本 {TAG}）；没能核对这次还带了哪些",
        f"web：平台已以bob的身份发布到 sand（版本 {web.tag}）；没能核对这次还带了哪些",
    ]
    # 经过里每一条都看得出是哪个仓库。
    assert [text for text in await _told(case, "stage") if "平台看到的" in text] == [
        "阶段：已合并（平台看到的），r：平台合并，提交 ccccccc",
        "阶段：已合并（平台看到的），web：平台合并，提交 ddddddd",
        f"阶段：已上线（平台看到的），web：平台核对过线上版本 {web.tag}",
    ]
    assert await _told(case, "deploy") == [
        f"r：sand 环境发布成功（版本 {TAG}）",
        f"web：sand 环境发布成功（版本 {web.tag}）",
    ]
    note = await case.note()
    assert (
        "r、web：线上版本已核对，包含这次合并：版本不用再派人核对，派人在正式环境看一次效果，正常就交付"
        in note
    )
    assert _stages(case.row)[-5:] == [
        *("merge_approved", "merged", "merged", "release_approved", "released"),
    ]
    approved = next(h for h in case.row.delivery["history"] if h["stage"] == "merge_approved")
    assert approved["prs"] == [PR, WEB]
    for url in (PR, WEB):
        agreed = await merge_review.approval(db_session, case.row, str(case.bob.id), url)
        assert agreed is not None and agreed["pr_url"] == url
    merges = case.row.delivery["merges"]
    assert {repo: found["sha"] for repo, found in merges.items()} == {
        "o/r": MERGED,
        "o/web": web.merged,
    }


async def test_nothing_is_merged_until_every_pr_can_be(db_session, monkeypatch: pytest.MonkeyPatch):
    """有一个合不了就都先不合；解决了冲突照原样再问，沿用他的同意接着做。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    web.pr["mergeable_state"] = "dirty"
    first = await case.approve(BOTH, "ship_ok")
    await case.tick()
    assert first.status == "done" and case.github.writes == []
    assert "web：PR 和主干有冲突" in first.summary
    note = await case.note()
    assert "照原样问一次" in note and "没改别的就沿用这次的同意" in note

    web.pr.update(mergeable_state="clean", head={"sha": NEXT})
    await _fake_github(
        monkeypatch,
        {f"o/web/compare/{HEAD}...{NEXT}": _compare([{"filename": "tests/test_x.py"}])},
    )
    out = await _tool(case, {**BOTH, "more": [{**WEB_ITEM, "report_commit": NEXT}]})
    assert out["skipped"] == "approved", out
    assert f"在 {first.code} 上同意过，r 之后没有新提交，web 之后只改了测试" in out["next"]
    question = await _question(case, out)
    await db_session.commit()
    await case.tick()
    assert _writes(case.github, "/merge") == ["o/r", "o/web"]
    assert question.waiting_on["kind"] == "ship"


async def test_code_changed_in_one_repo_asks_again(db_session, monkeypatch: pytest.MonkeyPatch):
    """一张卡上的几个仓库有一个改了代码：整张卡重新请他看。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    web.pr["mergeable_state"] = "dirty"
    await case.approve(BOTH, "ship_ok")
    await case.tick()
    web.pr.update(mergeable_state="clean", head={"sha": NEXT})
    await _fake_github(
        monkeypatch, {f"o/web/compare/{HEAD}...{NEXT}": _compare([{"filename": "app/x.py"}])}
    )
    out = await _tool(case, {**BOTH, "more": [{**WEB_ITEM, "report_commit": NEXT}]})
    assert "skipped" not in out and (await _question(case, out)).ask is not None


async def test_approvals_on_separate_cards_do_not_add_up(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """两个仓库是在两张卡上分别同意的（选的可能不一样）：放到一张卡上问时请他再看一次。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    alone = [(case.github, MERGE_CARD), (web, {**MERGE_CARD, "pr_url": WEB})]
    for github, args in alone:
        github.pr["mergeable_state"] = "dirty"
        await case.approve(args, "ship_ok")
        await case.tick()
        github.pr["mergeable_state"] = "clean"
    out = await _tool(case, BOTH)
    assert "skipped" not in out and (await _question(case, out)).ask is not None
    # 照原样一个一个问的，各自沿用。
    assert (await _tool(case, {**MERGE_CARD, "pr_url": WEB}))["skipped"] == "approved"


async def test_one_merged_by_hand_in_between_is_not_asked_about_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """同意以后有一个被人同步了主干、手工合并了：它只差发布，不用再验收、再看，照样沿用同意。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    await _accepted(case, {"o/r#7": HEAD, "o/web#7": HEAD})
    web.pr["mergeable_state"] = "dirty"
    first = await case.approve(BOTH, "ship_ok")
    await case.tick()
    assert first.status == "done" and case.github.writes == []
    case.github.pr["head"] = {"sha": NEXT}
    _is_merged(case.github)
    web.pr["mergeable_state"] = "clean"
    out = await _tool(case, BOTH)
    assert out["skipped"] == "approved", out
    assert "r 要发的版本没变，web 之后没有新提交" in out["next"]
    await db_session.commit()
    await case.tick()
    assert _writes(case.github, "/merge") == ["o/web"]
    assert _writes(case.github, "/dispatches") == ["o/r"]


async def test_what_is_left_out_is_told_when_the_approval_is_carried(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, web = await _repos(db_session, monkeypatch, [])
    web.pr["mergeable_state"] = "dirty"
    await case.approve(BOTH, "merge_ok")
    await case.tick()
    _is_merged(case.github)
    web.pr["mergeable_state"] = "clean"
    out = await _tool(case, BOTH)
    assert out["skipped"] == "approved" and out["left_out"].startswith("r：PR 已经合并了")


async def test_failure_halfway_stops_the_rest_and_goes_on_later(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """第一个仓库没发成：后面的不发；处理好照原样问剩下的，沿用合并卡上的同意。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    first = await case.approve(BOTH, "ship_ok")
    await case.tick()
    case.github.fail(42, "Migrate", "lock timeout")
    await case.tick(10)
    assert first.status == "done" and _writes(case.github, "/dispatches") == ["o/r"]
    assert first.summary.startswith(
        "同意，合并并上线（正式环境）；r、web 已合并，r：sand 发布没成功"
    )
    assert await _told(case, "deploy") == ["r：sand 环境发布没成功"]
    note = await case.note()
    assert (
        "release_env=sand、release_repo=https://github.com/o/r、more 里的 release_repo 是" in note
    )
    assert WEB_REPO in note and "沿用这次的同意" in note

    out = await _tool(case, {**SHIP_BOTH, "release_env": "sand"})
    assert out["skipped"] == "approved", out
    question = await _question(case, out)
    await db_session.commit()
    await case.tick()
    case.github.finish(43)
    await case.tick(10)
    web.finish(42)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"
    assert _writes(case.github, "/dispatches") == ["o/r", "o/r", "o/web"]


async def test_the_next_environment_is_one_card_too(db_session, monkeypatch: pytest.MonkeyPatch):
    """登记了两个环境：发完第一个、回归过了，第二个环境也是一张卡、一次同意。"""
    case, web = await _repos(db_session, monkeypatch, [SAND, PROD])
    question = await case.ask(BOTH)
    assert question.ask["options"][0]["label"] == "同意，合并并发布到 sand"
    await service.answer(
        db_session, question, case.bob, ask_id=question.ask["id"], option="ship_ok"
    )
    await db_session.commit()
    await case.tick()
    case.github.finish(42)
    await case.tick(10)
    web.finish(42)
    await case.tick(10)
    note = await case.note()
    assert "r、web：线上版本已核对" in note and "派评审员在 sand 环境回归" in note
    assert "release_env=prod、release_repo=https://github.com/o/r" in note
    assert "release_approved" not in _stages(case.row)

    question = await case.ask({**SHIP_BOTH, "release_env": "prod"})
    release = question.ask["release"]
    # 版本由平台定：发前一个环境发过的那个。
    assert (release["tag"], release["more"][0]["tag"]) == (TAG, web.tag)
    shown = str(cards.ask_elements(question, question.ask))
    assert "**发布**：2 个仓库，按这个顺序" in shown and "依次发布，跟到都发布完成" in shown
    await service.answer(
        db_session, question, case.bob, ask_id=question.ask["id"], option="release_ok"
    )
    await db_session.commit()
    assert question.waiting_on["human_text"] == "平台正在以bob的身份把 2 个仓库发布到 prod"
    await case.tick()
    case.github.finish(43)
    await case.tick(10)
    assert case.row.delivery["stage"] == "release_approved"
    web.finish(43)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"
    assert _stages(case.row).count("release_approved") == 1


async def test_merge_only_says_how_to_release_them_later(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, _ = await _repos(db_session, monkeypatch, [SAND])
    question = await case.approve(BOTH, "merge_ok")
    await case.tick()
    assert question.status == "done" and question.summary.endswith("2 个 PR 都已合并")
    assert _writes(case.github, "/merge") == ["o/r", "o/web"]
    assert case.github.sent("/dispatches") == []
    ask = f"发布卡（release_env=sand、release_repo=https://github.com/o/r、more 里的 {MORE}）"
    assert f"他选了先不发布：要发布时用{ask}问" in await case.note()
    assert _stages(case.row)[-1] == "merged"


CANARY = [{**PROD, "env": "canary"}, PROD]


async def test_repos_with_different_environments(db_session, monkeypatch: pytest.MonkeyPatch):
    """一个后面还有环境，另一个一步就到正式环境：后一个这次只合并，卡上写明；只合并时写明各怎么发。"""
    case, web = await _repos(db_session, monkeypatch, [SAND], CANARY)
    question = await case.ask(BOTH)
    assert question.ask["options"][0]["label"] == "同意，合并并发布到 canary"
    shown = str(cards.ask_elements(question, question.ask))
    assert "r 先只合并，等 web 发正式时一起发" in shown
    assert "都合并、构建好后一起发布：web 到 canary；r 只合并" in shown
    await _click(db_session, question, case.bob, "merge_ok")
    await case.tick()
    note = await case.note()
    assert f"release_env=canary、release_repo={WEB_REPO}）问" in note
    assert "r 先只合并了、还没发布：等 web 发正式时一起发" in note

    for github in (case.github, web):
        github.pr.update(state="open", merged=False)
    await _click(db_session, await case.ask({**BOTH, "recheck": True}), case.bob, "ship_ok")
    await case.tick()
    assert _writes(case.github, "/dispatches") == ["o/web"]
    assert "release_approved" not in _stages(case.row)


async def test_the_held_repo_goes_out_with_the_official_release(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """先只合并了的，另一个发到前面的环境后写明下一张正式发布卡要带上它、排在最后；没带上的提醒。"""
    case, web = await _repos(db_session, monkeypatch, [SAND, PROD], [{**SAND, "env": "online"}])
    await case.approve(BOTH, "ship_ok")
    await case.tick()
    case.github.finish(42)
    await case.tick(10)
    assert _writes(case.github, "/dispatches") == ["o/r"]
    note = await case.note()
    ask = (
        "发布卡（release_env=prod、release_repo=https://github.com/o/r、"
        f"more 里依次是 release_repo={WEB_REPO}、release_env=online）"
    )
    assert f"过了用{ask}问" in note and "web 之前先只合并了，这次一起发、排在最后" in note

    release = {"release_repo": "https://github.com/o/r", "release_env": "prod"}
    out = await _tool(case, release)
    assert "web：之前先只合并了、等着一起发正式，这张卡没带上" in out["left_out"]
    more = [{"release_repo": WEB_REPO, "release_env": "online"}]
    question = await _question(case, await _tool(case, {**release, "more": more}))
    assert question.ask["options"][0]["label"] == "同意上线（正式环境）"
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick(10)
    case.github.finish(43)
    await case.tick(10)
    assert _writes(case.github, "/dispatches") == ["o/r", "o/r", "o/web"]


async def test_the_last_only_repo_is_not_released_with_an_earlier_environment(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """都合并了再问发布的也一样：一步就到正式环境的不和别的仓库的前面环境放在一张发布卡上。"""
    case, _ = await _repos(db_session, monkeypatch, [SAND, PROD], [SAND])
    await case.approve(BOTH, "merge_ok")
    await case.tick()
    out = await _tool(case, {**SHIP_BOTH, "release_env": "sand"})
    assert "web：没放到卡上，它只有正式环境，等 r 发正式时一起发" in out["left_out"]
    card = (await _question(case, out)).ask["release"]
    assert card["repo"] == "r" and "more" not in card


async def test_a_mixed_card_sent_before_the_upgrade_does_no_more_than_its_button(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """以前发出去的卡按钮写的是「合并并发布」：点了以后，一步就到正式环境的那个也只合并。"""
    case, web = await _repos(db_session, monkeypatch, [SAND, PROD], [SAND])
    question = await case.ask(BOTH)
    merge = merge_review.each(question.ask["merge"])
    held = merge[1].pop("held")
    merge[1]["release"] = {k: v for k, v in held.items() if k not in ("why", "after")}
    for card in merge:
        card.pop("migrations", None)
        card.pop("migrations_unknown", None)
    options = [{"key": "ship_ok", "label": "同意，合并并发布到 sand"}]
    question.ask = {**question.ask, "merge": merge_review.together(merge), "options": options}
    await db_session.commit()
    await _click(db_session, question, case.bob, "ship_ok")
    await case.tick()
    assert web.pr["merged"] and _writes(case.github, "/dispatches") == ["o/r"]
    # 再问它上线时，这次的点击不算同意过。
    release = {"release_repo": WEB_REPO, "release_env": "sand"}
    assert "skipped" not in await _tool(case, release)


async def test_repo_without_release_steps_is_only_merged(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """有的仓库没登记发布步骤：它只合并，登记了的接着发；没登记的不算上线了。"""
    case, _ = await _repos(db_session, monkeypatch, [SAND], [])
    question = await case.ask(BOTH)
    assert question.ask["options"][0]["label"] == "同意，合并并上线（正式环境）"
    assert "一起上线：r 到 sand（正式环境）；web 只合并" in str(
        cards.ask_elements(question, question.ask)
    )
    await service.answer(
        db_session, question, case.bob, ask_id=question.ask["id"], option="ship_ok"
    )
    await db_session.commit()
    await case.tick()
    case.github.finish(42)
    await case.tick(10)
    assert question.status == "done"
    assert question.summary.endswith("2 个 PR 都已合并，r 已发布到 sand")
    assert "r：这次合并已经上线，还有 o/web 没有：接着推进" in await case.note()
    assert "released" not in _stages(case.row)


async def test_without_his_token_the_gateway_merges_each(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """他没有自己的令牌：交给部署方配的系统，一个一个合并；同样等每个都能合并了才开始。"""
    done = mcp_client.ToolResult(True, "merged")
    case, web = await _repos(db_session, monkeypatch, [], token=None, reply=done, kind="internal")

    async def call(url, token, name, arguments, **_):
        case.gateway.calls.append(arguments)
        case.github.at(f"https://github.com/o/{arguments['repo']}/pull/7")._merge()
        return done

    monkeypatch.setattr(mcp_client, "call_tool", call)
    _reader(case, monkeypatch)
    web.pr["mergeable"] = False
    question = await case.approve(BOTH, "merge_ok")
    await case.tick()
    assert question.status == "done" and "web：PR 和主干有冲突" in question.summary
    assert case.gateway.calls == [] and "照原样问一次" in await case.note()

    web.pr["mergeable"] = True
    checks = web.checks[HEAD] = [{"name": "e2e", "status": "in_progress"}]
    question = await _question(case, await _tool(case, BOTH))
    await db_session.commit()
    await case.tick()
    assert question.waiting_on["human_text"] == "web：等 PR 的检查跑完，过了就合并"
    assert case.gateway.calls == []
    checks[0].update(status="completed", conclusion="success")
    await case.tick(20)
    assert case.gateway.calls == [{"repo": "r", "number": 7}, {"repo": "web", "number": 7}]
    assert question.status == "done" and web.pr["merged"]


async def test_one_click_covers_every_repo_at_the_gateway(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """两个仓库点一次同意：合并、发布四次调用都带着他点过的同意，各写明是哪个仓库、哪个 PR。"""
    done = mcp_client.ToolResult(True, "done", {"executed": True})
    case, web = await _repos(
        db_session, monkeypatch, [SAND], token=None, reply=done, kind="internal"
    )
    _config(monkeypatch, replace(CONFIG, key=SHIP_KEY))
    web.pr["head"] = {"sha": NEXT}

    async def call(url, token, name, arguments, **kwargs):
        if name == CONFIG.merge_tool:
            case.github.at(f"https://github.com/o/{arguments['repo']}/pull/7")._merge()
        return await case.gateway.call(url, token, name, arguments, **kwargs)

    monkeypatch.setattr(mcp_client, "call_tool", call)
    both = {**MERGE_CARD, "more": [{**WEB_ITEM, "report_commit": NEXT}]}
    question = await case.approve(both, "ship_ok")
    await case.tick()
    said = _agreed(case.gateway)
    assert {(one["task"], one["at"]) for one in said if one} == {(question.code, said[0]["at"])}
    merged = [(one["repo"], one["number"], one["head"], one["base"]) for one in said[:2]]
    assert merged == [("o/r", 7, HEAD, "main"), ("o/web", 7, NEXT, "main")]
    released = [(one["repo"], one["env"], one["rollback"]) for one in said[2:]]
    assert released == [("o/r", "sand", False), ("o/web", "sand", False)]


async def test_merge_card_that_shows_a_rollback_agrees_to_it(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """合并卡上写明了发出去会撤下线上已有的提交，他点了「合并并上线」：发布时写明他同意回滚。"""
    case = await _gateway_case(db_session, monkeypatch)
    question = await case.ask(MERGE_CARD)
    merge = question.ask["merge"]
    release = {**merge["release"], "plan": ship.plan_of({"rolled_back_commits": 2})}
    question.ask = {**question.ask, "merge": {**merge, "release": release}}
    assert "会撤下线上已有的 2 个提交" in str(cards.ask_elements(question, question.ask))
    await _click(db_session, question, case.bob, "ship_ok", "feishu")
    await case.tick()
    said = _agreed(case.gateway)[-1]
    assert said is not None and (said["action"], said["rollback"]) == ("release", True)


async def test_declining_one_of_them_needs_a_new_card_for_the_rest(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """几个仓库分别要他在发布服务那边确认：拒绝了第二个，后面的都不做，剩下的重新发卡请他点。"""
    case, web = await _repos(
        db_session, monkeypatch, [SAND], token=None, reply=DECLINED, kind="internal"
    )

    async def call(url, token, name, arguments, **_):
        case.gateway.calls.append(arguments)
        if arguments["repo"] == "web":
            return DECLINED
        case.github._merge()
        return mcp_client.ToolResult(True, "merged")

    monkeypatch.setattr(mcp_client, "call_tool", call)
    question = await case.approve(BOTH, "ship_ok")
    await case.tick()
    assert case.gateway.calls == [{"repo": "r", "number": 7}, {"repo": "web", "number": 7}]
    assert question.status == "done" and not web.pr["merged"]
    assert "r 已合并，web：bob在发布服务那边拒绝了，没有合并" in question.summary
    note = await case.note()
    assert "再把这张卡照原样问一次（同样的 pr_url、more）：这次要发卡请他重新点" in note
    assert "同样沿用这次的同意" not in note

    out = await _tool(case, BOTH)
    assert "skipped" not in out, out
    card = (await _question(case, out)).ask["merge"]
    assert card["merged"] and [item["pr_url"] for item in card["more"]] == [WEB]


@pytest.mark.parametrize("web_kind", ["internal", "external"])
async def test_only_developers_are_asked_for_a_token(
    db_session, monkeypatch: pytest.MonkeyPatch, web_kind: str
):
    """几个都是内部系统：放行的是系统负责人，发布服务不让他做时交回去申请权限，不请他填令牌；
    有一个由研发放行的，他就是研发，照旧请他填。"""
    case, _ = await _repos(
        db_session, monkeypatch, [SAND], token=None, reply=NO_GRANT, kind="internal"
    )
    gate = await db_session.scalar(select(RepoGate).where(RepoGate.repo == "o/web"))
    gate.kind = web_kind
    await db_session.commit()
    question = await case.approve(BOTH, "ship_ok")
    await case.tick()
    asked = list(await db_session.scalars(select(CredentialRequest)))
    if web_kind == "external":
        assert question.waiting_on["state"] == "token" and len(asked) == 1
        return
    assert question.status == "done" and asked == []
    note = await case.note()
    assert "向发布服务申请权限，不要请他填 GitHub 令牌；批下来后再把这张卡照原样问一次" in note
    assert "先把没合成的拿掉" not in note


async def test_token_is_sorted_out_before_anything_is_merged(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """他的令牌动不了其中一个仓库：一个都不先合，请他补权限；补好后照样等每个都能合并。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    web.pr["mergeable_state"], web.readonly = "behind", {"tok-bob"}
    question = await case.approve(BOTH, "ship_ok")
    await case.tick()
    assert question.waiting_on["state"] == "token"
    web.pr["mergeable_state"], web.readonly = "dirty", set()
    await case.tick(120)
    assert question.status == "done" and "web：PR 和主干有冲突" in question.summary
    assert case.github.writes == []


async def test_internal_systems_without_a_release_service_are_handed_back(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, _ = await _repos(db_session, monkeypatch, [SAND], token=None, kind="internal")
    question = await case.approve(BOTH, "ship_ok")
    assert question.status == "done" and "平台没配合并" in await case.note()


async def test_card_the_platform_cannot_do_in_full_is_handed_back(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """有一个仓库没登记发布步骤，平台发不了它：发布卡交回调度员；他没存令牌时合并卡也一样。"""
    case, web = await _repos(db_session, monkeypatch, [SAND], [], token=None)
    question = await case.approve(BOTH, "merge_ok")
    assert question.status == "done" and "平台没配合并" in await case.note()
    for github in (case.github, web):
        _is_merged(github)
    question = await case.ask({**SHIP_BOTH, "release_env": "sand"})
    assert "依次发布" not in str(cards.ask_elements(question, question.ask))
    await _click(db_session, question, case.bob, "release_ok")
    assert question.status == "done" and "平台没配发布" in await case.note()
    assert case.github.writes == []


async def test_slow_optional_checks_are_waited_for_only_once(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """不是必需的检查一直没跑完：合并之前等过了，到合并那一步不再从头等一遍。"""
    case, web = await _repos(db_session, monkeypatch, [])
    web.pr["mergeable_state"] = "unstable"
    web.checks[HEAD] = [{"name": "e2e", "status": "in_progress"}]
    question = await case.approve(BOTH, "merge_ok")
    await case.tick()
    assert question.waiting_on["human_text"] == "web：等 PR 的检查跑完就合并"
    await case.tick(ship_steps.SOFT_WAIT.total_seconds())
    assert question.status == "done" and _writes(case.github, "/merge") == ["o/r", "o/web"]


# ---- 停下来 ----------------------------------------------------------------------------------


async def test_pausing_before_the_merges_starts_the_wait_over(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """等检查时整件事暂停：一个都不合并；继续以后重新看一遍，暂停的时间不算在等待里。"""
    case, web = await _repos(db_session, monkeypatch, [])
    web.pr["mergeable_state"] = "blocked"
    web.checks[HEAD] = [{"name": "e2e", "status": "in_progress"}]
    question = await case.approve(BOTH, "merge_ok")
    await case.tick()
    case.row.waiting_on = {"kind": "paused"}
    await db_session.commit()
    await case.tick(4 * 3600)
    assert "任务暂停了" in question.waiting_on["human_text"] and case.github.writes == []
    case.row.waiting_on = None
    await db_session.commit()
    await case.tick(20)
    assert question.status == "waiting"  # 没有算成等了四个小时
    web.pr["mergeable_state"] = "clean"
    await case.tick(20)
    assert question.status == "done" and _writes(case.github, "/merge") == ["o/r", "o/web"]


async def test_cancelling_says_which_repos_are_left(db_session, monkeypatch: pytest.MonkeyPatch):
    case, _ = await _repos(db_session, monkeypatch, [SAND])
    question = await case.approve(BOTH, "ship_ok")
    assert (
        ship.dropped(question) == "没做的不做了：r 合并、web 合并、r 发布到 sand、web 发布到 sand"
    )
    await case.tick()
    said = ship.dropped(question)
    assert "r 发到 sand 的发布已经触发，取消不了" in said
    assert said.endswith("没做的不做了：web 发布到 sand")


async def test_every_repo_on_the_card_counts_as_being_worked_on(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """平台正在做的卡上有它：单独再问这个仓库的合并、发布都拒绝；还没点的旧卡也点不了。"""
    case, _ = await _repos(db_session, monkeypatch, [SAND])
    older = await case.ask({**MERGE_CARD, "pr_url": WEB})
    question = await case.approve(BOTH, "ship_ok")
    release = {"release_repo": WEB_REPO, "release_env": "sand"}
    for args in ({**MERGE_CARD, "pr_url": WEB}, release, BOTH):
        refused = await _tool(case, args)
        assert refused["error"] == "invalid_arguments" and question.code in refused["message"]
    with pytest.raises(WorkTaskError) as twice:
        await service.answer(db_session, older, case.bob, ask_id=older.ask["id"], option="ship_ok")
    assert twice.value.status == 409 and question.code in twice.value.message


async def test_card_with_a_repo_already_being_worked_on_cannot_be_approved(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """先发的卡问两个仓库，后来单独问的那张先点了：先发的那张不能再点，免得做两遍。"""
    case, _ = await _repos(db_session, monkeypatch, [SAND])
    both = await case.ask(BOTH)
    doing = await case.approve({**MERGE_CARD, "pr_url": WEB}, "ship_ok")
    with pytest.raises(WorkTaskError) as twice:
        await service.answer(db_session, both, case.bob, ask_id=both.ask["id"], option="ship_ok")
    assert twice.value.status == 409 and doing.code in twice.value.message


# ---- 哪些不用放到卡上 ------------------------------------------------------------------------


def _is_merged(github: GitHub) -> None:
    github._merge()


async def test_merged_pr_stays_only_to_be_released(db_session, monkeypatch: pytest.MonkeyPatch):
    """有一个已经合并、还没发布：留在卡上只差发布，不用再验收；没登记发布的不放上去。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    _is_merged(case.github)
    await _accepted(case, {"o/web#7": HEAD})
    question = await case.ask(BOTH)
    merge = question.ask["merge"]
    assert merge["merged"] is True and "merged" not in merge["more"][0]
    assert str(cards.merge_elements(merge)).count("已经合并，只差发布") == 1
    assert case.row.delivery["merges"]["o/r"]["sha"] == MERGED
    await service.answer(
        db_session, question, case.bob, ask_id=question.ask["id"], option="ship_ok"
    )
    await db_session.commit()
    assert question.waiting_on["human_text"].startswith("平台正在以bob的身份合并，合并后接着")
    approved = [h for h in case.row.delivery["history"] if h["stage"] == "merge_approved"]
    assert "prs" not in approved[-1]
    await case.tick()
    assert _writes(case.github, "/merge") == ["o/web"]
    case.github.finish(42)
    await case.tick(10)
    web.finish(42)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"


async def test_what_is_left_out_is_told(db_session, monkeypatch: pytest.MonkeyPatch):
    case, web = await _repos(db_session, monkeypatch, [])
    _is_merged(case.github)
    out = await _tool(case, BOTH)
    assert out["left_out"] == ("r：PR 已经合并了（提交 ccccccc），没放到卡上：要上线另用发布卡问")
    question = await _question(case, out)
    assert question.ask["merge"]["pr_url"] == WEB and "more" not in question.ask["merge"]
    _is_merged(web)
    out = await _tool(case, BOTH)
    assert out["skipped"] == "merged"
    assert "这几个 PR 都已经合并了（提交 ccccccc、ddddddd）" in out["next"]
    merged = [h["url"] for h in case.row.delivery["history"] if h["stage"] == "merged"]
    assert merged == [PR, WEB]


async def _accepted(case: Case, heads: dict[str, str]) -> None:
    """需求负责人验收的是这几个 PR 的这些提交（`_setup` 里的那条没写，管任何 PR）。"""
    history = [h for h in case.row.delivery["history"] if h["stage"] != "accepted"]
    seen = {"stage": "accepted", "approver_id": str(case.alice.id), "heads": heads}
    case.row.delivery = {**case.row.delivery, "history": [*history, seen]}
    await case.db.commit()


async def _record_release(case: Case, github: GitHub, env: str = "sand") -> None:
    """平台记着这个仓库的这次合并已经发到这个环境。"""
    entry = {"env": env, "conclusion": "success", "repo": github.name, "merge_sha": github.merged}
    data = dict(case.row.delivery)
    data["deployments"] = [*(data.get("deployments") or []), {**entry, "sha": github.merged}]
    case.row.delivery = data
    await case.db.commit()


async def test_environment_already_carrying_the_change_is_left_out(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """要发的环境有的已经包含这次的改动：卡上只放没发的；都包含了就不发卡，记已上线。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    args = {**SHIP_BOTH, "release_env": "sand"}
    for github in (case.github, web):
        _is_merged(github)
    delivery.set_merge(case.row, PR, MERGED)
    delivery.set_merge(case.row, WEB, web.merged)
    await _record_release(case, case.github)
    out = await _tool(case, args)
    assert "r：sand 环境已经包含这次的改动" in out["left_out"]
    assert "还有 o/web 没有上线，接着推进" in out["left_out"]
    question = await _question(case, out)
    assert question.ask["release"]["repo"] == "web" and "more" not in question.ask["release"]
    assert "released" not in _stages(case.row)

    await _record_release(case, web)
    out = await _tool(case, args)
    assert out["skipped"] == "released" and _stages(case.row)[-1] == "released", out
    *lines, way_out = out["next"].split("\n")
    assert [line.split("：")[0] for line in lines] == ["r", "web"]
    # 平台会看错：查到线上其实没有的，写明怎么照常发卡。
    assert "release_evidence" in way_out


async def test_merged_and_already_released_is_left_out_of_a_merge_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, web = await _repos(db_session, monkeypatch, [SAND, PROD])
    _is_merged(case.github)
    delivery.set_merge(case.row, PR, MERGED)
    await _record_release(case, case.github)
    out = await _tool(case, BOTH)
    assert (
        "sand 环境也已经包含，没放到卡上：回归过了用 release_env=prod 的发布卡问" in out["left_out"]
    )
    assert (await _question(case, out)).ask["merge"]["pr_url"] == WEB


# ---- 问谁、能不能问 --------------------------------------------------------------------------


async def test_asks_someone_who_can_approve_every_repo(db_session, monkeypatch: pytest.MonkeyPatch):
    case, _ = await _repos(db_session, monkeypatch, [])
    alice, bob = case.alice, case.bob
    first, second = [
        await db_session.scalar(select(RepoGate).where(RepoGate.repo == name))
        for name in ("o/r", "o/web")
    ]
    first.approvers, second.approvers = [alice.id, bob.id], [bob.id]
    await db_session.commit()
    out = await _tool(case, BOTH)
    assert "按仓库 r、web 的放行登记问了bob" in out["asked"]
    assert (await _question(case, out)).ask["gate"]["approvers"] == [str(bob.id)]

    # 没有谁能放行全部：告诉调度员怎么分开问，不从名单里另找人。
    first.approvers = [alice.id]
    await db_session.commit()
    out = await _tool(case, BOTH)
    assert out["error"] == "invalid_arguments"
    assert "分开问：r 一张（问alice）；web 一张（问bob）" in out["message"]

    # 有的登记了、有的没登记。
    await db_session.delete(second)
    await db_session.commit()
    out = await _tool(case, BOTH)
    assert "web 一张（没登记放行人，to_user_id 填要问的人）" in out["message"]
    await db_session.delete(first)
    await db_session.commit()
    question = await _question(case, await _tool(case, BOTH))
    assert "gate" not in question.ask and question.assignee_user_id == bob.id


async def test_every_pr_needs_its_own_acceptance(db_session, monkeypatch: pytest.MonkeyPatch):
    reply = mcp_client.ToolResult(True, "merged")
    case, _ = await _repos(db_session, monkeypatch, [SAND], reply=reply)
    history = [h for h in case.row.delivery["history"] if h["stage"] != "accepted"]
    await _accepted(case, {"o/r#7": HEAD})
    out = await _tool(case, BOTH)
    assert out["error"] == "invalid_arguments"
    assert out["message"].startswith("web：需求方验收还没有记到这个 PR")

    # 问的就是需求负责人：他点一次同意，几个 PR 同时算验收过。
    gates = await db_session.scalars(select(RepoGate))
    for gate in gates:
        gate.kind, gate.approvers = "internal", [case.alice.id]
    case.row.delivery = {**case.row.delivery, "history": history}
    await db_session.commit()
    out = await _tool(case, BOTH)
    question = await _question(case, out)
    await service.answer(
        db_session, question, case.alice, ask_id=question.ask["id"], option="merge_ok"
    )
    accepted = [h for h in case.row.delivery["history"] if h["stage"] == "accepted"]
    assert accepted[-1]["heads"] == {"o/r#7": HEAD, "o/web#7": HEAD}
    assert accepted[-1]["approver_id"] == str(case.alice.id)


@pytest.mark.parametrize(
    ("args", "why"),
    [
        ({"more": "web"}, "more 是其余的 PR 或仓库，每项是一个对象"),
        ({"more": [WEB_ITEM] * repo_card.CARD_MAX}, "一张卡最多放 8 个，多的另发一张"),
        (
            {"more": [{"pr_url": PR, "report_commit": HEAD, "touches_money": False}]},
            "同一个 PR 在一张卡上只能放一次",
        ),
        ({"more": [{"release_repo": WEB_REPO, "release_env": "sand"}]}, "要么都问合并"),
        ({"more": [{"report_commit": HEAD}]}, "要么都问合并"),
        ({"pr_url": "", "more": [WEB_ITEM]}, "要么都问合并"),
        ({"light": True, "more": [WEB_ITEM]}, "轻量通道一张卡只问一个 PR"),
        ({"more": [{**WEB_ITEM, "pr_url": "https://example.com/x"}]}, "第 2 个："),
        ({"more": [{**WEB_ITEM, "report_commit": NEXT}]}, "web："),
    ],
)
async def test_cards_that_cannot_be_asked(
    db_session, monkeypatch: pytest.MonkeyPatch, args: dict[str, Any], why: str
):
    case, _ = await _repos(db_session, monkeypatch, [])
    out = await _tool(case, {**MERGE_CARD, **args})
    assert out["error"] == "invalid_arguments" and why in out["message"], out
    assert await db_session.scalar(select(WorkTask).where(WorkTask.brief.like("[问题]%"))) is None


# ---- 一起上线的改动 --------------------------------------------------------------------------


def _commit(sha: str, parent: str, message: str) -> dict[str, Any]:
    return {
        "sha": sha,
        "commit": {"message": message},
        "author": {"login": "carol-gh"},
        "parents": [{"sha": parent}],
    }


def _platform_reads(monkeypatch: pytest.MonkeyPatch, case: Case) -> None:
    """平台的只读令牌看得到这几个仓库。"""

    async def get(path: str, *, http: Any = None) -> Any:
        async with case.github.client as client:
            answer = await client.get(
                f"https://api.github.com/repos/{path.lstrip('/')}",
                headers={"Authorization": "Bearer tok-bob"},
            )
        return answer.json() if answer.status_code == 200 else None

    monkeypatch.setattr(merge_review, "token", lambda: "tok-bob")
    monkeypatch.setattr(merge_review, "_get", get)


async def test_merge_card_lists_what_else_goes_live(db_session, monkeypatch: pytest.MonkeyPatch):
    """合并完直接上线的：别人已经在主干上、还没上线的改动列在卡上；这张卡问的 PR 自己不列。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    _platform_reads(monkeypatch, case)
    old = "e" * 40
    for github in (case.github, web):
        github.start("promote.yml")
        github.finish(42, sha=old, tag="v1")
    # r 已经合并、只差发布：主干上除了它，还有 #5。
    _is_merged(case.github)
    case.github.compared[f"{old}...main"] = {
        "total_commits": 2,
        "commits": [
            _commit("5" * 40, old, "Merge pull request #5 from o/price\n\n改价格"),
            _commit(MERGED, "5" * 40, "改接口 (#7)"),
        ],
    }
    web.compared[f"{old}...main"] = {"total_commits": 0, "commits": []}
    out = await _tool(case, BOTH)
    assert out["release_plan"] == (
        "r：卡上已列出除这次的改动外一起上线的 1 个 PR；"
        "web：卡上已列出除这次的改动外一起上线的 0 个 PR"
    )
    question = await _question(case, out)
    (first, second) = merge_review.each(question.ask["merge"])
    assert [(pr["number"], pr["title"]) for pr in first["release"]["plan"]["prs"]] == [
        (5, "改价格")
    ]
    shown = str(cards.ask_elements(question, question.ask))
    assert "**除了这次的改动，还会一起上线 1 个 PR**（线上 `v1` → `main`）" in shown
    assert "[#5](https://github.com/o/r/pull/5) 改价格（carol-gh）" in shown
    assert "除了这次的改动，没有别的一起上线" in shown
    # 卡上列的范围只给人看：不带进要做的步骤里。
    steps = ship.plan_steps(question.ask, "ship_ok")
    assert all("plan" not in step["card"] for step in steps if step["do"] == "release")


async def test_card_about_one_repo_lists_what_else_goes_live(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, _ = await _repos(db_session, monkeypatch, [SAND])
    _platform_reads(monkeypatch, case)
    old = "e" * 40
    case.github.start("promote.yml")
    case.github.finish(42, sha=old, tag="v1")
    one = [_commit("5" * 40, old, "Merge pull request #5 from o/price\n\n改价格")]
    case.github.compared[f"{old}...main"] = {"total_commits": 1, "commits": one}
    out = await _tool(case, MERGE_CARD)
    assert out["release_plan"] == "卡上已列出除这次的改动外一起上线的 1 个 PR"
    question = await _question(case, out)
    shown = str(cards.ask_elements(question, question.ask))
    assert "**除了这次的改动，还会一起上线 1 个 PR**" in shown and "改价格（carol-gh）" in shown


async def test_scope_is_left_to_the_release_card_when_more_environments_follow(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, _ = await _repos(db_session, monkeypatch, [SAND, PROD])
    _platform_reads(monkeypatch, case)
    out = await _tool(case, BOTH)
    assert "release_plan" not in out
    assert "plan" not in (await _question(case, out)).ask["merge"]["release"]


async def test_gateway_that_cannot_tell_the_scope_is_replaced_by_the_platform(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发布服务没接这个仓库、查不了范围：平台照 GitHub 上的发布记录自己算。"""
    refused = mcp_client.ToolResult(False, "这个仓库不经 MCP")
    case, web = await _repos(db_session, monkeypatch, [SAND], reply=refused)
    _platform_reads(monkeypatch, case)
    config = ship.Config(system=CONFIG.system, plan_tool="scope", plan_args=CONFIG.release_args)
    monkeypatch.setattr(ship, "config", lambda: config)
    # r 没有发布记录：照实写列不出来。
    web.start("promote.yml")
    web.finish(42, sha="e" * 40)
    out = await _tool(case, BOTH)
    assert {call["name"] for call in case.gateway.calls} == {"scope"}
    assert (
        "r：拿不到线上当前版本（没查到 sand 的发布记录），卡上写了列不出来" in out["release_plan"]
    )
    assert "web：卡上已列出除这次的改动外一起上线的 0 个 PR" in out["release_plan"]


# ---- 卡片 ------------------------------------------------------------------------------------


async def test_card_shows_each_repo_with_its_own_links(db_session, monkeypatch: pytest.MonkeyPatch):
    case, web = await _repos(db_session, monkeypatch, [SAND])
    web.pr["title"] = "改<b>[页面](https://evil.example.com)"
    question = await case.ask(BOTH)
    parts = cards.merge_elements(question.ask["merge"])
    texts = [part["content"] for part in parts if part["tag"] == "markdown"]
    assert texts[0] == "**合并前请先看**：2 个 PR，按这个顺序"
    assert texts[1].startswith(f"**1. r**　[t]({PR})　提交 `aaaaaaa`")
    # 标题是别人写的：不当链接、标签。
    assert "**2. web**　[改‹b›【页面】(https://evil.example.com)]" in texts[2]
    then = todo.then_of(question.ask)
    assert "等每个都能合并了才开始），都合并、构建好后依次上线到 sand（正式环境）" in then
    # 预览、报告是同一个：只放一个按钮。
    assert str(parts).count(PREVIEW) == 1 and str(parts).count(REPORT) == 1

    question = await case.ask({**BOTH, "more": [{**WEB_ITEM, "report_url": OTHER_REPORT}]})
    parts = cards.merge_elements(question.ask["merge"])
    texts = [part["content"] for part in parts if part["tag"] == "markdown"]
    assert f"[评审报告]({REPORT})" in texts[1] and f"[评审报告]({OTHER_REPORT})" in texts[2]
    assert str(parts).count(PREVIEW) == 1


async def test_a_long_card_still_fits(db_session, monkeypatch: pytest.MonkeyPatch):
    """一张卡放满、每个都带着很多一起上线的改动：列出来的平分，卡片不超限。"""
    prs = [{"number": n, "title": "改" * 80, "url": "", "by": "carol"} for n in range(1, 31)]
    plan = {"prs": prs, "count": 40}
    release = {"repo_url": WEB_REPO, "owner": "o", "repo": "web", "env": "prod", "plan": plan}
    card = merge_review.together([release] * repo_card.CARD_MAX)
    each = cards.PLAN_LINES // repo_card.CARD_MAX
    parts = cards.release_elements(card)
    assert str(parts).count("改" * 80) == each * repo_card.CARD_MAX
    assert str(parts).count(f"还有 {40 - each} 个没列出") == repo_card.CARD_MAX
    assert len(json.dumps(parts, ensure_ascii=False).encode()) < MAX_BYTES

    merge = {"pr_url": WEB, "title": "改" * 200, "head": HEAD, "release": {**release, "last": True}}
    parts = cards.merge_elements(merge_review.together([merge] * repo_card.CARD_MAX))
    assert str(parts).count(f"还有 {40 - each} 个没列出") == repo_card.CARD_MAX
    assert len(json.dumps(parts, ensure_ascii=False).encode()) < MAX_BYTES

    # 每个都带着很多表结构改动、主干构建没过、上次同意之后又变了的也放得下。
    noted = {"prs": [{"number": n, "title": "改" * 80, "url": WEB} for n in range(1, 41)]}
    broken = {"sha": MERGED, "note": "主干构建没过：" + "image、" * 20}
    release |= {"schema": noted, "broken": broken, "last": True}
    parts = cards.release_elements(merge_review.together([release] * repo_card.CARD_MAX))
    assert len(json.dumps(parts, ensure_ascii=False).encode()) < MAX_BYTES
    merge = {**merge, "migrations": [f"db/migrations/{n}.sql" for n in range(40)]}
    merge |= {"changed": "改了 " + "app/x.py、" * 20, "release": release}
    parts = cards.merge_elements(merge_review.together([merge] * repo_card.CARD_MAX))
    assert len(json.dumps(parts, ensure_ascii=False).encode()) < MAX_BYTES


# ---- GitHub 上的动作 -------------------------------------------------------------------------


async def _event(case: Case, event: str, payload: dict[str, Any]) -> GithubWebhookEvent:
    trimmed = github_hooks.trim(event, {"repository": {"full_name": "o/web"}, **payload})
    assert trimmed is not None
    row = GithubWebhookEvent(delivery_id=f"repos-{event}", **trimmed)
    case.db.add(row)
    await case.db.flush()
    return row


async def test_approving_on_github_does_not_answer_a_card_about_several_repos(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """在 GitHub 上批准的是一个 PR：卡上还有别的仓库的，不算同意，记一笔叫他到卡上点。"""
    case, _ = await _repos(db_session, monkeypatch, [])
    question = await case.ask(BOTH)
    case.bob.github_login = "bob-gh"
    monkeypatch.setattr(github_hooks, "enabled", lambda: True)
    review = {"state": "approved", "commit_id": HEAD, "user": {"login": "bob-gh"}}
    payload = {
        "action": "submitted",
        "review": review,
        "pull_request": {"number": 7, "head": {"sha": HEAD}},
        "sender": {"login": "bob-gh"},
    }
    await _event(case, "pull_request_review", payload)
    await github_hooks.tick(db_session, case.at, github_hooks.Config())
    assert question.ask is not None and question.waiting_on is None
    said = await db_session.scalar(
        select(WorkTaskEvent.human_text).where(
            WorkTaskEvent.work_task_id == question.id, WorkTaskEvent.kind == "github"
        )
    )
    assert "这张卡一起问了几个 PR：要在卡上点，没算数" in said


async def test_release_of_a_repo_merged_earlier_is_recorded(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """现在跟的是 o/web 的 PR，之前在 o/r 合并过：别人把 o/r 发出去了，也记在这件事上。"""
    case, _ = await _repos(db_session, monkeypatch, [])
    delivery.set_merge(case.row, PR, MERGED)
    await db_session.commit()
    assert case.row.delivery["pr_url"] == WEB
    monkeypatch.setattr(github_hooks, "enabled", lambda: True)
    config = github_hooks.Config(deploy={"*": {"prod": "release*"}})
    monkeypatch.setattr(github_hooks, "config", lambda: config)
    run = {
        "id": 5,
        "name": "release",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "head_sha": MERGED,
        "html_url": "https://github.com/o/r/actions/runs/5",
        "pull_requests": [],
    }
    payload = {"action": "completed", "workflow_run": run, "repository": {"full_name": "o/r"}}
    event = await _event(case, "workflow_run", payload)
    await github_hooks.tick(db_session, case.at, config)
    await db_session.refresh(case.row)
    assert case.row.delivery["deployments"][-1]["repo"] == "o/r", event.outcome
