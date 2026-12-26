"""Codex 的登录凭证：跟着当前席位走，令牌剩得太少就不起这一轮。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from runtime_daemon import turn_credentials as creds
from tests.unit.test_assistant_turn_credentials import NOW, jwt, write

FAR = 4_102_444_800.0


def login(directory: Path, account: str) -> Path:
    write(
        directory / "auth.json",
        {"tokens": {"access_token": jwt(FAR), "refresh_token": "r", "account_id": account}},
    )
    return directory


def account(credential: creds.Credential) -> str:
    return json.loads(credential.content or b"")["tokens"]["account_id"]


def test_codex_login_follows_the_active_seat(tmp_path):
    """切过席位还用默认目录的旧账号，额度就算错人；旧账号到期后所有轮次都起不来。"""
    seat = login(tmp_path / "seats" / "second", "seat-account")
    login(tmp_path / ".codex", "default-account")
    # 同一份席位环境里还有 Claude 的目录：两种 AI 不能串。
    env = {"CODEX_HOME": str(seat), "CLAUDE_CONFIG_DIR": str(login(tmp_path / "other", "claude"))}
    assert account(creds.for_provider("codex", env, tmp_path)) == "seat-account"
    assert account(creds.for_provider("codex", {}, tmp_path)) == "default-account"


def test_a_seat_with_an_api_key_uses_it_instead_of_the_login_file(tmp_path):
    login(tmp_path / ".codex", "default-account")
    got = creds.for_provider("codex", {"OPENAI_API_KEY": "key-1"}, tmp_path)
    assert got == creds.Credential(env={"OPENAI_API_KEY": "key-1"})


def test_a_seat_without_a_login_does_not_borrow_the_default_one(tmp_path):
    login(tmp_path / ".codex", "default-account")
    with pytest.raises(creds.Unavailable) as caught:
        creds.for_provider("codex", {"CODEX_HOME": str(tmp_path / "empty")}, tmp_path)
    assert caught.value.code == "credential_missing"


def test_claude_login_defaults_to_the_home_directory(tmp_path):
    write(
        tmp_path / ".claude" / ".credentials.json",
        {"claudeAiOauth": {"accessToken": "home", "expiresAt": FAR * 1000}},
    )
    got = creds.for_provider("claude", {}, tmp_path)
    assert json.loads(got.content or b"")["claudeAiOauth"]["accessToken"] == "home"


def test_codex_needs_half_an_hour_left_on_the_token(tmp_path):
    """沙箱里刷新不了令牌：剩得太少，长一点的对话会在半路断掉。"""
    write(tmp_path / "auth.json", {"tokens": {"access_token": jwt(NOW + 31 * 60)}})
    assert creds.codex(tmp_path, {}, now=NOW).content
    write(tmp_path / "auth.json", {"tokens": {"access_token": jwt(NOW + 29 * 60)}})
    with pytest.raises(creds.Unavailable) as caught:
        creds.codex(tmp_path, {}, now=NOW)
    assert caught.value.code == "credential_expiring"
