"""数据库、附件和密钥必须落在具名数据卷里，卷名就是运维文档和部署脚本里写的那几个。

挂载丢了或卷改了名，升级时 PostgreSQL 会悄悄新建一个空库；备份文档里的命令也对不上。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from coreman.core.config import Settings
from tests.unit.test_coreman_script import (  # noqa: F401
    FakeStack,
    env_file,
    isolated_state_dir,
    stack,
)
from tests.unit.test_quickstart_compose import _render

ROOT = Path(__file__).resolve().parents[2]
# postgres 官方镜像 18 之前的默认数据目录。
PGDATA = "/var/lib/postgresql/data"
STORAGE = Settings.model_fields["object_storage_root"].default


def _production() -> dict[str, Any]:
    text = (ROOT / "deploy/docker-compose.yml").read_text(encoding="utf-8")
    return yaml.safe_load(text)  # type: ignore[no-any-return]


def _quickstart() -> dict[str, Any]:
    return _render()[1]


def _volume_name(
    compose: dict[str, Any], service: str, path: str, *, read_only: bool = False
) -> str:
    """容器里这个目录落在哪个 Docker 数据卷上（`docker volume ls` 里看到的名字）。

    要求正好挂在这个目录：postgres 镜像自己给数据目录声明了匿名卷，挂在上一级不管用。
    """
    for mount in compose["services"][service].get("volumes", []):
        if isinstance(mount, dict):
            source, target = mount.get("source", ""), mount["target"]
            locked = bool(mount.get("read_only"))
        else:
            source, target, *mode = mount.split(":")
            locked = "ro" in ",".join(mode).split(",")
        if target == path:
            # 顶层没声明的来源不是具名卷，而是宿主机目录。
            assert source in compose["volumes"], f"{service} 的 {path} 没挂具名数据卷：{mount}"
            assert locked is read_only, f"{service} 的 {path} 读写方式不对：{mount}"
            declared = compose["volumes"][source] or {}
            # 具名卷也能用 driver_opts 指到内存盘或别的目录，那就不是文档里说的数据卷了。
            assert not declared.get("driver_opts"), f"{source} 不是普通数据卷：{declared}"
            return str(declared.get("name") or f"{compose['name']}_{source}")
    raise AssertionError(f"{service} 的 {path} 没有挂数据卷，容器重建就丢了")


def _pgdata_volume(compose: dict[str, Any]) -> str:
    postgres = compose["services"]["postgres"]
    major = int(postgres["image"].split(":")[1].split(".")[0].split("-")[0])
    assert major < 18, "postgres 18 起默认数据目录变了，挂载要一起改"
    return _volume_name(compose, "postgres", postgres["environment"].get("PGDATA", PGDATA))


def _backup_guide() -> str:
    text = (ROOT / "docs/operations.md").read_text(encoding="utf-8")
    return text.split("\n## 备份与恢复\n", 1)[1].split("\n## ", 1)[0]


def test_the_backup_guide_only_names_volumes_that_exist() -> None:
    """备份、恢复步骤里照抄的卷名，每一个都得是 Compose 真正会建的。"""
    real = {
        f"{compose['name']}_{volume}"
        for compose in (_production(), _quickstart())
        for volume in compose["volumes"]
    }
    named = set(re.findall(r"\bcoreman(?:-quickstart)?_[a-z_]+", _backup_guide()))
    # 验证备份时临时建的库，不是数据卷。
    named.discard("coreman_restore_check")
    assert {"coreman_pgdata", "coreman-quickstart_pgdata"} <= named <= real


def test_production_data_lives_in_the_documented_volumes() -> None:
    compose, guide = _production(), _backup_guide()
    assert _pgdata_volume(compose) == "coreman_pgdata"
    assert "数据卷 `coreman_pgdata`" in guide
    # 写附件的、签名下载的、清理的、初始化目录的必须是同一个卷。
    users = ("storage-init", "api-1", "api-2", "worker-a", "worker-b", "scheduler")
    names = {name: _volume_name(compose, name, STORAGE) for name in users}
    assert names == dict.fromkeys(users, "coreman_storage")
    assert "数据卷 `coreman_storage`" in guide


def test_quickstart_data_lives_in_the_documented_volumes() -> None:
    compose, guide = _quickstart(), _backup_guide()
    assert _pgdata_volume(compose) == "coreman-quickstart_pgdata"
    users = ("storage-init", "api", "worker", "scheduler")
    names = {name: _volume_name(compose, name, STORAGE) for name in users}
    assert names == dict.fromkeys(users, "coreman-quickstart_storage")
    # 主密钥和库密码由 init 生成，各服务从同一个卷里读。
    users = ("init", "postgres", "migrate", "api", "worker", "scheduler")
    names = {
        name: _volume_name(compose, name, "/run/coreman", read_only=name != "init")
        for name in users
    }
    assert names == dict.fromkeys(users, "coreman-quickstart_secrets")
    for suffix in ("pgdata", "storage", "secrets"):
        assert f"`coreman-quickstart_{suffix}`" in guide


def test_the_existing_database_guard_looks_at_the_real_volume(stack: FakeStack) -> None:  # noqa: F811
    """`coreman up` 发现已有数据库就不再生成新密钥；它查的卷得是 Compose 真正建的那个。"""
    volume = _pgdata_volume(_production())
    stack.env_file.unlink()
    refused = stack.run("up", COMPOSE_PROJECT_NAME="", FAKE_DOCKER_VOLUMES=volume)
    assert refused.returncode == 2 and volume in refused.stderr
    assert not stack.env_file.exists()
