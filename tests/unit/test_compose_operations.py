"""正式部署 compose 里只在出事时才看得出来的设置：停机宽限、附件卷、连接上限、数据库版本。"""

import importlib.util
import inspect
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from coreman.core.config import Settings
from coreman.runtime.gateway_feishu import service as feishu
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from coreman.runtime.init_storage import initialize
from coreman.runtime.worker.service import WorkerService

ROOT = Path(__file__).resolve().parents[2]
PRODUCTION = (ROOT / "deploy/docker-compose.yml").read_text(encoding="utf-8")
QUICKSTART = (ROOT / "deploy/quickstart/compose.yaml").read_text(encoding="utf-8")


def _services(text: str) -> dict[str, dict]:  # type: ignore[type-arg]
    services: dict[str, dict] = yaml.safe_load(text)["services"]  # type: ignore[type-arg]
    return services


def _seconds(service: str) -> float:
    match = re.fullmatch(r"(\d+)s", _services(PRODUCTION)[service]["stop_grace_period"])
    assert match, service
    return float(match.group(1))


def _default(func: object, name: str) -> float:
    return float(inspect.signature(func).parameters[name].default)  # type: ignore[arg-type]


@pytest.mark.parametrize("name", ["worker-a", "worker-b"])
def test_workers_get_as_long_to_stop_as_they_wait_for_running_turns(name: str) -> None:
    """worker 停机时按自己的宽限等在跑的回合；compose 给得更短，回合会被强行杀掉、回复断在一半。"""
    assert _seconds(name) >= _default(WorkerService.__init__, "stop_grace_seconds") >= 3600


@pytest.mark.parametrize("name", ["gateway-wecom-a", "gateway-wecom-b"])
def test_wecom_gateways_get_long_enough_to_hand_over_their_bots(name: str) -> None:
    assert _seconds(name) >= _default(GatewayWecomService.__init__, "stop_grace_seconds") >= 60


@pytest.mark.parametrize("name", ["gateway-feishu-a", "gateway-feishu-b"])
def test_feishu_gateways_get_long_enough_to_hand_over_their_bots(name: str) -> None:
    """网关自己到点会杀掉剩下的子进程并登记已停止，compose 要晚于它才动手。"""
    assert _seconds(name) > feishu.SHUTDOWN_HARD_SECONDS >= 60


@pytest.mark.parametrize("name", ["api-1", "api-2", "scheduler"])
def test_api_and_scheduler_finish_requests_in_flight(name: str) -> None:
    assert _seconds(name) >= 30


@pytest.mark.parametrize(
    ("text", "users"),
    [
        (PRODUCTION, {"api-1", "api-2", "worker-a", "worker-b", "scheduler", "storage-init"}),
        (
            QUICKSTART,
            {"api", "worker", "scheduler", "gateway-feishu", "gateway-wecom", "storage-init"},
        ),
    ],
    ids=["production", "quickstart"],
)
def test_attachment_volume_is_shared_at_the_default_storage_root(
    text: str, users: set[str]
) -> None:
    """附件默认存本地：少挂一个进程，它存的附件别处读不到，容器重建后就没了。"""
    root = Settings.model_fields["object_storage_root"].default
    assert inspect.signature(initialize).parameters["root"].default == root
    services = _services(text)
    mounted = {name for name in users if f"storage:{root}" in services[name].get("volumes", [])}
    assert mounted == users
    assert "storage" in yaml.safe_load(text)["volumes"]


@pytest.mark.parametrize("text", [PRODUCTION, QUICKSTART], ids=["production", "quickstart"])
def test_every_service_runs_its_own_program(text: str) -> None:
    """命令指向不存在的模块容器会反复重启；指向别的服务则两份抢同一份活，自己那份没人做。"""
    checked = set()
    for name, service in _services(text).items():
        command = service.get("command") or []
        if "-m" not in command:
            continue
        module = command[command.index("-m") + 1]
        assert importlib.util.find_spec(module), (name, module)
        kind = (service.get("environment") or {}).get("COREMAN_SERVICE")
        if kind:
            assert module == f"coreman.runtime.{kind.replace('-', '_')}", name
            assert importlib.util.find_spec(f"{module}.__main__"), (name, module)
            checked.add(kind)
    assert checked == {"worker", "scheduler", "gateway-wecom", "gateway-feishu"}
    assert _services(text)["migrate"]["command"][-2:] == ["upgrade", "head"]


def _postgres_options() -> dict[str, str]:
    command = _services(PRODUCTION)["postgres"]["command"]
    assert command[0] == "postgres"
    flags = command[1:]
    assert flags[::2] == ["-c"] * (len(flags) // 2)
    return dict(option.split("=", 1) for option in flags[1::2])


def test_database_accepts_the_budgeted_number_of_connections() -> None:
    """不写就是默认的 100 条：每个飞书应用占几条，机器人一多，高峰时新连接全被拒。"""
    assert int(_postgres_options().get("max_connections", 100)) >= 300


POSTGRES_UPGRADE = (
    "PostgreSQL 大版本变了：新版本打不开旧版本的数据目录，老部署执行 up 后数据库起不来。"
    "先准备好数据迁移步骤（pg_upgrade 或导出再导入）和升级说明，再一起改这里的版本号。"
)


def test_postgres_major_version_only_changes_with_a_data_migration() -> None:
    ci, full = (
        yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))["jobs"]
        for name in ("ci.yml", "full-tests.yml")
    )
    images = {
        "正式部署": _services(PRODUCTION)["postgres"]["image"],
        "快速体验版": _services(QUICKSTART)["postgres"]["image"],
        "合并前的主流程": ci["main-flow"]["services"]["postgres"]["image"],
        "每天的全量": full["python"]["services"]["postgres"]["image"],
    }
    majors = {where: re.split(r"[:.-]", image)[1] for where, image in images.items()}
    assert majors == dict.fromkeys(images, "16"), POSTGRES_UPGRADE


def test_dependabot_leaves_the_postgres_major_version_alone() -> None:
    config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))
    compose = [u for u in config["updates"] if u["package-ecosystem"] == "docker-compose"]
    assert compose
    for update in compose:
        ignored = {
            kind
            for rule in update.get("ignore", [])
            if rule["dependency-name"] == "postgres"
            for kind in rule["update-types"]
        }
        assert "version-update:semver-major" in ignored, POSTGRES_UPGRADE


def test_drain_tool_can_run_from_another_image_than_the_target() -> None:
    """回退时排空工具要用当前 API 的镜像，目标旧版本不一定带它；没指定时跟着部署标签走。"""
    image = _services(PRODUCTION)["operations"]["image"]

    def resolve(**env: str) -> str:
        # compose 的 ${变量:-默认值} 与 sh 同义，交给 sh 展开。
        return subprocess.run(
            ["/bin/sh", "-c", f'printf %s "{image}"'],
            env={"PATH": os.environ["PATH"], **env},
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    assert resolve(COREMAN_IMAGE_TAG="v1", COREMAN_OPERATIONS_IMAGE="sha256:abc") == "sha256:abc"
    assert resolve(COREMAN_IMAGE_TAG="v1") == "coreman-api:v1"
