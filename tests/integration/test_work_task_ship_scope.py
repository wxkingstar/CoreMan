"""发出去的就是卡上写的：触发发布之前再算一次会带上什么，带表结构改动、主干构建没过的先写明再请人点。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from coreman.core.db.models import RepoGate, WorkTask, WorkTaskEvent
from coreman.core.systems_catalog import mcp_client
from coreman.core.work_tasks import cards, merge_review, ship, ship_scope
from tests.fakes.github import HEAD, MERGED, TAG
from tests.integration.test_work_task_carry import SAND_CARD, _again
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_ship import MERGE_CARD, _click
from tests.integration.test_work_task_ship_github import (
    PROD,
    SAND,
    Case,
    _case,
    _gateway_case,
    _pause,
    _push,
)
from tests.integration.test_work_task_ship_repos import (
    BOTH,
    WEB,
    _commit,
    _platform_reads,
    _question,
    _repos,
    _tool,
    _writes,
)

OLD, SCHEMA = "e" * 40, "db/migrations/0008_price.sql"
PR_5, PR_9 = "https://github.com/o/r/pull/5", "https://github.com/o/r/pull/9"
PROD_CARD = {"release_repo": "https://github.com/o/r", "release_env": "prod"}
MIGRATE = {**SAND, "migrate_inputs": {"migrate": "true"}}
RED = {"conclusion": "failure", "html_url": "https://ci.example.com/1"}


def _online(case: Case, env: str = "sand") -> None:
    """那个环境跑着旧版本，有发布记录。"""
    run = case.github.start("prod.yml" if env == "prod" else "promote.yml")
    case.github.finish(run["id"], sha=OLD, tag="v1")
    case.github.older = {OLD}


def _on_main(case: Case, *numbers: int, head: str = "main") -> None:
    """线上版本之后，主干上先后合并了这几个 PR。"""
    commits, parent = [], OLD
    for number in numbers:
        sha = f"{number:040d}"
        commits.append(
            _commit(sha, parent, f"Merge pull request #{number} from o/x\n\n改 {number}")
        )
        parent = sha
    found = {"total_commits": len(commits), "commits": commits}
    case.github.compared[f"{OLD}...{head}"] = found


async def _other(
    case: Case, number: int = 5, *, accepted: bool = True, card: Any = None, option: str = "ship_ok"
) -> WorkTask:
    """另一件任务合并过 `number`；`card` 是那件任务里放行人点过的合并卡。"""
    url = f"https://github.com/o/r/pull/{number}"
    history = [{"stage": "accepted", "heads": {f"o/r#{number}": HEAD}}] if accepted else []
    history += [{"stage": "merged", "url": url, "at": "2026-12-01T00:00:00+00:00"}]
    root = WorkTask(
        code=f"T-X{number}",
        title="t",
        status="in_progress",
        goal_kind="development",
        delivery={"history": history},
    )
    case.db.add(root)
    await case.db.flush()
    asked = WorkTask(code=f"T-X{number}-Q1", title="问", status="done", parent_id=root.id)
    asked.root_id = root.id
    case.db.add(asked)
    await case.db.flush()
    if card is not None:
        case.db.add(
            WorkTaskEvent(
                work_task_id=asked.id,
                kind="answer",
                actor_type="human",
                actor_id=str(case.bob.id),
                agent_detail={"chosen": option, "merge": {"pr_url": url, **card}},
            )
        )
    await case.db.commit()
    return root


LIVE = {"release": {"repo_url": "https://github.com/o/r", "env": "sand", "last": True}}
EARLY = {"release": {"repo_url": "https://github.com/o/r", "env": "sand", "next_env": "prod"}}


async def _shipping(db_session, monkeypatch: pytest.MonkeyPatch, releases: Any = None) -> Case:
    """点了「合并并上线」：卡上列的是除了自己没有别的。"""
    case = await _case(db_session, monkeypatch, releases or [SAND])
    _platform_reads(monkeypatch, case)
    _online(case)
    _on_main(case)
    case.github.pushes = [_push()]
    return case


# ---- 多出来的 ----


@pytest.mark.parametrize("why", ["nobody", "agreed"])
async def test_extra_changes_that_may_go_live_are_named_in_the_result(
    db_session, monkeypatch: pytest.MonkeyPatch, why: str
):
    """点了同意之后主干上又合并了别的：人自己合的、那件任务里已经同意上线的，照发，结果里写明。"""
    case = await _shipping(db_session, monkeypatch)
    if why == "agreed":
        await _other(case, card=LIVE)
    question = await case.approve(MERGE_CARD, "ship_ok")
    # 自己的 PR 不算多出来的。
    _on_main(case, 5, 7)
    await case.tick()
    case.github.finish(43)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"
    note = await case.note()
    assert "卡上没列、这次还带了：r#5 改 5" in note and "r#7" not in note


@pytest.mark.parametrize(
    ("why", "said"),
    [
        ("merge only", "T-X5 只同意了合并，没同意上线"),
        ("early", "T-X5 只同意了发到 sand，没同意上线"),
        ("nobody asked", "T-X5 还没有放行人同意它上线"),
        ("declined", "T-X5 放行人没同意它上线"),
        ("not accepted", "T-X5 还没验收"),
        ("disputed", "T-X5 里有人说过有问题，还没复验"),
        ("tables", "T-X5 带表结构改动，卡上没写"),
    ],
)
async def test_extra_changes_nobody_agreed_to_stop_the_official_release(
    db_session, monkeypatch: pytest.MonkeyPatch, why: str, said: str
):
    """多出来的里有不能不问就上线的：停下不发，写明是哪个 PR、为什么；新卡列出它，点了才发。"""
    case = await _shipping(db_session, monkeypatch)
    given = {
        "merge only": {"card": LIVE, "option": "merge_ok"},
        "early": {"card": EARLY},
        "nobody asked": {},
        "declined": {"card": LIVE, "option": "other"},
        "not accepted": {"accepted": False, "card": LIVE},
    }
    await _other(case, **given.get(why, {"card": LIVE}))
    if why == "disputed":

        async def wrong(session: Any, root: Any, url: str) -> str:
            return "alice 说不对" if url == PR_5 else ""

        monkeypatch.setattr(ship_scope.delivery, "disputed", wrong)
    if why == "tables":
        case.github.files[5] = ["app/x.py", SCHEMA]
    question = await case.approve(MERGE_CARD, "ship_ok")
    _on_main(case, 5, 7)
    await case.tick()
    assert question.status == "done" and case.github.sent("/dispatches") == []
    assert "没有发布到 sand（正式环境）" in question.summary
    note = await case.note()
    assert f"r#5（{said}）" in note
    assert "新卡会把它们列出来，请他看过重新点" in note and "沿用这次的同意" not in note
    # 他原来的同意不算同意了这几个：员工这一轮也不写他已经同意发布。
    assert not any("发布" in one for one in await ship.cleared(db_session, case.row, case.bob))

    out, question = await _again(case, SAND_CARD)
    assert "skipped" not in out and question is not None
    assert [pr["number"] for pr in question.ask["release"]["plan"]["prs"]] == [7, 5]
    if why == "tables":
        assert "[#5](" + PR_5 + ")" in str(cards.ask_elements(question, question.ask))
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick(10)
    case.github.finish(43)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"
    assert "卡上没列" not in question.summary


async def test_a_typed_no_in_the_other_task_stops_the_official_release(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """那件任务里他点过同意，后来再问时打字说先别上线、那张卡收掉了：不跟着这次一起上线。"""
    case = await _shipping(db_session, monkeypatch)
    root = await _other(case, card=LIVE)
    later = WorkTask(code="T-X5-Q2", title="再问", status="done", parent_id=root.id)
    later.root_id = root.id
    db_session.add(later)
    await db_session.flush()
    for kind, detail in (("asked", LIVE), ("done", {"result": "先别上线"})):
        db_session.add(
            WorkTaskEvent(
                work_task_id=later.id, kind=kind, actor_type="bot", agent_detail={**detail}
            )
        )
    question = await case.approve(MERGE_CARD, "ship_ok")
    _on_main(case, 5, 7)
    await case.tick()
    assert question.status == "done" and case.github.sent("/dispatches") == []
    assert "r#5（T-X5 只同意了合并，没同意上线）" in await case.note()


async def test_earlier_environment_takes_them_along_and_says_so(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发到前面的环境不拦：结果里写明还带了哪些，带表结构改动的也写明。"""
    case = await _shipping(db_session, monkeypatch, [SAND, PROD])
    await _other(case, card=LIVE, option="merge_ok")
    case.github.files[5] = [SCHEMA]
    question = await case.approve(MERGE_CARD, "ship_ok")
    _on_main(case, 5, 7)
    await case.tick()
    case.github.finish(43)
    await case.tick(10)
    assert question.status == "done" and "没有发布" not in question.summary
    assert "这次还带了：r#5 改 5（带表结构改动）" in await case.note()


async def test_scope_that_cannot_be_checked_does_not_stop_the_release(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """没有发布记录、列不全：照发，结果里写明没能核对。"""
    case = await _shipping(db_session, monkeypatch)
    question = await case.approve(MERGE_CARD, "ship_ok")
    case.github.compared[f"{OLD}...main"] = {"total_commits": 400, "commits": []}
    await case.tick()
    case.github.finish(43)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"
    assert "没能核对这次还带了哪些" in await case.note()


async def test_scope_is_checked_again_before_every_retry(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """构建机掉线过一会儿重发：这期间又合并了别的，重发之前再看一次。"""
    case = await _shipping(db_session, monkeypatch)
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(43, "Deploy", "The self-hosted runner lost communication with the server.")
    await _other(case, card=LIVE, option="merge_ok")
    await case.tick(10)
    assert question.status == "waiting"
    _on_main(case, 5, 7)
    await case.tick(70)
    assert question.status == "done" and "T-X5 只同意了合并" in await case.note()
    assert len(case.github.sent("/dispatches")) == 1


async def test_steps_queued_before_the_upgrade_are_checked_too(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """升级之前排上的没记卡上看过什么：自己的照发，多出来的按同样的规则看。"""
    case = await _shipping(db_session, monkeypatch)
    question = await case.approve(MERGE_CARD, "ship_ok")
    waiting = dict(question.waiting_on)
    for step in waiting["steps"]:
        step["card"] = {
            k: v for k, v in step["card"].items() if k not in ("seen", "schema", "migrations")
        }
    question.waiting_on = {**waiting, "said": 1}
    await db_session.commit()
    _on_main(case, 7)
    await case.tick()
    case.github.finish(43)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"
    assert "卡上没列" not in question.summary


async def test_the_new_card_names_them_even_if_the_platform_cannot_read(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """平台没有只读令牌：停下时是用他的令牌看到的，新卡照样列出来，点了就不再停。"""
    case = await _case(db_session, monkeypatch, [SAND])
    _online(case)
    case.github.pushes = [_push(**RED)]
    case.github.files[7] = [SCHEMA]
    await _other(case, card=LIVE, option="merge_ok")
    question = await case.approve(MERGE_CARD, "ship_ok")
    _on_main(case, 5, 7)
    await case.tick()
    built = "主干构建没过：image（https://ci.example.com/1），没有发布到 sand"
    assert built in await case.note()

    out, question = await _again(case, SAND_CARD)
    assert "skipped" not in out and question is not None
    assert "主干构建没过" in str(cards.ask_elements(question, question.ask))
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick(10)
    note = await case.note()
    assert "r#5（T-X5 只同意了合并，没同意上线）" in note
    assert "r#7（带表结构改动，卡上没写）" in note

    # 没过的构建上次已经写明过：新卡接着写，不来回停。
    out, question = await _again(case, SAND_CARD)
    assert "skipped" not in out and question is not None
    shown = str(cards.ask_elements(question, question.ask))
    assert "改 5" in shown and "含表结构改动" in shown and "主干构建没过" in shown

    # 又多了一个，再停一次：下一张卡把前面写过的也列上。
    await _other(case, 3, card=LIVE, option="merge_ok")
    _on_main(case, 3, 5, 7)
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick(10)
    note = await case.note()
    assert "r#3（T-X3 只同意了合并，没同意上线）" in note and "r#5（" not in note.split("r#3（")[1]
    out, question = await _again(case, SAND_CARD)
    assert "skipped" not in out and question is not None
    shown = str(cards.ask_elements(question, question.ask))
    assert "改 3" in shown and "改 5" in shown
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick(10)
    case.github.finish(43)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"
    assert "stopped" not in case.row.delivery or not case.row.delivery["stopped"]


async def test_carried_approval_is_compared_with_what_he_saw_then(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """沿用上次的同意按同一条规则：能跟着上线的照样沿用、写进结果；不能的发新卡。"""
    case = await _shipping(db_session, monkeypatch)
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(43, "Migrate", "lock timeout")
    await case.tick(10)
    _on_main(case, 5, 7)
    out, question = await _again(case, SAND_CARD)
    assert out["skipped"] == "approved" and question is not None, out
    await case.tick(10)
    assert question.status == "waiting"
    case.github.fail(44, "Migrate", "lock timeout")
    await case.tick(10)
    assert "这次还带了：r#5" not in question.summary  # 没发成的不说带了
    await _other(case, card=LIVE, option="merge_ok")
    out, question = await _again(case, SAND_CARD)
    assert "skipped" not in out and question is not None


async def test_carried_release_names_what_was_not_on_his_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _shipping(db_session, monkeypatch)
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(43, "Migrate", "lock timeout")
    await case.tick(10)
    _on_main(case, 5, 7)
    _, question = await _again(case, SAND_CARD)
    assert question is not None
    await case.tick(10)
    case.github.finish(44)
    await case.tick(10)
    assert question.status == "done" and "这次还带了：r#5 改 5" in await case.note()


# ---- 表结构改动 ----


async def test_a_merge_card_with_migrations_only_merges(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """PR 改了表结构：合并卡写明、只能只合并；发布卡写明执行哪几个、影响哪，点了才带上参数。"""
    case = await _shipping(db_session, monkeypatch, [MIGRATE, PROD])
    case.github.files[7] = ["app/x.py", SCHEMA]
    question = await case.ask(MERGE_CARD)
    keys = [(o["key"], o["label"]) for o in question.ask["options"]]
    assert keys == [("merge_ok", "同意，只合并"), ("forward", "该问别人")]
    shown = str(cards.ask_elements(question, question.ask))
    assert f"**含表结构改动**：{SCHEMA.replace('_', '＿')}。这次只合并，发布另外问" in shown
    await _click(db_session, question, case.bob, "merge_ok")
    await case.tick()
    assert case.github.sent("/dispatches") == []
    note = await case.note()
    assert "含表结构改动，这次只合并" in note and "release_env=sand" in note
    assert "他选了先不发布" not in note

    _on_main(case, 7)
    out, question = await _again(case, SAND_CARD)
    assert "skipped" not in out and question is not None
    assert "#7 带表结构改动，他点同意后发布时一起执行" in out["release_plan"]
    shown = str(cards.ask_elements(question, question.ask))
    assert f"**含表结构改动，影响 `sand` 环境**：[#7]({PR}) 改 7" in shown
    assert "点同意后，发布时一起执行" in shown
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick(10)
    assert case.github.sent("/dispatches")[0]["inputs"] == {"migrate": "true"}


async def test_migrations_the_platform_does_not_run_are_said_so(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """没登记执行用的参数：卡上写明要先由人执行，平台照发、不带参数。没有表结构改动的不带参数。"""
    case = await _shipping(db_session, monkeypatch)
    case.github.files[7] = [SCHEMA]
    await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    _on_main(case, 7)
    out, question = await _again(case, SAND_CARD)
    assert question is not None and "先派人在 sand 执行好" in out["release_plan"]
    shown = str(cards.ask_elements(question, question.ask))
    assert "平台发布时不会执行表结构改动，要先由人执行" in shown
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick(10)
    assert case.github.sent("/dispatches")[0]["inputs"] == {}


async def test_no_migrations_no_extra_inputs(db_session, monkeypatch: pytest.MonkeyPatch):
    case = await _shipping(db_session, monkeypatch, [MIGRATE])
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert case.github.sent("/dispatches")[0]["inputs"] == {}


async def test_unreadable_files_do_not_block_but_are_said_so(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发卡时读不到改了哪些文件：不拦，卡上写明。触发上线之前读到了有表结构改动，停下。"""
    case = await _shipping(db_session, monkeypatch)
    case.github.files[7] = None
    question = await case.ask(MERGE_CARD)
    assert question.ask["options"][0]["key"] == "ship_ok"
    assert "没能核对有没有表结构改动" in str(cards.ask_elements(question, question.ask))
    await _click(db_session, question, case.bob, "ship_ok")
    case.github.files[7] = [SCHEMA]
    await case.tick()
    assert "r#7（带表结构改动，卡上没写）" in await case.note()
    assert case.github.sent("/dispatches") == []


async def test_one_repo_with_migrations_holds_the_whole_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """几个 PR 一张卡，有一个带表结构改动：都只合并，发布另外问。"""
    case, _ = await _repos(db_session, monkeypatch, [SAND, PROD])
    _platform_reads(monkeypatch, case)
    case.github.files[7] = [SCHEMA]
    question = await _question(case, await _tool(case, BOTH))
    assert [o["key"] for o in question.ask["options"]] == ["merge_ok", "forward"]
    await _click(db_session, question, case.bob, "merge_ok")
    await case.tick()
    assert question.status == "done" and _writes(case.github, "/dispatches") == []
    assert f"more 里的 release_repo 是 {WEB.rpartition('/pull/')[0]}" in await case.note()


async def test_the_release_service_cannot_run_migrations(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发布服务带不了执行表结构改动用的参数：不经它发，免得当成执行过了。"""
    done = mcp_client.ToolResult(True, "ok")
    case = await _case(db_session, monkeypatch, [MIGRATE], token=None, reply=done, kind="internal")
    _platform_reads(monkeypatch, case)
    case.row.delivery = {
        **case.row.delivery,
        "merges": {"o/r": {"sha": MERGED, "pr_url": PR}},
        "history": [*case.row.delivery["history"], {"stage": "merged", "url": PR}],
    }
    case.github.files[7], case.github.pushes = [SCHEMA], [_push()]
    await db_session.commit()
    question = await case.approve(SAND_CARD, "release_ok")
    await case.tick()
    assert question.status == "done" and "发布服务带不了执行用的参数" in await case.note()
    assert ship.config().release_tool not in {call["name"] for call in case.gateway.calls}


# ---- 主干构建没过 ----


async def test_a_broken_build_stops_the_official_release_until_he_agrees(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _shipping(db_session, monkeypatch)
    case.github.pushes = [_push(**RED)]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert case.github.pr["merged"] and case.github.sent("/dispatches") == []
    assert "主干构建没过：image（https://ci.example.com/1）" in question.summary
    note = await case.note()
    assert "新卡会写明主干构建没过" in note and "沿用这次的同意" not in note

    out, question = await _again(case, SAND_CARD)
    assert "skipped" not in out and question is not None
    shown = str(cards.ask_elements(question, question.ask))
    assert "**主干构建没过：image（https://ci.example.com/1）**。点同意就带着它发" in shown
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick(10)
    case.github.finish(43)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"
    note = await case.note()
    assert "主干构建没过" in note and "不用再派人核对" not in note


async def test_a_build_that_passed_on_a_rerun_carries_the_approval(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """只因为主干构建没过停下的，重跑过了：没有别的变化，沿用他的同意。"""
    case = await _shipping(db_session, monkeypatch)
    case.github.pushes = [_push(**RED)]
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.pushes = [_push()]
    out, question = await _again(case, SAND_CARD)
    assert out["skipped"] == "approved" and question is not None, out


async def test_an_earlier_environment_goes_on_with_a_broken_build(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发到前面的环境接着发，结果和下一张正式的卡都写明；不说「不用再派人核对」。"""
    case = await _shipping(db_session, monkeypatch, [SAND, PROD])
    case.github.pushes = [_push(**RED)]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.finish(43)
    await case.tick(10)
    assert question.status == "done" and "主干构建没过" in str(await case.note())
    assert "派人看清是不是这次的改动弄坏的" in await case.note()

    question = await case.ask(PROD_CARD)
    assert question.ask["release"]["tag"] == TAG
    assert question.ask["release"]["broken"]["sha"] == MERGED
    assert "主干构建没过" in str(cards.ask_elements(question, question.ask))
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick(10)
    case.github.finish(44)
    await case.tick(10)
    assert case.row.delivery["stage"] == "released"
    assert "不用再派人核对" not in await case.note()


async def test_a_build_that_broke_after_the_card_was_sent(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """正式环境发的是前面验过的版本、不再等构建：触发之前照样看一眼。"""
    case = await _shipping(db_session, monkeypatch, [SAND, PROD])
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.finish(43)
    await case.tick(10)
    question = await case.approve(PROD_CARD, "release_ok")
    case.github.pushes = [_push(**RED)]
    await case.tick(10)
    assert "主干构建没过" in question.summary and "没有发布到 prod" in await case.note()
    assert len(case.github.sent("/dispatches")) == 1


def test_gate_registers_what_to_send_when_migrating():
    gate = RepoGate(repo="o/r", releases=[MIGRATE, PROD])
    assert ship.registered(gate)["migrate"] == {"migrate": "true"}
    assert "migrate" not in ship.registered(gate, "prod")


@pytest.mark.parametrize(
    ("path", "ok"),
    [
        ("db/migrations/0008_price.sql", True),
        ("app/migration/V2__price.sql", True),
        ("server/alembic/versions/ab12_price.py", True),
        ("db/migrate/20261201_price.rb", True),
        ("web/prisma/migrations/2026/migration.sql", True),
        ("db/changelog/2026/12.sql", True),
        ("app/migrations/__init__.py", False),
        ("tests/migrations/test_price.py", False),
        ("docs/migrations/readme.md", False),
        ("db/changelog/readme.md", False),
        ("app/price.sql", False),
    ],
)
def test_what_counts_as_a_migration(path: str, ok: bool):
    assert merge_review.is_migration(path) is ok


async def test_files_are_read_page_by_page():
    """改了一百多个文件的 PR，迁移在第二页也看得到。"""

    async def get(path: str) -> Any:
        page = int(path.rpartition("=")[2])
        names = [f"app/{n}.py" for n in range(100)] if page == 1 else [SCHEMA]
        return [{"filename": name, "status": "modified"} for name in names]

    assert await merge_review.migrations(PR_9, get=get) == [SCHEMA]


# ---- 停了一阵再接着发 ----


async def test_scope_is_checked_again_after_a_pause_when_github_was_down(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """核对过、触发时断了网，接着整件事暂停：几天后继续，先重新核对再触发，不带上没同意上线的。"""
    case = await _shipping(db_session, monkeypatch)
    question = await case.approve(MERGE_CARD, "ship_ok")
    started = case.github.start

    def lost(*args: Any, **kwargs: Any) -> dict[str, Any]:
        """连接断了，GitHub 没收到。"""
        raise httpx.ReadTimeout("lost")

    monkeypatch.setattr(case.github, "start", lost)
    await case.tick()
    assert question.waiting_on["memo"]["tried"] and question.waiting_on["memo"]["checked"]
    monkeypatch.setattr(case.github, "start", started)
    await _pause(case, True)
    await case.tick(10)
    await _other(case, card=LIVE, option="merge_ok")
    _on_main(case, 5, 7)
    await _pause(case, False)
    await case.tick(3 * 86400)
    assert question.status == "done" and "T-X5 只同意了合并" in await case.note()
    assert len(case.github.sent("/dispatches")) == 1


async def test_scope_is_checked_again_after_a_pause_before_the_gateway_releases(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """经发布服务发的一样：核对过、还没去调就暂停了，继续后重新核对。"""
    case = await _gateway_case(db_session, monkeypatch)
    _platform_reads(monkeypatch, case)
    _online(case)
    _on_main(case)
    question = await case.approve(SAND_CARD, "release_ok")
    save = ship._save

    async def pausing(session: Any, row: WorkTask, job: Any, *args: Any, **kwargs: Any) -> bool:
        again = await save(session, row, job, *args, **kwargs)
        if job.memo.get("mcp") and not case.gateway.calls:
            case.row.status = "waiting"
            case.row.waiting_on = {"kind": "paused", "human_text": "alice暂停了"}
        return again

    monkeypatch.setattr(ship, "_save", pausing)
    await case.tick()
    assert question.waiting_on["memo"]["checked"] and case.gateway.calls == []
    monkeypatch.setattr(ship, "_save", save)
    await _other(case, card=LIVE, option="merge_ok")
    _on_main(case, 5)
    await _pause(case, False)
    await case.tick(3 * 86400)
    assert case.gateway.calls == [] and "T-X5 只同意了合并" in question.summary
