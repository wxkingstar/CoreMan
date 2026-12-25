"""同一个仓库的几个修复一张合并卡问完：点一次同意，平台依次合并，合完等最后一个的构建，只发布一次。"""

from __future__ import annotations

from typing import Any

import pytest

from coreman.core.systems_catalog import mcp_client
from coreman.core.work_tasks import cards, delivery, merge_review, ship, ship_steps
from tests.fakes.github import HEAD, MERGED, TAG, GitHub
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_patrol import _use
from tests.integration.test_work_task_ship import MERGE_CARD, _click, _compare, _fake_github
from tests.integration.test_work_task_ship_github import (
    PROD,
    SAND,
    Case,
    _push,
    _reader,
    _stages,
)
from tests.integration.test_work_task_ship_repos import (
    NEXT,
    SHIP_BOTH,
    WEB,
    WEB_REPO,
    _commit,
    _platform_reads,
    _question,
    _record_release,
    _repos,
    _told,
    _tool,
    _writes,
)

WEB_8, SHA_7, SHA_8 = "https://github.com/o/web/pull/8", "d" * 40, "e" * 40
ITEM_7, ITEM_8 = [
    {"pr_url": url, "report_commit": HEAD, "touches_money": False} for url in (WEB, WEB_8)
]
R_ITEM = {"pr_url": PR, "report_commit": HEAD, "touches_money": False}
# o/web 的两个修复；再加上 o/r 的一个。
FIXES = {**MERGE_CARD, "pr_url": WEB, "more": [ITEM_8]}
THREE = {**FIXES, "more": [ITEM_8, R_ITEM]}
SHIP_WEB = {"release_repo": WEB_REPO, "release_env": "sand"}


async def _fixes(
    db_session,
    monkeypatch: pytest.MonkeyPatch,
    releases: list[dict[str, Any]],
    options: dict[str, Any] | None = None,
    **state: Any,
) -> tuple[Case, GitHub]:
    """o/web 里除了 #7 还有一个修复 #8（`state` 是它在 GitHub 上的状态）；o/r 有一个 #7。
    `options` 照原样给 `_repos`。"""
    case, web = await _repos(db_session, monkeypatch, releases, **(options or {}))
    web.open_pr(8, SHA_8, **state)
    web.pushes = [_push(id=2, head_sha=SHA_8), *web.pushes]
    opened = {"stage": "pr_open", "url": WEB_8}
    assert (await _use(db_session, case.row, case.lead, case.turn, "record_stage", opened))["ok"]
    await db_session.commit()
    return case, web


def _merged_at(root: Any, repo: str = "o/web") -> tuple[str, str]:
    """这件事记着的、这个仓库最后合并的 PR 和提交。"""
    found = root.delivery["merges"][repo]
    return found["pr_url"], found["sha"]


async def test_fixes_are_merged_in_order_and_released_once(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, web = await _fixes(db_session, monkeypatch, [SAND])
    out = await _tool(case, THREE)
    # 放行登记一个仓库只算一次。
    assert "按仓库 web、r 的放行登记问了bob" in out["asked"]
    question = await _question(case, out)
    await db_session.commit()
    shown = str(cards.ask_elements(question, question.ask))
    assert "**合并前请先看**：3 个 PR，按这个顺序" in shown
    assert all(f"**{name}**" in shown for name in ("1. web#7", "2. web#8", "3. r"))
    assert "都合并、构建好后依次上线到 `sand`（正式环境）" in shown

    # 最后合并的那个还在构建：前一个的已经过了也不发。
    web.pushes[0].update(status="in_progress", conclusion=None)
    await _click(db_session, question, case.bob, "ship_ok")
    doing = "平台正在以bob的身份合并 3 个 PR，合并后接着发布到 sand"
    assert question.waiting_on["human_text"] == doing
    await case.tick()
    assert _writes(case.github, "/merge") == ["o/web", "o/web", "o/r"]
    assert _writes(case.github, "/dispatches") == []
    assert question.waiting_on["human_text"] == "web：已合并，等主干构建跑完就发布"

    web.pushes[0].update(status="completed", conclusion="success")
    await case.tick(20)
    web.finish(42)
    await case.tick(20)
    case.github.finish(42)
    await case.tick(20)
    assert _writes(case.github, "/dispatches") == ["o/web", "o/r"]
    assert question.status == "done"
    assert question.summary.endswith("3 个 PR 都已合并，web、r 已发布到 sand")
    assert await _told(case, "deploy") == [
        f"web：sand 环境发布成功（版本 {web.tag}）",
        f"r：sand 环境发布成功（版本 {TAG}）",
    ]
    history = case.row.delivery["history"]
    assert [h["url"] for h in history if h["stage"] == "merged"] == [WEB, WEB_8, PR]
    assert _merged_at(case.row) == (WEB_8, SHA_8) and _stages(case.row)[-1] == "released"
    assert (
        "web、r：线上版本已核对，包含这次合并：版本不用再派人核对，派人在正式环境看一次效果，正常就交付"
        in await case.note()
    )


async def test_one_repo_is_asked_about_and_released_as_one(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """卡上只有一个仓库的几个修复：放行人、发布都按一个仓库算。"""
    case, web = await _fixes(db_session, monkeypatch, [SAND])
    out = await _tool(case, FIXES)
    assert "按仓库 o/web 的放行登记问了bob" in out["asked"]
    question = await _question(case, out)
    assert question.ask["gate"]["repo"] == "o/web"
    assert question.ask["options"][0]["label"] == "同意，合并并上线（正式环境）"
    shown = str(cards.ask_elements(question, question.ask))
    assert "都合并、构建好后一起上线到 `sand`（正式环境）" in shown
    steps = ship.plan_steps(question.ask, "ship_ok")
    assert [(step["do"], step.get("name")) for step in steps] == [
        ("ready", None),
        ("merge", "web#7"),
        ("merge", "web#8"),
        ("build", "web"),
        ("release", "web"),
    ]
    await db_session.commit()
    await _click(db_session, question, case.bob, "ship_ok")
    await case.tick()
    web.finish(42)
    await case.tick(20)
    assert question.summary.endswith("2 个 PR 都已合并，web 已发布到 sand")
    # o/r 的 PR 不在这张卡上，还没上线：不算整件事上线了。
    assert "web：这次合并已经上线，还有 o/r 没有：接着推进" in await case.note()
    assert "released" not in _stages(case.row)


async def test_only_the_last_environment_counts_as_live(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """登记了两个环境：发完第一个，第二个的发布卡一个仓库一项，发的是合完两个修复的版本。"""
    case, web = await _fixes(db_session, monkeypatch, [SAND, PROD])
    question = await case.approve(FIXES, "ship_ok")
    await case.tick()
    web.finish(42)
    await case.tick(20)
    assert question.status == "done" and _writes(case.github, "/dispatches") == ["o/web"]
    question = await case.ask({**SHIP_WEB, "release_env": "prod"})
    assert question.ask["release"]["tag"] == f"{SHA_8[:12]}-11"
    assert question.ask["release"]["merge_sha"] == SHA_8


# ---- 有一个没合成 ----------------------------------------------------------------------------


async def test_the_one_that_conflicts_is_taken_off_and_the_rest_goes_on(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """一个修复和主干有冲突：都先不合并。把它拿掉、其余的照原样问，沿用同意；修好了再单独问，
    也沿用同一次同意。"""
    case, web = await _fixes(db_session, monkeypatch, [SAND], mergeable_state="dirty")
    first = await case.approve(THREE, "ship_ok")
    await case.tick()
    assert first.status == "done" and case.github.writes == []
    assert "web#8：PR 和主干有冲突" in first.summary
    note = await case.note()
    assert "先把没合成的拿掉、其余的照原样问，同样沿用这次的同意，它处理好了再单独问" in note

    out = await _tool(case, {**MERGE_CARD, "pr_url": WEB, "more": [R_ITEM]})
    assert out["skipped"] == "approved", out
    assert f"在 {first.code} 上同意过，web 之后没有新提交，r 之后没有新提交" in out["next"]
    rest = await _question(case, out)
    await db_session.commit()
    await case.tick()
    web.finish(42)
    await case.tick(20)
    case.github.finish(42)
    await case.tick(20)
    assert rest.status == "done" and _writes(case.github, "/merge") == ["o/web", "o/r"]
    # #8 还开着：发出去的两个不算整件事上线了。
    assert f"还有 {WEB_8} 没有：接着推进" in await case.note()
    assert "released" not in _stages(case.row)

    # 它同步主干解决了冲突：单独问，沿用同意，合并、再发一次。
    web.more[8].update(mergeable_state="clean", head={"sha": NEXT})
    web.older.add(SHA_7)
    await _fake_github(
        monkeypatch,
        {f"o/web/compare/{HEAD}...{NEXT}": _compare([{"filename": "tests/test_x.py"}])},
    )
    out = await _tool(case, {**MERGE_CARD, "pr_url": WEB_8, "report_commit": NEXT})
    assert out["skipped"] == "approved", out
    await db_session.commit()
    await case.tick()
    web.finish(43)
    await case.tick(20)
    assert _writes(case.github, "/merge") == ["o/web", "o/r", "o/web"]
    assert _writes(case.github, "/dispatches") == ["o/web", "o/r", "o/web"]
    assert _merged_at(case.row) == (WEB_8, SHA_8) and _stages(case.row)[-1] == "released"


async def test_conflict_with_the_one_merged_just_before(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """两个修复互相冲突，合了第一个，第二个才合不了：停下来，不发布；第一个只差发布，沿用同意。"""
    case, web = await _fixes(db_session, monkeypatch, [SAND])
    merge = web._merge

    def then_conflicts(pr: dict[str, Any] | None = None) -> tuple[int, Any]:
        web.more[8]["mergeable_state"] = "dirty"
        return merge(pr)

    monkeypatch.setattr(web, "_merge", then_conflicts)
    first = await case.approve(THREE, "ship_ok")
    await case.tick()
    assert first.status == "done" and _writes(case.github, "/merge") == ["o/web"]
    assert first.summary.startswith(
        "同意，合并并上线（正式环境）；web#7 已合并，web#8：PR 和主干有冲突，没有合并"
    )
    assert _writes(case.github, "/dispatches") == [] and _merged_at(case.row) == (WEB, SHA_7)

    out = await _tool(case, {**MERGE_CARD, "pr_url": WEB, "more": [R_ITEM]})
    assert out["skipped"] == "approved", out
    assert "web 要发的版本没变，r 之后没有新提交" in out["next"]
    await db_session.commit()
    await case.tick()
    assert _writes(case.github, "/merge") == ["o/web", "o/r"]
    assert _writes(case.github, "/dispatches") == ["o/web"]


# ---- 有的不是这张卡合的 ----------------------------------------------------------------------


@pytest.mark.parametrize("then", ["clean", "conflict", "unknown"])
async def test_the_gateway_waits_for_github_to_look_at_the_next_one(
    db_session, monkeypatch: pytest.MonkeyPatch, then: str
):
    """他没有自己的令牌，经部署方配的系统合并：前一个合并以后 GitHub 要重新算后一个有没有冲突，
    算完再让它去合；一直算不出来的交给它的工具自己核对。"""
    done = mcp_client.ToolResult(True, "merged")
    options = {"token": None, "reply": done, "kind": "internal"}
    case, web = await _fixes(db_session, monkeypatch, [], options)
    second = web.more[8]

    async def call(url, token, name, arguments, *, http=None, headers=None):
        case.gateway.calls.append(arguments["number"])
        if arguments["number"] == 7:
            web._merge()
            second["mergeable"] = None
            return done
        if second["mergeable"] is None:
            return mcp_client.ToolResult(False, "GitHub 还没算出能不能合并")
        web._merge(second)
        return done

    monkeypatch.setattr(mcp_client, "call_tool", call)
    _reader(case, monkeypatch)
    # 合并之前也等它算完，等了多久和后面的分开算。
    second["mergeable"] = None
    question = await case.approve(FIXES, "merge_ok")
    await case.tick()
    assert case.gateway.calls == []
    second["mergeable"] = True
    await case.tick(5)
    assert case.gateway.calls == [7] and question.status == "waiting"
    if then == "unknown":
        await case.tick(ship_steps.UNKNOWN_WAIT.total_seconds() - 1)
        assert case.gateway.calls == [7]
        await case.tick(5)
        assert case.gateway.calls == [7, 8] and question.status == "done"
        assert "web#7 已合并，web#8：合并没成功：GitHub 还没算出" in question.summary
        return
    second["mergeable"] = then == "clean"
    await case.tick(5)
    assert question.status == "done" and second["merged"] is (then == "clean")
    if then == "clean":
        assert case.gateway.calls == [7, 8]
        assert question.summary.endswith("2 个 PR 都已合并")
    else:
        assert case.gateway.calls == [7]
        assert "web#7 已合并，web#8：PR 和主干有冲突" in question.summary


async def test_one_merged_by_hand_earlier_does_not_hide_the_later_one(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """排在后面的早就被人手工合并了：等构建、核对线上版本，照样按这次刚合并的那个来。"""
    case, web = await _fixes(db_session, monkeypatch, [SAND])
    web._merge(web.more[8])
    web.more[8]["merged_at"] = "2026-12-01T00:00:00Z"
    web.pushes.reverse()
    question = await case.ask(FIXES)
    assert "已经合并，只差发布" in str(cards.merge_elements(question.ask["merge"]))
    assert _merged_at(case.row) == (WEB_8, SHA_8)
    await _click(db_session, question, case.bob, "ship_ok")
    await case.tick()
    assert _writes(case.github, "/merge") == ["o/web"]
    assert _merged_at(case.row) == (WEB, SHA_7)
    assert question.waiting_on["merged"]["o/web"]["sha"] == SHA_7
    web.finish(42)
    await case.tick(20)
    assert case.row.delivery["deployments"][-1]["merge_sha"] == SHA_7


def test_the_last_merge_of_a_repo_is_the_one_kept():
    """同一个仓库记最后合并的那个；同一个 PR 再记一次、没写时间的旧记录，照样更新。"""
    early, late = "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"
    merges = delivery.add_merge({}, WEB_8, SHA_8, late)
    assert delivery.add_merge(merges, WEB, SHA_7, early) == merges
    assert delivery.add_merge(merges, PR, MERGED, early)["o/web"]["sha"] == SHA_8
    assert delivery.add_merge(merges, WEB_8, NEXT, early)["o/web"]["sha"] == NEXT
    assert delivery.add_merge(merges, WEB, SHA_7)["o/web"]["sha"] == SHA_7
    old = {"o/web": {"sha": SHA_8, "pr_url": WEB_8}}
    assert delivery.add_merge(old, WEB, SHA_7, early)["o/web"]["sha"] == SHA_7


async def test_another_fix_merged_while_releasing_is_still_to_go(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发布途中同一个仓库又合并了一个修复：发出去的不包含它，写明还差哪个 PR。"""
    case, web = await _fixes(db_session, monkeypatch, [SAND])
    question = await case.approve({**MERGE_CARD, "more": [ITEM_7]}, "ship_ok")
    await case.tick()
    case.github.finish(42)
    await case.tick(20)
    web._merge(web.more[8])
    web.older.add(SHA_7)
    delivery.set_merge(case.row, WEB_8, SHA_8)
    await db_session.commit()
    web.finish(42, sha=SHA_7, tag="v7")
    await case.tick(20)
    assert question.status == "done"
    assert f"这次合并已经上线，还有 {WEB_8} 没有：接着推进" in await case.note()
    assert "released" not in _stages(case.row)


async def test_merge_only_asks_for_one_release_per_repo_later(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, _ = await _fixes(db_session, monkeypatch, [SAND])
    question = await case.approve(THREE, "merge_ok")
    await case.tick()
    assert question.status == "done" and question.summary.endswith("3 个 PR 都已合并")
    card = (
        f"发布卡（release_env=sand、release_repo={WEB_REPO}、"
        "more 里的 release_repo 是 https://github.com/o/r）"
    )
    assert f"他选了先不发布：要发布时用{card}问" in await case.note()


async def test_version_online_is_not_everything_while_a_fix_is_still_open(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """要发的环境已经包含合并了的那个：同一个仓库还有修复开着，就不记已上线；关掉了才记。"""
    case, web = await _fixes(db_session, monkeypatch, [SAND])
    for github in (case.github, web):
        github._merge()
    delivery.set_merge(case.row, PR, MERGED)
    delivery.set_merge(case.row, WEB, SHA_7)
    for github in (case.github, web):
        await _record_release(case, github)
    args = {**SHIP_BOTH, "release_env": "sand"}
    out = await _tool(case, args)
    assert out["skipped"] == "deployed" and "released" not in _stages(case.row)
    assert f"还有 {WEB_8} 没有上线，接着推进" in out["next"]
    web.more[8]["state"] = "closed"
    out = await _tool(case, args)
    assert out["skipped"] == "released" and _stages(case.row)[-1] == "released"


# ---- 卡片 ------------------------------------------------------------------------------------


async def test_what_else_goes_live_is_listed_once_per_repo(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """一起上线的别人的改动，同一个仓库只列一次；卡上问的几个修复自己不算别人的。"""
    case, web = await _fixes(db_session, monkeypatch, [SAND])
    _platform_reads(monkeypatch, case)
    old = "f" * 40
    web.start("promote.yml")
    web.finish(42, sha=old, tag="v1")
    web._merge(web.more[8])
    web.more[8]["merged_at"] = "2026-12-01T00:00:00Z"
    web.compared[f"{old}...main"] = {
        "total_commits": 2,
        "commits": [
            _commit("5" * 40, old, "Merge pull request #5 from o/price\n\n改价格"),
            _commit(SHA_8, "5" * 40, "修按钮 (#8)"),
        ],
    }
    out = await _tool(case, FIXES)
    assert out["release_plan"] == "web：卡上已列出除这次的改动外一起上线的 1 个 PR"
    question = await _question(case, out)
    first, second = merge_review.each(question.ask["merge"])
    assert [pr["number"] for pr in first["release"]["plan"]["prs"]] == [5]
    assert "plan" not in second["release"]
    shown = str(cards.ask_elements(question, question.ask))
    assert shown.count("还会一起上线 1 个 PR") == 1


async def test_same_pr_twice_and_same_repo_twice_are_refused(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """合并卡按 PR 查重，发布卡按仓库查重。"""
    case, _ = await _fixes(db_session, monkeypatch, [SAND])
    out = await _tool(case, {**FIXES, "more": [ITEM_8, ITEM_7]})
    assert "同一个 PR 在一张卡上只能放一次" in out["message"]
    out = await _tool(case, {**SHIP_WEB, "more": [{"release_repo": WEB_REPO}]})
    assert "同一个仓库在一张发布卡上只能放一次" in out["message"]
