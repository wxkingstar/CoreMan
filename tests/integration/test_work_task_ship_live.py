"""同一个仓库的修复陆续合并、有人自己在 GitHub 上合并或发布：每个环境里现在有哪几个，以真的发上去的
为准。少算了会反复问人，多算了会把没上线的当成上线。"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import GithubWebhookEvent, RepoGate, WorkTask
from coreman.core.systems_catalog import mcp_client
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    cards,
    delivery,
    github_hooks,
    live_check,
    merge_review,
    pr_watch,
)
from tests.fakes.github import HEAD, MERGED, GitHub
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_patrol import _use
from tests.integration.test_work_task_ship import MERGE_CARD, _click
from tests.integration.test_work_task_ship_fixes import (
    FIXES,
    SHA_7,
    SHA_8,
    SHIP_WEB,
    WEB_8,
    _fixes,
    _merged_at,
)
from tests.integration.test_work_task_ship_github import PROD, SAND, Case, _reader, _stages
from tests.integration.test_work_task_ship_repos import (
    SHIP_BOTH,
    WEB,
    _accepted,
    _question,
    _record_release,
    _tool,
    _writes,
)

ONLY_7, ONLY_8 = {**MERGE_CARD, "pr_url": WEB}, {**MERGE_CARD, "pr_url": WEB_8}
SHIP_PROD = {**SHIP_WEB, "release_env": "prod"}
# 两次合并各自构建出来的版本。
V7, V8 = f"{SHA_7[:12]}-11", f"{SHA_8[:12]}-11"


async def _web(
    db_session,
    monkeypatch: pytest.MonkeyPatch,
    releases: list[dict[str, Any]],
    options: dict[str, Any] | None = None,
) -> tuple[Case, GitHub]:
    """只看 o/web 先后合并的 #7、#8（#7 的版本不包含 #8）：o/r 的早就合并、上线了。"""
    case, web = await _fixes(db_session, monkeypatch, releases, options)
    case.github._merge()
    delivery.set_merge(case.row, PR, MERGED)
    for step in releases:
        await _record_release(case, case.github, step["env"])
    web.older.update({SHA_7, SHA_7[:12]})
    await db_session.commit()
    return case, web


async def _ships(case: Case, args: dict[str, Any], option: str, run: int, **version: str) -> Any:
    """他点了同意，合并、发布一路做完；`version`：发出去的不是主干最新的版本时写明是哪个。"""
    question = await case.approve(args, option)
    await case.tick()
    case.github.others["o/web"].finish(run, **version)
    await case.tick(20)
    assert question.status == "done", question.waiting_on
    return question


def _deployed(case: Case, env: str) -> list[str]:
    """平台记的 o/web 发到这个环境的各次，包含的是哪次合并。"""
    entries = case.row.delivery["deployments"]
    return [e["merge_sha"] for e in entries if (e["repo"], e["env"]) == ("o/web", env)]


def _sees_github(monkeypatch: pytest.MonkeyPatch, web: GitHub) -> None:
    """平台看得到 GitHub 上最近一次发布的是哪个版本。"""

    async def latest(repo: str, env: str, sha: str) -> tuple[str, str] | None:
        found = next((d["sha"] for d in web.deployments if d["environment"] == env), None)
        if repo != "o/web" or found is None or (found != sha and found in web.older):
            return None
        return "https://github.com/o/web/actions/runs/9", found[:12]

    monkeypatch.setattr(live_check, "_latest", latest)


# ---- 发布途中又合并了一个 --------------------------------------------------------------------


@pytest.mark.parametrize("releases", [[SAND], [SAND, PROD]])
@pytest.mark.parametrize("both", [False, True])
async def test_a_release_counts_for_what_it_really_contains(
    db_session, monkeypatch: pytest.MonkeyPatch, releases: list[dict[str, Any]], both: bool
):
    """#7 在发布，平台又合并了 #8：没赶上的还差它，一起发上去了的（流程取的是主干最新的）都算。"""
    case, web = await _web(db_session, monkeypatch, releases)
    await case.approve(ONLY_7, "merge_ok")
    await case.tick()
    await case.approve(SHIP_WEB, "release_ok")
    await case.tick(10)
    assert _writes(case.github, "/dispatches") == ["o/web"]
    await case.approve(ONLY_8, "merge_ok")
    await case.tick(1)
    assert _merged_at(case.row) == (WEB_8, SHA_8)
    version = {} if both else {"sha": SHA_7, "tag": V7}
    web.finish(42, **version)
    await case.tick(20)
    assert _deployed(case, "sand") == [SHA_8 if both else SHA_7]
    if len(releases) == 1:
        assert ("released" in _stages(case.row)) is both
        assert (f"这次合并已经上线，还有 {WEB_8} 没有" in await case.note()) is not both
        return
    # 后面的环境发的是在这里验过的那个版本。
    card = (await case.ask(SHIP_PROD)).ask["release"]
    assert (card["merge_sha"], card["tag"]) == ((SHA_8, V8) if both else (SHA_7, V7))


async def test_a_later_merge_is_not_counted_in_a_release_already_running(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """正式环境在发 #7，这时 #8 合并、发到了 sand：正式环境的那次不包含 #8，还能接着问。"""
    case, web = await _web(db_session, monkeypatch, [SAND, PROD])
    await _ships(case, ONLY_7, "ship_ok", 42, sha=SHA_7, tag=V7)
    prod = await case.approve(SHIP_PROD, "release_ok")
    await case.tick()
    fix = await case.approve(ONLY_8, "ship_ok")
    await case.tick(1)
    web.finish(43, sha=SHA_7, tag=V7)
    await case.tick(20)
    assert prod.status == "done" and _deployed(case, "prod") == [SHA_7]
    if fix.status != "done":
        web.finish(44)
        await case.tick(20)
    assert fix.status == "done" and _deployed(case, "sand") == [SHA_7, SHA_8]
    card = (await case.ask(SHIP_PROD)).ask["release"]
    assert (card["merge_sha"], card["tag"]) == (SHA_8, V8)


# ---- 有人在 GitHub 上手工合并、关掉又打开 ------------------------------------------------------


@pytest.mark.parametrize("seen", ["", "webhook", "poll"])
async def test_a_hand_merge_that_missed_the_release_is_still_to_go(
    db_session, monkeypatch: pytest.MonkeyPatch, seen: str
):
    """#7 发布途中，有人在 GitHub 上合并了 #8：平台当场知道、发布完才看到，都写明还差它，不算都
    上线了。"""
    case, web = await _web(db_session, monkeypatch, [SAND])
    question = await case.approve(ONLY_7, "ship_ok")
    await case.tick()
    if seen:
        # 员工给 #8 又推了一次、记了一笔：平台接着跟它。
        noted = {"stage": "pr_open", "url": WEB_8}
        assert (await _use(db_session, case.row, case.lead, case.turn, "record_stage", noted))["ok"]
    web._merge(web.more[8])
    at = web.more[8]["merged_at"] = utcnow().isoformat()
    if seen == "webhook":
        pull = {"number": 8, "html_url": WEB_8, "state": "closed", "merged_at": at}
        payload = {
            "action": "closed",
            "repository": {"full_name": "o/web"},
            "pull_request": {**pull, "merged": True, "merge_commit_sha": SHA_8},
        }
        trimmed = github_hooks.trim("pull_request", payload)
        db_session.add(GithubWebhookEvent(delivery_id="by-hand", **trimmed))
        await db_session.flush()
        await github_hooks.tick(db_session, case.at, github_hooks.Config())
    elif seen == "poll":
        async with web.client as http:
            await pr_watch.tick(db_session, case.at, "tok-bob", http)
    await db_session.commit()
    assert (_merged_at(case.row) == (WEB_8, SHA_8)) == bool(seen)
    web.finish(42, sha=SHA_7, tag=V7)
    await case.tick(20)
    assert question.status == "done" and "released" not in _stages(case.row)
    assert f"这次合并已经上线，还有 {WEB_8} 没有：接着推进" in await case.note()
    assert _merged_at(case.row) == (WEB_8, SHA_8)
    merged = [h["url"] for h in case.row.delivery["history"] if h["stage"] == "merged"]
    assert [url for url in merged if url != PR] == [WEB, WEB_8]


async def test_a_hand_merge_after_the_release_is_asked_about(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """#7 上线以后有人手工合并了 #8：再问发布，不能答「已经包含、不用再发」。"""
    case, web = await _web(db_session, monkeypatch, [SAND])
    await _ships(case, ONLY_7, "ship_ok", 42, sha=SHA_7, tag=V7)
    web._merge(web.more[8])
    question = await _question(case, await _tool(case, SHIP_WEB))
    assert question.ask["release"]["merge_sha"] == SHA_8
    assert "released" not in _stages(case.row)


async def test_a_pr_closed_and_opened_again_is_still_to_go(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """#8 关掉了，平台记着不用等它；之后有人在 GitHub 上又打开，没人告诉平台：发布完再看它一眼。"""
    case, web = await _web(db_session, monkeypatch, [SAND])
    delivery.set_closed(case.row, WEB_8, True)
    await db_session.commit()
    await _ships(case, ONLY_7, "ship_ok", 42)
    assert "released" not in _stages(case.row)
    assert f"还有 {WEB_8} 没有：接着推进" in await case.note()
    web.more[8]["state"] = "closed"
    out = await _tool(case, SHIP_WEB)
    assert out["skipped"] == "released" and _stages(case.row)[-1] == "released", out


async def test_a_hand_merge_into_another_branch_is_not_on_the_main_one(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """有人把 #8 合进了开发分支：发布发的是主干，不能记成主干上最后合并的是它。"""
    case, web = await _web(db_session, monkeypatch, [SAND])
    web.more[8]["base"] = {"ref": "dev", "repo": {"default_branch": "main"}}
    web._merge(web.more[8])
    await _ships(case, ONLY_7, "ship_ok", 42)
    assert _merged_at(case.row) == (WEB, SHA_7) and _deployed(case, "sand") == [SHA_7]


async def test_a_repo_whose_pr_was_given_up_is_not_waited_for(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """o/api 的 PR 没合并就关掉了：别的都上线了就是都上线了，不等这个仓库。"""
    case, _ = await _web(db_session, monkeypatch, [SAND])
    api = "https://github.com/o/api/pull/7"
    case.github.add("o/api", "9" * 40).pr["state"] = "closed"
    opened = {"stage": "pr_open", "url": api}
    assert (await _use(db_session, case.row, case.lead, case.turn, "record_stage", opened))["ok"]
    delivery.set_closed(case.row, api, True)
    await db_session.commit()
    await _ships(case, FIXES, "ship_ok", 42)
    assert _stages(case.row)[-1] == "released"


@pytest.mark.parametrize("asked_before", [False, True])
async def test_when_it_was_merged_is_kept(
    db_session, monkeypatch: pytest.MonkeyPatch, asked_before: bool
):
    """核对过线上已经包含 #7，不把它的合并时间改成现在：之后补记手工合并的 #8，仍算它在后。"""
    case, web = await _web(db_session, monkeypatch, [SAND])
    await _ships(case, ONLY_7, "ship_ok", 42, sha=SHA_7, tag=V7)
    web._merge(web.more[8])
    web.more[8]["merged_at"] = utcnow().isoformat()
    if asked_before:
        card = {"repo_url": SHIP_WEB["release_repo"], "env": "sand", "merge_sha": SHA_7}
        hit = await live_check.online(case.row, card)
        assert hit is not None
        await live_check.note_online(db_session, case.row, [(card, hit)], [])
    out = await _tool(case, ONLY_8)
    assert out["skipped"] == "merged" and _merged_at(case.row) == (WEB_8, SHA_8)
    assert (await _tool(case, SHIP_WEB)).get("code")


# ---- 有人自己在 GitHub 上发布 ----------------------------------------------------------------


async def test_a_release_made_by_hand_goes_on_to_the_next_environment(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """sand 上的新版本是有人自己发的，平台没收到通知：直接问正式环境，发的也是它，不是上次的。"""
    case, web = await _web(db_session, monkeypatch, [SAND, PROD])
    _sees_github(monkeypatch, web)
    await _ships(case, ONLY_7, "ship_ok", 42, sha=SHA_7, tag=V7)
    await _ships(case, SHIP_PROD, "release_ok", 43, sha=SHA_7, tag=V7)
    await case.approve(ONLY_8, "merge_ok")
    await case.tick()
    # 还没发到 sand：正式环境没有新的可发。
    out = await _tool(case, SHIP_PROD)
    assert out["skipped"] == "deployed" and f"还有 {WEB_8} 没有上线" in out["next"], out
    web.start("promote.yml", actor="someone")
    web.finish(44)
    card = (await case.ask(SHIP_PROD)).ask["release"]
    assert card["merge_sha"] == SHA_8 and _deployed(case, "sand") == [SHA_7, SHA_8]
    # 记过的不重复记。
    await _tool(case, SHIP_PROD)
    assert _deployed(case, "sand") == [SHA_7, SHA_8]


async def test_the_wrong_version_in_a_later_environment_is_not_sent_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """sand 是有人自己发的，看不出版本号；正式环境发出去的却是更早的版本：发的本来就是前一个环境的
    版本，再发几次也一样，直接写明原因交回。"""
    case, web = await _web(db_session, monkeypatch, [SAND, PROD])
    _sees_github(monkeypatch, web)
    await case.approve(ONLY_7, "merge_ok")
    await case.tick()
    web.start("promote.yml", actor="someone")
    web.finish(42, sha=SHA_7)
    question = await case.ask(SHIP_PROD)
    assert "tag" not in question.ask["release"]
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick()
    old = "1" * 40
    web.older.add(old)
    web.finish(43, sha=old, tag=f"{old[:12]}-3")
    await case.tick(20)
    assert question.status == "done" and "不包含这次合并" in question.summary
    assert "released" not in _stages(case.row)
    assert len(case.github.sent("prod.yml/dispatches")) == 1


async def test_releases_made_by_hand_add_up_across_repos(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """两个仓库都是有人自己发的，分开各问了一次：第二次问到时就算都上线了，不会互相说对方没上线。"""
    case, web = await _fixes(db_session, monkeypatch, [SAND])
    repos = {"o/r": case.github, "o/web": web}
    for github in repos.values():
        github._merge()
    web._merge(web.more[8])

    async def latest(repo: str, env: str, sha: str) -> tuple[str, str] | None:
        return f"https://github.com/{repo}/actions/runs/9", repos[repo].tip[:12]

    monkeypatch.setattr(live_check, "_latest", latest)
    out = await _tool(case, SHIP_WEB)
    assert out["skipped"] == "deployed" and "还有 o/r 没有上线" in out["next"], out
    out = await _tool(case, {"release_repo": SHIP_BOTH["release_repo"], "release_env": "sand"})
    assert out["skipped"] == "released" and _stages(case.row)[-1] == "released", out


async def test_a_rollback_can_be_followed_by_the_newer_version(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """正式环境被人退回了旧版本：这次的改动不算在线上了，再发要他重新看过，不沿用上次的同意。"""
    case, web = await _web(db_session, monkeypatch, [SAND, PROD])
    await _ships(case, FIXES, "ship_ok", 42)
    await _ships(case, SHIP_PROD, "release_ok", 43)
    assert _stages(case.row)[-1] == "released"
    back = {"env": "prod", "conclusion": "success", "repo": "o/web", "sha": SHA_7, "merge_sha": ""}
    entry = {**back, "at": utcnow().isoformat()}
    delivery.add_deployment(db_session, case.row, entry, text="退回旧版本")
    await db_session.commit()
    assert delivery.deployed(case.row, "o/web", "prod", SHA_8) is None
    assert (await case.ask(SHIP_PROD)).ask["release"]["tag"] == V8


# ---- 发到后面的环境 --------------------------------------------------------------------------


async def test_the_next_environment_gets_what_was_tried_before_it(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """#7 在 sand 验过，问正式环境之前又合并了 #8：卡上钉的是验过的那个版本，点之前 #8 发到了 sand
    也不跟着变；发完写明还差 #8，不会反复发同一个版本。"""
    case, web = await _web(db_session, monkeypatch, [SAND, PROD])
    await _ships(case, ONLY_7, "ship_ok", 42, sha=SHA_7, tag=V7)
    await case.approve(ONLY_8, "merge_ok")
    await case.tick()
    prod = await case.ask(SHIP_PROD)
    assert (prod.ask["release"]["merge_sha"], prod.ask["release"]["tag"]) == (SHA_7, V7)
    await _ships(case, SHIP_WEB, "release_ok", 43)
    await _click(db_session, prod, case.bob, "release_ok")
    await case.tick()
    assert case.github.sent("prod.yml/dispatches")[0]["inputs"]["tag"] == V7
    web.finish(44, sha=SHA_7, tag=V7)
    await case.tick(20)
    assert prod.status == "done" and "released" not in _stages(case.row)
    assert f"这次合并已经上线，还有 {WEB_8} 没有" in await case.note()
    assert (await case.ask(SHIP_PROD)).ask["release"]["tag"] == V8


async def test_asking_again_does_not_send_the_same_version_twice(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """正式环境已经是验过的那个版本，#8 还没发到 sand：再问只说接着做什么，不沿用同意再发一遍。"""
    case, web = await _web(db_session, monkeypatch, [SAND, PROD])
    await _ships(case, ONLY_7, "ship_ok", 42, sha=SHA_7, tag=V7)
    await case.approve(ONLY_8, "merge_ok")
    await case.tick()
    await _ships(case, SHIP_PROD, "release_ok", 43, sha=SHA_7, tag=V7)
    for _ in range(2):
        out = await _tool(case, SHIP_PROD)
        assert out["skipped"] == "deployed" and f"还有 {WEB_8} 没有上线" in out["next"], out
    assert len(case.github.sent("prod.yml/dispatches")) == 1


async def test_an_older_release_card_does_not_roll_back(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """问正式环境的旧卡他一直没点，新的先发上去了：再点旧的只说已经包含，不会退回旧版本。"""
    case, web = await _web(db_session, monkeypatch, [SAND, PROD])
    await _ships(case, ONLY_7, "ship_ok", 42, sha=SHA_7, tag=V7)
    old = await case.ask(SHIP_PROD)
    await _ships(case, ONLY_8, "ship_ok", 43)
    await _ships(case, SHIP_PROD, "release_ok", 44)
    assert _stages(case.row)[-1] == "released"
    await _click(db_session, old, case.bob, "release_ok")
    await case.tick()
    assert old.status == "done" and "没有重复发布" in old.summary
    assert len(case.github.sent("prod.yml/dispatches")) == 1
    # 没有真的发：记着的还是新的那次，不多记一条。
    assert _deployed(case, "prod") == [SHA_8]


async def test_a_failed_release_goes_on_over_the_older_version(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """sand 上跑着他同意之前发的旧版本，这次没发成：不算后来有人换过，沿用同意接着发。"""
    case, web = await _web(db_session, monkeypatch, [SAND])
    await _ships(case, ONLY_7, "ship_ok", 42, sha=SHA_7, tag=V7)
    await case.approve(ONLY_8, "ship_ok")
    await case.tick()
    web.fail(43, "Migrate", "lock timeout")
    await case.tick(20)
    assert _merged_at(case.row) == (WEB_8, SHA_8) and "没成功" in await case.note()
    out = await _tool(case, SHIP_WEB)
    assert out["skipped"] == "approved", out


# ---- 合并 ------------------------------------------------------------------------------------


async def test_prs_into_different_branches_are_asked_separately(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """同一个仓库的两个 PR，一个合进主干、一个合进别的分支：放一张卡上发布时不知道该等哪个。"""
    case, web = await _web(db_session, monkeypatch, [SAND])
    web.more[8]["base"] = {"ref": "dev", "repo": {"default_branch": "main"}}
    web.pr["base"] = {"ref": "main", "repo": {"default_branch": "main"}}
    out = await _tool(case, FIXES)
    assert out["error"] and "合进的不是同一个分支，分开问" in out["message"]
    for card in (ONLY_7, ONLY_8):
        assert (await _tool(case, card)).get("code")


async def test_unreadable_pr_is_not_waved_through(db_session, monkeypatch: pytest.MonkeyPatch):
    """GitHub 一时读不到 PR：没验收过的照样不能问合并。"""
    case, web = await _web(db_session, monkeypatch, [SAND])
    await _accepted(case, {"o/r#7": HEAD, "o/web#7": HEAD})
    real = merge_review.read

    async def read(url: str, **kwargs: Any) -> merge_review.PullRequest | None:
        return None if url == WEB_8 else await real(url, **kwargs)

    monkeypatch.setattr(merge_review, "read", read)
    out = await _tool(case, ONLY_8)
    assert out["error"] and "还没有记到这个 PR" in out["message"], out


async def test_passing_an_unreadable_pr_does_not_pass_the_others(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """合并卡问的就是需求负责人，点同意同时算验收；当时读不到提交，也只算卡上那个 PR。"""
    case, web = await _web(db_session, monkeypatch, [SAND])
    data = copy.deepcopy(case.row.delivery)
    data["history"] = [h for h in data["history"] if h["stage"] != "accepted"]
    case.row.delivery = data
    case.row.owners = {"requirement": {"id": str(case.alice.id), "name": "alice"}}
    found = await db_session.get(RepoGate, "o/web")
    found.approvers = [case.alice.id]
    await db_session.commit()
    real = merge_review.read

    async def read(url: str, **kwargs: Any) -> merge_review.PullRequest | None:
        return None if url == WEB else await real(url, **kwargs)

    monkeypatch.setattr(merge_review, "read", read)
    question = await case.ask(ONLY_7)
    await _click(db_session, question, case.alice, "merge_ok")
    accepted = [h for h in case.row.delivery["history"] if h["stage"] == "accepted"]
    assert [h["heads"] for h in accepted] == [{"o/web#7": ""}]
    found.approvers = [case.bob.id]
    await db_session.commit()
    out = await _tool(case, ONLY_8)
    assert out["error"] and "还没有记到这个 PR" in out["message"], out


async def test_merging_only_half_done_goes_on_without_asking_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """他选了「只合并」，合了第一个、第二个刚好冲突：处理好了照原样再问，沿用同意。"""
    case, web = await _web(db_session, monkeypatch, [SAND])
    merge = web._merge

    def then_conflicts(pr: dict[str, Any] | None = None) -> tuple[int, Any]:
        web.more[8]["mergeable_state"] = "dirty"
        return merge(pr)

    monkeypatch.setattr(web, "_merge", then_conflicts)
    first = await case.approve(FIXES, "merge_ok")
    await case.tick()
    assert first.status == "done" and _writes(case.github, "/merge") == ["o/web"]
    monkeypatch.setattr(web, "_merge", merge)
    web.more[8]["mergeable_state"] = "clean"
    out = await _tool(case, FIXES)
    assert out["skipped"] == "approved", out
    await db_session.commit()
    await case.tick()
    assert _writes(case.github, "/merge") == ["o/web", "o/web"]
    # 他选的是先不发布：接着做也不发。
    assert _writes(case.github, "/dispatches") == []


@pytest.mark.parametrize("comes_back", [True, False])
async def test_the_gateway_merges_but_the_pr_cannot_be_read_right_after(
    db_session, monkeypatch: pytest.MonkeyPatch, comes_back: bool
):
    """经部署方配的系统合并后一时读不到 PR：等读到合并提交再往下做，不拿上一次合并去核对线上。
    一直读不到的，按已经合并、不知道是哪个提交往下做，不说成没合并。"""
    done = mcp_client.ToolResult(True, "merged")
    options = {"token": None, "reply": done, "kind": "internal"}
    case, web = await _web(db_session, monkeypatch, [SAND], options)
    real, hidden = merge_review.read, set[str]()

    async def read(url: str, **kwargs: Any) -> merge_review.PullRequest | None:
        return None if url in hidden else await real(url, **kwargs)

    async def call(url, token, name, arguments, *, http=None, headers=None):
        if "number" in arguments:
            web._merge(web.pr if arguments["number"] == 7 else web.more[8])
            if arguments["number"] == 8:
                hidden.add(WEB_8)
            return done
        run = web.start("promote.yml")
        sent = {"run": {"id": run["id"], "url": run["html_url"]}}
        return mcp_client.ToolResult(True, "sent", sent)

    monkeypatch.setattr(merge_review, "read", read)
    monkeypatch.setattr(mcp_client, "call_tool", call)
    _reader(case, monkeypatch)
    question = await case.approve(FIXES, "ship_ok")
    await case.tick()
    assert question.waiting_on["human_text"] == "web#8：合并请求已提交，等 GitHub 合并"
    if comes_back:
        hidden.clear()
    await case.tick(20 if comes_back else 700)
    assert question.waiting_on["merged"]["o/web"]["sha"] == (SHA_8 if comes_back else "")
    # 发布流程取的是主干上一次构建的版本，不包含 #8。
    web.finish(42, sha=SHA_7, tag=V7)
    await case.tick(20)
    assert "released" not in _stages(case.row)


async def test_what_was_being_merged_before_an_upgrade_goes_on(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """升级时正在等构建：以前只记了合并的提交，照样接着发布、核对。"""
    case, web = await _web(db_session, monkeypatch, [SAND])
    web.pushes[0].update(status="in_progress", conclusion=None)
    question = await case.approve(ONLY_8, "ship_ok")
    await case.tick()
    assert question.waiting_on["steps"][0]["do"] == "build"
    question.waiting_on = {**question.waiting_on, "merged": {"o/web": SHA_8}}
    await db_session.commit()
    web.pushes[0].update(status="completed", conclusion="success")
    await case.tick(120)
    web.finish(42)
    await case.tick(20)
    assert question.status == "done" and _deployed(case, "sand") == [SHA_8]


async def test_merges_recorded_before_the_upgrade_have_no_time(db_session):
    """以前记合并没写时间：按记「已合并」那一条的时间排先后，更早手工合并的补记不会盖掉它。"""
    row = WorkTask(delivery={})
    early, late = "2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00"
    noted = {"stage": "merged", "url": WEB_8, "at": late, "by": "平台"}
    row.delivery = {"merges": {"o/web": {"sha": SHA_8, "pr_url": WEB_8}}, "history": [noted]}
    delivery.set_merge(row, WEB, SHA_7, early)
    assert _merged_at(row) == (WEB_8, SHA_8)
    delivery.set_merge(row, WEB, SHA_7, "2026-12-03T00:00:00+00:00")
    assert _merged_at(row) == (WEB, SHA_7)


def test_a_release_of_unknown_version_does_not_count():
    """发布流程跑完了、却没写发的是哪个版本：不当成那里现在跑着的，仍按上一次看得出的算。"""
    known = {"env": "sand", "conclusion": "success", "repo": "o/web", "sha": V7}
    known["merge_sha"] = SHA_7
    row = WorkTask(delivery={"deployments": [known, {**known, "sha": "", "merge_sha": ""}]})
    assert delivery.deployed(row, "o/web", "sand", SHA_7) == known


async def test_the_release_card_says_which_version(db_session, monkeypatch: pytest.MonkeyPatch):
    """卡上写明要发的是哪个版本：他点的时候知道不包含后来合并的。"""
    case, web = await _web(db_session, monkeypatch, [SAND, PROD])
    await _ships(case, ONLY_7, "ship_ok", 42, sha=SHA_7, tag=V7)
    await case.approve(ONLY_8, "merge_ok")
    await case.tick()
    out = await _tool(case, SHIP_PROD)
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == out["code"]))
    assert V7 in str(cards.release_elements(question.ask["release"]))
