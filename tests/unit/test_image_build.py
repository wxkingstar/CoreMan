"""两个正式镜像里该有什么：文件、入口、健康检查端口、运行用户、版本号。

PR 阶段不构建镜像，这里照 Dockerfile 和 compose 推出结果，先拦住会让容器起不来的改动。
"""

import base64
import importlib.metadata
import importlib.util
import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI

from coreman.core.config import Settings, reset_settings_cache
from coreman.runtime import init_storage
from coreman.runtime.base import HEALTH_PORTS
from tests.fakes import image_build
from tests.fakes.image_build import IMAGES, ROOT

COMPOSE = yaml.safe_load((ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8"))
SERVICES: dict[str, dict[str, Any]] = COMPOSE["services"]


def image_of(service: str) -> str | None:
    """服务用的是哪个自建镜像；数据库、反向代理这些现成镜像返回 None。"""
    name = re.match(r"(?:\$\{COREMAN_OPERATIONS_IMAGE:-)?([\w-]+)", SERVICES[service]["image"])
    return name.group(1) if name and name.group(1) in IMAGES else None


OWN_SERVICES = sorted(name for name in SERVICES if image_of(name))


def start_command(service: str) -> list[str]:
    """容器实际执行的命令：compose 没写就是镜像自带的 CMD。"""
    if command := SERVICES[service].get("command"):
        return list(command)
    image = image_of(service)
    assert image
    return list(json.loads(image_build.stages(image)[-1].of("CMD")[-1]))


def lay_out_images(tmp_path: Path) -> dict[str, Path]:
    built = {name: tmp_path / "built" / name for name in ("web", "runtime-bundles")}
    for directory in built.values():
        directory.mkdir(parents=True)
    return {image: image_build.lay_out(image, tmp_path / image, built) for image in IMAGES}


@pytest.fixture
def layouts(tmp_path: Path) -> dict[str, Path]:
    return lay_out_images(tmp_path)


@pytest.mark.parametrize("image", sorted(IMAGES))
def test_everything_the_images_copy_is_in_the_build_context(image: str) -> None:
    """要拷的文件改了名、被 .dockerignore 挡住，都要到合并后的发布才报错。"""
    names = {name for stage in image_build.stages(image) for name in image_build.copied(stage)}
    assert {"coreman", "pyproject.toml"} <= names
    assert [m for name in sorted(names) for m in image_build.missing_from_context(name)] == []


def test_build_stages_have_the_files_they_read() -> None:
    """安装包和网页在前面的阶段构建，少拷一个文件要到真正构建时才失败。"""
    web, bundles = image_build.stages("coreman-api")[:2]
    script = (ROOT / "runtime_daemon" / "build.py").read_text(encoding="utf-8")
    read = set(re.findall(r'\bROOT / "([^"]+)"', script)) - {"runtime_daemon/dist"}
    assert "LICENSE" in read
    have = image_build.copied(bundles)
    assert [name for name in sorted(read) if name.split("/")[0] not in have] == []

    install = web.steps.index(("RUN", "npm ci"))
    before = image_build.copied(image_build.Stage("web", web.steps[:install]))
    assert {"web/package.json", "web/package-lock.json"} <= set(before)
    assert "web" in image_build.copied(web)


@pytest.mark.parametrize("image", sorted(IMAGES))
def test_images_contain_what_installing_the_project_needs(
    image: str, layouts: dict[str, Path]
) -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    for name in ("pyproject.toml", "uv.lock", project["readme"], *project["license-files"]):
        assert (layouts[image] / name).is_file(), name


@pytest.mark.parametrize("service", OWN_SERVICES)
def test_start_command_exists_in_the_image(service: str, layouts: dict[str, Path]) -> None:
    """入口写错、入口模块没进镜像，构建照样成功，容器起来才退出。"""
    image = image_of(service)
    assert image
    program, *arguments = start_command(service)
    workdir = image_build.stages(image)[-1].workdir
    assert os.path.dirname(program) == f"{workdir}/.venv/bin"
    if os.path.basename(program) == "python":
        assert arguments[0] == "-m"
        module = arguments[1]
        spec = importlib.util.find_spec(module)
        if spec and spec.submodule_search_locations:
            spec = importlib.util.find_spec(f"{module}.__main__")
    else:
        installed = {e.name for e in importlib.metadata.entry_points(group="console_scripts")}
        assert os.path.basename(program) in installed
        if os.path.basename(program) != "uvicorn":
            return
        module = arguments[0].split(":")[0]
        spec = importlib.util.find_spec(module)
    assert spec and spec.origin, module
    assert (layouts[image] / Path(spec.origin).relative_to(ROOT)).is_file()


def test_api_command_names_a_real_application(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://demo@127.0.0.1:1/demo")
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://testserver")
    monkeypatch.setenv("MASTER_KEY", base64.b64encode(b"\x09" * 32).decode())
    monkeypatch.setenv("SESSION_SECRET", "s" * 32)
    reset_settings_cache()
    module, _, name = start_command("api-1")[1].partition(":")
    try:
        assert isinstance(getattr(importlib.import_module(module), name), FastAPI)
    finally:
        reset_settings_cache()


def test_api_accepts_connections_from_other_containers() -> None:
    """只监听 127.0.0.1 时容器里的健康检查照样通过，Caddy 却一个请求都转不进来。"""
    for name in ("api-1", "api-2"):
        command = start_command(name)
        assert command[command.index("--host") + 1] == "0.0.0.0"


def test_migrate_can_read_every_migration_from_the_image(
    layouts: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert start_command("migrate")[1:] == ["upgrade", "head"]
    monkeypatch.chdir(layouts["coreman-api"])
    revisions = ScriptDirectory.from_config(Config("alembic.ini")).get_heads()
    assert revisions == ScriptDirectory(str(ROOT / "migrations")).get_heads()
    assert len(revisions) == 1


def test_repo_files_the_api_reads_are_in_the_image(layouts: dict[str, Path]) -> None:
    """接口按仓库路径读文件的地方，源码目录里跑测试看不出镜像里少了它。"""
    read = {
        name
        for path in (ROOT / "coreman").rglob("*.py")
        for name in re.findall(r'\bROOT / "([^"]+)"', path.read_text(encoding="utf-8"))
    }
    assert "runtime_daemon/install.sh" in read
    assert [name for name in sorted(read) if not (layouts["coreman-api"] / name).exists()] == []


def test_built_artifacts_land_where_the_api_looks(layouts: dict[str, Path]) -> None:
    """网页和四个平台的安装包由前面的构建阶段产出，落点要与接口进程的默认配置一致。"""
    env = image_build.environment("coreman-api", {})
    app = layouts["coreman-api"]
    built = app.parents[1] / "built"
    for setting, stage in (("web_dist_dir", "web"), ("runtime_bundle_dir", "runtime-bundles")):
        field = Settings.model_fields[setting]
        # 绝对路径从镜像的根目录算，相对路径从工作目录算。
        path = Path(env.get(str(field.alias), field.default))
        where = app.parent / path.relative_to("/") if path.is_absolute() else app / path
        assert where.resolve() == (built / stage).resolve(), setting


def test_every_long_running_service_checks_the_port_it_listens_on() -> None:
    """端口对不上时进程其实正常，却一直是不健康：up 等到超时，升级停在这一步。"""
    checked = {}
    for name in OWN_SERVICES:
        if SERVICES[name].get("restart") != "unless-stopped":
            continue
        command = start_command(name)
        if "-m" in command:
            port = HEALTH_PORTS[command[command.index("-m") + 1].split(".")[-1].replace("_", "-")]
        else:
            port = int(command[command.index("--port") + 1])
        code = SERVICES[name]["healthcheck"]["test"][-1]
        assert re.findall(r"http://[^']+", code) == [f"http://127.0.0.1:{port}/health"], name
        checked[name] = port
    assert {"api-1", "worker-a", "scheduler", "gateway-wecom-a", "gateway-feishu-b"} <= set(checked)
    caddyfile = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    upstreams = re.search(r"^reverse_proxy (.+) \{$", caddyfile, re.M)
    assert upstreams
    assert upstreams.group(1).split() == [f"api-1:{checked['api-1']}", f"api-2:{checked['api-2']}"]


def test_attachments_are_kept_on_the_shared_volume() -> None:
    """卷挂错位置时附件写进容器自己的磁盘：别的服务读不到，升级一次就全没了。"""
    root = Settings.model_fields["object_storage_root"].default
    mounts = {
        name: volume.partition(":")[2]
        for name in OWN_SERVICES
        for volume in SERVICES[name].get("volumes", [])
        if volume.startswith("storage:")
    }
    users = ("storage-init", "api-1", "api-2", "worker-a", "worker-b", "scheduler")
    assert mounts == dict.fromkeys(users, root)


# ---- 运行用户 ----


def test_containers_run_as_the_unprivileged_user_that_owns_the_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owners: set[tuple[int, int]] = set()
    monkeypatch.setattr(os, "chown", lambda path, uid, gid: owners.add((uid, gid)))
    init_storage.initialize(str(tmp_path / "storage"))
    for image in IMAGES:
        final = image_build.stages(image)[-1]
        assert final.of("USER")[-1:] == ["coreman"], image
        created = " ".join(final.of("RUN"))
        uid = re.search(r"useradd\b[^&]* -u (\d+) [^&]*\bcoreman\b", created)
        gid = re.search(r"groupadd\b[^&]* -g (\d+) coreman\b", created)
        assert uid and gid
        assert {(int(uid.group(1)), int(gid.group(1)))} == owners, image
        assert int(uid.group(1)) > 0
    # 只有准备附件目录的一次性任务以 root 执行，常驻服务都用镜像里的用户。
    assert {name for name in SERVICES if "user" in SERVICES[name]} == {"storage-init"}


@pytest.mark.parametrize("image", sorted(IMAGES))
def test_program_files_stay_owned_by_root(image: str) -> None:
    final = image_build.stages(image)[-1]
    assert not [rest for rest in final.of("COPY") if "--chown" in rest]
    for command in re.split(r"&&|;", " && ".join(final.of("RUN"))):
        words = [word for word in command.split() if not word.startswith("-")]
        if words and words[0] in ("chown", "chmod"):
            assert all(path.startswith("/data/") for path in words[2:]), command
