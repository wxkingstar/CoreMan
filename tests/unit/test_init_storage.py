"""首次启动建附件目录的一次性脚本：它不成功，清单里其余服务都不会启动。"""

import os
import pathlib
import re
import runpy
import stat
from pathlib import Path

import pytest
import yaml

from coreman.runtime import init_storage

ROOT = Path(__file__).resolve().parents[2]


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def owners(monkeypatch: pytest.MonkeyPatch) -> dict[Path, tuple[int, int]]:
    """改属主要 root：这里只记下脚本把哪个目录交给了谁。"""
    changed: dict[Path, tuple[int, int]] = {}
    monkeypatch.setattr(os, "chown", lambda p, uid, gid: changed.update({Path(p): (uid, gid)}))
    return changed


def test_the_whole_directory_tree_is_created_private_to_the_app_user(tmp_path, owners):
    root = tmp_path / "data" / "storage"  # 上级目录也还没有
    init_storage.initialize(str(root), uid=1234, gid=5678)
    assert owners == {root: (1234, 5678), root / "objects": (1234, 5678)}
    assert (_mode(root), _mode(root / "objects")) == (0o700, 0o700)


def test_the_current_user_can_write_after_initialization(tmp_path):
    root = tmp_path / "storage"
    init_storage.initialize(str(root), uid=os.getuid(), gid=os.getgid())
    (root / "objects" / "a").write_text("x")
    assert (root / "objects").stat().st_uid == os.getuid()


def test_running_again_keeps_the_files_and_tightens_loose_permissions(tmp_path, owners):
    """每次重启都会再跑一遍；挂载卷时已经建好的目录，权限也要收紧。"""
    objects = tmp_path / "objects"
    objects.mkdir()
    (objects / "kept").write_text("x")
    tmp_path.chmod(0o755)
    objects.chmod(0o755)
    init_storage.initialize(str(tmp_path), uid=1234, gid=5678)
    init_storage.initialize(str(tmp_path), uid=1234, gid=5678)
    assert (_mode(tmp_path), _mode(objects)) == (0o700, 0o700)
    assert (objects / "kept").read_text() == "x"
    # 只管这两层目录，不递归改里面的历史文件。
    assert set(owners) == {tmp_path, objects}


@pytest.mark.parametrize("link", ["storage", "storage/objects"])
def test_a_symlinked_storage_directory_is_refused(tmp_path, owners, link):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o755)
    elsewhere.chmod(0o755)
    path = tmp_path / link
    path.parent.mkdir(exist_ok=True)
    path.symlink_to(elsewhere)
    with pytest.raises(ValueError, match="symlink"):
        init_storage.initialize(str(tmp_path / "storage"), uid=1234, gid=5678)
    # 链接指向的目录原样不动。
    assert elsewhere not in owners and path not in owners
    assert _mode(elsewhere) == 0o755 and list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("compose", ["docker-compose.yml", "quickstart/compose.yaml"])
def test_run_as_a_script_it_prepares_the_volume_the_services_use(
    tmp_path, owners, monkeypatch, compose
):
    """照清单里的方式直接运行：建的是各服务挂载的目录，交给镜像里运行进程的那个用户。"""
    services = yaml.safe_load((ROOT / "deploy" / compose).read_text())["services"]
    assert services["storage-init"]["command"][-2:] == ["-m", "coreman.runtime.init_storage"]
    [mounted] = {
        volume.split(":")[1]
        for service in services.values()
        for volume in service.get("volumes", [])
        if volume.startswith("storage:")
    }
    [app_user] = {
        (int(uid), int(gid))
        for image in ("Dockerfile.runtime", "Dockerfile.api")
        for gid, uid in re.findall(
            r"groupadd .*?-g (\d+) .*?useradd .*?-u (\d+) ", (ROOT / "deploy" / image).read_text()
        )
    }
    # 绝对路径改到临时目录下，不碰本机的真实目录。
    with monkeypatch.context() as patched:
        patched.setattr(pathlib, "Path", lambda p: tmp_path / str(p).lstrip("/"))
        runpy.run_path(init_storage.__file__, run_name="__main__")
    inside = tmp_path / mounted.lstrip("/")
    assert (inside / "objects").is_dir()
    assert owners == {inside: app_user, inside / "objects": app_user}
