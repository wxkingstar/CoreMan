"""合并卡、发布卡上点同意之前要看到的几行字：谁验收过、评审报告基于哪个提交、合进的是不是主干、
测试报告和依据。几个 PR、几个仓库放在一张卡上时，各写在自己那一段里。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import WorkTask
from coreman.core.work_tasks import cards
from tests.fakes.github import HEAD
from tests.integration.test_work_task_acceptance import (  # noqa: F401  dev 是夹具
    WEB,
    Dev,
    dev,
)
from tests.integration.test_work_task_delivery import PR, REPORT
from tests.integration.test_work_task_group_create import _person
from tests.integration.test_work_task_ship import _compare, _fake_github
from tests.integration.test_work_task_ship_github import SAND
from tests.integration.test_work_task_ship_repos import (
    BOTH,
    NEXT,
    OTHER_REPORT,
    WEB_REPO,
    _is_merged,
    _repos,
)

FIRST_PASS = datetime(2026, 12, 1, 2, 30, tzinfo=UTC)
SECOND_PASS = datetime(2026, 12, 3, 9, 5, tzinfo=UTC)


def _texts(question: WorkTask) -> list[str]:
    """卡上的每一段文字。"""
    elements = cards.ask_elements(question, question.ask)
    return [str(each["content"]) for each in elements if each["tag"] == "markdown"]


def _parts(question: WorkTask, *starts: str) -> list[str]:
    """一张卡上几个 PR、几个仓库各自的那一段。"""
    found = [[text for text in _texts(question) if text.startswith(start)] for start in starts]
    assert [len(each) for each in found] == [1] * len(starts), _texts(question)
    return [text for (text,) in found]


def _buttons(question: WorkTask) -> list[tuple[str, str]]:
    """卡上打开链接的按钮：写的什么、打开哪里。"""
    found: list[tuple[str, str]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for each in node:
                walk(each)
        elif isinstance(node, dict):
            if node.get("tag") == "button":
                urls = [b["default_url"] for b in node["behaviors"] if b["type"] == "open_url"]
                found.extend((node["text"]["content"], url) for url in urls)
            for each in node.values():
                walk(each)

    walk(cards.ask_elements(question, question.ask))
    return found


def _passed(who: str, at: datetime) -> str:
    """「已验收」那一行：时间按看的人的时区显示，日期和时刻都写。"""
    shown = "".join(
        f"<local_datetime millisecond='{int(at.timestamp() * 1000)}' format_type='{part}'>"
        "</local_datetime>" + (" " if part == "date_short" else "")
        for part in ("date_short", "time")
    )
    return f"**已验收**：{who} {shown} 通过"


async def _asked(dev: Dev, out: dict[str, Any]) -> WorkTask:  # noqa: F811
    assert out.get("code"), out
    question = await dev.db.scalar(select(WorkTask).where(WorkTask.code == out["code"]))
    assert question is not None
    return question


async def _accepted_at(dev: Dev, *times: datetime) -> None:  # noqa: F811
    """把几次验收的时间改成写定的，断言时不依赖此刻。"""
    data, at = dict(dev.row.delivery), iter(times)
    data["history"] = [
        {**entry, "at": next(at).isoformat()} if entry["stage"] == "accepted" else entry
        for entry in data["history"]
    ]
    dev.row.delivery = data
    await dev.db.commit()


# ---- 谁验收过 ----------------------------------------------------------------------------


async def test_the_merge_card_says_who_accepted_it_and_when(dev: Dev):  # noqa: F811
    await dev.click(await dev.ask(), dev.alice)
    await _accepted_at(dev, FIRST_PASS)
    question = await _asked(dev, await dev.merge())
    assert _passed("alice", FIRST_PASS) in _texts(question)


async def test_everyone_who_accepted_the_pr_is_named(dev: Dev):  # noqa: F811
    """一个 PR 请两个人看过：两个人都写上，各是各的时间。"""
    carol = await _person(dev.db, "carol")
    first, second = await dev.ask(), await dev.ask(to_user_id=str(carol.id))
    await dev.click(first, dev.alice)
    await dev.click(second, carol)
    await _accepted_at(dev, FIRST_PASS, SECOND_PASS)
    (line,) = [
        text for text in _texts(await _asked(dev, await dev.merge())) if "**已验收**" in text
    ]
    named = line.removeprefix("**已验收**：").removesuffix(" 通过").split("、")
    alone = [
        _passed("alice", FIRST_PASS).removeprefix("**已验收**：").removesuffix(" 通过"),
        _passed("carol", SECOND_PASS).removeprefix("**已验收**：").removesuffix(" 通过"),
    ]
    assert sorted(named) == alone


async def test_the_merge_card_does_not_claim_an_acceptance_nobody_gave(dev: Dev):  # noqa: F811
    waived = {"stage": "accepted", "waived": True, "note": "只改了构建脚本"}
    assert (await dev.use("record_stage", waived))["ok"]
    shown = "\n".join(_texts(await _asked(dev, await dev.merge())))
    assert "已验收" not in shown and "这次没有人验收**，理由是：只改了构建脚本" in shown


async def test_each_pr_on_a_shared_card_says_who_accepted_it(dev: Dev):  # noqa: F811
    carol = await _person(dev.db, "carol")
    await dev.opened(WEB, head=NEXT)
    await dev.click(await dev.ask(prs=[PR]), dev.alice)
    await dev.click(await dev.ask(prs=[WEB], to_user_id=str(carol.id)), carol)
    await _accepted_at(dev, FIRST_PASS, SECOND_PASS)
    question = await _asked(dev, await dev.merge(PR, WEB))
    first, second = _parts(question, "**1. ", "**2. ")
    assert PR in first and WEB in second
    assert _passed("alice", FIRST_PASS) in first.split("\n") and "carol" not in first
    assert _passed("carol", SECOND_PASS) in second.split("\n") and "alice" not in second


# ---- 报告基于哪个提交、合进哪个分支 --------------------------------------------------------


async def test_each_pr_on_a_shared_card_says_which_commit_its_report_is_for(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """只有 web 在出报告之后又有提交（只改了测试）：写在它那一段，另一个不写。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    web.pr["head"] = {"sha": NEXT}
    await _fake_github(
        monkeypatch,
        {f"o/web/compare/{HEAD}...{NEXT}": _compare([{"filename": "tests/test_x.py"}])},
    )
    first, second = _parts(await case.ask(BOTH), "**1. ", "**2. ")
    assert "报告基于 aaaaaaa，之后只改了测试" in second and "提交 `bbbbbbb`" in second
    assert "报告基于" not in first


async def test_a_pr_that_does_not_go_into_the_default_branch_is_marked_on_a_shared_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, web = await _repos(db_session, monkeypatch, [SAND])
    web.pr["base"] = {"ref": "feature-x", "repo": {"default_branch": "main"}}
    first, second = _parts(await case.ask(BOTH), "**1. ", "**2. ")
    assert "合进 `feature-x`，不是主干：合并后不会上线" in second
    assert "不是主干" not in first


# ---- 几个仓库一张发布卡 --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("api_report", "web_report"),
    [(REPORT, REPORT), (REPORT, OTHER_REPORT), (None, OTHER_REPORT)],
    ids=["shared", "each", "only_one"],
)
async def test_the_release_card_links_the_report_of_each_repo(
    db_session, monkeypatch: pytest.MonkeyPatch, api_report: str | None, web_report: str
):
    """几个仓库是同一份测试报告的只放一个按钮；各有各的、只有一个有的，链接写在各自那一段。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    for github in (case.github, web):
        _is_merged(github)
    question = await case.ask(
        {
            "release_repo": "https://github.com/o/r",
            "release_env": "sand",
            **({"report_url": api_report} if api_report else {}),
            "more": [{"release_repo": WEB_REPO, "report_url": web_report}],
        }
    )
    first, second = _parts(question, "**1.** ", "**2.** ")
    if api_report == web_report:
        assert _buttons(question) == [("看测试报告", REPORT)]
        assert "[测试报告]" not in first + second
    else:
        assert _buttons(question) == []
        assert f"[测试报告]({OTHER_REPORT})" in second and REPORT not in second
        assert (f"[测试报告]({REPORT})" if api_report else "") in first
        assert first.count("[测试报告]") == bool(api_report) and OTHER_REPORT not in first


async def test_the_release_card_says_why_a_repo_is_asked_about_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """平台以为线上已经有了、员工查到其实没有的那个仓库：依据写在它那一段。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    for github in (case.github, web):
        _is_merged(github)
    evidence = "线上页面返回的版本号还是上周的"
    question = await case.ask(
        {
            "release_repo": "https://github.com/o/r",
            "release_env": "sand",
            "more": [{"release_repo": WEB_REPO, "release_evidence": evidence}],
        }
    )
    first, second = _parts(question, "**1.** ", "**2.** ")
    assert f"查到线上还没有这次改动：{evidence}" in second
    assert "查到线上还没有" not in first
