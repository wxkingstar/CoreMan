"""只运行已固定的脚本。非 Linux 测试以固定子进程验证输入、输出和资源回收。"""

import asyncio
import base64
import hashlib
import io
import platform
import shutil
import sys
import tarfile
import threading
from pathlib import Path

import pytest

from runtime_daemon import assistant_skill_run as skills
from runtime_daemon import build, sandbox


def payload():
    buf = io.BytesIO()
    script = b"""
import os, sys
assert sys.argv[1:] == ["--option", "$literal"]
assert "COREMAN_NODE_TOKEN" not in os.environ
assert "CLAUDE_CONFIG_DIR" not in os.environ
assert "ACCESS_TOKEN" in os.environ
print("done")
"""
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, data in (("SKILL.md", b"---\nname: report\n---\n"), ("tools/run.py", script)):
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    data = buf.getvalue()
    return {
        "release_id": "12345678-abcd-1234-1234-123456789abc",
        "name": "report",
        "archive": base64.b64encode(data).decode(),
        "sha256": hashlib.sha256(data).hexdigest(),
        "entrypoint": "tools/run.py",
        "args": ["--option", "$literal"],
        "domains": ["api.example.com"],
        "env": {"ACCESS_TOKEN": "synthetic-test-only"},
    }


@pytest.mark.parametrize(
    "change",
    [
        {"sha256": "f" * 64},
        {"release_id": "invalid"},
        {"name": "another"},
        {"archive": "invalid"},
        {"entrypoint": "tools/../run.py"},
        {"entrypoint": "tools/missing.py"},
        {"entrypoint": "tools/run.sh"},
        {"args": "bad"},
        {"args": ["x\0"]},
        {"args": ["x"] * 65},
        {"args": ["x" * 8193]},
        {"domains": ["127.0.0.1"]},
        {"domains": ["*.example.com"]},
        {"domains": ["example.com:8443"]},
        {"domains": ["localhost"]},
        {"env": {"COREMAN_BOT_KEY": "x"}},
        {"env": {"BOT_TOKEN_TEST": "x"}},
        {"env": {"CUSTOM_PROXY": "x"}},
        {"env": {"KEY": "x" * 16001}},
        {"env": {f"K{idx}": "x" * 16000 for idx in range(7)}},
        {"env": {"KEY": "\0"}},
    ],
)
def test_invalid_requests_never_launch(monkeypatch, change):
    monkeypatch.setattr(skills, "_execute", lambda *_a: pytest.fail("unexpected execution"))
    assert skills.run(payload() | change, None) == {"error": "skill_failed"}


def test_cancel_before_start_and_missing_bwrap(monkeypatch):
    stop = threading.Event()
    stop.set()
    assert skills.run(payload(), stop) == {"error": "cancelled"}
    monkeypatch.setattr(skills.shutil, "which", lambda _: None)
    assert skills.run(payload(), None) == {"error": "skill_failed"}


def test_skill_mounts_and_network_are_separate_from_the_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(skills.shutil, "which", lambda _: "/usr/bin/bwrap")
    argv = skills._argv(tmp_path / "package", tmp_path / "run")
    assert "--unshare-all" in argv and "--share-net" not in argv
    assert "--die-with-parent" in argv and "--remount-ro" in argv
    assert "--bind" not in argv and "--setenv" not in argv
    assert "/files" not in argv and "/work" not in argv and "/turn/config" not in argv
    assert "/usr" not in argv and "/proc" not in argv and "/etc/ssl" not in argv
    assert str(tmp_path / "package") in argv and "/skill" in argv
    assert sandbox.INSIDE["run"] in argv
    assert "/bridge.py" in argv and "/entry.py" in argv
    policy = skills._policy(payload()["domains"])
    assert policy.allowed == {("api.example.com", 443)} and policy.public_only
    assert not policy.upstream and not skills._policy([]).allowed
    files = build.source_files(build.ROOT)
    assert Path(skills.__file__) in files
    assert Path(skills.__file__).with_name("skill_entry.py") in files


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("print('ok')", {"ok": True, "output": "ok\n"}),
        ("print(x)", {"error": "sensitive_output"}),
        ("print(x,file=sys.stderr);sys.exit(9)", {"error": "skill_failed"}),
        ("print('a'*500000)", {"error": "output_too_large"}),
        ("import time; time.sleep(10)", {"error": "skill_timeout"}),
    ],
)
def test_bounded_process_and_cleanup(monkeypatch, body, expected, caplog):
    locations = []

    def fake_command(package, run_dir):
        locations.extend([package, run_dir])
        assert (package / "tools/run.py").is_file()
        assert (run_dir / sandbox.EGRESS_SOCKET).is_socket()
        # 固定程序代替 bwrap，不执行测试包里的代码。
        source = (
            "import json,os,sys\n"
            "assert 'ACCESS_TOKEN' not in os.environ\n"
            "assert 'COREMAN_NODE_TOKEN' not in os.environ\n"
            "assert os.environ['HTTPS_PROXY'].startswith('http://127.0.0.1:')\n"
            "request=json.load(sys.stdin)\n"
            "assert request['entrypoint']=='tools/run.py'\n"
            "assert request['args']==['--option','$literal']\n"
            "x=request['env']['ACCESS_TOKEN']\n"
        )
        return [sys.executable, "-I", "-c", source + body]

    monkeypatch.setenv("COREMAN_NODE_TOKEN", "should-not-inherit")
    monkeypatch.setattr(skills, "_argv", fake_command)
    monkeypatch.setattr(skills, "TIMEOUT", 1)
    assert skills.run(payload(), None) == expected
    assert locations and not any(p.exists() for p in locations)
    assert "synthetic-test-only" not in caplog.text


def test_child_exits_before_reading_request(monkeypatch, caplog):
    monkeypatch.setattr(skills, "_argv", lambda *_: [sys.executable, "-I", "-c", "exit(1)"])
    request = payload() | {"env": {f"KEY{i}": "值" * 5000 for i in range(6)}}
    assert skills.run(request, None) == {"error": "skill_failed"}
    assert "exception was never retrieved" not in caplog.text


@pytest.mark.skipif(
    platform.system() != "Linux" or not shutil.which("bwrap"), reason="requires Linux bubblewrap"
)
def test_real_skill_isolated_execution():
    assert asyncio.run(skills.probe())
    assert skills.run(payload(), None) == {"ok": True, "output": "done\n"}
