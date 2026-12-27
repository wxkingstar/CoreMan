"""管理命令以谁的身份操作：环境变量与 --as，以及留下的会话能追到真人、不会一直有效。"""

from __future__ import annotations

import asyncio
import socket
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from coreman.cli import main
from coreman.core.db.models import AdminSession
from tests.api.test_admin_cli import add_user


@pytest.fixture
def cli(api_settings, db_engine, capsys):  # type: ignore[no-untyped-def]
    """同 test_admin_cli：在另一个线程里跑命令，返回退出码与输出。"""

    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


async def test_session_names_the_operator_and_expires_within_an_hour(cli, db_session, monkeypatch):
    # 成员可以由 --as 随意指定，真正敲命令的系统账号和主机只记在会话里
    monkeypatch.setenv("LOGNAME", "demo-operator")
    monkeypatch.setattr(socket, "gethostname", lambda: "demo-host")
    await add_user(db_session, "ops", "platform_admin")

    started = datetime.now(UTC)
    code, _, err = await cli("teams", "list", "--as", "ops")
    assert code == 0, err
    row = await db_session.scalar(select(AdminSession))
    assert row.user_agent == "coreman-cli (demo-operator@demo-host)"
    # 命令被强行终止时来不及吊销，靠到期兜底
    assert row.expires_at <= datetime.now(UTC) + timedelta(hours=1)
    # 也不能太短：switch-job --wait 600 这样的命令要能跑完
    assert row.expires_at > started + timedelta(minutes=10)


async def test_actor_defaults_to_the_environment_variable(cli, db_session, monkeypatch):
    ops = await add_user(db_session, "ops", "platform_admin")
    alice = await add_user(db_session, "alice")
    monkeypatch.setenv("COREMAN_CLI_USER", "ops")

    async def acted_as(*flags: str) -> object:
        code, _, err = await cli("teams", "list", *flags)
        assert code == 0, err
        return await db_session.scalar(
            select(AdminSession.user_id).order_by(AdminSession.created_at.desc())
        )

    assert await acted_as() == ops.id
    # 两个都给时以命令行上写的为准
    assert await acted_as("--as", "alice") == alice.id
