"""线上出了问题要退回旧版本：写明旧版本去问，放行人有按钮可点；点完真的发上去，这件事不再算上线了。"""

from __future__ import annotations

from dataclasses import replace

import pytest
from sqlalchemy import delete

from coreman.core.db.models import PersonalCredential, RepoGate
from coreman.core.systems_catalog import mcp_client
from coreman.core.work_tasks import cards, delivery, live_check
from tests.fakes.github import GitHub
from tests.integration.test_work_task_ship import CONFIG, PERSONAL, _click
from tests.integration.test_work_task_ship_fixes import SHA_7, SHA_8, SHIP_WEB, WEB_8
from tests.integration.test_work_task_ship_github import (
    PROD,
    SAND,
    SHIP_KEY,
    Case,
    _agreed,
    _config,
    _stages,
)
from tests.integration.test_work_task_ship_live import (
    ONLY_7,
    ONLY_8,
    SHIP_PROD,
    V7,
    V8,
    _deployed,
    _ships,
    _web,
)
from tests.integration.test_work_task_ship_repos import _commit, _platform_reads, _question, _tool

BACK = {**SHIP_PROD, "release_tag": V7}
# 别人后来合并、发上去的版本，包含 #7、#8。
SHA_9 = "f" * 40
V9 = f"{SHA_9[:12]}-11"


async def _both_live(
    db_session, monkeypatch: pytest.MonkeyPatch, v7: str = V7, v8: str = V8
) -> tuple[Case, GitHub]:
    """#7、#8 先后发到了 sand 和 prod：正式环境现在跑着 V8，这件事已经上线。"""
    case, web = await _web(db_session, monkeypatch, [SAND, PROD])
    await _ships(case, ONLY_7, "ship_ok", 42, sha=SHA_7, tag=v7)
    await _ships(case, SHIP_PROD, "release_ok", 43, sha=SHA_7, tag=v7)
    await _ships(case, ONLY_8, "ship_ok", 44, sha=SHA_8, tag=v8)
    await _ships(case, SHIP_PROD, "release_ok", 45, sha=SHA_8, tag=v8)
    assert _stages(case.row)[-1] == "released"
    return case, web


def _by_hand(web: GitHub, sha: str, tag: str) -> None:
    """有人自己在 GitHub 上把这个版本发到了 prod，平台没收到通知。"""
    web.finish(web.start("prod.yml", actor="someone")["id"], sha=sha, tag=tag)


def _sent(case: Case) -> list[str]:
    """平台先后触发了哪些版本发到 prod。"""
    return [body["inputs"]["tag"] for body in case.github.sent("prod.yml/dispatches")]


# ---- 要不要发卡 ------------------------------------------------------------------------------


@pytest.mark.parametrize("reads", [True, False])
async def test_an_older_version_can_be_asked_for(
    db_session, monkeypatch: pytest.MonkeyPatch, reads: bool
):
    """正式环境跑着 V8，问退回 V7：发卡，写明是回滚、会撤下哪个 PR。平台读不到 GitHub 的照样发。"""
    case, web = await _both_live(db_session, monkeypatch)
    if reads:
        _platform_reads(monkeypatch, case)
        only_8 = {"total_commits": 1, "commits": [_commit(SHA_8, SHA_7, "修按钮 (#8)")]}
        web.compared[f"{SHA_7[:12]}...{SHA_8}"] = only_8
    before = _stages(case.row)
    out = await _tool(case, BACK)
    question = await _question(case, out)
    shown = str(cards.ask_elements(question, question.ask))
    assert f"→ `prod`（正式环境），版本 `{V7}`" in shown and "同意上线（正式环境）" in str(
        question.ask["options"]
    )
    if reads:
        assert f"**注意：这是回滚**（线上 `{V8}` → `{V7}`），会撤下 1 个 PR" in shown
        assert "修按钮" in shown and "卡上已标明是回滚" in out["release_plan"]
    # 只是问，没有顺带记一笔「已上线」。
    assert _stages(case.row) == before


@pytest.mark.parametrize("reads", [True, False])
@pytest.mark.parametrize("tag", ["", V8, SHA_8[:12], SHA_8])
async def test_the_version_already_there_is_not_asked_for(
    db_session, monkeypatch: pytest.MonkeyPatch, tag: str, reads: bool
):
    """没写版本、写的就是现在跑着的版本（只写提交也认）：照旧不发卡。"""
    case, _ = await _both_live(db_session, monkeypatch)
    if reads:
        _platform_reads(monkeypatch, case)
    out = await _tool(case, {**SHIP_PROD, **({"release_tag": tag} if tag else {})})
    assert out["skipped"] == "released" and "已经包含这次的改动" in out["next"], out


async def test_only_what_changes_is_on_the_card(db_session, monkeypatch: pytest.MonkeyPatch):
    """一张卡问两个仓库：要换版本的放上去，已经是那样的不放，写明是哪个、为什么。"""
    case, _ = await _both_live(db_session, monkeypatch)
    other = {"release_repo": "https://github.com/o/r"}
    out = await _tool(case, {**BACK, "more": [other]})
    release = (await _question(case, out)).ask["release"]
    assert (release["repo"], release["tag"], release.get("more")) == ("web", V7, None)
    assert out["left_out"].startswith("r：prod 环境已经包含这次的改动")

    await _ships(case, BACK, "release_ok", 46, sha=SHA_7, tag=V7)
    out = await _tool(case, {**BACK, "more": [{**other, "release_tag": V7}]})
    release = (await _question(case, out)).ask["release"]
    assert (release["repo"], release["tag"], release.get("more")) == ("r", V7, None)
    assert out["left_out"].startswith(f"web：prod 环境现在跑着的就是 {V7}")


# ---- 点了同意 --------------------------------------------------------------------------------


async def test_after_going_back_the_task_is_not_live(db_session, monkeypatch: pytest.MonkeyPatch):
    """点了同意，V7 真的发上去：#8 不算在线上了，不能交付；再发新版要请他重新点。"""
    case, web = await _both_live(db_session, monkeypatch)
    await _ships(case, BACK, "release_ok", 46, sha=SHA_7, tag=V7)
    assert _sent(case) == [V7, V8, V7]
    there = delivery.latest(case.row, "o/web", "prod")
    assert there is not None and there["tag"] == V7
    assert delivery.deployed(case.row, "o/web", "prod", SHA_8) is None
    # 还停在「已合并」：交付、按批交付都要等它再上线。
    assert _stages(case.row)[-1] == "merged" and not delivery.released(case.row)
    assert await live_check.offline(db_session, case.row) == ["o/web"]
    note = await case.note()
    assert "这次的改动不算在那里了" in note and "没核对上" not in note

    # 已经退回去了，再问同一个旧版本不发卡；要发新版，照常问，不沿用以前的同意。
    out = await _tool(case, BACK)
    assert out["skipped"] == "deployed" and f"prod 环境现在跑着的就是 {V7}" in out["next"], out
    out = await _tool(case, SHIP_PROD)
    assert "skipped" not in out
    again = await _question(case, out)
    assert again.ask["release"]["tag"] == V8
    await db_session.commit()
    await _click(db_session, again, case.bob, "release_ok")
    await case.tick()
    web.finish(47, sha=SHA_8, tag=V8)
    await case.tick(20)
    assert again.status == "done" and _sent(case)[-1] == V8
    assert _stages(case.row)[-1] == "released"


async def test_going_back_through_the_gateway(db_session, monkeypatch: pytest.MonkeyPatch):
    """放行人没有 GitHub 令牌，经发布服务发：一样真的发上去，带去的同意写明是回滚。"""
    case, web = await _both_live(db_session, monkeypatch)
    _platform_reads(monkeypatch, case)
    web.compared[f"{SHA_7[:12]}...{SHA_8}"] = {
        "total_commits": 1,
        "commits": [_commit(SHA_8, SHA_7, "修按钮 (#8)")],
    }
    await db_session.execute(delete(PersonalCredential))
    _config(monkeypatch, replace(CONFIG, key=SHIP_KEY))
    run = web.start("prod.yml", actor="gateway")
    case.gateway.result = mcp_client.ToolResult(True, "sent", {"run": {"id": run["id"]}})
    question = await case.approve(BACK, "release_ok")
    await case.tick()
    (said,) = _agreed(case.gateway)
    assert said is not None and (said["env"], said["tag"], said["rollback"]) == ("prod", V7, True)
    web.finish(run["id"], sha=SHA_7, tag=V7)
    await case.tick(20)
    assert question.status == "done" and _stages(case.row)[-1] == "merged"
    assert delivery.deployed(case.row, "o/web", "prod", SHA_8) is None


@pytest.mark.parametrize("by_hand", [False, True])
async def test_a_repo_without_release_steps_goes_back_too(
    db_session, monkeypatch: pytest.MonkeyPatch, by_hand: bool
):
    """仓库没登记发布步骤：发布服务没说是哪次运行的、交给员工用他的令牌去发的，都不再当成 V8 还在
    线上；要把这次的改动再发上去，照常发卡。"""
    case, _ = await _both_live(db_session, monkeypatch)
    await db_session.execute(delete(RepoGate).where(RepoGate.repo == "o/web"))
    _config(monkeypatch, CONFIG)
    case.gateway.result = PERSONAL if by_hand else mcp_client.ToolResult(True, "sent")
    question = await case.approve(BACK, "release_ok")
    await case.tick()
    assert question.status == "done" and _stages(case.row)[-1] == "merged"
    assert delivery.deployed(case.row, "o/web", "prod", SHA_8) is None
    note = await case.note()
    assert "这次的改动不算在那里了" in note
    assert ("用他本人个人凭证里的 GitHub token 发布" in note) is by_hand
    assert (await _tool(case, SHIP_PROD)).get("code")


async def test_version_names_that_do_not_show_the_commit(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """版本号看不出是哪个提交的（v1.7.0）：照样退得回去，不会当成已经包含、不用重复发。"""
    case, _ = await _both_live(db_session, monkeypatch, "v1.7.0", "v1.8.0")
    out = await _tool(case, {**SHIP_PROD, "release_tag": "v1.8.0"})
    assert out["skipped"] == "released", out
    back = {**SHIP_PROD, "release_tag": "v1.7.0"}
    await _ships(case, back, "release_ok", 46, sha=SHA_7, tag="v1.7.0")
    assert _sent(case)[-1] == "v1.7.0" and _stages(case.row)[-1] == "merged"
    assert delivery.deployed(case.row, "o/web", "prod", SHA_8) is None


async def test_going_back_to_a_version_that_has_the_change(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """别人后来发的 V9 出了问题，退回这件事发的 V8：照样发卡、发上去；这次的改动还在线上。"""
    case, web = await _both_live(db_session, monkeypatch)
    _platform_reads(monkeypatch, case)
    _by_hand(web, SHA_9, V9)
    web.compared[f"{SHA_9}...{SHA_8[:12]}"] = {"status": "behind"}
    web.compared[f"{SHA_8[:12]}...{SHA_9}"] = {
        "total_commits": 1,
        "commits": [_commit(SHA_9, SHA_8, "换图标 (#9)")],
    }
    question = await case.ask({**SHIP_PROD, "release_tag": V8})
    assert "换图标" in str(question.ask["release"]["plan"]["rolled_back"])
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick()
    web.finish(47, sha=SHA_8, tag=V8)
    await case.tick(20)
    assert question.status == "done" and _sent(case) == [V7, V8, V8]
    assert _deployed(case, "prod")[-1] == SHA_8 and _stages(case.row)[-1] == "released"


async def _released_by_hand(db_session, monkeypatch: pytest.MonkeyPatch) -> tuple[Case, GitHub]:
    """平台把 #7 发到了 prod、#8 只发到 sand；prod 的 #8 是有人自己发的，平台没收到通知。"""
    case, web = await _web(db_session, monkeypatch, [SAND, PROD])
    await _ships(case, ONLY_7, "ship_ok", 42, sha=SHA_7, tag="v1.7.0")
    await _ships(case, SHIP_PROD, "release_ok", 43, sha=SHA_7, tag="v1.7.0")
    await _ships(case, ONLY_8, "ship_ok", 44, sha=SHA_8, tag="v1.8.0")
    _by_hand(web, SHA_8, "v1.8.0")
    _platform_reads(monkeypatch, case)
    return case, web


async def test_a_version_someone_else_released_can_be_taken_back(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """线上的新版本不是平台发的：平台看 GitHub 认得出它包含这次的改动，点了退回一样真的发。"""
    case, _ = await _released_by_hand(db_session, monkeypatch)
    back = {**SHIP_PROD, "release_tag": "v1.7.0"}
    await _ships(case, back, "release_ok", 46, sha=SHA_7, tag="v1.7.0")
    assert _sent(case) == ["v1.7.0", "v1.7.0"] and _stages(case.row)[-1] == "merged"


async def test_a_version_someone_else_released_is_not_asked_for(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """写的就是别人发上去的那个版本、包含这次的改动：不发卡，平台补记已上线。"""
    case, _ = await _released_by_hand(db_session, monkeypatch)
    out = await _tool(case, {**SHIP_PROD, "release_tag": "v1.8.0"})
    assert out["skipped"] == "released", out
    assert _deployed(case, "prod")[-1] == SHA_8 and _stages(case.row)[-1] == "released"


async def test_an_earlier_environment_goes_back_on_its_own(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """只把 sand 退回旧版本：正式环境没动，这件事还是上线了的。"""
    case, _ = await _both_live(db_session, monkeypatch)
    back = {**SHIP_WEB, "release_tag": V7}
    await _ships(case, back, "release_ok", 46, sha=SHA_7, tag=V7)
    assert delivery.deployed(case.row, "o/web", "sand", SHA_8) is None
    assert delivery.released(case.row)


# ---- 点之前、发的时候又有变化 ----------------------------------------------------------------


async def test_an_old_card_does_not_take_down_a_newer_version(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """退回 V7 的卡一直没点，线上已经换成修好的 V9：再点它也不会撤下 V9，要退就重新问。"""
    case, web = await _both_live(db_session, monkeypatch)
    _platform_reads(monkeypatch, case)
    question = await case.ask(BACK)
    _by_hand(web, SHA_9, V9)
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick()
    assert question.status == "done" and f"从 {V8} 换成了 {V9}" in question.summary
    assert _sent(case) == [V7, V8]
    assert f"release_tag 照旧写 {V7}" in await case.note()


async def test_someone_already_went_back_by_hand(db_session, monkeypatch: pytest.MonkeyPatch):
    """他点之前有人自己退回了 V7：不重复发，平台补记线上现在是它。"""
    case, web = await _both_live(db_session, monkeypatch)
    question = await case.ask(BACK)
    _by_hand(web, SHA_7, V7)
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick()
    assert question.status == "done" and "没有重复发布" in question.summary
    assert _sent(case) == [V7, V8] and _stages(case.row)[-1] == "merged"
    assert delivery.deployed(case.row, "o/web", "prod", SHA_8) is None


@pytest.mark.parametrize("failed", [True, False])
async def test_a_failed_rollback_is_asked_about_again(
    db_session, monkeypatch: pytest.MonkeyPatch, failed: bool
):
    """没发成、或发上去的不是写明的版本：交回写明照旧写哪个版本去问，每次都请他重新点。"""
    case, web = await _both_live(db_session, monkeypatch)
    question = await case.approve(BACK, "release_ok")
    await case.tick()
    if failed:
        web.fail(46, "Migrate", "lock timeout")
    else:
        web.finish(46, sha=SHA_8, tag=V8)
    await case.tick(20)
    why = "lock timeout" if failed else f"发到 prod 的版本是 {V8}，不是 {V7}"
    assert question.status == "done" and why in question.summary
    assert delivery.deployed(case.row, "o/web", "prod", SHA_8) is not None
    note = await case.note()
    assert f"release_tag 照旧写 {V7}" in note and "请他重新点" in note and "沿用" not in note
    assert (await _tool(case, BACK)).get("code")


async def test_a_release_without_a_record_is_taken_as_done(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发布流程跑完了、没写发布记录：不再当成 V8 还在线上。"""
    case, web = await _both_live(db_session, monkeypatch)
    question = await case.approve(BACK, "release_ok")
    await case.tick()
    web.finish(46, sha=SHA_7, tag=V7)
    web.deployments.pop(0)
    await case.tick(20)
    assert question.status == "done" and "核对不了线上是哪个版本" in question.summary
    assert delivery.deployed(case.row, "o/web", "prod", SHA_8) is None
    assert _stages(case.row)[-1] == "merged" and WEB_8 in str(case.row.delivery["history"][-1])
