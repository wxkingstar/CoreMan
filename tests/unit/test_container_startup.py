"""容器能不能起得来：谁要等数据库迁移做完，接口镜像自带的启动命令指向的应用在不在。"""

import base64
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi import FastAPI
from uvicorn.importer import import_from_string

from coreman.core.config import Settings, reset_settings_cache

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
SERVICES: dict[str, dict[str, Any]] = yaml.safe_load(
    (DEPLOY / "docker-compose.yml").read_text(encoding="utf-8")
)["services"]
FINISHED = {"condition": "service_completed_successfully"}


def test_services_start_only_after_the_database_is_migrated() -> None:
    """迁移还没做完或失败了就起进程，新代码会去查还不存在的表和列。"""
    long_running = {
        name
        for name, service in SERVICES.items()
        if "coreman-" in service["image"] and service.get("restart") == "unless-stopped"
    }
    assert {"api-1", "api-2", "worker-a", "worker-b", "scheduler"} < long_running
    assert {f"gateway-{p}-{side}" for p in ("wecom", "feishu") for side in "ab"} < long_running
    for name in sorted(long_running):
        needs = SERVICES[name].get("depends_on", {})
        assert needs.get("migrate") == FINISHED, name
        # 附件目录没交给运行用户之前，进程写不进去。
        assert needs.get("storage-init") == FINISHED, name
    # 迁移自己要等数据库能接受连接。
    assert SERVICES["migrate"]["depends_on"]["postgres"] == {"condition": "service_healthy"}


def test_the_proxy_starts_only_after_every_api_is_ready() -> None:
    """代理先起，首次健康检查会把 API 都判成不可用；启动命令已报成功，管理台却还有几秒是 503。"""
    apis = {name for name in SERVICES if name.startswith("api-")}
    assert apis and all("healthcheck" in SERVICES[name] for name in apis)
    assert SERVICES["caddy"]["depends_on"] == {
        name: {"condition": "service_healthy"} for name in apis
    }


def test_services_that_handle_attachments_share_one_directory() -> None:
    """漏挂一台 worker 时，轮到它处理的附件写进容器自己的磁盘，别的进程读不到。"""
    mounted = {
        name: volume.split(":")[1:]
        for name, service in SERVICES.items()
        for volume in service.get("volumes", [])
        if volume.startswith("storage:")
    }
    assert mounted == dict.fromkeys(
        ("storage-init", "api-1", "api-2", "worker-a", "worker-b", "scheduler"),
        [Settings.model_fields["object_storage_root"].default],
    )


def test_the_api_image_starts_the_real_application(monkeypatch: pytest.MonkeyPatch) -> None:
    """compose 没给 API 写启动命令，用的就是镜像自带的；照 uvicorn 的办法把它指的应用取出来。"""
    assert "command" not in SERVICES["api-1"] and "command" not in SERVICES["api-2"]
    dockerfile = (DEPLOY / "Dockerfile.api").read_text(encoding="utf-8").replace("\\\n", " ")
    command = [line for line in dockerfile.splitlines() if line.startswith("CMD ")][-1]
    program, target, *options = json.loads(command.removeprefix("CMD "))
    assert program.endswith("/uvicorn")
    # 只听本机时容器自己的健康检查照样通过，反向代理却连不上。
    assert options[options.index("--host") + 1] == "0.0.0.0"

    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://demo:demo@127.0.0.1:1/demo")
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://testserver")
    monkeypatch.setenv("MASTER_KEY", base64.b64encode(b"\x09" * 32).decode())
    monkeypatch.setenv("SESSION_SECRET", "s" * 32)
    reset_settings_cache()
    try:
        app = import_from_string(target)
    finally:
        reset_settings_cache()
    assert isinstance(app, FastAPI)
    assert app.url_path_for("health") == "/health"
