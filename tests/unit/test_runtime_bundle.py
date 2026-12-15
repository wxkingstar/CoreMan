"""发布包源码摘要：构建脚本与下发接口必须算出同一个摘要，过期的发布包不能下发。"""

import importlib.util
import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import runtime_daemon
from coreman.core.runtime_nodes import bundle
from runtime_daemon import build

REPO = Path(__file__).resolve().parents[2]


def test_build_script_and_api_agree_on_the_repository_digest():
    files = build.source_manifest(REPO)
    assert files == bundle.source_manifest(REPO)
    assert build.source_digest(files) == bundle.source_digest(files)
    assert "runtime_daemon/daemon.py" in files and "runtime_daemon/drivers/go.mod" in files
    assert not any(name.endswith("_test.go") for name in files)


def fake_tree(root: Path) -> None:
    daemon = root / "runtime_daemon"
    (daemon / "drivers/cmd/relay-x/testdata").mkdir(parents=True)
    (daemon / "drivers/.cache").mkdir()
    (daemon / "daemon.py").write_text("daemon")
    (daemon / "requirements.txt").write_text("httpx")
    (daemon / "drivers/go.mod").write_text("module x")
    (daemon / "drivers/cmd/relay-x/main.go").write_text("package main")
    (daemon / "drivers/cmd/relay-x/main_test.go").write_text("package main")
    (daemon / "drivers/cmd/relay-x/testdata/case.json").write_text("{}")
    (daemon / "drivers/.cache/state").write_text("x")


def test_digest_follows_shipped_sources_only(tmp_path):
    fake_tree(tmp_path)
    files = bundle.source_manifest(tmp_path)
    assert sorted(files) == [
        "runtime_daemon/daemon.py",
        "runtime_daemon/drivers/cmd/relay-x/main.go",
        "runtime_daemon/drivers/go.mod",
        "runtime_daemon/requirements.txt",
    ]
    before = bundle.source_digest(files)
    (tmp_path / "runtime_daemon/drivers/cmd/relay-x/main_test.go").write_text("changed")
    assert bundle.source_digest(bundle.source_manifest(tmp_path)) == before
    (tmp_path / "runtime_daemon/drivers/cmd/relay-x/main.go").write_text("changed")
    assert bundle.source_digest(bundle.source_manifest(tmp_path)) != before


def test_stale_bundle_detection(tmp_path):
    archive = tmp_path / "dist/coreman-runtime-linux-amd64.tar.gz"
    archive.parent.mkdir()
    archive.write_bytes(b"bundle")
    # 镜像内：没有源码树，不校验。
    assert bundle.stale_bundle_reason(tmp_path, archive) is None
    fake_tree(tmp_path)
    missing = bundle.stale_bundle_reason(tmp_path, archive)
    assert missing and "build.py" in missing
    digest = bundle.source_digest(bundle.source_manifest(tmp_path))
    manifest = bundle.manifest_path(archive)
    manifest.write_text(json.dumps({"source_digest": digest}))
    assert bundle.stale_bundle_reason(tmp_path, archive) is None
    (tmp_path / "runtime_daemon/daemon.py").write_text("newer")
    stale = bundle.stale_bundle_reason(tmp_path, archive)
    assert stale and "摘要不一致" in stale and "build.py" in stale


# ---- 发布包记下源码提交号，节点报告的版本带上它：节点列表里看得出各节点装的是哪次构建 ----

REVISION = "0123456789abcdef0123456789abcdef01234567"
REAL_RUN = subprocess.run


def git(cwd: Path, *args: str) -> str:
    return REAL_RUN(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def source_tree(root: Path) -> Path:
    """build.py 打包用到的最小源码树；__init__.py 是仓库里真实的那份。"""
    daemon = root / "runtime_daemon"
    (daemon / "drivers").mkdir(parents=True)
    shutil.copy2(REPO / "runtime_daemon/__init__.py", daemon / "__init__.py")
    (daemon / "requirements.txt").write_text("httpx")
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        (root / name).write_text("x")
    for name in ("LICENSE", "SOURCE.json"):
        (daemon / "drivers" / name).write_text("x")
    return root


def built_version(monkeypatch, root: Path, *args: str) -> str:
    """在 root 上跑一遍 build.py（pip 下载与 Go 编译换成占位），返回装上这个包的节点报告的版本。"""

    def fake_run(command, **kwargs):
        if command[1:3] == ["-m", "pip"]:
            Path(command[command.index("-d") + 1]).mkdir()
        elif command[:2] == ["go", "build"]:
            Path(command[command.index("-o") + 1]).write_bytes(b"driver")
        else:
            return REAL_RUN(command, **kwargs)
        return subprocess.CompletedProcess(command, 0)

    out, release = root.parent / "dist", root.parent / "release"
    monkeypatch.setattr(build, "ROOT", root)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        sys, "argv", ["build.py", "--output", str(out), "--target", "linux-amd64", *args]
    )
    build.main()
    shutil.rmtree(release, ignore_errors=True)
    with tarfile.open(out / "coreman-runtime-linux-amd64.tar.gz") as archive:
        archive.extractall(release, filter="data")
    spec = importlib.util.spec_from_file_location(
        "bundled_runtime_daemon", release / "runtime_daemon/__init__.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.__version__


def test_bundle_version_carries_the_revision_passed_to_the_build(tmp_path, monkeypatch):
    # 镜像构建阶段没有 .git，提交号由 --revision 传入。
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = source_tree(tmp_path / "src")
    plain = runtime_daemon.__version__
    # 从源码直接跑（没经过 build.py）：没有发布包清单，只有纯版本号。
    assert "+" not in plain
    assert built_version(monkeypatch, root, "--revision", REVISION) == f"{plain}+{REVISION[:12]}"
    dirty = built_version(monkeypatch, root, "--revision", REVISION + "-dirty")
    assert dirty == f"{plain}+{REVISION[:12]}-dirty"


def test_bundle_built_outside_git_keeps_the_plain_version(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = source_tree(tmp_path / "src")
    assert build.source_revision(root) == ""
    assert built_version(monkeypatch, root) == runtime_daemon.__version__
    # 构建参数没传时的占位值不是提交号，同样不带后缀。
    assert built_version(monkeypatch, root, "--revision", "unknown") == runtime_daemon.__version__
    # 构建机没装 git 也不报错。
    monkeypatch.setenv("PATH", str(tmp_path / "no-git-here"))
    assert build.source_revision(root) == ""


def test_bundle_built_in_git_uses_the_last_commit_that_changed_the_daemon(tmp_path, monkeypatch):
    root = source_tree(tmp_path / "src")
    git(root, "init", "-q")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "daemon")
    daemon_commit = git(root, "rev-parse", "HEAD")
    # 之后只改了别处的提交不改变安装包的提交号：同一份守护进程源码，版本就相同。
    (root / "README.md").write_text("server only")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "elsewhere")
    assert git(root, "rev-parse", "HEAD") != daemon_commit
    assert build.source_revision(root) == daemon_commit
    plain = runtime_daemon.__version__
    assert built_version(monkeypatch, root) == f"{plain}+{daemon_commit[:12]}"
    # 守护进程目录里有没提交的改动（改了已有文件，或多了新文件）：标成 -dirty。
    (root / "runtime_daemon/requirements.txt").write_text("changed")
    assert build.source_revision(root) == daemon_commit + "-dirty"
    assert built_version(monkeypatch, root) == f"{plain}+{daemon_commit[:12]}-dirty"
    git(root, "checkout", "-q", "--", "runtime_daemon/requirements.txt")
    (root / "runtime_daemon/extra.py").write_text("")
    assert build.source_revision(root) == daemon_commit + "-dirty"
