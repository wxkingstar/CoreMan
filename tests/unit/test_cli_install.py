"""成员按文档 `uv tool install` 装的是现打的包：入口、包里的文件、用到的库都按装好的样子测。

测试环境里项目是可编辑安装、还多装了开发依赖，直接跑源码看不出漏打包、漏声明依赖。
"""

from __future__ import annotations

import importlib.metadata as metadata
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]

# 照 console_script 的样子执行入口；不是项目声明的依赖带来的库一律当作没装。
RUN = """
import importlib, importlib.abc, json, sys
site, hidden, module, name, *argv = json.loads(sys.argv[1])
class Hidden(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname.partition(".")[0] in hidden:
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
sys.meta_path.insert(0, Hidden())
sys.argv = ["coreman", *argv]
found = importlib.import_module(module)
assert found.__file__.startswith(site), found.__file__
sys.exit(getattr(found, name)())
"""


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _undeclared(requires: list[str]) -> list[str]:
    """装了、但不在声明的依赖（含它们的依赖）里的库的顶层模块名。"""
    wanted: set[tuple[str, str]] = set()
    waiting = [Requirement(line) for line in requires]
    while waiting:
        need = waiting.pop()
        for extra in ("", *need.extras):
            key = (_normal(need.name), extra)
            if key in wanted:
                continue
            wanted.add(key)
            try:
                lines = metadata.requires(need.name) or []
            except metadata.PackageNotFoundError:
                continue  # 只在别的系统上才要的
            more = [Requirement(line) for line in lines]
            waiting += [
                item for item in more if not item.marker or item.marker.evaluate({"extra": extra})
            ]
    names = {name for name, _ in wanted} | {"coreman"}
    return sorted(
        module
        for module, owners in metadata.packages_distributions().items()
        if not names & {_normal(owner) for owner in owners}
    )


@pytest.fixture(scope="module")
def installed(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """打成包再解开；返回装好的目录。"""
    uv = os.environ.get("UV") or shutil.which("uv")
    if uv is None:
        pytest.skip("needs uv")
    out = tmp_path_factory.mktemp("wheel")
    build = [uv, "build", "--wheel", "--out-dir", str(out), str(ROOT)]
    # 装这个项目时用过的构建工具在缓存里，不用联网；缓存清掉了才去下载。
    done = subprocess.run([*build, "--offline"], capture_output=True, text=True, timeout=120)
    if done.returncode:
        done = subprocess.run(build, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    (wheel,) = out.glob("coreman-*.whl")
    site = tmp_path_factory.mktemp("site")
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(site)
    return site


@pytest.fixture(scope="module")
def coreman(installed: Path, tmp_path_factory: pytest.TempPathFactory):  # type: ignore[no-untyped-def]
    """像成员那样执行装好的 `coreman`。"""
    (info,) = metadata.distributions(name="coreman", path=[str(installed)])
    commands = {item.name: item for item in info.entry_points.select(group="console_scripts")}
    hidden = _undeclared(info.requires or [])
    home = tmp_path_factory.mktemp("home")

    def run(*argv: str) -> subprocess.CompletedProcess[str]:
        assert list(commands) == ["coreman"]
        entry = commands["coreman"]
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "PYTHONPATH": str(installed),
            "PYTHONDONTWRITEBYTECODE": "1",
            "COREMAN_CONFIG_DIR": str(home / "config"),
        }
        call = json.dumps([str(installed), hidden, entry.module, entry.attr, *argv])
        return subprocess.run(
            [sys.executable, "-c", RUN, call],
            cwd=home,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    return run


def test_package_carries_every_file_the_program_reads(installed: Path) -> None:
    """文档页、网页模板、图标名单不是代码，最容易漏打包。"""

    def files(root: Path) -> set[str]:
        found = {path.relative_to(root) for path in (root / "coreman").rglob("*") if path.is_file()}
        return {
            path.as_posix()
            for path in found
            if "__pycache__" not in path.parts and not path.name.startswith(".")
        }

    packed = files(installed)
    assert files(ROOT) - packed == set()
    assert "coreman/docs_site/pages/coreman-cli.md" in packed


@pytest.mark.parametrize(
    ("argv", "code", "said"),
    [
        (["--help"], 0, ["contact-sync", "login"]),
        (["login", "--help"], 0, ["--server", "--no-browser"]),
        # 没登录过就用：说清楚要先登录，不是报缺了什么库。
        (["whoami"], 1, ["coreman login"]),
    ],
)
def test_installed_command_runs_without_development_packages(coreman, argv, code, said) -> None:  # type: ignore[no-untyped-def]
    done = coreman(*argv)
    assert "Traceback" not in done.stderr, done.stderr
    assert done.returncode == code
    for words in said:
        assert words in done.stdout + done.stderr


def test_undeclared_packages_are_really_hidden() -> None:
    """上一条的前提：开发依赖带来的库在那个环境里确实用不了，声明过的不受影响。"""
    declared = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    hidden = _undeclared(declared)
    assert {"pytest", "respx", "hypothesis"} <= set(hidden)
    assert not {"httpx", "fastapi", "yaml", "pydantic_core"} & set(hidden)
