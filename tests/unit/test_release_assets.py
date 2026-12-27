"""发布到 Release 上的附件：每日发布脚本靠「四个平台各三个文件，外加 compose.yaml 和 SHA256SUMS」
判断一个版本有没有发完（web/scripts/github-releases.mjs），少传一个，那个版本就会被反复重建。"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

from runtime_daemon import build
from tests.unit.test_runtime_bundle import source_tree

ROOT = Path(__file__).resolve().parents[2]
REAL_RUN = subprocess.run
# 与 web/tests/dailyReleaseScript.spec.ts 的 ASSETS 是同一份名单：
# 平台或文件变了，两边和脚本里的数要一起改
ASSETS = {
    f"coreman-runtime-{platform}.tar.gz{suffix}"
    for platform in ("linux-amd64", "linux-arm64", "darwin-amd64", "darwin-arm64")
    for suffix in ("", ".sha256", ".manifest.json")
} | {"compose.yaml", "SHA256SUMS"}

FAKE_DOCKER = """#!/usr/bin/env bash
case "$1" in
  create) echo container-1 ;;
  cp) cp -R "$BUNDLES/." "$3" ;;
esac
"""
FAKE_GH = f"""#!{sys.executable}
import json, os, sys
with open(os.environ["GH_CALLS"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
"""


def build_bundles(monkeypatch, root: Path, output: Path) -> None:
    """和镜像构建一样不指定平台跑一遍 build.py，只把 pip 下载和 Go 编译换成占位。"""

    def fake_run(command, **kwargs):
        if command[1:3] == ["-m", "pip"]:
            Path(command[command.index("-d") + 1]).mkdir()
        elif command[:2] == ["go", "build"]:
            Path(command[command.index("-o") + 1]).write_bytes(b"driver")
        else:
            return REAL_RUN(command, **kwargs)
        return subprocess.CompletedProcess(command, 0)

    with monkeypatch.context() as patch:
        patch.setattr(build, "ROOT", root)
        patch.setattr(subprocess, "run", fake_run)
        patch.setattr(sys, "argv", ["build.py", "--output", str(output)])
        build.main()


def test_release_carries_exactly_the_files_that_mark_a_version_as_done(tmp_path, monkeypatch):
    bundles = tmp_path / "bundles"
    build_bundles(monkeypatch, source_tree(tmp_path / "src"), bundles)

    checkout, bin_dir, calls = tmp_path / "checkout", tmp_path / "bin", tmp_path / "gh.jsonl"
    shutil.copytree(ROOT / "deploy/quickstart", checkout / "deploy/quickstart")
    bin_dir.mkdir()
    for name, script in (("docker", FAKE_DOCKER), ("gh", FAKE_GH)):
        (bin_dir / name).write_text(script)
        (bin_dir / name).chmod(0o755)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "BUNDLES": str(bundles),
        "GH_CALLS": str(calls),
        "GITHUB_REPOSITORY": "demo/coreman",
        "TAG": "v1.0.5",
    }
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    for step in workflow["jobs"]["runtime-bundles"]["steps"]:
        if "run" not in step:
            continue
        # macOS 自带的 bash 3.2 不认 ${X,,}，仓库所有者先换成小写的固定值
        script = step["run"].replace("${GITHUB_REPOSITORY_OWNER,,}", "demo")
        done = REAL_RUN(
            ["bash", "-c", script], cwd=checkout, env=env, capture_output=True, text=True
        )
        assert done.returncode == 0, done.stdout + done.stderr

    # 附件传完才标成最新，否则 releases/latest 的下载链接会先失效一段时间
    upload, mark_latest = [
        args for args in map(json.loads, calls.read_text().splitlines()) if args[1] != "view"
    ]
    assert upload[:3] == ["release", "upload", "v1.0.5"]
    assert mark_latest[:3] == ["release", "edit", "v1.0.5"] and "--latest" in mark_latest
    uploaded = [Path(arg).name for arg in upload if arg.startswith("dist/")]
    assert sorted(uploaded) == sorted(ASSETS)
    # 校验表覆盖使用者会下载的每个安装包和 compose.yaml
    sums = (checkout / "dist/SHA256SUMS").read_text().splitlines()
    assert {line.split()[1] for line in sums} == {
        name for name in ASSETS if name.endswith((".tar.gz", ".yaml"))
    }
