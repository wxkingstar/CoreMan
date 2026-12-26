"""一张卡问几个 PR：已经合并、这次又不接着发布的不放上去，写明它在等什么、之后怎么问。"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import WorkTask
from coreman.core.systems_catalog import mcp_client
from coreman.core.work_tasks import cards, merge_review
from tests.integration.test_work_task_holds import WAIT
from tests.integration.test_work_task_money import YES
from tests.integration.test_work_task_patrol import _use
from tests.integration.test_work_task_ship import CONFIG
from tests.integration.test_work_task_ship_github import RELEASE_SAND, SAND, _case, _config
from tests.integration.test_work_task_ship_repos import (
    BOTH,
    CANARY,
    WEB,
    _platform_reads,
    _question,
    _repos,
    _tool,
)

LEFT_OUT = "r：PR 已经合并了，没放到卡上："


@pytest.mark.parametrize(
    ("why", "said"),
    [
        ("other repo first", "等 web 发正式时一起发"),
        ("tables", "卡上有表结构改动，发布另外用发布卡问"),
        ("money", "卡上有涉及钱、价格的改动，上线另外用发布卡问"),
        ("hold", f"o/r 的正式发布要先等 {WEB} 发到 sand：{WAIT['why']}"),
    ],
)
async def test_merged_pr_not_released_this_time_is_left_out_with_the_reason(
    db_session, monkeypatch: pytest.MonkeyPatch, why: str, said: str
):
    """r 已经合并、这次又不发布：没有要他点的，卡上只问 web；为什么、之后怎么问写给调度员。"""
    web_steps = CANARY if why == "other repo first" else [SAND]
    case, _ = await _repos(db_session, monkeypatch, [SAND], web_steps)
    _platform_reads(monkeypatch, case)
    if why == "tables":
        case.github.files[7] = ["db/migrations/0008_price.sql"]
    if why == "hold":
        made = await _use(db_session, case.row, case.lead, case.turn, "hold_release", WAIT)
        assert made.get("ok"), made
    case.github._merge()
    out = await _tool(case, {**BOTH, **(YES if why == "money" else {})})
    merge = (await _question(case, out)).ask["merge"]
    assert merge["pr_url"] == WEB and "more" not in merge
    assert out["left_out"].startswith(LEFT_OUT + said)


async def test_a_pr_that_could_not_be_checked_is_not_dropped_silently(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """核对其中一个 PR 时代码出错：整张卡都不发，不能少放一个又不说。"""
    case, _ = await _repos(db_session, monkeypatch, [SAND])
    _platform_reads(monkeypatch, case)
    get = merge_review._get

    async def broken(path: str, *, http: Any = None) -> Any:
        if "o/web/pulls/7/files" in path:
            raise RuntimeError("boom")
        return await get(path, http=http)

    monkeypatch.setattr(merge_review, "_get", broken)
    with pytest.raises(RuntimeError, match="boom"):
        await _tool(case, BOTH)
    asked = select(WorkTask).where(WorkTask.brief.like("[问题]%"))
    assert await db_session.scalar(asked) is None


async def test_the_dispatcher_is_told_which_release_takes_commits_back(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """要发的版本会撤下线上已有的提交、又查不到是哪个 PR 的：卡上标明，也告诉调度员。"""
    found = {"rolled_back_commits": 2, "online": {"tag": "v2"}, "target": {"tag": "v1"}}
    reply = mcp_client.ToolResult(True, "{}", found)
    case = await _case(db_session, monkeypatch, [SAND], reply=reply)
    plan = replace(CONFIG, plan_tool="release_plan", plan_args=CONFIG.release_args)
    _config(monkeypatch, plan)
    out = await _tool(case, RELEASE_SAND)
    assert out["release_plan"].endswith("会撤下线上已有的 2 个提交（查不到对应的 PR），卡上已标明")
    question = await _question(case, out)
    assert "会撤下线上已有的 2 个提交" in str(cards.ask_elements(question, question.ask))
