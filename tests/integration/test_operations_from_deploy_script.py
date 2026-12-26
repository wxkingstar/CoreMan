"""部署脚本拼的排空命令、进程自己登记的实例名、排空工具的校验，三处要互相认得。

脚本的用例用假 docker，工具的用例手写实例名，任何一处单独改了格式两边都还是绿的，
真正升级时却一直等不到就绪，每次都卡在 worker 那一步。
"""

import asyncio
import base64
import itertools
import os
import shlex
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from sqlalchemy import update

from coreman import operations
from coreman.core.bus import instances
from coreman.core.config import reset_settings_cache
from coreman.core.db.models import ProcessInstance
from coreman.runtime.base import Service

ROOT = Path(__file__).resolve().parents[2]
SERVICES = yaml.safe_load((ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8"))[
    "services"
]


def upgrade_commands(tmp_path: Path) -> list[str]:
    """`coreman upgrade all` 会执行的 docker 命令；DRY_RUN 下容器主机名一律是 dry-run。"""
    env = {
        **os.environ,
        "DRY_RUN": "1",
        "COREMAN_ENV_FILE": str(tmp_path / "absent.env"),
        "COREMAN_STATE_DIR": str(tmp_path),
        "LC_ALL": "C",
    }
    done = subprocess.run(
        [str(ROOT / "deploy" / "coreman"), "upgrade", "all", "v2"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return [line for line in done.stdout.splitlines() if line.startswith("docker compose ")]


def run_tool(arguments: list[str], monkeypatch: pytest.MonkeyPatch) -> int:
    """像容器里那样从命令行入口执行排空工具，返回退出码。"""
    monkeypatch.setattr("sys.argv", ["coreman.operations", *arguments])
    try:
        operations.main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


async def test_every_upgrade_step_is_understood_by_the_drain_tool(
    db_session, migrated_database, tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("DATABASE_URL", migrated_database)
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://testserver")
    monkeypatch.setenv("MASTER_KEY", base64.b64encode(b"\x09" * 32).decode())
    monkeypatch.setenv("SESSION_SECRET", "s" * 32)
    monkeypatch.setattr(socket, "gethostname", lambda: "dry-run")
    # 等不到就绪时工具要等几分钟：每看一次表过去 100 秒，认不出实例时马上就有结果。
    clock = SimpleNamespace(monotonic=itertools.count(0, 100).__next__)
    monkeypatch.setattr(operations, "time", clock)

    async def start(name: str) -> None:
        """起一个容器：实例名由进程自己按 compose 给的环境变量生成。"""
        environment = SERVICES[name]["environment"]
        monkeypatch.setenv("COREMAN_INSTANCE_NAME", environment["COREMAN_INSTANCE_NAME"])
        reset_settings_cache()
        service = environment["COREMAN_SERVICE"]
        await instances.register(
            db_session,
            instance_id=Service(service, port=0).instance_id,
            service=service,
            version="test",
            capacity=None,
        )
        await db_session.commit()

    async def exit_after_draining(prefix: str) -> None:
        await db_session.execute(
            update(ProcessInstance)
            .where(ProcessInstance.id.startswith(prefix, autoescape=True))
            .values(stopped_at=ProcessInstance.started_at)
        )
        await db_session.commit()

    managed = [name for name in SERVICES if name.startswith(("worker-", "gateway-"))]
    assert len(managed) == 6
    for name in managed:
        await start(name)

    drained = []
    for line in upgrade_commands(tmp_path):
        if " --force-recreate " in line:
            await start(line.split()[-1])
        if " -m coreman.operations " not in line:
            continue
        arguments = shlex.split(line.split(" -m coreman.operations ")[1])
        if arguments[0] == "drain":
            prefix = arguments[arguments.index("--prefix") + 1]
            await exit_after_draining(prefix)
            drained.append(prefix.split(":")[0])
        code = await asyncio.to_thread(run_tool, arguments, monkeypatch)
        output = capsys.readouterr()
        assert code == 0, f"{line}\n{output.out}{output.err}"
    # 两个 worker 和两个平台的网关都走到了。
    assert set(drained) == set(managed)
