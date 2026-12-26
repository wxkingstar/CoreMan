"""install.sh 不肯装的情形：说清原因、不留东西、不动原来的 Runtime；装好没上线时保留安装。

脚本真的跑，安装包从本机假平台下载；建虚拟环境与装依赖换成占位（真的一条在
test_runtime_daemon_install.py）。
"""

import base64
import fcntl
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.runtime_daemon_support import https_server, make_bundle, make_pki, release_files

ROOT = Path(__file__).resolve().parents[2]

FAKE_VENV = f"""
import pathlib, sys
python = pathlib.Path(sys.argv[1]) / "bin/python"
python.parent.mkdir(parents=True)
python.write_text('#!/bin/sh\\n[ "$2" = pip ] && exit 0\\nexec "{sys.executable}" "$@"\\n')
python.chmod(0o700)
"""

# 服务已注册、配置已写好，但没等到上线（install_service 的 EXIT_NOT_CONFIRMED）。
UNCONFIRMED_INSTALL_SERVICE = """
import argparse, pathlib, shutil, sys
parser = argparse.ArgumentParser()
parser.add_argument("--config", type=pathlib.Path)
parser.add_argument("--staged-config")
parser.add_argument("--retire", type=pathlib.Path)
args = parser.parse_args()
if args.retire:
    args.retire.mkdir()
    args.config.rename(args.retire / "config.json")
    sys.exit(0)
shutil.copy(args.staged_config, args.config)
sys.exit(3)
"""


class Installer:
    def __init__(self, tmp_path: Path, platform_server: SimpleNamespace) -> None:
        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.projects = tmp_path / "projects"
        self.install = self.home / ".local/share/coreman-runtime"
        self.server = platform_server
        self.server.respond = self.respond
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        (self.bin / "python3").symlink_to(sys.executable)
        self.site = tmp_path / "site"
        self.site.mkdir()
        (self.site / "venv.py").write_text(FAKE_VENV)
        (self.site / "ensurepip.py").write_text("")
        self.bundle = make_bundle(release_files(UNCONFIRMED_INSTALL_SERVICE))
        self.checksum: str | None = None
        self.path = f"{self.bin}:/usr/bin:/bin"
        self.downloads: list[str] = []

    def pretend(self, source: str) -> None:
        """在脚本开始之前改掉解释器看到的本机情况（系统、版本、缺少的模块）。"""
        (self.site / "sitecustomize.py").write_text("import platform, sys\n" + source)

    def respond(self, path):
        self.downloads.append(path)
        checksum = self.checksum
        if checksum is None:
            checksum = hashlib.sha256(self.bundle).hexdigest()
        return 200, {"X-SHA256": checksum}, self.bundle

    def run(self, *args, workspace_root=None):
        payload = {
            "api_url": self.server.url,
            "install_token": "link.token",
            "workspace_root": str(workspace_root or self.projects),
            "ca_pem": self.server.ca_pem,
        }
        encoded = base64.b64encode(json.dumps(payload).encode()).decode()
        script = self.tmp / "install.sh"
        source = (ROOT / "runtime_daemon/install.sh").read_text()
        script.write_text(source.replace("__COREMAN_CONFIG__", encoded))
        return subprocess.run(
            ["/bin/sh", str(script), *args],
            cwd=self.tmp,
            env={
                "HOME": str(self.home),
                "PATH": self.path,
                "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
                "PYTHONPATH": str(self.site),
            },
            capture_output=True,
            text=True,
            timeout=120,
        )

    def existing_runtime(self) -> dict:
        self.install.mkdir(parents=True)
        config = {"api_url": "https://old.example.com", "node_id": "old-node-id"}
        (self.install / "config.json").write_text(json.dumps(config))
        (self.install / "runtime.log").write_text("old log")
        return config

    def backups(self) -> list[Path]:
        return sorted(self.install.parent.glob("coreman-runtime.bak-*"))


@pytest.fixture(scope="module")
def platform_server(tmp_path_factory):
    """本机假平台，整个文件共用一个；每条用例换上自己的应答。"""
    pki = make_pki(tmp_path_factory.mktemp("pki"))
    server = SimpleNamespace(ca_pem=pki.ca_pem, respond=None)
    with https_server(pki, lambda path: server.respond(path)) as port:
        server.url = f"https://127.0.0.1:{port}"
        yield server


@pytest.fixture
def installer(tmp_path, platform_server):
    return Installer(tmp_path, platform_server)


def refused(result, message):
    assert result.returncode != 0
    assert message in result.stderr and "Traceback" not in result.stderr, result.stderr


# ---- 本机不满足条件：什么都不建、不下载 ----


@pytest.mark.parametrize(
    "machine,message",
    [
        ("sys.version_info = (3, 9, 18)", "需要 Python 3.10 或以上版本"),
        ("sys.modules['venv'] = None", "请先安装 python3-venv"),
        ("sys.modules['ensurepip'] = None", "请先安装 python3-venv"),
        (
            "platform.system = lambda: 'Windows'\nplatform.machine = lambda: 'x86_64'",
            "目前支持 Linux/macOS 的 amd64 与 arm64",
        ),
        (
            "platform.system = lambda: 'Linux'\nplatform.machine = lambda: 'riscv64'",
            "目前支持 Linux/macOS 的 amd64 与 arm64",
        ),
    ],
    ids=["old-python", "no-venv", "no-ensurepip", "windows", "riscv"],
)
def test_an_unsuitable_machine_is_told_what_to_do(installer, machine, message):
    installer.pretend(machine)
    refused(installer.run(), message)
    assert not installer.projects.exists() and not list(installer.home.iterdir())
    assert installer.downloads == []


def test_a_machine_without_python_is_told_to_install_it(installer):
    installer.path = str(installer.tmp / "empty")
    refused(installer.run(), "需要 Python 3.10+；请安装后重新运行此命令。")
    assert not list(installer.home.iterdir())


# ---- 目录 ----


@pytest.mark.parametrize("root", ["/", "projects", "{tmp}/a/../projects"])
def test_an_unusable_workspace_root_is_refused(installer, root):
    refused(installer.run(workspace_root=root.format(tmp=installer.tmp)), "项目主目录无效")
    assert not installer.projects.exists() and not list(installer.home.iterdir())
    assert installer.downloads == []


def test_symlinked_directories_are_refused(installer):
    elsewhere = installer.tmp / "elsewhere"
    elsewhere.mkdir(mode=0o755)
    (elsewhere / "notes.txt").write_text("keep")
    installer.projects.symlink_to(elsewhere)
    refused(installer.run(), "项目主目录不能是符号链接")
    installer.projects.unlink()
    installer.install.parent.mkdir(parents=True)
    installer.install.symlink_to(elsewhere)
    refused(installer.run(), "安装目录不能是符号链接")
    # 软链指向的目录是别人的：不改权限、不往里写。
    assert [p.name for p in elsewhere.iterdir()] == ["notes.txt"]
    assert elsewhere.stat().st_mode & 0o777 == 0o755
    assert installer.downloads == []


def test_only_one_installation_runs_at_a_time(installer):
    config = installer.existing_runtime()
    with (installer.install / "install.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        refused(installer.run("--replace"), "另一个安装、升级或卸载操作正在进行，请稍后重试")
        assert installer.downloads == []
        assert json.loads((installer.install / "config.json").read_text()) == config
        assert not installer.backups()


def test_an_installation_in_progress_keeps_another_out(installer):
    """两个安装真的同时跑：第一个下载安装包时，再起第二个。"""
    answer, second = installer.respond, []

    def respond(path):
        installer.server.respond = answer
        second.append(installer.run("--replace"))
        return answer(path)

    installer.server.respond = respond
    first = installer.run()
    [other] = second
    refused(other, "另一个安装、升级或卸载操作正在进行，请稍后重试")
    # 第一个不受影响，照常装完。
    refused(first, "服务已注册但尚未确认上线，安装已保留")
    assert len(installer.downloads) == 1 and not installer.backups()


# ---- 安装包 ----


def huge_bundle() -> bytes:
    """包头里报 500 MB、实际没有内容：不必真的打一个大包。"""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT) as archive:
        info = tarfile.TarInfo("runtime_daemon/huge")
        info.pax_headers = {"GNU.sparse.realsize": str(500 * 1024 * 1024)}
        archive.addfile(info)
    return buffer.getvalue()


def linking_bundle() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        folder = tarfile.TarInfo("runtime_daemon")
        folder.type, folder.mode = tarfile.DIRTYPE, 0o755
        archive.addfile(folder)
        link = tarfile.TarInfo("alias")
        link.type, link.linkname = tarfile.SYMTYPE, "runtime_daemon"
        archive.addfile(link)
    return buffer.getvalue()


@pytest.mark.parametrize("replace", [False, True], ids=["fresh", "replace"])
@pytest.mark.parametrize(
    "bundle,checksum,message",
    [
        (None, "0" * 64, "安装包大小或校验值无效"),
        # 平台没给校验值也不能当成通过。
        (None, "", "安装包大小或校验值无效"),
        (huge_bundle, None, "安装包解压大小超过上限"),
        (lambda: make_bundle({"../../outside.txt": ("x", 0o644)}), None, "安装包包含无效文件"),
        (linking_bundle, None, "安装包包含无效文件"),
    ],
    ids=["wrong-checksum", "no-checksum", "too-large", "outside-path", "symlink"],
)
def test_a_bad_bundle_changes_nothing(installer, bundle, checksum, message, replace):
    config = installer.existing_runtime() if replace else None
    if bundle is not None:
        installer.bundle = bundle()
    installer.checksum = checksum
    result = installer.run(*(["--replace"] if replace else []))
    refused(result, message)
    kept = {"install.lock"} | ({"config.json", "runtime.log"} if replace else set())
    assert {p.name for p in installer.install.iterdir()} == kept
    if replace:
        # 坏包在停原来的 Runtime 之前就被拒绝：身份、日志原样，没有备份目录。
        assert "正在停止现有 Runtime" not in result.stdout
        assert json.loads((installer.install / "config.json").read_text()) == config
        assert not installer.backups()


# ---- 已注册、尚未确认上线 ----


@pytest.mark.parametrize("replace", [False, True], ids=["fresh", "replace"])
def test_a_registered_but_unconfirmed_install_is_kept(installer, replace):
    """服务已经指向这个版本目录：这时清理掉，节点起不来，也不能直接重装。"""
    old = installer.existing_runtime() if replace else None
    result = installer.run(*(["--replace"] if replace else []))
    refused(result, "服务已注册但尚未确认上线，安装已保留")
    assert "无需重新运行安装命令" in result.stderr and "已清理" not in result.stderr
    config = json.loads((installer.install / "config.json").read_text())
    release = Path(config["release"])
    assert release.parent == installer.install.resolve()
    assert (release / "runtime_daemon/install_service.py").is_file()
    assert (release / ".venv/bin/python").is_file()
    assert Path(config["ca_file"]).read_text() == installer.server.ca_pem
    if replace:
        [backup] = installer.backups()
        assert f"原 Runtime 的备份在 {backup}" in result.stderr
        assert json.loads((backup / "config.json").read_text()) == old
    else:
        assert "备份" not in result.stderr
