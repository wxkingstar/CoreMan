import base64

import pytest

from coreman.cli import main
from coreman.core.config import reset_settings_cache

PASSWORD = "pass-1234-bootstrap"


def _env(monkeypatch: pytest.MonkeyPatch, *, bootstrap: bool) -> None:
    base = {
        "DATABASE_URL": "postgresql+asyncpg://u:p@localhost:5432/coreman",
        "PUBLIC_BASE_URL": "http://testserver",
        "MASTER_KEY": base64.b64encode(b"\x07" * 32).decode(),
        "SESSION_SECRET": "s" * 32,
    }
    for key, value in base.items():
        monkeypatch.setenv(key, value)
    if bootstrap:
        monkeypatch.setenv("BOOTSTRAP_ADMIN_USERNAME", "admin")
        monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", PASSWORD)
    else:
        monkeypatch.delenv("BOOTSTRAP_ADMIN_USERNAME", raising=False)
        monkeypatch.delenv("BOOTSTRAP_ADMIN_PASSWORD", raising=False)
    reset_settings_cache()


def test_setup_info_prints_login(monkeypatch: pytest.MonkeyPatch, capsys) -> None:  # type: ignore[no-untyped-def]
    _env(monkeypatch, bootstrap=True)
    assert main(["setup-info"]) == 0
    out = capsys.readouterr().out
    assert "管理台：http://testserver/" in out
    assert "用户名：admin" in out
    assert f"密码：{PASSWORD}" in out


def test_setup_info_without_bootstrap(monkeypatch: pytest.MonkeyPatch, capsys) -> None:  # type: ignore[no-untyped-def]
    _env(monkeypatch, bootstrap=False)
    assert main(["setup-info"]) == 1
    assert "未配置引导管理员" in capsys.readouterr().out
