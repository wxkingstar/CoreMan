"""主流程脚本：清单里的用例要真的跑过，被跳过或被筛掉都不算通过。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CASES = """
import pytest

def test_ok():
    pass

@pytest.mark.parametrize("n", [1, 2])
def test_some(n):
    if n == 2:
        pytest.skip("no")

class TestGroup:
    def test_inner(self):
        pass
"""


def load():
    spec = importlib.util.spec_from_file_location("main_flow", ROOT / "scripts" / "main-flow.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(tmp_path, monkeypatch, capfd, wanted: list[str], *extra: str) -> tuple[int, str]:
    script = load()
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_demo.py").write_text(CASES, encoding="utf-8")
    monkeypatch.setattr(script, "ROOT", tmp_path)
    monkeypatch.setattr(script, "listed", lambda kind: [f"tests/test_demo.py::{w}" for w in wanted])
    options = ["-q", "-p", "no:cacheprovider", "-c", "/dev/null", "--rootdir", str(tmp_path)]
    code = script.run_pytest([*options, *extra])
    return code, capfd.readouterr().out


def test_passes_when_every_listed_test_ran(tmp_path, monkeypatch, capfd) -> None:
    wanted = ["test_ok", "test_some[1]", "TestGroup::test_inner"]
    code, out = run(tmp_path, monkeypatch, capfd, wanted)
    assert code == 0 and "没有跑到" not in out


def test_fails_when_a_listed_test_was_skipped_or_filtered(tmp_path, monkeypatch, capfd) -> None:
    code, out = run(tmp_path, monkeypatch, capfd, ["test_ok", "test_some"])
    assert code == 1 and "tests/test_demo.py::test_some" in out.split("没有跑到")[1]

    code, out = run(tmp_path, monkeypatch, capfd, ["test_ok", "TestGroup::test_inner"], "-k", "ok")
    missed = out.split("没有跑到")[1]
    assert code == 1 and "test_inner" in missed and "test_ok" not in missed


def test_a_failing_test_keeps_the_exit_code_of_pytest(tmp_path, monkeypatch, capfd) -> None:
    code, _ = run(tmp_path, monkeypatch, capfd, ["test_missing"])
    assert code not in (0, 1)
