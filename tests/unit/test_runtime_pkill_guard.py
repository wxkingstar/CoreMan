import os
import shutil
import subprocess
import sys

import pytest

from runtime_daemon import pkill_guard

pytestmark = pytest.mark.skipif(not shutil.which("pgrep"), reason="needs pgrep")

SLEEP = "import sys, time; print('up', flush=True); time.sleep(60)"


@pytest.fixture
def guard(tmp_path):
    """真的 pgrep、假的 pkill（只记参数），再起一个冒充守护进程的进程。"""
    tag = f"guard{os.getpid()}x"
    daemon = subprocess.Popen(
        [sys.executable, "-c", SLEEP, f"/home/{tag}/daemon"], stdout=subprocess.PIPE
    )
    daemon.stdout.readline()
    tools = tmp_path / "tools"
    tools.mkdir()
    calls = tmp_path / "calls"
    (tools / "pkill").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{calls}"\n')
    (tools / "pkill").chmod(0o755)
    (tools / "pgrep").symlink_to(shutil.which("pgrep"))
    script = tmp_path / "pkill"
    script.write_text(pkill_guard.command_script(daemon.pid, str(tools)))

    def run(*args):
        calls.unlink(missing_ok=True)
        done = subprocess.run(["/bin/sh", str(script), *args], capture_output=True, text=True)
        return done, calls.read_text().splitlines() if calls.exists() else None

    yield tag, run
    daemon.kill()
    daemon.wait()


@pytest.mark.parametrize("signal", [[], ["-9"], ["-KILL"], ["--signal", "TERM"]])
def test_pattern_that_matches_the_daemon_is_refused(guard, signal):
    tag, run = guard
    done, called = run(*signal, "-f", tag)
    assert done.returncode == 2 and called is None
    assert "已拦截" in done.stderr


@pytest.mark.skipif(sys.platform != "darwin", reason="BSD getopt stops at the first pattern")
def test_options_after_the_pattern_become_patterns_on_macos(guard):
    tag, run = guard
    done, called = run("-f", "no such process here", "-u", tag)
    assert done.returncode == 2 and called is None


@pytest.mark.parametrize(
    "args",
    [["-f", "no such [p]rocess here"], ["-9", "-f", "no such [p]rocess"], ["--bad-option"], []],
)
def test_other_calls_reach_the_real_pkill_unchanged(guard, args):
    _tag, run = guard
    done, called = run(*args)
    assert done.returncode == 0
    assert called == (args or [""])


def test_no_wrapper_without_system_pkill(tmp_path):
    assert pkill_guard.command_script(1, str(tmp_path)) is None
