"""快速体验版照 README 两条命令就能起来并登录：不用 Docker，把 compose 里的入口和命令真的跑一遍。

镜像里的 /app/.venv/bin 换成当前虚拟环境，secrets 卷换成临时目录，数据库换成测试库，其余原样执行。
"""

import os
import re
import socket
import subprocess
import sys
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.runtime.base import HEALTH_PORTS
from tests.unit.test_quickstart_compose import CORE, _env_values, _render, _run_init

ROOT = Path(__file__).resolve().parents[2]
VENV_BIN = Path(sys.executable).parent


def interpolate(value: str, env: dict[str, str]) -> str:
    """compose 的变量替换：${变量:-默认值}（默认值里可以再嵌一层）和 $$。"""
    innermost = re.compile(r"(?<!\$)\$\{([A-Z_]+):-([^${}]*)\}")
    while match := innermost.search(value):
        value = value.replace(match.group(0), env.get(match.group(1)) or match.group(2))
    return value.replace("$$", "$")


class Quickstart:
    def __init__(self, tmp_path: Path) -> None:
        self.doc = _render(prefix="", tag="ci")[1]
        self.services: dict[str, dict[str, Any]] = self.doc["services"]
        self.secrets = tmp_path / "secrets"
        self.secrets.mkdir()
        # 进程从工作目录读 .env；放一个干净的工作目录，不受开发机上那份影响。
        self.cwd = tmp_path / "app"
        self.cwd.mkdir()
        for name in ("alembic.ini", "migrations"):
            (self.cwd / name).symlink_to(ROOT / name)
        result = _run_init(self.secrets)
        assert result.returncode == 0, result.stderr

    @property
    def generated(self) -> dict[str, str]:
        return _env_values(self.secrets / "coreman.env")

    def argv(self, service: str, command: list[str] | None = None) -> list[str]:
        svc = self.services[service]
        argv = [interpolate(a, {}) for a in [*svc["entrypoint"], *(command or svc["command"])]]
        return [
            a.replace("/run/coreman/", f"{self.secrets}/").replace(
                "/app/.venv/bin/", f"{VENV_BIN}/"
            )
            for a in argv
        ]

    def env(self, service: str) -> dict[str, str]:
        declared = self.services[service]["environment"]
        return {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            **{key: interpolate(value, {}) for key, value in declared.items()},
        }

    def run(self, service: str, command: list[str] | None = None) -> subprocess.CompletedProcess:  # type: ignore[type-arg]
        return subprocess.run(
            self.argv(service, command),
            cwd=self.cwd,
            env=self.env(service),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )


@pytest.fixture
def quickstart(tmp_path: Path) -> Quickstart:
    return Quickstart(tmp_path)


def test_entrypoint_hands_the_secrets_to_the_real_command(quickstart: Quickstart) -> None:
    """入口读完密钥要接着执行服务本身的命令：参数原样，退出码也是它的，Compose 靠它判断成败。"""
    show = (
        "import os, sys;"
        "print(os.environ['DATABASE_URL'], os.environ['MASTER_KEY'], sys.argv[1:]); sys.exit(7)"
    )
    values = quickstart.generated
    for service in sorted(CORE | {"setup-info"}):
        r = quickstart.run(service, [sys.executable, "-c", show, "two words"])
        assert r.returncode == 7, (service, r.stderr)
        expected = f"{values['DATABASE_URL']} {values['MASTER_KEY']} ['two words']\n"
        assert r.stdout == expected, service


def _listen_port(service: dict[str, Any]) -> int:
    probe = " ".join(service["healthcheck"]["test"])
    match = re.search(r"127\.0\.0\.1:(\d+)/health", probe)
    assert match, probe
    return int(match.group(1))


def test_services_are_wired_to_each_other(quickstart: Quickstart) -> None:
    services, values = quickstart.services, quickstart.generated
    # 数据库用 init 生成的那份密码初始化，应用用同一份密码连同一个地址
    postgres = services["postgres"]
    database = urllib.parse.urlsplit(values["DATABASE_URL"])
    password_file = postgres["environment"]["POSTGRES_PASSWORD_FILE"]
    assert "secrets:/run/coreman:ro" in postgres["volumes"]
    generated_password = quickstart.secrets / Path(password_file).relative_to("/run/coreman")
    assert generated_password.read_text() == database.password
    assert (database.hostname, database.port) == ("postgres", 5432)
    assert database.username == postgres["environment"]["POSTGRES_USER"]
    assert database.path == "/" + postgres["environment"]["POSTGRES_DB"]
    for name in CORE - {"storage-init"}:  # 初始化附件目录不连库
        assert set(services[name]["networks"]) & set(postgres["networks"]), name
    # 8080 → Caddy → API
    caddy, api = services["caddy"], services["api"]
    config = next(part for part in caddy["command"] if "reverse_proxy" in part)
    [proxied] = re.findall(r"^\s*reverse_proxy (\S+)$", config, re.M)
    upstream, port = proxied.split(":")
    assert upstream == "api" and set(caddy["networks"]) & set(api["networks"])
    assert port == api["command"][api["command"].index("--port") + 1] == str(_listen_port(api))
    assert interpolate(caddy["ports"][0], {}) == "8080:80"
    assert re.search(r"^\s*:80$", config, re.M)
    # 健康检查查的是服务真正监听的端口，否则 up --wait 永远等不到
    for name, listening in HEALTH_PORTS.items():
        assert _listen_port(services[name]) == listening, name


def test_everything_waits_for_what_it_needs(quickstart: Quickstart) -> None:
    services = quickstart.services

    def waits_for(name: str) -> dict[str, str]:
        found: dict[str, str] = {}
        depends = services[name].get("depends_on", {})
        for other, how in depends.items() if isinstance(depends, dict) else ():
            found |= {other: how["condition"], **waits_for(other)}
        return found

    done, healthy = "service_completed_successfully", "service_healthy"
    assert waits_for("postgres") == {"init": done}
    assert waits_for("storage-init") == {"init": done}
    assert waits_for("migrate") == {"postgres": healthy, "init": done}
    for name in CORE - {"migrate", "storage-init"}:
        assert waits_for(name) == {
            "init": done,
            "postgres": healthy,
            "migrate": done,
            "storage-init": done,
        }, name
    # 等「成功退出」的服务自己不能设成总是重启，否则永远等不到
    assert all(services[name]["restart"] == "no" for name in ("init", "migrate", "storage-init"))


@contextmanager
def serving(quickstart: Quickstart) -> Iterator[str]:
    """按 compose 里的命令启动 API；监听套接字由测试先开好传进去，不用猜空闲端口，也不用轮询。"""
    argv = quickstart.argv("api")
    host = argv.index("--host")
    assert argv[host : host + 4] == ["--host", "0.0.0.0", "--port", "8000"]
    with socket.create_server(("127.0.0.1", 0)) as listener:
        argv[host : host + 4] = ["--fd", str(listener.fileno())]
        process = subprocess.Popen(
            argv,
            cwd=quickstart.cwd,
            env=quickstart.env("api"),
            pass_fds=[listener.fileno()],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
        )
        port = listener.getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        process.terminate()
        output, _ = process.communicate(timeout=30)
        print(output)  # 失败时 pytest 会带上 API 的输出


def test_first_login_works_with_the_printed_account(
    quickstart: Quickstart, migrated_database: str, db_engine: AsyncEngine
) -> None:
    """迁移 → 启动 API → setup-info 打印账号 → 用它登录管理台。"""
    env_path = quickstart.secrets / "coreman.env"
    values = quickstart.generated | {"DATABASE_URL": migrated_database}
    env_path.write_text("".join(f"{key}={value}\n" for key, value in values.items()))

    migrated = quickstart.run("migrate")
    assert migrated.returncode == 0, migrated.stderr
    info = quickstart.run("setup-info")
    assert info.returncode == 0, info.stderr
    printed = dict(line.split("：", 1) for line in info.stdout.splitlines())
    assert printed["管理台"] == "http://localhost:8080/"

    account = {"username": printed["用户名"], "password": printed["密码"]}
    with serving(quickstart) as url, httpx.Client(base_url=url, timeout=60) as browser:
        health = browser.get("/health")
        assert (health.status_code, health.json()["db"]) == (200, "ok")
        wrong = browser.post("/api/auth/bootstrap", json={**account, "password": "wrong"})
        assert wrong.status_code == 401
        login = browser.post("/api/auth/bootstrap", json=account)
        assert login.status_code == 200, login.text
        me = browser.get("/api/admin/auth/me")
        assert me.status_code == 200 and me.json()["data"]["role"] == "platform_admin"


@pytest.mark.parametrize("env", [{}, {"COREMAN_EDGE_SUBNET": "192.0.2.0/28"}])
def test_api_trusts_only_the_network_caddy_is_on(
    quickstart: Quickstart, env: dict[str, str]
) -> None:
    """两处网段对不上时，API 把所有人都看成同一个 IP，一个人输错几次密码大家一起被限流。"""
    subnet = quickstart.doc["networks"]["edge"]["ipam"]["config"][0]["subnet"]
    trusted = quickstart.services["api"]["environment"]["FORWARDED_ALLOW_IPS"]
    assert interpolate(trusted, env) == interpolate(subnet, env)
    assert "--proxy-headers" in quickstart.services["api"]["command"]
    members = {n for n, svc in quickstart.services.items() if "edge" in svc.get("networks", [])}
    assert members == {"caddy", "api"}
    # Caddy 只在这个网段里：到 API 的连接不会从别的网段过来
    assert quickstart.services["caddy"]["networks"] == ["edge"]
