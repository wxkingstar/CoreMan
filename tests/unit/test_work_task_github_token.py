"""平台读 GitHub 的令牌：按仓库现取时怎么问、留多久、取不到怎么算。"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from coreman.core import config
from coreman.core.work_tasks import github_hooks, github_token, merge_review
from coreman.core.work_tasks.github_person import Person, Refused, Unavailable

PATH = "/repos/Acme/Web/pulls/7"


@pytest.fixture(autouse=True)
def _clean() -> None:
    github_token._kept.clear()
    github_token._running.clear()


class Script:
    """一条真的会运行的命令：问了什么都记在 `asked` 里。"""

    def __init__(self, folder: Path, body: str) -> None:
        self.log, code = folder / "asked", folder / "helper.py"
        self.log.touch()
        code.write_text(
            "import sys, time\n"
            f"with open({str(self.log)!r}, 'a') as f:\n"
            "    f.write(' '.join([sys.argv[1], *sys.stdin.read().split()]) + '\\n')\n" + body
        )
        self.helper = github_token.Helper((sys.executable, str(code)))

    @property
    def asked(self) -> list[str]:
        return self.log.read_text().splitlines()


def _gives(seconds: int) -> str:
    return f"print('password=tok'); print('password_expiry_utc={int(time.time()) + seconds}')"


async def test_a_fixed_token_is_used_as_it_is() -> None:
    assert await github_token.value("fixed", PATH) == "fixed"
    assert await github_token.value(None, PATH) is None


async def test_the_command_is_asked_once_per_repository(tmp_path: Path) -> None:
    script = Script(tmp_path, _gives(3600))
    paths = [PATH, "/repos/acme/web/commits/abc/status?per_page=100", PATH]
    found = await asyncio.gather(*(github_token.value(script.helper, p) for p in paths))
    assert found == ["tok"] * 3
    assert await github_token.value(script.helper, "/repos/acme/api") == "tok"
    assert script.asked == [
        "get protocol=https host=github.com path=acme/web.git",
        "get protocol=https host=github.com path=acme/api.git",
    ]


async def test_a_token_about_to_expire_or_rejected_is_fetched_again(tmp_path: Path) -> None:
    script = Script(tmp_path, _gives(60))
    assert await github_token.value(script.helper, PATH) == "tok"
    assert await github_token.value(script.helper, PATH) == "tok"
    assert len(script.asked) == 2
    lasting = Script(tmp_path, _gives(3600))
    await github_token.value(lasting.helper, PATH)
    github_token.forget(lasting.helper, PATH)
    before = len(lasting.asked)
    await github_token.value(lasting.helper, PATH)
    assert len(lasting.asked) == before + 1


async def test_a_path_outside_a_repository_has_no_token(tmp_path: Path) -> None:
    script = Script(tmp_path, _gives(3600))
    assert await github_token.value(script.helper, "/user") is None
    assert script.asked == []


async def test_no_password_means_no_access_to_that_repository(tmp_path: Path) -> None:
    script = Script(tmp_path, "")
    for _ in range(2):
        assert await github_token.value(script.helper, PATH) is None
    assert len(script.asked) == 1
    async with httpx.AsyncClient() as http:
        assert await github_hooks._get(http, script.helper, PATH) is None


@pytest.mark.parametrize("body", ["print('password=tok'); sys.exit(3)", "time.sleep(30)"])
async def test_a_failing_command_is_not_taken_for_no_access(
    tmp_path: Path, body: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_token, "TIMEOUT", 1.0)
    script = Script(tmp_path, body)
    async with httpx.AsyncClient() as http:
        for _ in range(2):
            with pytest.raises(github_hooks.Unreadable):
                await github_hooks._get(http, script.helper, PATH)
        with pytest.raises(Unavailable):
            await Person(http, [], script.helper).get(PATH)
    # 刚出过错，隔一会儿才再运行。
    assert len(script.asked) == 1


async def test_a_missing_command_is_a_failure() -> None:
    with pytest.raises(github_token.Unavailable):
        await github_token.value(github_token.Helper(("/no/such/helper",)), PATH)


async def test_requests_carry_the_fetched_token_and_drop_it_once_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script, seen = Script(tmp_path, _gives(3600)), []

    def reply(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return httpx.Response(401)

    monkeypatch.setattr(merge_review, "token", lambda: script.helper)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        assert await github_hooks._get(http, script.helper, PATH) is None
        assert await merge_review._get("acme/web/pulls/7", http=http) is None
        with pytest.raises(Refused):
            await Person(http, [], script.helper).get(PATH)
    assert seen == ["Bearer tok"] * 3
    assert len(script.asked) == 3


async def test_a_person_reads_with_the_platform_token_only_when_refused(tmp_path: Path) -> None:
    script = Script(tmp_path, _gives(3600))

    def reply(request: httpx.Request) -> httpx.Response:
        known = request.headers["Authorization"] in ("Bearer good", "Bearer tok")
        return httpx.Response(200 if known else 404, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        assert await Person(http, ["good"], script.helper).get(PATH) == {}
        assert script.asked == []
        assert await Person(http, ["other"], script.helper).get(PATH) == {}
        assert len(script.asked) == 1
        with pytest.raises(Refused):
            await Person(http, ["other"]).get(PATH)


def test_the_command_wins_over_a_fixed_token(monkeypatch: pytest.MonkeyPatch) -> None:
    def use(**more: Any) -> None:
        settings = SimpleNamespace(
            **{"work_task_github_token": None, "work_task_github_credential_helper": "", **more}
        )
        monkeypatch.setattr(config, "get_settings", lambda: settings)

    use()
    assert github_token.configured() is None
    use(work_task_github_credential_helper="/opt/helper --flag 'a b'")
    assert github_token.configured() == github_token.Helper(("/opt/helper", "--flag", "a b"))
    assert merge_review.token() == github_token.configured()


def test_an_unbalanced_quote_stops_the_process_at_startup() -> None:
    with pytest.raises(ValidationError):
        config.Settings(WORK_TASK_GITHUB_CREDENTIAL_HELPER="/opt/helper 'x")  # type: ignore[call-arg]
