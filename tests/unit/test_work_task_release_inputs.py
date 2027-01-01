"""部署方配的合并、发布工具各归各位；发布卡上填错的环境、版本、报告链接在发卡之前就说清。"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from coreman.core.config import reset_settings_cache
from coreman.core.work_tasks import github_hooks, ship
from tests.unit.test_config import _env

KEY = "k" * 32
MERGE = '{"merge": "{number}"}'
RELEASE = '{"release": "{env}"}'
PLAN = '{"plan": "{env}"}'


@pytest.fixture(autouse=True)
def deployment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """只看这里写的变量：不读开发机上的 .env，用完把缓存的配置清掉。"""
    monkeypatch.chdir(tmp_path)
    yield
    reset_settings_cache()


def test_every_ship_setting_lands_in_its_own_place(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(
        monkeypatch,
        WORK_TASK_SHIP_SYSTEM=" gateway ",
        WORK_TASK_SHIP_KEY=KEY,
        WORK_TASK_MERGE_TOOL=" pr_merge ",
        WORK_TASK_MERGE_ARGS=MERGE,
        WORK_TASK_RELEASE_TOOL=" deploy ",
        WORK_TASK_RELEASE_ARGS=RELEASE,
        WORK_TASK_RELEASE_PLAN_TOOL=" release_plan ",
        WORK_TASK_RELEASE_PLAN_ARGS=PLAN,
        WORK_TASK_RELEASE_RETRY_ON='["waiting for approval", "busy"]',
    )
    found = ship.config()
    assert found == ship.Config(
        system="gateway",
        key=KEY,
        merge_tool="pr_merge",
        merge_args=MERGE,
        release_tool="deploy",
        release_args=RELEASE,
        plan_tool="release_plan",
        plan_args=PLAN,
        retry_on=("waiting for approval", "busy"),
    )
    assert (found.tool("merge"), found.args("merge")) == ("pr_merge", MERGE)
    assert (found.tool("release"), found.args("release")) == ("deploy", RELEASE)
    # 写进日志、异常信息时不带出密钥。
    assert KEY not in repr(found)


def test_github_settings_carry_the_token_and_the_release_workflows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(
        monkeypatch,
        WORK_TASK_GITHUB_TOKEN="tok-read",
        GITHUB_DEPLOY_WORKFLOWS='{"*": {"sand": "sand-*"}, "o/r": {"prod": "release*"}}',
        PUBLIC_BASE_URL="https://coreman.example.com/",
    )
    assert github_hooks.config() == github_hooks.Config(
        token="tok-read",
        deploy={"*": {"sand": "sand-*"}, "o/r": {"prod": "release*"}},
        base_url="https://coreman.example.com",
    )


def test_nothing_configured_means_the_platform_has_no_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "WORK_TASK_SHIP_SYSTEM",
        "WORK_TASK_SHIP_KEY",
        "WORK_TASK_MERGE_TOOL",
        "WORK_TASK_RELEASE_TOOL",
        "WORK_TASK_RELEASE_PLAN_TOOL",
        "WORK_TASK_RELEASE_RETRY_ON",
        "WORK_TASK_GITHUB_TOKEN",
        "WORK_TASK_GITHUB_CREDENTIAL_HELPER",
        "GITHUB_DEPLOY_WORKFLOWS",
    ):
        monkeypatch.delenv(name, raising=False)
    _env(monkeypatch)
    found = ship.config()
    assert (found.system, found.key, found.plan_tool, found.retry_on) == ("", "", "", ())
    assert found.tool("merge") == found.tool("release") == ""
    hooks = github_hooks.config()
    assert (hooks.token, hooks.deploy) == (None, {})
    # 只写了工具名、没写是哪个系统的，也算没配。
    half = ship.Config(merge_tool="pr_merge", release_tool="deploy")
    assert half.tool("merge") == half.tool("release") == ""


CARD = {
    "release_repo": "https://github.com/o/r",
    "release_env": "prod",
    "release_tag": "v1.2.3+build_4-x",
    "report_url": "https://files.example.com/report.html",
}


def test_a_release_card_filled_in_properly_is_accepted() -> None:
    assert ship.release_links(CARD) == {
        "repo_url": "https://github.com/o/r",
        "owner": "o",
        "repo": "r",
        "env": "prod",
        "tag": "v1.2.3+build_4-x",
        "report_url": "https://files.example.com/report.html",
    }
    # 前后多出来的空格不算填错，也不带进发布流程。
    padded = {key: f" {value}\n" for key, value in CARD.items()}
    assert ship.release_links(padded) == ship.release_links(CARD)
    # 版本、报告都可以不写。
    bare = ship.release_links({**CARD, "release_tag": "", "report_url": ""})
    assert bare is not None and not {"tag", "report_url"} & set(bare)


@pytest.mark.parametrize(
    ("wrong", "said"),
    [
        ({"release_env": ""}, "问发布要写 release_env"),
        ({"release_env": "prod east"}, "问发布要写 release_env"),
        ({"release_env": "e" * 41}, "≤40 字"),
        ({"release_tag": "v1 2"}, "release_tag 只能是字母数字"),
        ({"release_tag": "v1;v2"}, "release_tag 只能是字母数字"),
        ({"release_tag": "v" * 101}, "≤100 字"),
        ({"report_url": "ftp://files.example.com/report.html"}, "report_url 要以 https:// 开头"),
        ({"report_url": "javascript:void(0)"}, "report_url 要以 https:// 开头"),
        ({"report_url": "files.example.com/report.html"}, "report_url 要以 https:// 开头"),
    ],
)
def test_a_release_card_filled_in_wrong_says_what_to_fix(wrong: dict[str, Any], said: str) -> None:
    with pytest.raises(ValueError, match="release_env|release_tag|report_url") as refused:
        ship.release_links({**CARD, **wrong})
    assert said in str(refused.value)
