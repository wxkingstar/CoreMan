"""`wait_for` 等的是哪个仓库、哪个 PR、哪一次发布：像但不是的事件都不算，不叫醒、不误报。"""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration.test_work_task_awaits import (
    OPEN,
    WAIT_PR,
    WAIT_PROD,
    WEB,
    WEB_CLOSED,
    WEB_MERGED,
    WEB_SHA,
    GitHub,
    _note,
    _release,
    _stopped,
    _wait,
    _waiting,
    _web_pr,
)
from tests.integration.test_work_task_github_hooks import _event
from tests.integration.test_work_task_waits import (
    _tick,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)

ELSEWHERE = "acme/other"


async def _pr_elsewhere(s: Any, page: dict[str, Any]) -> None:
    """别的仓库里编号一样的 PR。"""
    payload = {"action": "closed", "pull_request": {"number": 12, **page}}
    await _event(s.db, "pull_request", {"repository": {"full_name": ELSEWHERE}, **payload})
    await s.db.commit()


async def _run_event(s: Any, repo: str, action: str, **run: Any) -> None:
    """一条发布流程的事件；流程名和真正在等的那个一样。"""
    payload = {
        "action": action,
        "workflow_run": {
            "id": 77,
            "name": "release-prod",
            "status": action,
            "conclusion": None,
            "head_sha": WEB_SHA,
            "html_url": f"https://github.com/{repo}/actions/runs/77",
            **run,
        },
    }
    await _event(s.db, "workflow_run", {"repository": {"full_name": repo}, **payload})
    await s.db.commit()


async def test_only_the_very_pr_wakes_the_waiter(db_session, monkeypatch) -> None:
    """同仓库别的 PR、别的仓库同编号的 PR 合并了：要等的改动还没进主干，接着等。"""
    s = await _stopped(db_session, monkeypatch)
    assert (await _wait(s, WAIT_PR))["ok"]
    await _web_pr(s, "closed", WEB_MERGED, number=13)
    assert await _tick(s) == 0
    await _pr_elsewhere(s, WEB_MERGED)
    assert await _tick(s) == 0
    assert _waiting(s) == ["pr:acme/web#12"]

    await _web_pr(s, "closed", WEB_MERGED)
    assert await _tick(s) == 1
    assert "https://github.com/acme/web/pull/12 合并了" in await _note(s)
    assert await _tick(s) == 0


async def test_another_pr_being_closed_does_not_end_the_wait_for_a_release(
    db_session, monkeypatch
) -> None:
    """等的是包含 #12 的发布：别的 PR 关掉了，不能说成「等不到了」。"""
    s = await _stopped(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, OPEN)
    assert (await _wait(s, WAIT_PROD))["ok"]
    await _web_pr(s, "closed", WEB_CLOSED, number=13)
    await _pr_elsewhere(s, WEB_CLOSED)
    assert await _tick(s, cfg=hub.cfg) == 0
    await _web_pr(s, "closed", WEB_CLOSED)
    assert await _tick(s, cfg=hub.cfg) == 1
    assert "环境等不到它了" in await _note(s)


@pytest.mark.parametrize("conclusion", ["success", "failure"])
async def test_a_release_of_another_repo_does_not_wake_the_waiter(
    db_session, monkeypatch, conclusion
) -> None:
    """几个仓库的发布流程同名：别的仓库发完了、发失败了，都和这里等的没有关系。"""
    s = await _stopped(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, WEB_MERGED)
    assert (await _wait(s, WAIT_PROD))["ok"]
    # 手动触发、标题没写版本：平台自己认不出发的是什么，全靠仓库区分。
    manual = {"event": "workflow_dispatch", "display_title": "release"}
    await _run_event(s, ELSEWHERE, "completed", conclusion=conclusion, **manual)
    assert await _tick(s, cfg=hub.cfg) == 0
    await _release(s, "success")
    assert await _tick(s, cfg=hub.cfg) == 1
    assert f"{WEB} 的 prod 环境已经跑上了" in await _note(s)


async def test_a_release_still_running_is_not_an_outcome(db_session, monkeypatch) -> None:
    """发布刚开始、还在跑：没有结论不等于没发成，跑完了才叫醒。"""
    s = await _stopped(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, WEB_MERGED)
    assert (await _wait(s, WAIT_PROD))["ok"]
    for action in ("requested", "in_progress"):
        await _run_event(s, WEB, action)
        assert await _tick(s, cfg=hub.cfg) == 0
    await _release(s, "success")
    assert await _tick(s, cfg=hub.cfg) == 1
    note = await _note(s)
    assert "已经跑上了包含 PR #12 的版本" in note and "没发成" not in note


async def test_a_failure_before_waiting_is_only_mentioned(db_session, monkeypatch) -> None:
    """登记之前就失败的那次当场提醒一句，不算等到了结果。"""
    s = await _stopped(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, WEB_MERGED)
    await _release(s, "failure")
    out = await _wait(s, WAIT_PROD)
    assert out["ok"] and "最近一次发布没成功" in out["notice"][0]
    assert await _tick(s, cfg=hub.cfg) == 0
    assert _waiting(s) == ["deploy:acme/web:prod:#12"]
    await _release(s, "failure")
    assert await _tick(s, cfg=hub.cfg) == 1
    assert "prod 环境没发成" in await _note(s)


async def test_a_pr_event_from_before_waiting_is_not_news(db_session, monkeypatch) -> None:
    """重新打开过的 PR：登记之前收到的「关掉了」是旧事，读得到 GitHub 时以现在的样子为准。"""
    s = await _stopped(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, OPEN)
    await _web_pr(s, "closed", WEB_CLOSED)
    assert (await _wait(s, WAIT_PR))["ok"]
    assert await _tick(s, cfg=hub.cfg) == 0
    assert _waiting(s) == ["pr:acme/web#12"]
