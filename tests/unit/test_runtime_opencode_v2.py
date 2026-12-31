"""OpenCode 2.x：节点守护进程按 CLI 大版本选命令与环境，OpenCode Go 额度走官方用量接口。"""

import json
import subprocess

import httpx
import pytest

from runtime_daemon import opencode_usage, seats
from runtime_daemon.agent import OperationError
from runtime_daemon.state_mirror import missing_session


def use_generation(monkeypatch, value: int) -> None:
    monkeypatch.setitem(seats._opencode_generation, "value", value)
    monkeypatch.setitem(seats._opencode_generation, "at", float("inf"))


def test_generation_is_read_from_the_version_and_kept_on_failure(monkeypatch):
    monkeypatch.setitem(seats._opencode_generation, "value", 0)
    outputs = iter(["opencode v2.4.0\n", "1.19.5\n", ""])

    def run(cmd, **kwargs):
        assert cmd == ["opencode", "--version"]
        return subprocess.CompletedProcess(cmd, 0, stdout=next(outputs), stderr="")

    monkeypatch.setattr(seats.subprocess, "run", run)
    assert seats.opencode_generation() == 2
    monkeypatch.setitem(seats._opencode_generation, "at", -1e9)  # 缓存过期
    assert seats.opencode_generation() == 1
    monkeypatch.setitem(seats._opencode_generation, "at", -1e9)
    assert seats.opencode_generation() == 1  # 读不到时沿用上次的结果
    monkeypatch.setitem(seats._opencode_generation, "value", 0)
    outputs = iter([""])
    assert seats.opencode_generation() == 2  # 从没读到过：按新版算


def test_v2_commands_run_standalone_and_keep_the_data_directory(monkeypatch, tmp_path):
    env = {"HOME": str(tmp_path), seats.SEAT_HOME_ENV: str(tmp_path / "seat"), "X": "1"}
    use_generation(monkeypatch, 2)
    assert seats.opencode_command("session", "export", "ses_a") == [
        "opencode",
        "session",
        "export",
        "ses_a",
        "--standalone",
    ]
    # 2.x 会把数据目录里的 auth.json 复制进共用的库：席位目录不再当数据目录。
    assert seats.cli_env(env) == {
        "HOME": str(tmp_path),
        "X": "1",
        "OPENCODE_DISABLE_FILEWATCHER": "1",
    }
    assert seats.cli_env({"HOME": str(tmp_path), "OPENCODE_DISABLE_FILEWATCHER": "0"}) == {
        "HOME": str(tmp_path),
        "OPENCODE_DISABLE_FILEWATCHER": "0",
    }
    assert seats.cli_env({"HOME": str(tmp_path), "OPENCODE_FILEWATCHER_DISABLE": "0"}) == {
        "HOME": str(tmp_path),
        "OPENCODE_FILEWATCHER_DISABLE": "0",
    }
    assert seats.opencode_auth_file(env) == tmp_path / "seat/opencode/auth.json"
    use_generation(monkeypatch, 1)
    assert seats.opencode_command("export", "ses_a") == ["opencode", "export", "ses_a"]
    assert seats.cli_env(env)["XDG_DATA_HOME"] == str(tmp_path / "seat")
    assert seats.opencode_auth_file(env) == tmp_path / "seat/opencode/auth.json"
    assert seats.opencode_auth_file({"HOME": str(tmp_path)}) == (
        tmp_path / ".local/share/opencode/auth.json"
    )


def test_missing_session_recognises_both_generations():
    assert missing_session(1, b"", b"\x1b[91mError: \x1b[0mSession not found\n")
    assert missing_session(1, b"", b"Session not found: ses_a\n", "ses_a")
    assert not missing_session(1, b"", b"Session not found: ses_b\n", "ses_a")
    assert not missing_session(1, b"", b"Session not found: ses_a\nmore\n", "ses_a")
    assert not missing_session(0, b"", b"Session not found: ses_a\n", "ses_a")


def test_usage_windows_maps_rolling_and_weekly():
    usage = {
        "rolling": {"status": "ok", "percent": 37, "resetsAt": "2026-12-09T20:00:00Z"},
        "weekly": {"status": "rate-limited", "percent": 100, "resetsAt": "2026-12-14T00:00:00Z"},
        "monthly": {"status": "ok", "percent": 12, "resetsAt": "2027-01-01T00:00:00Z"},
    }
    assert opencode_usage.usage_windows(usage) == {
        "five_hour": {"used_percentage": 37.0, "resets_at": "2026-12-09T20:00:00+00:00"},
        "seven_day": {"used_percentage": 100.0, "resets_at": "2026-12-14T00:00:00+00:00"},
    }
    odd = {"rolling": {"percent": 120, "resetsAt": "soon"}, "weekly": {"percent": True}}
    assert opencode_usage.usage_windows(odd) == {
        "five_hour": {"used_percentage": 100.0, "resets_at": None}
    }
    with pytest.raises(OperationError, match="窗口缺失"):
        opencode_usage.usage_windows({"monthly": {"percent": 3}})


@pytest.fixture
def seat_env(tmp_path):
    seat = tmp_path / "seat"
    (seat / "opencode").mkdir(parents=True)
    (seat / "opencode/auth.json").write_text(
        json.dumps({"opencode-go": {"type": "api", "key": "sk-go-test"}, "other": {"key": "x"}})
    )
    return {"HOME": str(tmp_path), seats.SEAT_HOME_ENV: str(seat)}


def test_go_limits_read_the_usage_endpoint_with_the_seat_key(monkeypatch, seat_env):
    seen = []

    def get(url, headers, timeout):
        seen.append((url, headers))
        body = {"usage": {"rolling": {"percent": 5, "resetsAt": "2026-12-09T20:00:00Z"}}}
        return httpx.Response(200, json=body)

    monkeypatch.setattr(opencode_usage.httpx, "get", get)
    assert opencode_usage.opencode_go_limits(seat_env) == {
        "five_hour": {"used_percentage": 5.0, "resets_at": "2026-12-09T20:00:00+00:00"}
    }
    assert seen == [(opencode_usage.USAGE_URL, {"Authorization": "Bearer sk-go-test"})]


@pytest.mark.parametrize(
    ("status", "message"),
    [(401, "API Key 无效"), (403, "没有 OpenCode Go 订阅"), (500, "HTTP 500")],
)
def test_go_limits_explain_failures(monkeypatch, seat_env, status, message):
    monkeypatch.setattr(
        opencode_usage.httpx, "get", lambda *a, **k: httpx.Response(status, json={})
    )
    with pytest.raises(OperationError, match=message):
        opencode_usage.opencode_go_limits(seat_env)


def test_go_limits_need_a_key(tmp_path):
    with pytest.raises(OperationError, match="没有 OpenCode Go 的 API Key"):
        opencode_usage.opencode_go_limits({"HOME": str(tmp_path)})
