"""管理命令：平台应用改一项不动其余、连通测试的结果反映在退出码上、立即同步通讯录。"""

from __future__ import annotations

import asyncio
import base64
import json

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.cli import main
from coreman.core.contacts import runner
from coreman.core.contacts.types import Directory, DirectoryDept, DirectoryUser
from coreman.core.crypto import Cipher
from coreman.core.db.models import ContactSyncRun, PlatformApp, User
from coreman.core.platforms import wecom
from tests.api.conftest import MASTER_KEY
from tests.api.test_admin_cli import add_user

CIPHER = Cipher(base64.b64decode(MASTER_KEY))


@pytest.fixture
def cli(api_settings, db_engine, capsys):  # type: ignore[no-untyped-def]
    """同 test_admin_cli：在另一个线程里跑命令，返回退出码与输出。"""

    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


async def _app(session: AsyncSession, **fields: object) -> PlatformApp:
    row = PlatformApp(
        platform="wecom",
        name="企微应用",
        capabilities=["contact_sync", "callback"],
        corp_id="ww_demo",
        app_id="1000002",
        secret_enc=CIPHER.encrypt("app-secret-value", "platform_apps.secret_enc"),
        callback_token_enc=CIPHER.encrypt("token-value", "platform_apps.callback_token_enc"),
        callback_aes_key_enc=CIPHER.encrypt("aes-key-value", "platform_apps.callback_aes_key_enc"),
        extra={"region": "demo"},
        **fields,
    )
    session.add(row)
    await session.commit()
    return row


def _stored(row: PlatformApp) -> dict[str, object]:
    """库里现在存的整份配置，密钥解开比。"""
    secrets = {}
    for field in ("secret", "callback_token", "callback_aes_key"):
        sealed = getattr(row, f"{field}_enc")
        secrets[field] = CIPHER.decrypt(sealed, f"platform_apps.{field}_enc") if sealed else None
    plain = ("platform", "name", "capabilities", "corp_id", "app_id", "extra", "enabled")
    return {field: getattr(row, field) for field in plain} | secrets


async def test_changing_one_app_field_keeps_everything_else(cli, db_session, tmp_path):
    await add_user(db_session, "ops", "platform_admin")
    row = await _app(db_session, enabled=False)
    expected = _stored(row)
    assert expected["enabled"] is False and expected["callback_aes_key"] == "aes-key-value"

    async def change(*options: str, **now: object) -> None:
        code, out, err = await cli("apps", "set", str(row.id)[:8], *options, "--as", "ops")
        assert code == 0, err
        assert not any(value in out for value in ("app-secret", "token-value", "aes-key"))
        await db_session.refresh(row)
        expected.update(now)
        assert _stored(row) == expected

    # 停用着的应用改个名字：不会被重新打开，回调的两个密钥都还在。
    await change("--name", "企微应用二", name="企微应用二")
    key = tmp_path / "aes"
    key.write_text("new-aes-key-value\n", encoding="utf-8")
    await change("--callback-aes-key-file", str(key), callback_aes_key="new-aes-key-value")
    await change("--corp-id", "ww_other", corp_id="ww_other")
    await change("--enabled", "on", enabled=True)


async def test_app_connection_check_reports_through_the_exit_code(cli, db_session, monkeypatch):
    await add_user(db_session, "ops", "platform_admin")
    await _app(db_session)
    used: list[tuple[str, str]] = []
    failure: list[Exception] = []

    async def get_token(self: wecom.WeComClient, *, force: bool = False) -> str:
        used.append((self._corp_id, self._secret))
        if failure:
            raise failure[0]
        return "T"

    monkeypatch.setattr(wecom.WeComClient, "get_token", get_token)
    code, out, err = await cli("apps", "test", "企微应用", "--as", "ops")
    assert code == 0 and "企微应用：通过" in out, err
    assert used == [("ww_demo", "app-secret-value")]

    # 换错密钥时脚本要能从退出码看出来，屏幕上写明原因。
    failure.append(wecom.WeComError(40001, "invalid credential"))
    code, out, _ = await cli("apps", "test", "企微应用", "--as", "ops")
    assert code == 1 and "企微应用：未通过" in out and "40001" in out
    code, out, _ = await cli("apps", "test", "企微应用", "--json", "--as", "ops")
    assert code == 1 and json.loads(out)["ok"] is False


async def test_sync_now_finishes_and_its_record_can_be_read(cli, db_session, monkeypatch):
    ops = await add_user(db_session, "ops", "platform_admin")
    row = await _app(db_session)

    async def fetch(client: object) -> Directory:
        return Directory(
            "wecom",
            [DirectoryDept("1", None, "公司", 1)],
            [DirectoryUser("a", "艾琳", ["1"], "1", None, None, None, None, True, {})],
        )

    monkeypatch.setattr(runner, "fetch_wecom_directory", fetch)
    code, out, err = await cli("apps", "sync", "企微应用", "--as", "ops")
    assert code == 0 and "已开始同步 企微应用" in out, err
    run = await db_session.scalar(select(ContactSyncRun))
    assert run is not None and f"记录 {run.id}" in out
    assert run.platform_app_id == row.id and run.triggered_by == ops.id
    # 同步在命令自己的进程里跑：退出前要等它做完，不能留下一条永远「进行中」的记录。
    assert run.status == "success" and run.finished_at is not None
    assert await db_session.scalar(select(User.id).where(User.display_name == "艾琳"))

    code, out, err = await cli("apps", "run-show", str(run.id), "--as", "ops")
    assert code == 0, err
    shown = [line.split() for line in out.splitlines()]
    for line in (["记录", str(run.id)], ["状态", "success"], ["触发人", str(ops.id)]):
        assert line in shown
    code, out, err = await cli("apps", "runs", "企微应用", "--json", "--as", "ops")
    assert code == 0 and [r["id"] for r in json.loads(out)] == [run.id], err

    # 停用的应用不能同步，原因照实报出来。
    row.enabled = False
    await db_session.commit()
    code, _, err = await cli("apps", "sync", "企微应用", "--as", "ops")
    assert code == 1 and "未启用" in err
    assert len(list(await db_session.scalars(select(ContactSyncRun.id)))) == 1
