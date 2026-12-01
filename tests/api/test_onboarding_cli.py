"""onboarding 命令：本机 --as 模式（不连远程服务）。"""

from __future__ import annotations

import asyncio

import pytest

from coreman.cli import main
from tests.api.test_admin_cli import add_user


@pytest.fixture
def cli(api_settings, db_engine, capsys):  # type: ignore[no-untyped-def]
    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


async def test_onboarding_status_and_complete(cli, db_session):
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "bob")

    code, _, err = await cli("onboarding", "status", "--as", "bob")
    assert code == 1 and err.strip()

    code, out, _ = await cli("onboarding", "status", "--as", "ops")
    assert code == 0 and "未标记完成" in out and "未完成" in out

    code, out, _ = await cli("onboarding", "complete", "--as", "ops")
    assert code == 0 and "已标记引导完成" in out

    code, out, _ = await cli("onboarding", "status", "--as", "ops", "--json")
    assert code == 0 and '"completed_at": "' in out
